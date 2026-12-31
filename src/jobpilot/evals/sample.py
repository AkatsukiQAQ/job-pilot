"""Which messages to look at.

Three slices, kept apart because they answer different questions and must never be averaged
together:

* ``random`` -- a plain uniform draw. The only slice whose distribution is the real one, so the
  only slice a false-alarm rate may be computed on.
* ``stratified`` -- up to N per category the system currently assigns, so the rare-but-decisive
  categories (a rejection, a fixed interview time) have enough rows to say anything about.
* ``probe`` -- messages the system filed as nothing in particular, but which carry a sign that it
  is wrong: a sibling in a thread that is clearly a selection process, a sender domain belonging
  to a company already in the tracker, or a phrase from the region pack that fired without
  changing the verdict. Sampling only from what the classifier already believes cannot find the
  mail it never noticed; this slice is the one that can.
"""

from __future__ import annotations

import random
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from jobpilot.classify import phrases
from jobpilot.classify.rules import RuleSet
from jobpilot.domain import NON_PROCESS_CATEGORIES, EmailCategory
from jobpilot.evals.dataset import BodyRow, Pool, PoolRow, Prior

DEFAULT_RANDOM = 150
DEFAULT_PER_CATEGORY = 20
DEFAULT_PROBE = 80
DEFAULT_SEED = 1020

_CANDIDATES = """
SELECT m.msg_id, m.gmail_id, m.account_id, m.thread_id, m.internal_date_ms, m.from_domain,
       m.subject, m.subject_public, m.snippet,
       (m.body_text IS NOT NULL) AS has_body,
       c.category, c.confidence, c.method, c.model, c.needs_review
  FROM email_message m
  LEFT JOIN email_classification c ON c.msg_id = m.msg_id
"""

_JOB_THREADS = """
SELECT DISTINCT m.thread_id
  FROM email_message m
  JOIN email_classification c ON c.msg_id = m.msg_id
 WHERE c.is_job_related = 1 OR c.application_id IS NOT NULL
"""

_EMPLOYER_DOMAINS = """
SELECT domain AS d FROM company WHERE domain IS NOT NULL AND domain <> ''
UNION
SELECT alias_norm AS d FROM company_alias WHERE kind = 'domain'
"""

# Phrase scores are keyed by category name, but the table also carries helper categories
# (pii_*, quote_marker) that are not EmailCategory values at all -- hence a set rather than a
# membership test against the enum.
_PROCESS_NAMES = frozenset(c.value for c in EmailCategory if c not in NON_PROCESS_CATEGORIES)


@dataclass
class _Candidate:
    row: dict[str, Any]
    signals: tuple[str, ...] = ()

    @property
    def gmail_id(self) -> str:
        return str(self.row["gmail_id"])

    @property
    def category(self) -> str | None:
        return self.row["category"]


def _pool_row(candidate: _Candidate, pool: Pool) -> PoolRow:
    row = candidate.row
    return PoolRow(
        gmail_id=str(row["gmail_id"]),
        msg_id=int(row["msg_id"]),
        account_id=int(row["account_id"]),
        pool=pool,
        internal_date_ms=int(row["internal_date_ms"] or 0),
        from_domain=row["from_domain"],
        subject_public=str(row["subject_public"] or ""),
        has_body=bool(row["has_body"]),
        prior=Prior(
            category=row["category"],
            confidence=row["confidence"],
            method=row["method"],
            model=row["model"],
            needs_review=None if row["needs_review"] is None else bool(row["needs_review"]),
        ),
    )


def _probe_signals(
    candidate: _Candidate,
    rs: RuleSet,
    *,
    job_threads: frozenset[str],
    employer_domains: frozenset[str],
) -> tuple[str, ...]:
    """Reasons to suspect a message filed as nothing is actually part of a process."""
    found: list[str] = []
    row = candidate.row
    if str(row["thread_id"] or "") in job_threads:
        found.append("thread")
    domain = (row["from_domain"] or "").casefold()
    if domain and domain in employer_domains:
        found.append("domain")
    result = phrases.score(
        rs.phrases, subject=str(row["subject"] or ""), body=str(row["snippet"] or "")
    )
    if any(score > 0 for name, score in result.scores.items() if name in _PROCESS_NAMES):
        found.append("phrase")
    return tuple(found)


def build_pool(
    conn: sqlite3.Connection,
    rs: RuleSet,
    *,
    n_random: int = DEFAULT_RANDOM,
    per_category: int = DEFAULT_PER_CATEGORY,
    n_probe: int = DEFAULT_PROBE,
    seed: int = DEFAULT_SEED,
) -> list[PoolRow]:
    """The three slices, deduplicated and shuffled into one labelling order.

    Shuffled on purpose: labelling 150 pieces of junk and only then 80 interesting ones is how
    attention runs out exactly where it matters. The shuffle is seeded, so the same seed over the
    same mailbox produces the same file.
    """
    rng = random.Random(seed)
    candidates = [_Candidate(dict(r)) for r in conn.execute(_CANDIDATES)]
    by_id = {c.gmail_id: c for c in candidates}
    taken: set[str] = set()
    picked: list[PoolRow] = []

    def take(pool: Pool, chosen: list[_Candidate]) -> None:
        for candidate in chosen:
            if candidate.gmail_id in taken:
                continue
            taken.add(candidate.gmail_id)
            picked.append(_pool_row(candidate, pool))

    ordered = sorted(by_id.values(), key=lambda c: c.gmail_id)
    take("random", rng.sample(ordered, min(n_random, len(ordered))))

    buckets: dict[str, list[_Candidate]] = {}
    for candidate in ordered:
        if candidate.gmail_id in taken:
            continue
        buckets.setdefault(candidate.category or "unclassified", []).append(candidate)
    for name in sorted(buckets):
        group = buckets[name]
        take("stratified", rng.sample(group, min(per_category, len(group))))

    if n_probe > 0:
        job_threads = frozenset(str(r["thread_id"]) for r in conn.execute(_JOB_THREADS))
        employer_domains = frozenset(
            str(r["d"]).casefold() for r in conn.execute(_EMPLOYER_DOMAINS) if r["d"]
        )
        suspects: list[_Candidate] = []
        for candidate in ordered:
            if candidate.gmail_id in taken:
                continue
            name = candidate.category
            if name is not None and EmailCategory(name) not in NON_PROCESS_CATEGORIES:
                continue
            signals = _probe_signals(
                candidate, rs, job_threads=job_threads, employer_domains=employer_domains
            )
            if signals:
                suspects.append(_Candidate(candidate.row, signals))
        rng.shuffle(suspects)
        suspects.sort(key=lambda c: len(c.signals), reverse=True)  # stable: ties keep the shuffle
        take("probe", suspects[:n_probe])

    rng.shuffle(picked)
    return picked


@dataclass
class PoolSummary:
    total: int = 0
    by_pool: dict[str, int] = field(default_factory=dict)
    by_category: dict[str, int] = field(default_factory=dict)
    with_body: int = 0

    @property
    def body_coverage(self) -> float:
        return self.with_body / self.total if self.total else 0.0


def summarise(rows: list[PoolRow]) -> PoolSummary:
    summary = PoolSummary(total=len(rows))
    for row in rows:
        summary.by_pool[row.pool] = summary.by_pool.get(row.pool, 0) + 1
        name = row.prior.category or "unclassified"
        summary.by_category[name] = summary.by_category.get(name, 0) + 1
        summary.with_body += int(row.has_body)
    return summary


def fetch_bodies(
    service: Any,
    budget: Any,
    rows: list[PoolRow],
    *,
    have: frozenset[str],
    pools: frozenset[str] = frozenset({"stratified", "probe"}),
) -> list[BodyRow]:
    """Read the full text of sampled messages that were only stored as metadata.

    A read-only ``users.messages.get`` through the same pinned transport as a sync, cached in the
    eval directory and never written back to ``email_message``: the point is to let a human read
    the mail before judging it, not to change what the product stored.
    """
    from jobpilot.connectors.gmail import parse
    from jobpilot.connectors.gmail import sync as gmail_api

    out: list[BodyRow] = []
    for row in rows:
        if row.gmail_id in have or row.has_body or row.pool not in pools:
            continue
        payload = gmail_api.fetch_message(service, row.gmail_id, fmt="full", budget=budget)
        if payload is None:
            continue
        text = parse.get_body_text(payload.get("payload") or {})
        if text:
            out.append(BodyRow(gmail_id=row.gmail_id, body_text=text))
    return out


__all__ = [
    "DEFAULT_PER_CATEGORY",
    "DEFAULT_PROBE",
    "DEFAULT_RANDOM",
    "DEFAULT_SEED",
    "PoolSummary",
    "build_pool",
    "fetch_bodies",
    "summarise",
]
