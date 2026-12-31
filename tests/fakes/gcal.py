"""Offline stand-in for the Calendar API. Fictional data only."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httplib2
from googleapiclient.errors import HttpError

BASE = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)


def make_event(
    event_id: str,
    *,
    summary: str = "Interview - Acme",
    organizer: str | None = "recruiting@acme.example",
    attendees: list[str] | None = None,
    start: datetime | None = None,
    minutes: int = 60,
    status: str = "confirmed",
    all_day: bool = False,
    location: str | None = None,
) -> dict[str, Any]:
    """One events.list item, in the shape the API returns it."""
    begin = start or BASE
    if all_day:
        times = {
            "start": {"date": begin.date().isoformat()},
            "end": {"date": (begin + timedelta(days=1)).date().isoformat()},
        }
    else:
        times = {
            "start": {"dateTime": begin.isoformat().replace("+00:00", "Z")},
            "end": {
                "dateTime": (begin + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")
            },
        }
    item: dict[str, Any] = {
        "id": event_id,
        "iCalUID": f"{event_id}@google.com",
        "status": status,
        "summary": summary,
        **times,
    }
    if organizer:
        item["organizer"] = {"email": organizer}
    if attendees:
        item["attendees"] = [{"email": a} for a in attendees]
    if location:
        item["location"] = location
    return item


@dataclass
class FakeRequest:
    payload: dict[str, Any]
    expired: bool = False

    def execute(self, num_retries: int = 0) -> dict[str, Any]:
        del num_retries
        if self.expired:
            # Where a stale syncToken actually surfaces: at execute, not at build.
            raise HttpError(httplib2.Response({"status": 410}), b"sync token expired")
        return self.payload


@dataclass
class FakeEvents:
    pages: list[dict[str, Any]]
    calls: list[dict[str, Any]] = field(default_factory=list)
    expire_sync_token: bool = False
    _served: int = 0

    def list(self, **kwargs: Any) -> FakeRequest:
        self.calls.append(kwargs)
        self._served = 0
        expired = bool(kwargs.get("syncToken")) and self.expire_sync_token
        return FakeRequest(self.pages[0], expired=expired)

    def list_next(self, request: FakeRequest, response: dict[str, Any]) -> FakeRequest | None:
        del request, response
        self._served += 1
        if self._served >= len(self.pages):
            return None
        return FakeRequest(self.pages[self._served])


@dataclass
class FakeCalendarService:
    """What `get_calendar_service` would return, with no network behind it."""

    events_resource: FakeEvents

    def events(self) -> FakeEvents:
        return self.events_resource


def make_service(
    items: list[dict[str, Any]],
    *,
    next_sync_token: str | None = "tok-2",
    expire_sync_token: bool = False,
) -> FakeCalendarService:
    page = {"items": items, "nextSyncToken": next_sync_token}
    return FakeCalendarService(FakeEvents([page], expire_sync_token=expire_sync_token))
