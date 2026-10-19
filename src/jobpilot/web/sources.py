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
from jobpilot.connectors.gmail import auth as gmail_auth
from jobpilot.connectors.gmail import sync as gmail_api
from jobpilot.connectors.gmail.readonly_http import (
    TRANSPORT_NAME,
    get_gmail_service,
    get_read_only_http,
)
from jobpilot.secrets import build_secret_store
from jobpilot.services import gmail_sync
from jobpilot.settings import Settings
from jobpilot.store.db import connect
from jobpilot.store.repo import CampaignRepo, EmailAccountRepo, EmailRepo, SourceStateRepo
from jobpilot.web.deps import Conn, error, settings_of
from jobpilot.web.jobs import KIND_AUTH, KIND_SYNC, Job, JobBusy, JobRunner
from jobpilot.web.schemas import AuthIn, EnabledIn, JobOut, SourceOut, SyncIn

router = APIRouter(prefix="/api")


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
    """Every mailbox with its health, cursor and whatever job is running for it."""
    runner = _runner(request)
    states = {s.source: s for s in SourceStateRepo(conn).list()}
    emails = EmailRepo(conn)
    out: list[SourceOut] = []
    for account in EmailAccountRepo(conn).list():
        state = states.get(gmail_sync.source_key(account.account_id))
        job = runner.for_account(account.account_id)
        out.append(
            SourceOut(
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
        return _job_out(_runner(request).start(KIND_SYNC, account_id, work))
    except JobBusy as e:
        raise error(409, "job_running", job_id=str(e)) from e


@router.post("/sources/{account_id}/enabled")
def set_enabled(account_id: int, body: EnabledIn, conn: Conn, request: Request) -> SourceOut:
    accounts = EmailAccountRepo(conn)
    account = accounts.get(account_id)
    if account is None:
        raise error(404, "not_found")
    if _runner(request).for_account(account_id) is not None:
        raise error(409, "job_running")
    accounts.set_enabled(account_id, body.enabled, actor="user", source="web")
    sources = SourceStateRepo(conn)
    key = gmail_sync.source_key(account_id)
    if body.enabled:
        # Deliberately not mark_success: enabling is not a sync, and stamping a sync time here
        # would show the user a fetch that never happened.
        sources.mark_enabled(key, transport=TRANSPORT_NAME, source_tag="web")
    else:
        sources.mark_disabled(key, transport=TRANSPORT_NAME, source_tag="web")
    return _one(conn, request, account_id)


def _one(conn: sqlite3.Connection, request: Request, account_id: int) -> SourceOut:
    return next(s for s in list_sources(conn, request) if s.account_id == account_id)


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
