"""The labelling loop: one message on the screen, one keystroke, one line appended.

Three properties are worth more here than any feature:

* **Nothing is lost.** Every keystroke appends a line and flushes. Closing the terminal mid-way
  costs nothing, and ``resume`` is simply "the first pool row with no label yet".
* **Undo is a line, not a rewrite.** ``u`` appends a tombstone for the previous message, which
  the folding reader treats as "no label"; the cursor steps back and the message comes round
  again. No file is ever rewritten in place while a human is typing into it.
* **The human sees more than the model.** The proposal was made from the whitelist (subject,
  domain, preview); the screen also shows the raw body when it is on disk. Where those two
  disagree is where the eval set earns its keep, so the proposal is always shown as a suggestion
  and never pre-selected.

Two verdicts are on screen at once and they are not the same thing. The *system verdict* is what
the shipped pipeline decided when the mail was synced -- the thing under test. The *suggestion*
is what the strong model proposed during pre-labelling. ``k`` keeps the first, ``enter`` takes
the second, and a category key overrules both; which one a label came from is recorded, so "how
often was the system already right" is a query rather than a guess.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import click
from rich.console import Console
from rich.markup import escape

from jobpilot.domain import EmailCategory
from jobpilot.evals.dataset import (
    LABEL_FILE,
    Label,
    LabelSource,
    PoolRow,
    append_jsonl,
    load_bodies,
    load_labels,
    load_pool,
)
from jobpilot.evals.words import FALLBACK_LANG, Words

# Keys reserved for the loop itself; every other printable key may name a category.
ACCEPT = "\r"
KEEP_KEY = "k"  # label it with what the system already decided
COMPANY_KEY = "c"
NOTE_KEY = "n"
SKIP_KEY = "s"
UNDO_KEY = "u"
QUIT_KEY = "q"
PAGE_KEY = " "
HELP_KEY = "?"
_RESERVED = frozenset(
    {KEEP_KEY, COMPANY_KEY, NOTE_KEY, SKIP_KEY, UNDO_KEY, QUIT_KEY, PAGE_KEY, HELP_KEY}
)

BODY_PAGE = 900


def _key_map() -> dict[str, EmailCategory]:
    """digits, then letters that no command has taken, in enum order."""
    free = [c for c in "1234567890abcdefghijklmnoprtvwxyz" if c not in _RESERVED]
    return dict(zip(free, EmailCategory, strict=False))


KEYS: dict[str, EmailCategory] = _key_map()
BY_CATEGORY: dict[EmailCategory, str] = {v: k for k, v in KEYS.items()}


@dataclass
class _View:
    """What the screen shows for one message, read fresh from the database."""

    subject: str = ""
    snippet: str = ""
    from_addr: str | None = None
    from_domain: str | None = None
    body: str | None = None
    language: str | None = None

    @classmethod
    def load(cls, conn: sqlite3.Connection, gmail_id: str, bodies: dict[str, str]) -> _View:
        # By gmail_id, never msg_id: the row id is a local autoincrement that a rebuilt mailbox
        # hands out again in a different order, which would silently show the wrong mail.
        row = conn.execute(
            "SELECT gmail_id, subject, snippet, from_addr, from_domain, body_text, language"
            " FROM email_message WHERE gmail_id = ?",
            (gmail_id,),
        ).fetchone()
        if row is None:
            return cls()
        return cls(
            subject=str(row["subject"] or ""),
            snippet=str(row["snippet"] or ""),
            from_addr=row["from_addr"],
            from_domain=row["from_domain"],
            body=row["body_text"] or bodies.get(str(row["gmail_id"])),
            language=row["language"],
        )


def _local_date(ms: int, tz: str) -> str:
    try:
        zone: Any = ZoneInfo(tz)
    except Exception:
        zone = UTC
    return datetime.fromtimestamp(ms / 1000, tz=zone).strftime("%Y-%m-%d %H:%M")


def _render(
    console: Console,
    row: PoolRow,
    view: _View,
    words: Words,
    *,
    position: tuple[int, int],
    page: int,
    note: str = "",
    company: str | None = None,
    tz: str = "UTC",
) -> None:
    console.clear()
    done, total = position
    console.print(
        f"[bold]{done + 1}/{total}[/bold]  pool=[cyan]{row.pool}[/cyan]"
        f"  [dim]{words.text('date')} {_local_date(row.internal_date_ms, tz)}"
        f"  {words.text('sender')} {escape(view.from_addr or '?')}"
        f"  {words.text('language')} {view.language or '?'}[/dim]"
    )
    console.print(f"[bold]{words.text('subject')}[/bold] {escape(view.subject) or '-'}")
    if view.snippet:
        console.print(f"[bold]{words.text('snippet')}[/bold] {escape(view.snippet[:300])}")
    if view.body:
        chunk = view.body[page * BODY_PAGE : (page + 1) * BODY_PAGE]
        more = (
            f" [dim]({words.text('body_more')})[/dim]"
            if len(view.body) > (page + 1) * BODY_PAGE
            else ""
        )
        console.print(f"[bold]{words.text('body')}[/bold] {escape(chunk)}{more}")
    else:
        console.print(f"[dim]{words.text('body_missing')}[/dim]")

    # The two verdicts, each next to the key that takes it. They are different claims: one is
    # the pipeline being measured, the other is the pre-labeller's opinion.
    console.print()
    prior = row.prior
    if prior.category is not None:
        confidence = f"{prior.confidence:.2f}" if prior.confidence is not None else "-"
        console.print(
            f"[yellow]{words.text('current')}[/yellow]  {escape(words.named(prior.category))}"
            f"  {confidence}  {prior.method or '-'}"
            f"   [dim]<- {words.text('keep_hint')}[/dim]"
        )
    else:
        console.print(f"[dim]{words.text('current_none')}[/dim]")
    if row.proposal is not None:
        p = row.proposal
        company_text = f"  {words.text('company')}={escape(p.company)}" if p.company else ""
        console.print(
            f"[green]{words.text('proposal')}[/green]  {escape(words.named(p.category))}"
            f"  {p.confidence:.2f}{company_text}  [dim]{escape(p.reason)}[/dim]"
            f"   [dim]<- {words.text('accept_hint')}[/dim]"
        )
    else:
        console.print(f"[dim]{words.text('proposal_none')}[/dim]")
    if company or note:
        console.print(
            f"[magenta]{words.text('pending')}[/magenta]"
            f"  {words.text('company')}={escape(company or '-')}  {escape(note or '-')}"
        )

    console.print()
    console.print(_keys_line(words))
    console.print(
        f"[dim]{words.text('key_company')}  {words.text('key_note')}  {words.text('key_skip')}"
        f"  {words.text('key_undo')}  {words.text('key_quit')}  {words.text('key_help')}[/dim]"
    )


def _keys_line(words: Words) -> str:
    parts = [f"[cyan]{key}[/cyan] {words.category(category)}" for key, category in KEYS.items()]
    lines: list[str] = []
    for i in range(0, len(parts), 5):
        lines.append("  ".join(parts[i : i + 5]))
    return "\n".join(lines)


def _ask_text(console: Console, question: str, default: str = "") -> str:
    console.print(f"[bold]{question}[/bold] ", end="")
    try:
        return input().strip() or default
    except (EOFError, KeyboardInterrupt):
        return default


@dataclass
class SessionResult:
    labelled: int = 0
    skipped: int = 0
    undone: int = 0
    remaining: int = 0


def run_session(
    conn: sqlite3.Connection,
    eval_dir: Path,
    *,
    console: Console,
    words: Words | None = None,
    tz: str = "UTC",
    limit: int | None = None,
    getkey: Any = None,
) -> SessionResult:
    """Label until the pool runs out, the limit is reached, or the human presses q.

    ``getkey`` is injected so a test can drive the loop with a list of keystrokes; it defaults to
    ``click.getchar``, which reads one key without waiting for a newline.
    """
    read_key = getkey or click.getchar
    words = words or Words.load(FALLBACK_LANG)
    pool = load_pool(eval_dir)
    bodies = load_bodies(eval_dir)
    labels = load_labels(eval_dir)
    path = eval_dir / LABEL_FILE
    result = SessionResult()

    todo = [row for row in pool if row.gmail_id not in labels]
    done_before = len(pool) - len(todo)
    index = 0
    page = 0
    note = ""
    company: str | None = None
    history: list[tuple[int, PoolRow]] = []  # (position, labelled row) so undo can step back

    while index < len(todo):
        if limit is not None and result.labelled >= limit:
            break
        row = todo[index]
        view = _View.load(conn, row.gmail_id, bodies)
        _render(
            console,
            row,
            view,
            words,
            position=(done_before + index, len(pool)),
            page=page,
            note=note,
            company=company,
            tz=tz,
        )
        key = read_key()
        if key in {QUIT_KEY, "\x03", "\x04"}:  # q, Ctrl-C, Ctrl-D
            break
        if key == PAGE_KEY:
            page = page + 1 if view.body and (page + 1) * BODY_PAGE < len(view.body) else 0
            continue
        if key == HELP_KEY:
            console.print(_keys_line(words))
            read_key()
            continue
        if key == UNDO_KEY:
            if history:
                position, previous = history.pop()
                # A tombstone, not a rewrite: the folding reader sees "no label" again.
                append_jsonl(path, previous.model_copy(update={"label": None}))
                result.undone += 1
                result.labelled = max(0, result.labelled - 1)
                index = position
            note, company, page = "", None, 0
            continue
        if key == SKIP_KEY:
            result.skipped += 1
            index += 1
            note, company, page = "", None, 0
            continue
        if key == COMPANY_KEY:
            company = _ask_text(console, words.text("ask_company")) or None
            continue
        if key == NOTE_KEY:
            note = _ask_text(console, words.text("ask_note"))
            continue

        category: EmailCategory | None = None
        source: LabelSource = "manual"
        if key in {ACCEPT, "\n"} and row.proposal is not None:
            category = EmailCategory(row.proposal.category)
            source = "proposal"
        elif key == KEEP_KEY and row.prior.category is not None:
            # "The system already had it right" is a verdict of its own, and the one that makes
            # the baseline measurable -- it must cost one key, not a hunt through the legend.
            category = EmailCategory(row.prior.category)
            source = "prior"
        elif key in KEYS:
            category = KEYS[key]
        if category is None:
            continue

        if company is None and source == "proposal" and row.proposal is not None:
            company = row.proposal.company
        labelled = row.model_copy(
            update={
                "label": Label(
                    category=category,
                    company=company,
                    note=note,
                    source=source,
                )
            }
        )
        append_jsonl(path, labelled)
        history.append((index, labelled))
        result.labelled += 1
        index += 1
        note, company, page = "", None, 0

    result.remaining = len(todo) - index
    return result


__all__ = ["KEYS", "SessionResult", "run_session"]
