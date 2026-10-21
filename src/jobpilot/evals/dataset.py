"""The files the eval commands pass between themselves, and the rows inside them.

Everything is JSONL, one object per line, because the only writer that matters is the labelling
loop: it appends after every keystroke, so an interrupted session loses nothing. Labels are an
append-only log rather than a table -- a correction is a later line for the same message, and an
undo is a line whose ``label`` is null. ``load_labels`` folds the log by ``gmail_id``, last line
wins, which makes resume, correction and undo the same mechanism.
"""

from __future__ import annotations

import hashlib
import json
import random
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from jobpilot.domain import EmailCategory

Pool = Literal["random", "stratified", "probe"]
Split = Literal["dev", "test"]
Variant = Literal["subject", "snippet", "body"]
LabelSource = Literal["manual", "proposal", "prior"]

POOL_FILE = "pool.jsonl"
LABEL_FILE = "labels.jsonl"
BODY_FILE = "bodies.jsonl"
LOCK_FILE = "test.lock"
RUN_DIR = "runs"
REPORT_DIR = "reports"


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def run_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


class Prior(BaseModel):
    """What the system thought before anyone looked -- the thing under test, recorded up front."""

    category: str | None = None
    confidence: float | None = None
    method: str | None = None
    model: str | None = None
    needs_review: bool | None = None


class Proposal(BaseModel):
    """The strong model's answer, shown to the labeller as a starting point."""

    category: str
    confidence: float
    company: str | None = None
    reason: str = ""
    model: str = ""


class Label(BaseModel):
    """The human verdict, and where it came from.

    ``source`` is the cheap half of two measurements: ``prior`` counts the times the shipped
    pipeline was already right (the baseline, confirmed by a human rather than assumed), and
    ``proposal`` counts the times the pre-labeller was. ``manual`` is the interesting rest --
    the mail neither of them read correctly.
    """

    category: EmailCategory
    company: str | None = None
    note: str = ""
    source: LabelSource = "manual"
    labelled_at: str = Field(default_factory=now_iso)


class PoolRow(BaseModel):
    """One sampled message as it travels from sampling to scoring.

    Only ``subject_public`` is carried along, and only so the files stay readable by eye; every
    other piece of text is read from the database when it is needed, which keeps one copy of the
    mail on the machine instead of two.
    """

    gmail_id: str
    msg_id: int
    account_id: int
    pool: Pool
    internal_date_ms: int = 0
    from_domain: str | None = None
    subject_public: str = ""
    has_body: bool = False
    prior: Prior = Field(default_factory=Prior)
    proposal: Proposal | None = None
    label: Label | None = None
    split: Split | None = None


class RunRow(BaseModel):
    """One message replayed through ``classify_message``."""

    gmail_id: str
    msg_id: int
    pool: Pool
    split: Split | None = None
    truth: EmailCategory
    predicted: EmailCategory
    confidence: float
    needs_review: bool
    method: str
    company: str | None = None
    backend: str = ""
    variant: Variant = "subject"
    asked: bool = False  # whether the triager was consulted at all (D45 only asks the unsettled)
    body_used: bool = False  # 'body' variant falls back to the snippet when none was fetched
    elapsed_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


class BodyRow(BaseModel):
    gmail_id: str
    body_text: str
    fetched_at: str = Field(default_factory=now_iso)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Every parsable line. A half-written last line is skipped, not fatal: the labelling loop
    appends while the process may be killed at any moment, and losing one keystroke is better
    than refusing to open the file."""
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def write_jsonl(path: Path, rows: list[BaseModel]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(r.model_dump_json() + "\n" for r in rows)
    path.write_text(body, encoding="utf-8")


def append_jsonl(path: Path, row: BaseModel) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(row.model_dump_json() + "\n")
        fh.flush()


def load_pool(eval_dir: Path) -> list[PoolRow]:
    return [PoolRow.model_validate(r) for r in read_jsonl(eval_dir / POOL_FILE)]


def save_pool(eval_dir: Path, rows: list[PoolRow]) -> None:
    write_jsonl(eval_dir / POOL_FILE, list(rows))


def load_labels(eval_dir: Path) -> dict[str, PoolRow]:
    """The folded label log: the last line for a message is the one that counts, and a line with
    no label removes it (that is what undo writes)."""
    folded: dict[str, PoolRow] = {}
    for raw in read_jsonl(eval_dir / LABEL_FILE):
        try:
            row = PoolRow.model_validate(raw)
        except ValueError:
            continue
        if row.label is None:
            folded.pop(row.gmail_id, None)
        else:
            folded[row.gmail_id] = row
    return folded


def labelled_pool(eval_dir: Path) -> list[PoolRow]:
    """The sample in pool order, carrying whatever labels exist, unlabelled ones dropped."""
    labels = load_labels(eval_dir)
    return [labels[row.gmail_id] for row in load_pool(eval_dir) if row.gmail_id in labels]


def load_bodies(eval_dir: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in read_jsonl(eval_dir / BODY_FILE):
        gmail_id = str(raw.get("gmail_id") or "")
        text = raw.get("body_text")
        if gmail_id and isinstance(text, str):
            out[gmail_id] = text
    return out


def assign_splits(
    rows: list[PoolRow], *, seed: int = 1020, test_fraction: float = 0.5
) -> list[PoolRow]:
    """Halve the labelled set, stratified by slice and by true label.

    Stratified rather than a plain cut because the categories that decide everything are the
    scarce ones: an unlucky split that puts five of the six rejections in one half makes both
    halves lie. Prompts are tuned against ``dev``; ``test`` exists to be looked at rarely.
    """
    rng = random.Random(seed)
    groups: dict[tuple[str, str], list[PoolRow]] = {}
    for row in rows:
        if row.label is None:
            continue
        groups.setdefault((row.pool, row.label.category.value), []).append(row)
    out: list[PoolRow] = []
    for key in sorted(groups):
        group = sorted(groups[key], key=lambda r: r.gmail_id)
        rng.shuffle(group)
        n_test = round(len(group) * test_fraction)
        for i, row in enumerate(group):
            out.append(row.model_copy(update={"split": "test" if i < n_test else "dev"}))
    return sorted(out, key=lambda r: r.gmail_id)


def split_digest(rows: list[PoolRow], split: Split) -> str:
    ids = sorted(r.gmail_id for r in rows if r.split == split)
    return hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()


def write_lock(eval_dir: Path, rows: list[PoolRow]) -> dict[str, Any]:
    """Freeze the test split.

    Not a safety mechanism -- anyone can delete the file -- but a tripwire: once prompts start
    being tuned, the only way to keep the final number honest is to notice when the set it was
    measured on has changed underneath.
    """
    lock = {
        "sha256": split_digest(rows, "test"),
        "n": sum(1 for r in rows if r.split == "test"),
        "created_at": now_iso(),
    }
    (eval_dir / LOCK_FILE).write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    return lock


def check_lock(eval_dir: Path, rows: list[PoolRow]) -> str | None:
    """None when the test split still matches the lock, else a sentence saying how it differs."""
    path = eval_dir / LOCK_FILE
    if not path.exists():
        return None
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    current = split_digest(rows, "test")
    if current == lock.get("sha256"):
        return None
    return (
        f"the test split has changed since it was frozen on {lock.get('created_at')}"
        f" ({lock.get('n')} messages then, {sum(1 for r in rows if r.split == 'test')} now);"
        " numbers from before and after are not comparable"
    )


def run_path(eval_dir: Path, name: str) -> Path:
    return eval_dir / RUN_DIR / (name if name.endswith(".jsonl") else f"{name}.jsonl")


def load_run(path: Path) -> list[RunRow]:
    return [RunRow.model_validate(r) for r in read_jsonl(path)]


__all__ = [
    "BODY_FILE",
    "LABEL_FILE",
    "LOCK_FILE",
    "POOL_FILE",
    "REPORT_DIR",
    "RUN_DIR",
    "BodyRow",
    "Label",
    "LabelSource",
    "Pool",
    "PoolRow",
    "Prior",
    "Proposal",
    "RunRow",
    "Split",
    "Variant",
    "append_jsonl",
    "assign_splits",
    "check_lock",
    "labelled_pool",
    "load_bodies",
    "load_labels",
    "load_pool",
    "load_run",
    "now_iso",
    "read_jsonl",
    "run_path",
    "run_stamp",
    "save_pool",
    "split_digest",
    "write_jsonl",
    "write_lock",
]
