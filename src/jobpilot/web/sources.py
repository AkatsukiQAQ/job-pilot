"""Routes for the Sources page: mailboxes, in-app authorisation, and on-demand syncs.

Nothing here runs by itself. A mailbox only moves forward when the user presses a button or
runs `jobpilot sync` (decision D36), which is why every long operation goes through the job
runner rather than blocking the request.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Request

from jobpilot.classify import triage as triage_port
from jobpilot.connectors.gcal import sync as gcal_api
from jobpilot.connectors.gmail import auth as gmail_auth
from jobpilot.connectors.gmail import sync as gmail_api
from jobpilot.connectors.gmail.readonly_http import (
    TRANSPORT_NAME,
    get_calendar_service,
    get_gmail_service,
    get_read_only_http,
)
from jobpilot.domain import CalendarEvent
from jobpilot.secrets import build_secret_store
from jobpilot.services import gcal_sync, gmail_sync
from jobpilot.settings import Settings
from jobpilot.store.db import connect
from jobpilot.store.repo import (
    ApplicationRepo,
    CalendarAccountRepo,
    CalendarEventRepo,
    CampaignRepo,
    EmailAccountRepo,
    EmailRepo,
    SourceStateRepo,
)
from jobpilot.web.deps import Conn, error, settings_of
from jobpilot.web.jobs import KIND_AUTH, KIND_SYNC, Job, JobBusy, JobRunner
from jobpilot.web.schemas import (
    AssignIn,
    AuthIn,
    CalendarEventOut,
    EnabledIn,
    JobOut,
    SourceOut,
    SyncIn,
)

router = APIRouter(prefix="/api")

KIND_GMAIL = "gmail"
KIND_GCAL = "gcal"


# Exception class name -> stable error code the frontend translates.
ERROR_CODES = {
    "AuthRequired": "auth_required",
    "ScopeViolation": "scope_violation",
    "ConsentTimeout": "consent_timeout",
    "ClientSecretError": "client_secret_missing",
    "RuleDataError": "rule_data_invalid",
    "RateLimited": "rate_limited",
    "HistoryExpired": "history_expired",
}


# Codes an exception may already carry on its own `code` attribute, rather than being looked
# up by class name. They reach the frontend unchanged, so each one needs a `jobs.error.*` entry.
CARRIED_CODES = frozenset({*ERROR_CODES.values(), "sync_failed", triage_port.CONFIG_ERROR_CODE})


class SyncFailed(RuntimeError):
    """A sync job failed. ``code`` is the stable name the UI translates."""

    def __init__(self, failure: str, detail: str | None = None) -> None:
        super().__init__(detail or failure)
        self.code = ERROR_CODES.get(failure, "sync_failed")


def _runner(request: Request) -> JobRunner:
    runner = getattr(request.app.state, "jobs", None)
    assert isinstance(runner, JobRunner)
    return runner


def _job_out(job: Job) -> JobOut:
    data = job.as_dict()
    if job.error:
        data["error_code"] = _error_code(job.error)
    return JobOut(**data)


def _error_code(error: str) -> str:
    """``error`` is an exception class name, or a code the exception carried itself.

    Mapping a code a second time is what used to turn every in-sync failure into the useless
    `job_failed`: `auth_required` is not a class name, so the lookup missed.
    """
    if error in ERROR_CODES:
        return ERROR_CODES[error]
    return error if error in CARRIED_CODES else "job_failed"


@router.get("/sources")
def list_sources(conn: Conn, request: Request) -> list[SourceOut]:
    """Every connected source -- mailboxes and calendars -- with health and any running job.

    Two kinds in one list (D47). They are authorised, synced and disabled separately, so each
    row carries its own key; the frontend draws one card per row.
    """
    runner = _runner(request)
    states = {s.source: s for s in SourceStateRepo(conn).list()}
    emails = EmailRepo(conn)
    out: list[SourceOut] = []
    for account in EmailAccountRepo(conn).list():
        key = gmail_sync.source_key(account.account_id)
        state = states.get(key)
        job = runner.for_source(key)
        out.append(
            SourceOut(
                kind=KIND_GMAIL,
                source=key,
                account_id=account.account_id,
                email=account.email,
                label=account.label,
                enabled=account.enabled,
                backfill_done=account.backfill_done,
                has_cursor=bool(account.history_id),
                message_count=emails.count(account.account_id),
                last_sync_at=account.last_sync_at,
                health=state.status.value if state else "unavailable",
                last_error=state.last_error if state else None,
                data_as_of=state.data_as_of if state else None,
                job=_job_out(job) if job else None,
            )
        )
    calendar_events = CalendarEventRepo(conn)
    for calendar in CalendarAccountRepo(conn).list():
        key = gcal_sync.source_key(calendar.account_id)
        state = states.get(key)
        job = runner.for_source(key)
        out.append(
            SourceOut(
                kind=KIND_GCAL,
                source=key,
                account_id=calendar.account_id,
                email=calendar.email,
                label=calendar.label,
                enabled=calendar.enabled,
                backfill_done=bool(calendar.sync_token),
                has_cursor=bool(calendar.sync_token),
                message_count=calendar_events.count(calendar.account_id),
                unmatched_count=calendar_events.count_unmatched(calendar.account_id),
                last_sync_at=calendar.last_sync_at,
                health=state.status.value if state else "unavailable",
                last_error=state.last_error if state else None,
                data_as_of=state.data_as_of if state else None,
                job=_job_out(job) if job else None,
            )
        )
    return out


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request) -> JobOut:
    job = _runner(request).get(job_id)
    if job is None:
        # Jobs live in memory, so a restart loses them; the frontend treats 404 as "unknown"
        # and stops polling rather than spinning forever.
        raise error(404, "not_found")
    return _job_out(job)


@router.post("/sources/google/auth", status_code=202)
def start_auth(body: AuthIn, conn: Conn, request: Request) -> JobOut:
    """Run the loopback consent flow on a worker thread and register the mailbox it returns."""
    settings = settings_of(request)
    settings.ensure_dirs()
    try:
        client_config = gmail_auth.get_client_config(settings.client_secret_path)
    except gmail_auth.ClientSecretError as e:
        raise error(422, "client_secret_missing", message=str(e)) from e

    def work(job: Job) -> dict[str, Any]:
        job.progress = {"phase": "consent"}
        credentials = gmail_auth.fetch_consent(
            client_config,
            login_hint=body.login_hint,
            host=settings.oauth_loopback_host,
            timeout_seconds=settings.oauth_timeout_seconds,
            # The mailbox scope alone: connecting mail must not hand over the calendar (D47).
            scopes=gmail_auth.GMAIL_SCOPES,
        )
        http = get_read_only_http(credentials)
        budget = gmail_api.Budget(settings.gmail_units_per_minute)
        profile = gmail_api.fetch_profile(get_gmail_service(http), budget)
        email = str(profile.get("emailAddress") or "").casefold()
        if not email:
            raise gmail_auth.AuthRequired("could not determine the authorized mailbox")
        gmail_auth.fetch_tokeninfo(http, credentials)
        job.progress = {"phase": "registering", "email": email}
        worker_conn = connect(settings.db_path, check_same_thread=False)
        try:
            account = gmail_sync.register_account(
                worker_conn,
                build_secret_store(settings),
                credentials=credentials,
                email=email,
                label=body.label,
            )
        finally:
            worker_conn.close()
        job.account_id = account.account_id
        return {"account_id": account.account_id, "email": account.email}

    try:
        return _job_out(_runner(request).start(KIND_AUTH, None, work))
    except JobBusy as e:
        raise error(409, "job_running", job_id=str(e)) from e


@router.post("/sources/{account_id}/sync", status_code=202)
def start_sync(account_id: int, body: SyncIn, conn: Conn, request: Request) -> JobOut:
    settings = settings_of(request)
    account = EmailAccountRepo(conn).get(account_id)
    if account is None:
        raise error(404, "not_found")
    if not account.enabled:
        raise error(409, "account_disabled")
    if CampaignRepo(conn).get_active() is None:
        raise error(409, "no_active_campaign")

    def work(job: Job) -> dict[str, Any]:
        worker_conn = connect(settings.db_path, check_same_thread=False)
        try:
            worker_rs, worker_campaign = gmail_sync.load_rule_set(worker_conn, settings)
            fresh = EmailAccountRepo(worker_conn).get(account_id)
            assert fresh is not None
            service = gmail_sync.get_service(build_secret_store(settings), fresh)
            outcome = gmail_sync.sync_account(
                worker_conn,
                settings=settings,
                account=fresh,
                service=service,
                rs=worker_rs,
                campaign=worker_campaign,
                backfill_days=body.backfill_days,
                full=body.full,
                triage=triage_port.from_settings(settings, build_secret_store(settings)),
                progress=lambda state: setattr(job, "progress", state.as_dict()),
            )
        finally:
            worker_conn.close()
        if not outcome.ok:
            raise SyncFailed(outcome.error or "sync_failed", outcome.error_detail)
        return {"mode": outcome.mode, **outcome.progress.as_dict()}

    try:
        return _job_out(
            _runner(request).start(
                KIND_SYNC, account_id, work, source=gmail_sync.source_key(account_id)
            )
        )
    except JobBusy as e:
        raise error(409, "job_running", job_id=str(e)) from e


@router.post("/sources/{account_id}/enabled")
def set_enabled(account_id: int, body: EnabledIn, conn: Conn, request: Request) -> SourceOut:
    accounts = EmailAccountRepo(conn)
    account = accounts.get(account_id)
    if account is None:
        raise error(404, "not_found")
    key = gmail_sync.source_key(account_id)
    if _runner(request).for_source(key) is not None:
        raise error(409, "job_running")
    accounts.set_enabled(account_id, body.enabled, actor="user", source="web")
    sources = SourceStateRepo(conn)
    if body.enabled:
        # Deliberately not mark_success: enabling is not a sync, and stamping a sync time here
        # would show the user a fetch that never happened.
        sources.mark_enabled(key, transport=TRANSPORT_NAME, source_tag="web")
    else:
        sources.mark_disabled(key, transport=TRANSPORT_NAME, source_tag="web")
    return _one(conn, request, key)


def _one(conn: sqlite3.Connection, request: Request, source: str) -> SourceOut:
    return next(s for s in list_sources(conn, request) if s.source == source)


# ---------------------------------------------------------------------------- calendar


@router.post("/sources/calendar/auth", status_code=202)
def start_calendar_auth(body: AuthIn, conn: Conn, request: Request) -> JobOut:
    """Connect a calendar. Reuses a mailbox grant that already covers the calendar scope.

    A user who authorised before the sources were split granted both scopes in one click;
    making them click through consent again to read a calendar they already granted would be
    theatre. With no such grant this runs its own consent, for the calendar scope alone (D47).
    """
    settings = settings_of(request)
    hint = (body.login_hint or "").casefold()
    if hint:
        reusable = gcal_sync.find_reusable_grant(conn, hint)
        if reusable is not None and _grant_covers_calendar(settings, reusable):
            account = gcal_sync.adopt_mailbox_grant(
                conn, email=hint, token_ref=reusable, label=body.label
            )
            job = _runner(request).start(
                KIND_AUTH, account.account_id, lambda _: {"account_id": account.account_id}
            )
            return _job_out(job)

    client_config = _client_config(settings)

    def work(job: Job) -> dict[str, Any]:
        job.progress = {"phase": "consent"}
        credentials = gmail_auth.fetch_consent(
            client_config,
            login_hint=body.login_hint,
            host=settings.oauth_loopback_host,
            timeout_seconds=settings.oauth_timeout_seconds,
            scopes=gmail_auth.CALENDAR_SCOPES,
        )
        service = get_calendar_service(get_read_only_http(credentials))
        budget = gmail_api.Budget(settings.calendar_requests_per_minute)
        email = (
            gcal_api.fetch_calendar_identity(service, budget=budget)
            or (body.login_hint or "").casefold()
        )
        if not email:
            raise gmail_auth.AuthRequired("could not determine which calendar was authorized")
        job.progress = {"phase": "registering", "email": email}
        worker_conn = connect(settings.db_path, check_same_thread=False)
        try:
            account = gcal_sync.register_account(
                worker_conn,
                build_secret_store(settings),
                credentials=credentials,
                email=email,
                label=body.label,
            )
        finally:
            worker_conn.close()
        job.account_id = account.account_id
        return {"account_id": account.account_id, "email": account.email}

    try:
        return _job_out(_runner(request).start(KIND_AUTH, None, work))
    except JobBusy as e:
        raise error(409, "job_running", job_id=str(e)) from e


@router.post("/sources/calendar/{account_id}/sync", status_code=202)
def start_calendar_sync(account_id: int, body: SyncIn, conn: Conn, request: Request) -> JobOut:
    settings = settings_of(request)
    account = CalendarAccountRepo(conn).get(account_id)
    if account is None:
        raise error(404, "not_found")
    if not account.enabled:
        raise error(409, "account_disabled")
    if CampaignRepo(conn).get_active() is None:
        raise error(409, "no_active_campaign")

    def work(job: Job) -> dict[str, Any]:
        worker_conn = connect(settings.db_path, check_same_thread=False)
        try:
            worker_rs, worker_campaign = gmail_sync.load_rule_set(worker_conn, settings)
            fresh = CalendarAccountRepo(worker_conn).get(account_id)
            assert fresh is not None
            outcome = gcal_sync.sync_account(
                worker_conn,
                settings=settings,
                account=fresh,
                service=gcal_sync.get_service(build_secret_store(settings), fresh),
                rs=worker_rs,
                campaign=worker_campaign,
                full=body.full,
                progress=lambda state: setattr(job, "progress", state.as_dict()),
            )
        finally:
            worker_conn.close()
        if not outcome.ok:
            raise SyncFailed(outcome.error or "sync_failed", outcome.error_detail)
        return {"mode": outcome.mode, **outcome.progress.as_dict()}

    try:
        job = _runner(request).start(
            KIND_SYNC, account_id, work, source=gcal_sync.source_key(account_id)
        )
    except JobBusy as e:
        raise error(409, "job_running", job_id=str(e)) from e
    return _job_out(job)


@router.post("/sources/calendar/{account_id}/enabled")
def set_calendar_enabled(
    account_id: int, body: EnabledIn, conn: Conn, request: Request
) -> SourceOut:
    accounts = CalendarAccountRepo(conn)
    if accounts.get(account_id) is None:
        raise error(404, "not_found")
    key = gcal_sync.source_key(account_id)
    if _runner(request).for_source(key) is not None:
        raise error(409, "job_running")
    accounts.set_enabled(account_id, body.enabled, actor="user", source="web")
    sources = SourceStateRepo(conn)
    if body.enabled:
        sources.mark_enabled(key, transport=TRANSPORT_NAME, source_tag="web")
    else:
        sources.mark_disabled(key, transport=TRANSPORT_NAME, source_tag="web")
    return _one(conn, request, key)


@router.delete("/sources/calendar/{account_id}", status_code=204)
def disconnect_calendar(account_id: int, conn: Conn, request: Request) -> None:
    """Forget one calendar. The timeline entries it produced stay: they happened."""
    key = gcal_sync.source_key(account_id)
    if _runner(request).for_source(key) is not None:
        raise error(409, "job_running")
    if not CalendarAccountRepo(conn).delete(account_id, actor="user", source="web"):
        raise error(404, "not_found")
    SourceStateRepo(conn).mark_disabled(key, transport=TRANSPORT_NAME, source_tag="web")


@router.get("/calendar/unmatched")
def list_unmatched(conn: Conn, limit: int = 50) -> list[CalendarEventOut]:
    """Entries no application could be found for: the calendar card's own small queue."""
    return [_event_out(e) for e in CalendarEventRepo(conn).list_unmatched(limit=limit)]


@router.post("/calendar/{cal_event_id}/assign")
def assign_event(
    cal_event_id: int, body: AssignIn, conn: Conn, request: Request
) -> CalendarEventOut:
    """Place an entry on an application by hand, or take it off one again.

    The only way an unmatched entry ever reaches a timeline: the rules propose nothing here,
    because naming the company is the user's call (D39).
    """
    events = CalendarEventRepo(conn)
    stored = events.get(cal_event_id)
    if stored is None:
        raise error(404, "not_found")
    if body.application_id is not None and ApplicationRepo(conn).get(body.application_id) is None:
        raise error(404, "not_found")
    rs, _ = gmail_sync.load_rule_set(conn, settings_of(request))
    gcal_sync.assign(conn, rs=rs, cal_event_id=cal_event_id, application_id=body.application_id)
    placed = events.get(cal_event_id)
    assert placed is not None
    return _event_out(placed)


def _event_out(event: CalendarEvent) -> CalendarEventOut:
    return CalendarEventOut(
        cal_event_id=event.cal_event_id,
        account_id=event.account_id,
        title=event.title_public or event.title,
        starts_at=event.starts_at,
        ends_at=event.ends_at,
        is_all_day=event.is_all_day,
        organizer_domain=event.organizer_domain,
        attendee_domains=event.attendee_domains,
        application_id=event.application_id,
        matched_by=event.matched_by.value if event.matched_by else None,
    )


def _client_config(settings: Settings) -> dict[str, Any]:
    settings.ensure_dirs()
    try:
        return gmail_auth.get_client_config(settings.client_secret_path)
    except gmail_auth.ClientSecretError as e:
        raise error(422, "client_secret_missing", message=str(e)) from e


def _grant_covers_calendar(settings: Settings, token_ref: str) -> bool:
    try:
        credentials = gmail_auth.get_credentials(build_secret_store(settings), token_ref)
    except gmail_auth.ScopeViolation:
        return False
    if credentials is None:
        return False
    granted = frozenset(credentials.granted_scopes or credentials.scopes or ())
    return set(gmail_auth.CALENDAR_SCOPES) <= granted


def source_health(conn: sqlite3.Connection, settings: Settings) -> list[dict[str, Any]]:
    """Compact health list for the dashboard strip (no job state, no message counts)."""
    del settings
    states = {s.source: s for s in SourceStateRepo(conn).list()}
    out: list[dict[str, Any]] = []
    for account in EmailAccountRepo(conn).list():
        state = states.get(gmail_sync.source_key(account.account_id))
        out.append(
            {
                "account_id": account.account_id,
                "email": account.email,
                "health": state.status.value if state else "unavailable",
                "last_sync_at": account.last_sync_at,
            }
        )
    return out


__all__ = ["ERROR_CODES", "router", "source_health"]
