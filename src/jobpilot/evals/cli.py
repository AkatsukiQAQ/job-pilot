"""``jobpilot eval ...`` -- six commands that pass files to each other.

Each one opens its own read-only connection instead of borrowing the CLI's: an eval must not be
able to change the thing it measures, and ``mode=ro`` says so at the driver rather than in a
comment.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console

from jobpilot.classify.rules import load_rules
from jobpilot.classify.triage import BACKEND_ANTHROPIC, ConfigError
from jobpilot.evals import dataset, prelabel, sample, score
from jobpilot.evals import label as label_mod
from jobpilot.evals import run as run_mod
from jobpilot.evals import words as words_mod
from jobpilot.evals.dataset import PoolRow
from jobpilot.regions import get_region_pack, list_region_packs
from jobpilot.secrets import build_secret_store
from jobpilot.services import gmail_sync
from jobpilot.settings import Settings
from jobpilot.store.db import connect
from jobpilot.store.repo import CampaignRepo, EmailAccountRepo

console = Console(highlight=False)
err = Console(stderr=True, highlight=False)

eval_app = typer.Typer(
    help="Measure the classifier against mail you have labelled yourself.",
    no_args_is_help=True,
)

# Per-command rather than a setting: an eval set is a working file, and more than one of them is
# a normal thing to want (one per region pack, one per prompt experiment). Every command takes
# it, so a second set is a different path on the command line and nothing else.
EvalDir = Annotated[
    Path | None,
    typer.Option(
        "--eval-dir",
        help="Where the eval files live. Default: <data dir>/eval. Never put it in the repo.",
    ),
]


def _fail(message: str, code: int = 1) -> typer.Exit:
    err.print(f"[red]error:[/red] {message}")
    return typer.Exit(code=code)


def _settings() -> Settings:
    return Settings()


def _open(settings: Settings) -> sqlite3.Connection:
    if not settings.db_path.exists():
        raise _fail(f"no database at {settings.db_path}; run `jobpilot sync` first")
    return connect(settings.db_path, readonly=True)


def _rules(conn: sqlite3.Connection, settings: Settings) -> Any:
    campaign = CampaignRepo(conn).get_active()
    return load_rules(campaign.region_pack if campaign else None, settings.rules_dir)


def _tz(conn: sqlite3.Connection, settings: Settings) -> str:
    if settings.tz:
        return settings.tz
    campaign = CampaignRepo(conn).get_active()
    if campaign is not None and campaign.region_pack in list_region_packs():
        return get_region_pack(campaign.region_pack).default_tz
    return "UTC"


def _warn_if_unreadable(words: words_mod.Words) -> None:
    """Say so before the first screen, not after a hundred question marks.

    A console still on a legacy code page silently replaces whatever it cannot encode, which
    looks like a broken tool rather than a terminal setting.
    """
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    sample = "".join(words.categories.values())
    try:
        sample.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        err.print(
            f"[yellow]warning:[/yellow] this console is {encoding}, which cannot show the"
            f" {words.lang} screen. Set PYTHONUTF8=1 (or `chcp 65001`), or use --lang en."
        )


def _eval_dir(settings: Settings, override: Path | None = None) -> Path:
    path = (override or settings.eval_dir).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return path


@eval_app.command("sample")
def sample_cmd(
    n_random: Annotated[
        int, typer.Option("--random", help="Uniform draw; the only slice false alarms come from.")
    ] = sample.DEFAULT_RANDOM,
    per_category: Annotated[
        int, typer.Option("--per-category", help="Cap per category the system assigns today.")
    ] = sample.DEFAULT_PER_CATEGORY,
    n_probe: Annotated[
        int, typer.Option("--probe", help="Mail filed as nothing that looks like something.")
    ] = sample.DEFAULT_PROBE,
    seed: Annotated[int, typer.Option("--seed", help="Same seed, same sample.")] = (
        sample.DEFAULT_SEED
    ),
    fetch_bodies: Annotated[
        bool,
        typer.Option("--fetch-bodies/--no-fetch-bodies", help="Read missing bodies from Gmail."),
    ] = True,
    force: Annotated[
        bool, typer.Option("--force", help="Overwrite an existing pool (labels are kept).")
    ] = False,
    eval_dir: EvalDir = None,
) -> None:
    """Pick the messages to label and write pool.jsonl."""
    settings = _settings()
    eval_dir = _eval_dir(settings, eval_dir)
    if (eval_dir / dataset.POOL_FILE).exists() and not force:
        raise _fail(f"{eval_dir / dataset.POOL_FILE} exists; --force to replace it")
    conn = _open(settings)
    rows = sample.build_pool(
        conn,
        _rules(conn, settings),
        n_random=n_random,
        per_category=per_category,
        n_probe=n_probe,
        seed=seed,
    )
    dataset.save_pool(eval_dir, rows)
    summary = sample.summarise(rows)
    console.print(f"[bold]{summary.total}[/bold] messages -> {eval_dir / dataset.POOL_FILE}")
    console.print("  " + "  ".join(f"{k}={v}" for k, v in sorted(summary.by_pool.items())))
    console.print(f"  body on disk: {summary.with_body} ({summary.body_coverage * 100:.0f}%)")
    console.print("  now: " + "  ".join(f"{k}={v}" for k, v in sorted(summary.by_category.items())))
    if fetch_bodies:
        _fetch_bodies(conn, settings, eval_dir, rows)


def _fetch_bodies(
    conn: sqlite3.Connection, settings: Settings, eval_dir: Path, rows: list[PoolRow]
) -> None:
    from jobpilot.connectors.gmail import sync as gmail_api

    have = frozenset(dataset.load_bodies(eval_dir))
    accounts = EmailAccountRepo(conn)
    store = build_secret_store(settings)
    budget = gmail_api.Budget(settings.gmail_units_per_minute)
    written = 0
    for account_id in sorted({r.account_id for r in rows}):
        account = accounts.get(account_id)
        if account is None:
            continue
        mine = [r for r in rows if r.account_id == account_id]
        try:
            service = gmail_sync.get_service(store, account)
            fetched = sample.fetch_bodies(service, budget, mine, have=have)
        except Exception as e:
            err.print(f"[yellow]bodies for {account.email}: {e.__class__.__name__}[/yellow]")
            continue
        for body in fetched:
            dataset.append_jsonl(eval_dir / dataset.BODY_FILE, body)
            written += 1
    console.print(f"  fetched {written} bodies -> {eval_dir / dataset.BODY_FILE}")


@eval_app.command("prelabel")
def prelabel_cmd(
    model: Annotated[
        str, typer.Option("--model", help="Strong model that proposes a first answer.")
    ] = prelabel.DEFAULT_MODEL,
    limit: Annotated[
        int | None, typer.Option("--limit", help="Stop after this many calls.")
    ] = None,
    redo: Annotated[
        bool, typer.Option("--redo", help="Replace proposals that already exist.")
    ] = False,
    eval_dir: EvalDir = None,
) -> None:
    """Ask a strong model for a first answer on every sampled message.

    One call each, with the same prompt and the same whitelist the sync sends (decision D43):
    subject, sender domain and preview. Nothing else leaves the machine.
    """
    settings = _settings()
    eval_dir = _eval_dir(settings, eval_dir)
    rows = dataset.load_pool(eval_dir)
    if not rows:
        raise _fail("no pool; run `jobpilot eval sample` first")
    conn = _open(settings)
    secrets = build_secret_store(settings)
    # Checked before the first call, not during: a typo in the model id should cost nothing.
    try:
        backend, _ = prelabel.split_spec(model)
    except ConfigError as e:
        raise _fail(str(e)) from e
    hosted = backend == BACKEND_ANTHROPIC
    key = secrets.get("anthropic_api_key" if hosted else "openai_api_key")
    if hosted and not key:
        raise _fail("store a key with `jobpilot secrets set anthropic_api_key`")
    if not hosted and not settings.llm_base_url:
        raise _fail("set JOBPILOT_LLM_BASE_URL=<http://host:port/v1> to use a local model")

    todo = [r for r in rows if redo or r.proposal is None]
    if limit is not None:
        todo = todo[:limit]
    done = 0
    tokens = [0, 0]
    with typer.progressbar(todo, label="asking") as progress:
        for row in progress:
            request = _request_for(conn, row)
            if request is None:
                continue
            try:
                answer = prelabel.propose(
                    model,
                    request,
                    api_key=key,
                    base_url=settings.llm_base_url,
                    timeout=float(settings.llm_timeout_seconds),
                )
            except ConfigError as e:
                raise _fail(str(e)) from e
            if answer.proposal is None:
                continue
            row.proposal = answer.proposal
            tokens[0] += answer.input_tokens
            tokens[1] += answer.output_tokens
            done += 1
    dataset.save_pool(eval_dir, rows)
    console.print(f"{done} proposals, {tokens[0]} in / {tokens[1]} out tokens")


def _request_for(conn: sqlite3.Connection, row: PoolRow) -> Any:
    from jobpilot.classify.triage import TriageRequest

    found = conn.execute(
        "SELECT subject_public, snippet_public, from_domain, language"
        " FROM email_message WHERE gmail_id = ?",
        (row.gmail_id,),
    ).fetchone()
    if found is None:
        return None
    request = TriageRequest(
        subject=str(found["subject_public"] or ""),
        snippet=str(found["snippet_public"] or ""),
        from_domain=found["from_domain"],
        language=found["language"],
    )
    return request if (request.subject or request.snippet) else None


@eval_app.command("label")
def label_cmd(
    limit: Annotated[
        int | None, typer.Option("--limit", help="Stop after this many labels.")
    ] = None,
    lang: Annotated[
        str, typer.Option("--lang", help="Screen language: one of evals/data/screen.<lang>.yaml.")
    ] = "zh",
    eval_dir: EvalDir = None,
) -> None:
    """Judge the sampled mail yourself. Resumes where you left off; q saves and quits.

    Two verdicts are shown per message and they answer different questions: what the pipeline
    decided at sync time (k keeps it) and what the pre-labeller proposed (enter takes it).
    """
    settings = _settings()
    eval_dir = _eval_dir(settings, eval_dir)
    if not (eval_dir / dataset.POOL_FILE).exists():
        raise _fail("no pool; run `jobpilot eval sample` first")
    if lang not in words_mod.available_langs():
        raise _fail(f"no screen for {lang!r}; have: {', '.join(words_mod.available_langs())}")
    words = words_mod.Words.load(lang)
    _warn_if_unreadable(words)
    conn = _open(settings)
    result = label_mod.run_session(
        conn, eval_dir, console=console, words=words, tz=_tz(conn, settings), limit=limit
    )
    console.print(
        f"{words.text('done')} {result.labelled}, {words.text('skipped')} {result.skipped},"
        f" {words.text('undone')} {result.undone}, {words.text('remaining')} {result.remaining}"
    )


@eval_app.command("split")
def split_cmd(
    seed: Annotated[int, typer.Option("--seed")] = sample.DEFAULT_SEED,
    test_fraction: Annotated[
        float, typer.Option("--test-fraction", help="Share held back for the frozen half.")
    ] = 0.5,
    force: Annotated[
        bool, typer.Option("--force", help="Re-split even though a test lock exists.")
    ] = False,
    eval_dir: EvalDir = None,
) -> None:
    """Halve the labelled set into dev and test, stratified, and freeze test."""
    settings = _settings()
    eval_dir = _eval_dir(settings, eval_dir)
    if (eval_dir / dataset.LOCK_FILE).exists() and not force:
        raise _fail("a test split is already frozen; --force only if you mean to break it")
    rows = dataset.labelled_pool(eval_dir)
    if not rows:
        raise _fail("nothing labelled yet")
    split = dataset.assign_splits(rows, seed=seed, test_fraction=test_fraction)
    for row in split:
        dataset.append_jsonl(eval_dir / dataset.LABEL_FILE, row)
    lock = dataset.write_lock(eval_dir, split)
    dev = sum(1 for r in split if r.split == "dev")
    console.print(f"dev {dev}, test {lock['n']}  (lock {lock['sha256'][:12]})")


@eval_app.command("run")
def run_cmd(
    backend: Annotated[
        str, typer.Option("--backend", help="rules | anthropic:<model> | openai_compat:<model>")
    ] = run_mod.BACKEND_RULES,
    variant: Annotated[
        str, typer.Option("--variant", help="subject | snippet | body (how much the model sees)")
    ] = "subject",
    split: Annotated[
        str | None, typer.Option("--split", help="dev | test; default is everything labelled.")
    ] = None,
    pool: Annotated[str | None, typer.Option("--pool", help="random | stratified | probe")] = None,
    name: Annotated[str | None, typer.Option("--name", help="File name for the run.")] = None,
    eval_dir: EvalDir = None,
) -> None:
    """Replay the labelled mail through the production classifier and store the predictions."""
    settings = _settings()
    eval_dir = _eval_dir(settings, eval_dir)
    rows = [r for r in dataset.labelled_pool(eval_dir) if r.label is not None]
    if not rows:
        raise _fail("nothing labelled yet")
    if split is not None:
        rows = [r for r in rows if r.split == split]
    if pool is not None:
        rows = [r for r in rows if r.pool == pool]
    if not rows:
        raise _fail("no labelled messages match that filter")
    if variant not in {"subject", "snippet", "body"}:
        raise _fail(f"unknown variant {variant!r}")

    conn = _open(settings)
    if split == "test":
        warning = dataset.check_lock(eval_dir, dataset.labelled_pool(eval_dir))
        if warning:
            err.print(f"[yellow]warning:[/yellow] {warning}")
    try:
        if variant == "body" and run_mod.reaches_the_network(backend, settings):
            raise _fail(
                "the body variant only runs against a loopback model server: sending mail bodies"
                " to a hosted provider is outside the egress whitelist (decision D43)"
            )
        triage = run_mod.triager_for(backend, settings, build_secret_store(settings))
    except ConfigError as e:
        raise _fail(str(e)) from e

    config = run_mod.RunConfig(
        backend=backend,
        variant=variant,  # type: ignore[arg-type]
        review_threshold=settings.review_threshold,
        bodies=dataset.load_bodies(eval_dir),
    )
    results: list[Any] = []
    with typer.progressbar(length=len(rows), label="replaying") as progress:
        results = run_mod.replay(
            conn,
            _rules(conn, settings),
            rows,
            config=config,
            triage=triage,
            own_addresses=gmail_sync.own_addresses(conn),
            demoted=frozenset(),
            on_row=lambda _row: progress.update(1),
        )
    stamp = name or f"{dataset.run_stamp()}-{backend.replace(':', '-')}-{variant}"
    path = dataset.run_path(eval_dir, stamp)
    dataset.write_jsonl(path, results)
    report = score.score(results)
    console.print(score.render(report, title=stamp))
    console.print(f"[dim]{path}[/dim]")


@eval_app.command("score")
def score_cmd(
    run_file: Annotated[str, typer.Argument(help="Run file name or path.")],
    versus: Annotated[
        str | None, typer.Option("--vs", help="Earlier run to compare against.")
    ] = None,
    split: Annotated[str | None, typer.Option("--split", help="dev | test")] = None,
    pool: Annotated[str | None, typer.Option("--pool", help="random | stratified | probe")] = None,
    save: Annotated[bool, typer.Option("--save/--no-save", help="Write the report to disk.")] = (
        True
    ),
    eval_dir: EvalDir = None,
) -> None:
    """Read a run file and say how it went."""
    settings = _settings()
    eval_dir = _eval_dir(settings, eval_dir)
    rows = dataset.load_run(_resolve_run(eval_dir, run_file))
    if not rows:
        raise _fail(f"no rows in {run_file}")
    rows = score.filtered(rows, pool=pool, split=split)  # type: ignore[arg-type]
    if not rows:
        raise _fail("no rows match that filter")
    baseline = None
    old: list[Any] = []
    if versus is not None:
        old = score.filtered(
            dataset.load_run(_resolve_run(eval_dir, versus)),
            pool=pool,  # type: ignore[arg-type]
            split=split,
        )
        baseline = score.score(old) if old else None
    report = score.score(rows)
    text = score.render(report, title=Path(run_file).stem, baseline=baseline)
    if baseline is not None:
        moved = score.changes(rows, old)
        text += "\n## changed since " + Path(versus or "").stem + "\n" + "\n".join(moved) + "\n"
    console.print(text)
    if save:
        out = eval_dir / dataset.REPORT_DIR / f"{dataset.run_stamp()}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        console.print(f"[dim]{out}[/dim]")


def _resolve_run(eval_dir: Path, name: str) -> Path:
    direct = Path(name)
    if direct.exists():
        return direct
    return dataset.run_path(eval_dir, name)


__all__ = ["eval_app"]
