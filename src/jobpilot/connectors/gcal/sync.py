"""Google Calendar API access (no database): paged listing of one calendar's events.

Calendar has no unit system the way Gmail does -- it meters plain requests -- so the Gmail
``Budget`` is reused with one unit per call and a request-per-minute ceiling.

Two ways to list, same as Gmail's two cursors. A sync token asks for "what changed since last
time" and is the normal path; it expires (HTTP 410) after a while or whenever the query
changes, and then the caller falls back to a time window. Expiry is routine, not an error.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from googleapiclient.errors import HttpError

from jobpilot.connectors.gmail.sync import Budget, RateLimited, _execute, _status

UNITS_LIST = 1
PAGE_SIZE = 250


class SyncTokenExpired(RuntimeError):
    """events.list returned 410: the stored syncToken is too old; list by time window instead."""


@dataclass(frozen=True)
class EventPage:
    """One page of events, plus the token that follows the whole listing."""

    events: list[dict[str, Any]]
    next_sync_token: str | None


def list_events(
    service: Any,
    *,
    calendar_id: str = "primary",
    budget: Budget,
    time_min: datetime | None = None,
    time_max: datetime | None = None,
    sync_token: str | None = None,
    page_size: int = PAGE_SIZE,
) -> EventPage:
    """Every event of one calendar, expanded and including the cancellations.

    ``singleEvents`` turns a recurring series into the individual occurrences, which is what an
    interview actually is -- a series would carry one start time for every rescheduling of it.
    ``showDeleted`` keeps cancelled occurrences in the answer, because a cancelled interview has
    to reach the database too: an interview that silently stays on a timeline is worse than one
    that was never recorded.

    A sync token and a time window are mutually exclusive in the API, so the token wins when
    both are given; the caller drops the token when it expires and calls again.
    """
    events = service.events()
    kwargs: dict[str, Any] = {
        "calendarId": calendar_id,
        "maxResults": page_size,
        "singleEvents": True,
        "showDeleted": True,
    }
    if sync_token:
        kwargs["syncToken"] = sync_token
    else:
        # orderBy is only accepted without a syncToken, and only with singleEvents.
        kwargs["orderBy"] = "startTime"
        if time_min is not None:
            kwargs["timeMin"] = _rfc3339(time_min)
        if time_max is not None:
            kwargs["timeMax"] = _rfc3339(time_max)

    out: list[dict[str, Any]] = []
    token: str | None = None
    req = events.list(**kwargs)
    while req is not None:
        budget.spend(UNITS_LIST)
        resp = _list(req)
        out.extend(resp.get("items", []) or [])
        token = resp.get("nextSyncToken") or token
        req = events.list_next(req, resp)
    return EventPage(events=out, next_sync_token=token)


def fetch_calendar_identity(service: Any, *, calendar_id: str = "primary", budget: Budget) -> str:
    """Whose calendar this is. events.list echoes the calendar's own title back as `summary`,
    and for a primary calendar that title is the account's address -- which the events scope
    can see, where calendarList.get would need a broader one."""
    budget.spend(UNITS_LIST)
    resp = _list(service.events().list(calendarId=calendar_id, maxResults=1))
    return str(resp.get("summary") or "").casefold()


def get_event_times(event: dict[str, Any]) -> Iterator[tuple[str, bool]]:
    """(RFC3339 or date string, is_all_day) for an event's start and end, in that order."""
    for key in ("start", "end"):
        slot = event.get(key) or {}
        value = slot.get("dateTime") or slot.get("date")
        if value:
            yield str(value), "dateTime" not in slot


def _list(request: Any) -> dict[str, Any]:
    try:
        resp: dict[str, Any] = _execute(request)
    except RateLimited:
        raise
    except HttpError as e:
        if _status(e) == 410:
            raise SyncTokenExpired(str(e)) from e
        raise
    return resp


def _rfc3339(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


# Only the read verbs, as in gmail/sync.py: tests/test_readonly_guard.py asserts that a
# connector's exported surface cannot be read as anything but fetching. The page dataclass and
# the expiry exception are imported by name where they are needed.
__all__ = ["fetch_calendar_identity", "list_events"]
