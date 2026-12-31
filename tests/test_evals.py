"""The eval harness: sampling, labelling, replay, scoring.

The harness is the instrument the triager will be judged by, so these tests are mostly about the
instrument not lying -- a seed that reproduces, a label log that survives being killed, a rate
that refuses to be computed on a slice it would misdescribe, and a replay that cannot write.
"""

from __future__ import annotations

import io
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from jobpilot.classify.rules import load_rules, rule_rows
from jobpilot.classify.triage import ConfigError, TriageRequest, TriageVerdict
from jobpilot.domain import EmailCategory
from jobpilot.evals import dataset, prelabel, sample, score, words
from jobpilot.evals import label as label_mod
from jobpilot.evals import run as run_mod
from jobpilot.evals.dataset import Label, Pool, PoolRow, Prior, Proposal, RunRow
from jobpilot.services import pipeline
from jobpilot.settings import Settings
from jobpilot.store.db import connect
from jobpilot.store.repo import ClassificationRepo, EmailAccountRepo, EmailRepo, RuleRepo
from tests.fakes.mails import corpus, make_record


@pytest.fixture
def rs(conn: sqlite3.Connection, tmp_path: Path):
    compiled = load_rules("japan", tmp_path)
    RuleRepo(conn).sync(rule_rows(compiled))
    return compiled


@pytest.fixture
def mailbox(conn: sqlite3.Connection, rs) -> list[int]:
    """The fixture corpus, stored and classified exactly as a sync would leave it."""
    EmailAccountRepo(conn).add("me@example.com", token_ref="acct-eval")
    emails = EmailRepo(conn)
    classifications = ClassificationRepo(conn)
    ids: list[int] = []
    for case in corpus():
        msg_id, _ = emails.upsert(case.record)
        stored = emails.get(msg_id)
        assert stored is not None
        created, _ = pipeline.classify_message(rs, stored)
        classifications.upsert(created)
        ids.append(msg_id)
    return ids


@pytest.fixture
def quiet() -> Console:
    """A console that renders into nothing, so a labelling test prints no screens."""
    return Console(file=io.StringIO(), width=100)


@pytest.fixture
def eval_dir(tmp_path: Path) -> Path:
    path = tmp_path / "eval"
    path.mkdir()
    return path


# ------------------------------------------------------------------------------------ sampling


def test_the_same_seed_picks_the_same_sample(conn, rs, mailbox) -> None:
    first = sample.build_pool(conn, rs, n_random=5, per_category=2, n_probe=3, seed=7)
    second = sample.build_pool(conn, rs, n_random=5, per_category=2, n_probe=3, seed=7)
    assert [r.gmail_id for r in first] == [r.gmail_id for r in second]
    assert [r.pool for r in first] == [r.pool for r in second]


def test_a_message_belongs_to_one_slice_only(conn, rs, mailbox) -> None:
    rows = sample.build_pool(conn, rs, n_random=5, per_category=3, n_probe=5, seed=11)
    ids = [r.gmail_id for r in rows]
    assert len(ids) == len(set(ids))


def test_the_stratified_slice_is_capped_per_category(conn, rs, mailbox) -> None:
    rows = sample.build_pool(conn, rs, n_random=0, per_category=1, n_probe=0, seed=3)
    counts: dict[str, int] = {}
    for row in rows:
        name = row.prior.category or "unclassified"
        counts[name] = counts.get(name, 0) + 1
    assert rows and max(counts.values()) == 1


def test_the_probe_finds_the_mail_the_rules_filed_as_nothing(conn, rs, mailbox) -> None:
    """Two shapes of miss the other slices cannot reach: a bland message inside a thread that is
    plainly a selection process, and one from a company already in the tracker."""
    emails = EmailRepo(conn)
    classifications = ClassificationRepo(conn)
    conn.execute(
        "INSERT INTO company (name, name_norm, domain) VALUES ('Acme', 'acme', 'acme.example')"
    )
    for record in (
        make_record("miss1", thread_id="ja2", subject="FW", from_addr="hr@nimbus.example"),
        make_record("miss2", subject="A question", from_addr="hr@acme.example"),
    ):
        msg_id, _ = emails.upsert(record)
        stored = emails.get(msg_id)
        assert stored is not None
        created, _ = pipeline.classify_message(rs, stored)
        assert created.category is EmailCategory.OTHER  # the rules have no opinion
        classifications.upsert(created)

    rows = sample.build_pool(conn, rs, n_random=0, per_category=0, n_probe=20, seed=5)
    assert {r.gmail_id for r in rows} >= {"miss1", "miss2"}
    for row in rows:
        assert row.pool == "probe"
        category = row.prior.category
        assert category is None or EmailCategory(category) in {
            EmailCategory.OTHER,
            EmailCategory.OTHER,
            EmailCategory.OTHER,
        }


def test_the_sample_records_what_the_system_thinks_today(conn, rs, mailbox) -> None:
    rows = sample.build_pool(conn, rs, n_random=30, per_category=0, n_probe=0, seed=2)
    priors = {r.gmail_id: r.prior for r in rows}
    stored = {
        str(r["gmail_id"]): r
        for r in conn.execute(
            "SELECT m.gmail_id, c.category, c.confidence FROM email_message m"
            " JOIN email_classification c ON c.msg_id = m.msg_id"
        )
    }
    for gmail_id, prior in priors.items():
        assert prior.category == stored[gmail_id]["category"]
        assert prior.confidence == pytest.approx(stored[gmail_id]["confidence"])


# ------------------------------------------------------------------------------------ labelling


def _pool(eval_dir: Path, rows: list[tuple[str, int, Pool]]) -> None:
    dataset.save_pool(
        eval_dir,
        [
            PoolRow(
                gmail_id=gmail_id,
                msg_id=msg_id,
                account_id=1,
                pool=pool,
                prior=Prior(category="other", confidence=0.9, method="llm"),
                proposal=Proposal(category="result", confidence=0.8, company="Acme"),
            )
            for gmail_id, msg_id, pool in rows
        ],
    )


class Keys:
    """A keyboard, as a list. The loop asks for one key at a time and so does this."""

    def __init__(self, *keys: str) -> None:
        self.keys = list(keys)

    def __call__(self) -> str:
        return self.keys.pop(0) if self.keys else "q"


def test_a_session_appends_one_line_per_verdict(conn, mailbox, eval_dir, quiet) -> None:
    _pool(eval_dir, [("en1", mailbox[0], "random"), ("en2", mailbox[1], "stratified")])
    result = label_mod.run_session(
        conn,
        eval_dir,
        console=quiet,
        getkey=Keys("\r", label_mod.BY_CATEGORY[EmailCategory.OTHER]),
    )
    assert result.labelled == 2
    labels = dataset.load_labels(eval_dir)
    assert labels["en1"].label is not None
    assert labels["en1"].label.category is EmailCategory.RESULT  # accepted the proposal
    assert labels["en1"].label.source == "proposal"
    assert labels["en2"].label is not None
    assert labels["en2"].label.category is EmailCategory.OTHER
    assert labels["en2"].label.source == "manual"


def test_a_session_resumes_where_it_stopped(conn, mailbox, eval_dir, quiet) -> None:
    _pool(eval_dir, [("en1", mailbox[0], "random"), ("en2", mailbox[1], "random")])
    first = label_mod.run_session(conn, eval_dir, console=quiet, getkey=Keys("\r", "q"))
    assert first.labelled == 1
    second = label_mod.run_session(conn, eval_dir, console=quiet, getkey=Keys("\r"))
    assert second.labelled == 1
    assert set(dataset.load_labels(eval_dir)) == {"en1", "en2"}


def test_undo_takes_a_verdict_back(conn, mailbox, eval_dir, quiet) -> None:
    _pool(eval_dir, [("en1", mailbox[0], "random"), ("en2", mailbox[1], "random")])
    result = label_mod.run_session(
        conn, eval_dir, console=quiet, getkey=Keys("\r", "u", "\r", "\r")
    )
    assert result.undone == 1
    labels = dataset.load_labels(eval_dir)
    assert set(labels) == {"en1", "en2"}  # the undone one was labelled again afterwards
    assert len(dataset.read_jsonl(eval_dir / dataset.LABEL_FILE)) == 4  # log, not table


def test_keeping_the_system_verdict_takes_one_key(conn, mailbox, eval_dir, quiet) -> None:
    """The baseline has to be cheap to record, or it never gets recorded."""
    _pool(eval_dir, [("en1", mailbox[0], "random")])
    result = label_mod.run_session(conn, eval_dir, console=quiet, getkey=Keys(label_mod.KEEP_KEY))
    assert result.labelled == 1
    label = dataset.load_labels(eval_dir)["en1"].label
    assert label is not None
    assert label.category is EmailCategory.OTHER  # the prior in _pool(), not the proposal
    assert label.source == "prior"


def test_a_subject_in_square_brackets_does_not_break_the_screen(
    conn, mailbox, eval_dir, quiet
) -> None:
    """Mail is data, not markup: '[GitHub] ...' subjects are common and rich would eat them."""
    emails = EmailRepo(conn)
    msg_id, _ = emails.upsert(
        make_record("sq1", subject="[Acme] /bold run failed", from_addr="ci@acme.example")
    )
    _pool(eval_dir, [("sq1", msg_id, "random")])
    rendered = io.StringIO()
    label_mod.run_session(
        conn, eval_dir, console=Console(file=rendered, width=120), getkey=Keys("s")
    )
    assert "[Acme] /bold run failed" in rendered.getvalue()


def test_a_pool_survives_the_mailbox_being_rebuilt(conn, rs, mailbox, eval_dir, quiet) -> None:
    """msg_id is a local autoincrement; a re-sync hands the same mail different ids, so the
    pool has to resolve by the Gmail id or it silently labels the wrong messages."""
    rows = sample.build_pool(conn, rs, n_random=3, per_category=0, n_probe=0, seed=9)
    dataset.save_pool(eval_dir, rows)
    subjects = {
        r.gmail_id: conn.execute(
            "SELECT subject FROM email_message WHERE gmail_id = ?", (r.gmail_id,)
        ).fetchone()["subject"]
        for r in rows
    }
    # Shift every msg_id, as a wiped-and-refilled database would.
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("UPDATE email_message SET msg_id = msg_id + 500")
    conn.execute("PRAGMA foreign_keys=ON")
    for row in rows:
        view = label_mod._View.load(conn, row.gmail_id, {})
        assert view.subject == subjects[row.gmail_id]


def test_every_category_has_a_word_in_every_screen(eval_dir) -> None:
    for lang in words.available_langs():
        screen = words.Words.load(lang)
        missing = [c.value for c in EmailCategory if c.value not in screen.categories]
        assert missing == [], (lang, missing)
        assert screen.named(EmailCategory.PORTAL).endswith("(portal)")


def test_an_unknown_language_falls_back_rather_than_crashing() -> None:
    screen = words.Words.load("klingon")
    assert screen.category(EmailCategory.PORTAL) == "check the portal"  # the English file
    assert screen.text("current") == "system says"


def test_a_half_written_line_is_not_fatal(eval_dir) -> None:
    path = eval_dir / dataset.LABEL_FILE
    row = PoolRow(gmail_id="a", msg_id=1, account_id=1, pool="random")
    labelled = row.model_copy(update={"label": Label(category=EmailCategory.OTHER)})
    dataset.append_jsonl(path, labelled)
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"gmail_id": "b", "msg_')  # killed mid-write
    assert set(dataset.load_labels(eval_dir)) == {"a"}


# --------------------------------------------------------------------------------------- splits


def _labelled(category: EmailCategory, n: int, pool: Pool = "random") -> list[PoolRow]:
    return [
        PoolRow(
            gmail_id=f"{category.value}-{i}",
            msg_id=i,
            account_id=1,
            pool=pool,
            label=Label(category=category),
        )
        for i in range(n)
    ]


def test_both_halves_get_the_scarce_categories(eval_dir) -> None:
    rows = _labelled(EmailCategory.OTHER, 20) + _labelled(EmailCategory.RESULT, 4)
    split = dataset.assign_splits(rows, seed=1)
    rejections = [r for r in split if r.label and r.label.category is EmailCategory.RESULT]
    assert sum(r.split == "test" for r in rejections) == 2
    assert sum(r.split == "dev" for r in rejections) == 2


def test_the_lock_notices_a_changed_test_set(eval_dir) -> None:
    rows = dataset.assign_splits(_labelled(EmailCategory.OTHER, 10), seed=1)
    dataset.write_lock(eval_dir, rows)
    assert dataset.check_lock(eval_dir, rows) is None
    more = dataset.assign_splits(_labelled(EmailCategory.OTHER, 12), seed=1)
    assert dataset.check_lock(eval_dir, more) is not None


# ---------------------------------------------------------------------------------------- replay


class FakeTriager:
    name = "fake"

    def __init__(self, verdict: TriageVerdict | None = None) -> None:
        self.verdict = verdict
        self.seen: list[TriageRequest] = []

    def triage(self, request: TriageRequest) -> TriageVerdict | None:
        self.seen.append(request)
        return self.verdict


def test_the_variant_decides_what_the_backend_is_shown() -> None:
    inner = FakeTriager()
    request = TriageRequest(subject="s", snippet="preview", from_domain="acme.example")

    subject_only = run_mod.VariantTriager(inner=inner, variant="subject")
    subject_only.start("the whole body")
    subject_only.triage(request)
    assert inner.seen[-1].snippet == ""
    assert inner.seen[-1].body is None

    with_snippet = run_mod.VariantTriager(inner=inner, variant="snippet")
    with_snippet.start("the whole body")
    with_snippet.triage(request)
    assert inner.seen[-1].snippet == "preview"
    assert inner.seen[-1].body is None

    with_body = run_mod.VariantTriager(inner=inner, variant="body")
    with_body.start("the whole body")
    with_body.triage(request)
    assert inner.seen[-1].body == "the whole body"
    assert with_body.body_used is True


def test_a_run_cannot_write_to_the_database(conn, rs, mailbox, settings: Settings) -> None:
    rows = [
        PoolRow(
            gmail_id=f"en{i}",
            msg_id=msg_id,
            account_id=1,
            pool="random",
            label=Label(category=EmailCategory.RESULT),
        )
        for i, msg_id in enumerate(mailbox[:5], start=1)
    ]
    conn.commit() if hasattr(conn, "commit") else None
    readonly = connect(settings.db_path, readonly=True)
    results = run_mod.replay(readonly, rs, rows, config=run_mod.RunConfig())
    assert len(results) == 5
    with pytest.raises(sqlite3.OperationalError):
        readonly.execute("DELETE FROM email_message")
    readonly.close()


def test_a_replayed_row_carries_both_answers(conn, rs, mailbox) -> None:
    rows = [
        PoolRow(
            gmail_id="ja2",
            msg_id=mailbox[8],
            account_id=1,
            pool="stratified",
            split="dev",
            label=Label(category=EmailCategory.RESULT),
        )
    ]
    results = run_mod.replay(conn, rs, rows, config=run_mod.RunConfig(backend="rules"))
    assert results[0].truth is EmailCategory.RESULT
    assert results[0].predicted is EmailCategory.RESULT
    assert results[0].asked is False  # no backend was injected
    assert results[0].split == "dev"


def test_the_body_variant_refuses_a_hosted_backend(settings: Settings) -> None:
    assert run_mod.reaches_the_network("anthropic:claude-haiku-5-5", settings) is True
    assert run_mod.reaches_the_network("rules", settings) is False
    local = settings.model_copy(update={"llm_base_url": "http://127.0.0.1:11434/v1"})
    assert run_mod.reaches_the_network("openai_compat:qwen3", local) is False


# --------------------------------------------------------------------------------------- scoring


def _run_row(truth: str, predicted: str, **kwargs: Any) -> RunRow:
    base: dict[str, Any] = {
        "gmail_id": f"{truth}->{predicted}-{kwargs.get('gmail_id', '')}",
        "msg_id": 1,
        "pool": "random",
        "truth": truth,
        "predicted": predicted,
        "confidence": 0.9,
        "needs_review": False,
        "method": "llm",
    }
    base.update(kwargs)
    return RunRow.model_validate(base)


def test_the_three_readings_count_what_they_say() -> None:
    rows = [
        _run_row("result", "result"),  # strict hit
        _run_row("interview", "task"),  # same group, wrong category
        _run_row("result", "other"),  # lost a process
        _run_row("other", "other"),  # strict hit
    ]
    report = score.score(rows)
    assert report.strict == pytest.approx(0.5)
    assert report.grouped == pytest.approx(0.75)
    assert report.weighted == pytest.approx((1 + 0.5 + 0 + 1) / 4)
    # of the three that really announce a step, two stayed in the process group
    assert report.action_recall == pytest.approx(2 / 3)
    assert report.action_recall_strict == pytest.approx(1 / 3)


def test_a_false_alarm_rate_needs_the_random_slice() -> None:
    biased = [_run_row("other", "result", pool="probe")]
    assert score.score(biased).false_alarm is None
    honest = [_run_row("other", "result"), _run_row("other", "other")]
    assert score.score(honest).false_alarm == pytest.approx(0.5)


def test_the_queue_table_counts_the_errors_nobody_sees() -> None:
    rows = [
        _run_row("result", "other", needs_review=False),  # wrong and silent
        _run_row("result", "other", needs_review=True, gmail_id="2"),  # wrong but queued
        _run_row("other", "other", needs_review=True, gmail_id="3"),  # queued for nothing
    ]
    queue = score.score(rows).queue
    assert queue.errors == 2
    assert queue.flagged == 2
    assert queue.queue_precision == pytest.approx(0.5)
    assert queue.silent_errors == 1
    assert queue.silent_process_errors == 1


def test_calibration_says_what_a_confidence_is_worth() -> None:
    rows = [_run_row("result", "result", gmail_id=str(i)) for i in range(5)]
    rows += [_run_row("result", "other", gmail_id=f"x{i}") for i in range(5)]
    report = score.score(rows)
    bucket = next(b for b in report.calibration if b.low == 0.9)
    assert bucket.n == 10
    assert bucket.mean_confidence == pytest.approx(0.9)
    assert bucket.accuracy == pytest.approx(0.5)
    assert report.ece == pytest.approx(0.4)


def test_a_report_can_be_rendered_and_compared() -> None:
    old = [_run_row("result", "other")]
    new = [_run_row("result", "result")]
    text = score.render(score.score(new), title="t", baseline=score.score(old))
    assert "grouped hit" in text and "queue" in text
    assert score.changes(new, old) == [] or "fixed" in score.changes(new, old)[0]


# --------------------------------------------------------------------------------------- egress


def test_the_prelabeller_sends_only_the_whitelist(monkeypatch) -> None:
    sent: dict[str, Any] = {}

    def fake_post(url, payload, *, headers, allowed_host, timeout):
        sent["url"] = url
        sent["payload"] = payload
        sent["host"] = allowed_host
        return {
            "content": [
                {
                    "type": "text",
                    "text": '{"category": "result", "outcome": "fail", "confidence": 0.9}',
                }
            ]
        }

    monkeypatch.setattr(prelabel, "post_json", fake_post)
    request = TriageRequest(
        subject="scrubbed subject",
        snippet="scrubbed preview",
        from_domain="acme.example",
        language="en",
        body="the body, which must stay on this machine",
    )
    answer = prelabel.propose("anthropic:claude-opus-5-5", request, api_key="k")
    assert answer.proposal is not None
    assert answer.proposal.category == "result"
    content = sent["payload"]["messages"][0]["content"]
    assert "scrubbed subject" in content
    assert "acme.example" in content
    assert "scrubbed preview" in content
    assert "stay on this machine" not in content
    assert sent["host"] == "api.anthropic.com"


def test_a_prelabel_spec_must_name_a_backend() -> None:
    assert prelabel.split_spec("anthropic:claude-opus-5-5") == ("anthropic", "claude-opus-5-5")
    with pytest.raises(ConfigError):
        prelabel.split_spec("claude-opus-5-5")
    with pytest.raises(ConfigError):
        prelabel.split_spec("rules:something")


def test_the_label_keys_cover_every_category() -> None:
    assert set(label_mod.KEYS.values()) == set(EmailCategory)
    assert not set(label_mod.KEYS) & {"k", "c", "n", "s", "u", "q", " ", "?"}


def test_nothing_in_the_pool_file_carries_a_body(conn, rs, mailbox, eval_dir) -> None:
    """The pool is an index into the mailbox, not a copy of it."""
    rows = sample.build_pool(conn, rs, n_random=5, per_category=0, n_probe=0, seed=4)
    dataset.save_pool(eval_dir, rows)
    text = (eval_dir / dataset.POOL_FILE).read_text(encoding="utf-8")
    bodies = [c.record.body_text for c in corpus() if c.record.body_text]
    assert all(body not in text for body in bodies)


def test_eval_dir_puts_the_files_where_the_flag_says(
    conn, rs, mailbox, runner, settings: Settings, tmp_path: Path
) -> None:
    """One eval set per experiment: the directory is a flag, not a setting."""
    from jobpilot.cli import app

    elsewhere = tmp_path / "experiment-two"
    result = runner.invoke(
        app,
        ["eval", "sample", "--eval-dir", str(elsewhere), "--no-fetch-bodies", "--random", "3"],
    )
    assert result.exit_code == 0, result.output
    assert (elsewhere / dataset.POOL_FILE).exists()
    assert not (settings.eval_dir / dataset.POOL_FILE).exists()


def test_the_sampler_sees_messages_with_no_classification(conn, rs, mailbox) -> None:
    EmailRepo(conn).upsert(make_record("new1", subject="Untouched", from_addr="x@acme.example"))
    rows = sample.build_pool(conn, rs, n_random=100, per_category=0, n_probe=0, seed=6)
    fresh = next(r for r in rows if r.gmail_id == "new1")
    assert fresh.prior.category is None
