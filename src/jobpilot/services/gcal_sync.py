"""Calendar ingestion: land every entry, tie the ones we can recognise to an application.

What a calendar adds that mail cannot: a time. An interview invitation says "2pm next Monday"
in prose, and the same meeting sits in the calendar with a start, an end and an organiser. So
the calendar is read for *when*, and the identity question is answered the same way it is for
mail -- by looking up a domain we already know, never by inventing a company (D39/D40/D47).

Two deliberate silences:

* An entry whose title says nothing about a selection step writes no timeline entry. Once a
  company is known, every internal meeting at it would otherwise become an "interview"; the
  entry is still stored and still counted as unmatched, where a human can place it.
* An entry we cannot place stays in `calendar_event` with no application. It is not a question
  the review queue can ask -- that queue is about mail -- so it is counted, not pushed.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from jobpilot.classify import phrases, pii
from jobpilot.classify.rules import RuleSet
from jobpilot.connectors.gcal import sync as gcal_api
from jobpilot.connectors.gcal.sync import SyncTokenExpired
from jobpilot.connectors.gmail import auth as gmail_auth
from jobpilot.connectors.gmail.readonly_http import (
    TRANSPORT_NAME,
    get_calendar_service,
    get_read_only_http,
)
from jobpilot.connectors.gmail.sync import Budget
from jobpilot.domain import (
    CATEGORY_DEFAULT_EVENT,
    CalendarAccount,
    CalendarEventCreate,
    CalendarEventStatus,
    Campaign,
    EmailCategory,
    EventCreate,
    EventSource,
    EventType,
    MatchedBy,
    StepKind,
)
from jobpilot.secrets import SecretStore
from jobpilot.services import resolve, status, steps
from jobpilot.services.pipeline import matching_applications
from jobpilot.settings import Settings
from jobpilot.store.repo import (
    ApplicationRepo,
    CalendarAccountRepo,
    CalendarEventRepo,
    EmailAccountRepo,
    EventRepo,
    SourceStateRepo,
)
from jobpilot.textutil import registrable_domain

SOURCE = "gcal"
SUMMARY_MAX = 120
# Mail providers and meeting tools: an attendee there identifies a person, never an employer.
GENERIC_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "google.com",
        "resource.calendar.google.com",
        "group.calendar.google.com",
        "outlook.com",
        "hotmail.com",
        "yahoo.co.jp",
        "yahoo.com",
        "icloud.com",
        "me.com",
        "qq.com",
        "163.com",
        "zoom.us",
        "calendly.com",
    }
)
# Only these say "a step in a selection process happened at this time".
MEETING_EVENTS: frozenset[EventType] = frozenset(
    {
        EventType.INTERVIEW,
        EventType.FINAL_INTERVIEW,
        EventType.CASUAL_INTERVIEW,
        EventType.OFFER_MEETING,
        EventType.ASSESSMENT,
        EventType.WEB_TEST,
    }
)


def source_key(account_id: int) -> str:
    return f"{SOURCE}:{account_id}"


def calendar_token_ref(email: str) -> str:
    """A calendar's own SecretStore qualifier, separate from the mailbox's.

    Two sources, two grants: writing a calendar-only token under the mailbox's qualifier would
    silently strip the mailbox of the scope it runs on.
    """
    return gmail_auth.get_token_ref(email).replace("acct-", "gcal-", 1)


@dataclass
class CalendarProgress:
    phase: str = "starting"
    total: int = 0
    done: int = 0
    landed: int = 0
    matched: int = 0
    events: int = 0
    unmatched: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "total": self.total,
            "done": self.done,
            "landed": self.landed,
            "matched": self.matched,
            "events": self.events,
            "unmatched": self.unmatched,
        }


ProgressHook = Callable[[CalendarProgress], None]


@dataclass
class CalendarOutcome:
    account_id: int
    email: str
    mode: str
    progress: CalendarProgress = field(default_factory=CalendarProgress)
    error: str | None = None
    error_detail: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def get_service(store: SecretStore, account: CalendarAccount) -> Any:
    creds = gmail_auth.fetch_fresh_credentials(store, account.token_ref)
    return get_calendar_service(get_read_only_http(creds))


def find_reusable_grant(conn: sqlite3.Connection, email: str) -> str | None:
    """The mailbox grant for this address, when it already covers the calendar scope.

    A user who authorised before the two sources were split has one token with both scopes;
    asking them to click through consent again to read a calendar they already granted would
    be theatre. Only the stored grant is inspected -- nothing is re-requested here.
    """
    account = EmailAccountRepo(conn).get_by_email(email)
    return account.token_ref if account is not None else None


def register_account(
    conn: sqlite3.Connection,
    store: SecretStore,
    *,
    credentials: Any,
    email: str,
    label: str | None = None,
    calendar_id: str = "primary",
) -> CalendarAccount:
    """Store a calendar's own grant and its row. Re-authorising replaces the token in place."""
    token_ref = calendar_token_ref(email)
    store.set(gmail_auth.TOKEN_SLOT, credentials.to_json(), qualifier=token_ref)
    account = CalendarAccountRepo(conn).add(
        email, token_ref=token_ref, label=label, calendar_id=calendar_id, source="web"
    )
    SourceStateRepo(conn).mark_enabled(
        source_key(account.account_id), transport=TRANSPORT_NAME, source_tag="web"
    )
    return account


def adopt_mailbox_grant(
    conn: sqlite3.Connection,
    *,
    email: str,
    token_ref: str,
    label: str | None = None,
    calendar_id: str = "primary",
) -> CalendarAccount:
    """Connect a calendar using a mailbox grant that already carries the calendar scope."""
    account = CalendarAccountRepo(conn).add(
        email, token_ref=token_ref, label=label, calendar_id=calendar_id, source="web"
    )
    SourceStateRepo(conn).mark_enabled(
        source_key(account.account_id), transport=TRANSPORT_NAME, source_tag="web"
    )
    return account


def sync_account(
    conn: sqlite3.Connection,
    *,
    settings: Settings,
    account: CalendarAccount,
    service: Any,
    rs: RuleSet,
    campaign: Campaign | None,
    full: bool = False,
    progress: ProgressHook | None = None,
) -> CalendarOutcome:
    """Read one calendar and write what it implies. ``full`` ignores the stored sync token."""
    state = CalendarProgress()
    outcome = CalendarOutcome(
        account_id=account.account_id, email=account.email, mode="", progress=state
    )
    budget = Budget(settings.calendar_requests_per_minute)
    sources = SourceStateRepo(conn)
    key = source_key(account.account_id)

    def report() -> None:
        if progress is not None:
            progress(state)

    try:
        token = None if full else account.sync_token
        outcome.mode = "incremental" if token else "window"
        state.phase = "listing"
        report()
        now = datetime.now(UTC)
        time_min = now - timedelta(days=settings.calendar_past_days)
        time_max = now + timedelta(days=settings.calendar_future_days)
        try:
            page = gcal_api.list_events(
                service, calendar_id=account.calendar_id, budget=budget, sync_token=token
            )
        except SyncTokenExpired:
            # Routine: Google drops sync tokens after a while, and after any query change.
            outcome.mode = "window"
            page = gcal_api.list_events(
                service,
                calendar_id=account.calendar_id,
                budget=budget,
                time_min=time_min,
                time_max=time_max,
            )

        state.phase = "reading"
        state.total = len(page.events)
        report()
        own = _own_addresses(conn)
        for raw in page.events:
            _ingest(conn, account=account, rs=rs, campaign=campaign, raw=raw, own=own, state=state)
            state.done += 1
            report()

        CalendarAccountRepo(conn).set_sync_token(
            account.account_id, page.next_sync_token, last_sync_at=datetime.now(UTC)
        )
        state.unmatched = CalendarEventRepo(conn).count_unmatched(account.account_id)
        state.phase = "done"
        report()
        sources.mark_success(key, transport=TRANSPORT_NAME, cursor=page.next_sync_token)
    except gmail_auth.AuthRequired as e:
        outcome.error = e.__class__.__name__
        outcome.error_detail = str(e)[:200]
        sources.mark_failure(
            key, transport=TRANSPORT_NAME, error_label=outcome.error_detail, auth_required=True
        )
    except Exception as e:
        outcome.error = e.__class__.__name__
        outcome.error_detail = f"{e.__class__.__name__}: {e}"[:200]
        sources.mark_failure(key, transport=TRANSPORT_NAME, error_label=outcome.error_detail)
    return outcome


def assign(
    conn: sqlite3.Connection,
    *,
    rs: RuleSet,
    cal_event_id: int,
    application_id: int | None,
) -> None:
    """Place an entry on an application by hand, or take it off one again.

    The human has said what the title could not, so the entry earns a timeline line even when
    the wording names no step -- an interview is still an interview when it is called "Chat".
    """
    events = CalendarEventRepo(conn)
    stored = events.get(cal_event_id)
    if stored is None:
        return
    _drop_timeline_entry(conn, cal_event_id=cal_event_id, event_id=stored.event_id)
    if application_id is None:
        return
    record = CalendarEventCreate(
        account_id=stored.account_id,
        provider_event_id=stored.provider_event_id,
        starts_at=stored.starts_at,
        title=stored.title,
        title_public=stored.title_public,
    )
    event_id = _write_timeline_entry(
        conn, rs=rs, record=record, application_id=application_id, fallback=EventType.INTERVIEW
    )
    events.set_match(
        cal_event_id,
        application_id=application_id,
        matched_by=MatchedBy.MANUAL,
        event_id=event_id,
    )


def _ingest(
    conn: sqlite3.Connection,
    *,
    account: CalendarAccount,
    rs: RuleSet,
    campaign: Campaign | None,
    raw: dict[str, Any],
    own: frozenset[str],
    state: CalendarProgress,
) -> None:
    record = _record(conn, account=account, raw=raw, own=own)
    if record is None:
        return
    events = CalendarEventRepo(conn)
    cal_event_id, moved = events.upsert(record)
    state.landed += 1

    stored = events.get(cal_event_id)
    assert stored is not None
    if record.status is CalendarEventStatus.CANCELLED or moved:
        # The meeting is off, or it is at a different time now: the old line has to go first.
        _drop_timeline_entry(conn, cal_event_id=cal_event_id, event_id=stored.event_id)
        stored = events.get(cal_event_id)
        assert stored is not None
    if record.status is CalendarEventStatus.CANCELLED:
        return

    application_id, matched_by = stored.application_id, stored.matched_by
    if application_id is None and campaign is not None:
        application_id, matched_by = _match(conn, rs=rs, campaign=campaign, record=record)
    if application_id is None:
        return
    state.matched += 1
    event_id = stored.event_id
    if event_id is None:
        event_id = _write_timeline_entry(conn, rs=rs, record=record, application_id=application_id)
        if event_id is not None:
            state.events += 1
    events.set_match(
        cal_event_id, application_id=application_id, matched_by=matched_by, event_id=event_id
    )


def _record(
    conn: sqlite3.Connection,
    *,
    account: CalendarAccount,
    raw: dict[str, Any],
    own: frozenset[str],
) -> CalendarEventCreate | None:
    times = list(gcal_api.get_event_times(raw))
    if not times:
        return None  # a cancelled occurrence of a series carries no time at all
    starts_at, all_day = _moment(times[0][0]), times[0][1]
    ends_at = _moment(times[1][0]) if len(times) > 1 else None
    organizer = str((raw.get("organizer") or {}).get("email") or "").casefold() or None
    title = str(raw.get("summary") or "")
    return CalendarEventCreate(
        account_id=account.account_id,
        provider_event_id=str(raw["id"]),
        ical_uid=str(raw.get("iCalUID") or "") or None,
        status=_status(raw),
        starts_at=starts_at,
        ends_at=ends_at,
        is_all_day=all_day,
        title=title,
        title_public=pii.scrub_text(conn, title),
        organizer_addr=organizer,
        organizer_domain=_employer_domain(organizer, own),
        attendee_domains=_attendee_domains(raw, own),
        # A meeting link is a credential: whoever holds it can walk into the room.
        location_public=pii.scrub_text(conn, str(raw.get("location") or ""))[:200] or None,
    )


def _match(
    conn: sqlite3.Connection, *, rs: RuleSet, campaign: Campaign, record: CalendarEventCreate
) -> tuple[int | None, MatchedBy | None]:
    """Which application this entry belongs to, by domain first and by name last."""
    candidates: list[tuple[str | None, str | None, MatchedBy]] = [
        (record.organizer_domain, None, MatchedBy.ORGANIZER_DOMAIN),
        *[(d, None, MatchedBy.ATTENDEE_DOMAIN) for d in record.attendee_domains],
        (None, record.title, MatchedBy.TITLE_ALIAS),
    ]
    for domain, name, how in candidates:
        if not domain and not name:
            continue
        resolution = resolve.resolve_company(conn, rs=rs, name_text=name, domain=domain)
        if resolution.company is None or resolution.reason is not None:
            continue
        matches = matching_applications(conn, campaign.campaign_id, resolution.company.company_id)
        if len(matches) == 1:
            return matches[0].application_id, how
    return None, None


def _write_timeline_entry(
    conn: sqlite3.Connection,
    *,
    rs: RuleSet,
    record: CalendarEventCreate,
    application_id: int,
    fallback: EventType | None = None,
) -> int | None:
    event_type = _meeting_type(rs, record.title) or fallback
    if event_type is None:
        return None
    event, _ = EventRepo(conn).add_idempotent(
        EventCreate(
            application_id=application_id,
            event_type=event_type,
            occurred_at=record.starts_at,
            source=EventSource.GCAL,
            source_ref=f"{SOURCE}:{record.account_id}:{record.provider_event_id}",
            confidence=0.9,
            summary=record.title_public[:SUMMARY_MAX] or None,
        ),
        actor="system",
        source=SOURCE,
    )
    application = ApplicationRepo(conn).get(application_id)
    if application is not None:
        # The ledger has the entry; the step is what the board reads. The calendar is the one
        # source that reliably knows *when*, so it is also what gives a step its time.
        steps.calendar_meeting(
            conn,
            application_id=application_id,
            kind=_meeting_kind(rs, record.title),
            starts_at=record.starts_at,
            tz=rs.default_tz,
            source=SOURCE,
        )
        status.recompute(conn, application_id, source=SOURCE)
    return event.event_id


def _drop_timeline_entry(
    conn: sqlite3.Connection, *, cal_event_id: int, event_id: int | None
) -> None:
    if event_id is not None:
        # Already gone when the application it hung on was deleted.
        with contextlib.suppress(KeyError):
            EventRepo(conn).delete(event_id, actor="system", source=SOURCE)
    CalendarEventRepo(conn).set_match(
        cal_event_id, application_id=None, matched_by=None, event_id=None
    )


def _meeting_type(rs: RuleSet, title: str) -> EventType | None:
    """The selection step a title announces, or None when it announces none.

    Deliberately strict. Once a company is known, a matched calendar would otherwise turn every
    stand-up at that employer into an interview on their timeline.
    """
    result = phrases.score(rs.phrases, title=title)
    best = result.best()
    if best is None:
        return None
    override = result.event_type(best[0])
    found = EventType(override) if override else CATEGORY_DEFAULT_EVENT[EmailCategory(best[0])]
    return found if found in MEETING_EVENTS else None


def _meeting_kind(rs: RuleSet, title: str) -> StepKind | None:
    """Which kind of round a title names -- technical, casual, final -- when it names one."""
    result = phrases.score(rs.phrases, title=title)
    best = result.best()
    if best is None:
        return None
    value = result.step_kind(best[0])
    try:
        return StepKind(value) if value else None
    except ValueError:
        return None


def _employer_domain(address: str | None, own: frozenset[str]) -> str | None:
    if not address or address in own:
        return None
    domain = registrable_domain(address)
    return None if not domain or domain in GENERIC_DOMAINS else domain


def _attendee_domains(raw: dict[str, Any], own: frozenset[str]) -> list[str]:
    out: list[str] = []
    for attendee in raw.get("attendees", []) or []:
        if attendee.get("self") or attendee.get("resource"):
            continue
        domain = _employer_domain(str(attendee.get("email") or "").casefold() or None, own)
        if domain and domain not in out:
            out.append(domain)
    return out


def _own_addresses(conn: sqlite3.Connection) -> frozenset[str]:
    mail = {a.email.casefold() for a in EmailAccountRepo(conn).list()}
    return frozenset(mail | {a.email.casefold() for a in CalendarAccountRepo(conn).list()})


def _status(raw: dict[str, Any]) -> CalendarEventStatus:
    value = str(raw.get("status") or "confirmed").casefold()
    try:
        return CalendarEventStatus(value)
    except ValueError:
        return CalendarEventStatus.CONFIRMED


def _moment(value: str) -> datetime:
    """RFC3339 timestamp, or a bare date for an all-day entry, as UTC."""
    text = value.replace("Z", "+00:00")
    moment = datetime.fromisoformat(text) if "T" in text else datetime.fromisoformat(f"{text}")
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


__all__ = [
    "CalendarOutcome",
    "CalendarProgress",
    "adopt_mailbox_grant",
    "assign",
    "calendar_token_ref",
    "find_reusable_grant",
    "get_service",
    "register_account",
    "source_key",
    "sync_account",
]
