"""Replay the labelled messages through the real classifier.

The point of replaying rather than calling a backend directly: what you feel as accuracy is the
whole chain -- sender rules, phrase scores, the D45 gate that decides whether the model is even
asked, and the confidence ladder that decides whether anyone ever sees the answer. Measuring the
model alone would make a backend look good while the board stays wrong.

``classify_message`` is pure (it returns a row, it does not store one), so a run opens the
database read-only and nothing in the product can move underneath.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from jobpilot.classify import triage as triage_port
from jobpilot.classify.backends.http import LOOPBACK_HOSTS
from jobpilot.classify.rules import RuleSet
from jobpilot.classify.triage import TriageRequest, TriageVerdict
from jobpilot.domain import DEFAULT_REVIEW_THRESHOLD, EmailMessage
from jobpilot.evals.dataset import PoolRow, RunRow, Variant
from jobpilot.evals.prelabel import split_spec
from jobpilot.services import pipeline
from jobpilot.store.repo import EmailRepo

if TYPE_CHECKING:
    from jobpilot.secrets import SecretStore
    from jobpilot.settings import Settings

BACKEND_RULES = triage_port.BACKEND_RULES


def triager_for(
    spec: str, settings: Settings, secrets: SecretStore | None = None
) -> triage_port.Triager | None:
    """Build the backend a run asks for, without touching the configured one.

    The factory already knows how to read a backend out of settings, so the spec is pushed into
    a copy of them -- one run can compare two models without the user editing .env between them.
    """
    cleaned = (spec or BACKEND_RULES).strip()
    if cleaned.casefold() in {"", BACKEND_RULES, "none", "off"}:
        return None
    backend, _ = split_spec(cleaned)
    tuned = settings.model_copy(update={"triage": backend, "classifier_model": cleaned})
    return triage_port.from_settings(tuned, secrets)


def reaches_the_network(spec: str, settings: Settings) -> bool:
    """Whether this backend sends anything off the machine (a loopback server does not)."""
    cleaned = (spec or BACKEND_RULES).strip().casefold()
    if cleaned in {"", BACKEND_RULES, "none", "off"}:
        return False
    backend, _ = split_spec(cleaned)
    if backend != triage_port.BACKEND_OPENAI_COMPAT:
        return True
    from urllib.parse import urlparse

    host = (urlparse(settings.llm_base_url or "").hostname or "").casefold()
    return host not in LOOPBACK_HOSTS


@dataclass
class VariantTriager:
    """Decides how much of a message the backend is shown, which is the thing being compared.

    ``subject`` is what production sends on the first pass, ``snippet`` what it sends on the
    second, and ``body`` is the local text the production path never sends at all. The current
    message is handed in by the runner before each call because a ``TriageRequest`` carries no
    identity of its own.
    """

    inner: triage_port.Triager
    variant: Variant = "subject"
    name: str = "variant"
    body: str | None = None
    asked: bool = False
    body_used: bool = False
    calls: int = 0
    elapsed_ms: int = 0

    def start(self, body: str | None) -> None:
        self.body = body
        self.asked = False
        self.body_used = False
        self.elapsed_ms = 0

    def triage(self, request: TriageRequest) -> TriageVerdict | None:
        self.asked = True
        self.calls += 1
        if self.variant == "subject":
            shown = TriageRequest(
                subject=request.subject,
                from_domain=request.from_domain,
                language=request.language,
            )
        elif self.variant == "snippet":
            shown = request
        else:
            self.body_used = bool(self.body)
            shown = TriageRequest(
                subject=request.subject,
                snippet=request.snippet,
                body=self.body,
                from_domain=request.from_domain,
                language=request.language,
            )
        started = time.perf_counter()
        try:
            return self.inner.triage(shown)
        finally:
            self.elapsed_ms = int((time.perf_counter() - started) * 1000)


@dataclass
class RunConfig:
    backend: str = BACKEND_RULES
    variant: Variant = "subject"
    review_threshold: float = DEFAULT_REVIEW_THRESHOLD
    bodies: dict[str, str] = field(default_factory=dict)


def replay(
    conn: sqlite3.Connection,
    rs: RuleSet,
    rows: list[PoolRow],
    *,
    config: RunConfig,
    triage: triage_port.Triager | None = None,
    own_addresses: frozenset[str] = frozenset(),
    demoted: frozenset[str] = frozenset(),
    on_row: Any = None,
) -> list[RunRow]:
    """One RunRow per labelled message, in pool order."""
    messages = EmailRepo(conn)
    wrapper = VariantTriager(inner=triage, variant=config.variant) if triage is not None else None
    out: list[RunRow] = []
    for row in rows:
        if row.label is None:
            continue
        # Resolved by gmail_id: msg_id is a local autoincrement, so a pool sampled before a
        # rebuild would quietly line up against different mail after one.
        message: EmailMessage | None = messages.get_by_gmail_id(row.account_id, row.gmail_id)
        if message is None:
            continue
        if wrapper is not None:
            wrapper.start(message.body_text or config.bodies.get(row.gmail_id))
        created, _ = pipeline.classify_message(
            rs,
            message,
            own_addresses=own_addresses,
            review_threshold=config.review_threshold,
            demoted=demoted,
            triage=wrapper,
        )
        out.append(
            RunRow(
                gmail_id=row.gmail_id,
                msg_id=message.msg_id,
                pool=row.pool,
                split=row.split,
                truth=row.label.category,
                predicted=created.category,
                confidence=created.confidence,
                needs_review=bool(created.needs_review),
                method=str(created.method),
                company=created.company,
                backend=config.backend,
                variant=config.variant,
                asked=bool(wrapper and wrapper.asked),
                body_used=bool(wrapper and wrapper.body_used),
                elapsed_ms=wrapper.elapsed_ms if wrapper else 0,
            )
        )
        if on_row is not None:
            on_row(out[-1])
    return out


__all__ = ["RunConfig", "VariantTriager", "reaches_the_network", "replay", "triager_for"]
