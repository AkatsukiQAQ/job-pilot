"""Status engine: derive an application's automatic status from its event ledger.

Shared by every writer of events (manual entry now, Gmail classification and chat later),
so the derivation lives in one place. ``user_status`` is never touched here.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Final

from jobpilot.domain import (
    DEFAULT_REVIEW_THRESHOLD,
    EVENT_STATUS,
    SILENCE_STATUSES,
    STATUS_RANK,
    Application,
    ApplicationEvent,
    ApplicationStatus,
    EventType,
    StatusSetBy,
)
from jobpilot.store.repo import ApplicationRepo, AutoUpdate, EventRepo

GHOSTED_DAYS = 30
# Silence this long in a live process raises a follow-up to-do (REQUIREMENTS 3.1).
FOLLOWUP_DAYS = 14
# The to-do a portal notice leaves behind: the company did write, it just wrote somewhere we
# cannot read. application.next_action holds this string.
NEXT_ACTION_PORTAL = "portal_check"

# Events that do not represent contact from the company; they never move last_event_at and are
# not the "latest event" shown on the board.
SILENT_EVENT_TYPES: Final[frozenset[EventType]] = frozenset(
    {EventType.NOTE, EventType.FOLLOWUP_NEEDED, EventType.PORTAL_CHECK_REQUIRED}
)

# Statuses that prove an application was submitted; applied_at is the earliest such event.
APPLIED_STATUSES: Final[frozenset[ApplicationStatus]] = frozenset(
    {
        ApplicationStatus.APPLIED,
        ApplicationStatus.ASSESSMENT,
        ApplicationStatus.INTERVIEWING,
        ApplicationStatus.OFFER,
        ApplicationStatus.ACCEPTED,
        ApplicationStatus.JOINED,
    }
)

# Statuses whose deadlines / next actions no longer belong on the to-do lists.
CLOSED_FOR_TODO: Final[frozenset[ApplicationStatus]] = frozenset(
    {
        ApplicationStatus.REJECTED,
        ApplicationStatus.WITHDRAWN,
        ApplicationStatus.UNSUITABLE,
        ApplicationStatus.ACCEPTED,
        ApplicationStatus.JOINED,
    }
)


def is_pending(event: ApplicationEvent, review_threshold: float = DEFAULT_REVIEW_THRESHOLD) -> bool:
    """True while an automatic event still waits for a human verdict.

    Such an event is recorded and shown with a review tag, but it must not move any derived
    state: the hard rule is that a low-confidence guess never changes an application's status
    (REQUIREMENTS 3.1). Accepting it in the review queue sets user_confirmed and releases it.
    """
    return not event.user_confirmed and event.confidence < review_threshold


def derive_auto_status(
    events: Sequence[ApplicationEvent], *, review_threshold: float = DEFAULT_REVIEW_THRESHOLD
) -> ApplicationStatus:
    """Highest-ranked status implied by the events; ties go to the latest event.

    Events without an implied status (notes, portal checks, follow-ups) and events still awaiting
    a verdict are ignored.
    """
    best: tuple[int, datetime, ApplicationStatus] | None = None
    for ev in events:
        status = EVENT_STATUS.get(ev.event_type)
        if status is None or is_pending(ev, review_threshold):
            continue
        key = (STATUS_RANK[status], ev.occurred_at, status)
        if best is None or key[:2] > best[:2]:
            best = key
    return best[2] if best else ApplicationStatus.UNRECORDED


def recompute(
    conn: sqlite3.Connection,
    application_id: int,
    *,
    source: str = "sync",
    review_threshold: float = DEFAULT_REVIEW_THRESHOLD,
) -> Application:
    """Re-derive auto_status / last_event_at / applied_at from the ledger and persist them."""
    events = [
        ev
        for ev in EventRepo(conn).list_for(application_id)
        if not is_pending(ev, review_threshold)
    ]
    dated = [ev.occurred_at for ev in events if ev.event_type not in SILENT_EVENT_TYPES]
    applied = [
        ev.occurred_at for ev in events if EVENT_STATUS.get(ev.event_type) in APPLIED_STATUSES
    ]
    return ApplicationRepo(conn).update_auto(
        application_id,
        AutoUpdate(
            auto_status=derive_auto_status(events, review_threshold=review_threshold),
            status_set_by=StatusSetBy.SYSTEM,
            last_event_at=max(dated) if dated else None,
            applied_at=min(applied) if applied else None,
            force_dates=True,
        ),
        actor="system",
        source=source,
    )


def is_ghosted(app: Application, now: datetime, days: int = GHOSTED_DAYS) -> bool:
    """True when an in-progress application has heard nothing for ``days``. Not persisted.

    An open portal to-do is not silence. The company did answer, in a mailbox on its own site
    that we cannot read; the message is waiting for the user, not the other way round, and
    labelling it "ghosted" would tell them the opposite of what to do. A follow-up to-do is the
    reverse case and deliberately does not exempt anything.
    """
    return (
        app.status in SILENCE_STATUSES
        and app.next_action != NEXT_ACTION_PORTAL
        and app.last_event_at is not None
        and now - app.last_event_at >= timedelta(days=days)
    )


__all__ = [
    "APPLIED_STATUSES",
    "CLOSED_FOR_TODO",
    "FOLLOWUP_DAYS",
    "GHOSTED_DAYS",
    "NEXT_ACTION_PORTAL",
    "SILENT_EVENT_TYPES",
    "derive_auto_status",
    "is_ghosted",
    "is_pending",
    "recompute",
]
