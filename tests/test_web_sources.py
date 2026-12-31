"""The Sources routes: account list, jobs, enable/disable, and job isolation between apps."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobpilot.domain import (
    ApplicationCreate,
    CalendarEventCreate,
    CampaignCreate,
    CampaignKind,
    CompanyCreate,
    EventType,
    Origin,
    SourceHealth,
    Track,
)
from jobpilot.settings import Settings
from jobpilot.store.db import connect, run_migrations
from jobpilot.store.repo import (
    ApplicationRepo,
    CalendarAccountRepo,
    CalendarEventRepo,
    CampaignRepo,
    CompanyRepo,
    EmailAccountRepo,
    EventRepo,
    SourceStateRepo,
)
from jobpilot.web import sources
from jobpilot.web.app import create_app
from jobpilot.web.jobs import STATUS_DONE, STATUS_ERROR, JobRunner


@pytest.fixture
def db(settings: Settings) -> sqlite3.Connection:
    settings.ensure_dirs()
    conn = connect(settings.db_path)
    run_migrations(conn)
    return conn


@pytest.fixture
def client(settings: Settings, tmp_path: Path, db: sqlite3.Connection) -> Iterator[TestClient]:
    app = create_app(settings, dist_dir=tmp_path / "no-dist")
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c


def seed(db: sqlite3.Connection, *, campaign: bool = True) -> int:
    if campaign:
        CampaignRepo(db).add(
            CampaignCreate(name="Cycle A", kind=CampaignKind.NEWGRAD, region_pack="japan")
        )
    account = EmailAccountRepo(db).add("me@example.com", token_ref="acct-test")
    SourceStateRepo(db).mark_enabled(f"gmail:{account.account_id}")
    db.commit()
    return account.account_id


def wait_for(client: TestClient, job_id: str, timeout: float = 5.0) -> dict:
    """Poll a job the way the frontend does, until it leaves the running state."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/api/jobs/{job_id}").json()
        if body["status"] != "running":
            return body
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} never finished")


# ---------------------------------------------------------------------------- listing


def test_sources_are_empty_before_any_mailbox(client: TestClient) -> None:
    assert client.get("/api/sources").json() == []


def test_sources_report_health_and_counts(client: TestClient, db: sqlite3.Connection) -> None:
    account_id = seed(db)
    body = client.get("/api/sources").json()
    assert len(body) == 1
    row = body[0]
    assert row["account_id"] == account_id
    assert row["email"] == "me@example.com"
    assert row["enabled"] is True
    assert row["backfill_done"] is False
    assert row["has_cursor"] is False
    assert row["message_count"] == 0
    assert row["health"] == SourceHealth.HEALTHY.value
    assert row["job"] is None


# ---------------------------------------------------------------------------- enable / disable


def test_disable_then_enable_never_invents_a_sync_time(
    client: TestClient, db: sqlite3.Connection
) -> None:
    account_id = seed(db)
    off = client.post(f"/api/sources/{account_id}/enabled", json={"enabled": False}).json()
    assert off["enabled"] is False
    assert off["health"] == SourceHealth.DISABLED.value

    on = client.post(f"/api/sources/{account_id}/enabled", json={"enabled": True}).json()
    assert on["enabled"] is True
    assert on["health"] == SourceHealth.HEALTHY.value
    # Re-enabling is not a fetch, so it must not claim one happened.
    assert on["last_sync_at"] is None


def test_enabling_an_unknown_account_is_404(client: TestClient, db: sqlite3.Connection) -> None:
    seed(db)
    r = client.post("/api/sources/999/enabled", json={"enabled": False})
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "not_found"


def test_a_disabled_account_cannot_sync(client: TestClient, db: sqlite3.Connection) -> None:
    account_id = seed(db)
    client.post(f"/api/sources/{account_id}/enabled", json={"enabled": False})
    r = client.post(f"/api/sources/{account_id}/sync", json={})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "account_disabled"


def test_sync_needs_an_active_campaign(client: TestClient, db: sqlite3.Connection) -> None:
    account_id = seed(db, campaign=False)
    r = client.post(f"/api/sources/{account_id}/sync", json={})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "no_active_campaign"


# ---------------------------------------------------------------------------- jobs


def test_sync_runs_as_a_job_and_reports_its_failure(
    client: TestClient, db: sqlite3.Connection
) -> None:
    """No token is stored, so the worker fails; the job carries the reason, not a 500."""
    account_id = seed(db)
    started = client.post(f"/api/sources/{account_id}/sync", json={})
    assert started.status_code == 202
    job = started.json()
    assert job["kind"] == "sync"
    assert job["status"] == "running"

    finished = wait_for(client, job["job_id"])
    assert finished["status"] == STATUS_ERROR
    assert finished["error_code"] == "auth_required"


def test_a_misconfigured_triager_names_the_setting(
    client: TestClient,
    db: sqlite3.Connection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The model id in JOBPILOT_TRIAGE used to fail every sync with an opaque `job_failed`."""
    account_id = seed(db)
    monkeypatch.setattr(sources.gmail_sync, "get_service", lambda store, account: object())
    monkeypatch.setattr(settings, "triage", "anthropic:some-model-id")

    started = client.post(f"/api/sources/{account_id}/sync", json={"full": True})
    finished = wait_for(client, started.json()["job_id"])
    assert finished["status"] == STATUS_ERROR
    assert finished["error_code"] == "triage_config_invalid"
    assert "JOBPILOT_TRIAGE" in finished["detail"]


def test_a_failure_inside_the_sync_keeps_its_own_code(
    client: TestClient, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service already resolved the code; mapping it a second time threw it away."""
    account_id = seed(db)
    outcome = sources.gmail_sync.SyncOutcome(
        account_id=account_id,
        email="me@example.com",
        mode="full",
        error="AuthRequired",
        error_detail="AuthRequired: the stored token no longer works",
    )
    monkeypatch.setattr(sources.gmail_sync, "get_service", lambda store, account: object())
    monkeypatch.setattr(sources.gmail_sync, "sync_account", lambda *a, **k: outcome)

    started = client.post(f"/api/sources/{account_id}/sync", json={})
    finished = wait_for(client, started.json()["job_id"])
    assert finished["error_code"] == "auth_required"
    assert "no longer works" in finished["detail"]


def test_the_resync_button_asks_for_the_full_mode(
    client: TestClient, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both buttons are the same endpoint and the same job; only the mode differs."""
    account_id = seed(db)
    seen: list[bool] = []

    def spy(*args: object, **kwargs: object) -> object:
        seen.append(bool(kwargs.get("full")))
        raise RuntimeError("stop here; the flag is what this test is about")

    # No token is stored, so the worker would fail before it ever reached sync_account.
    monkeypatch.setattr(sources.gmail_sync, "get_service", lambda store, account: object())
    monkeypatch.setattr(sources.gmail_sync, "sync_account", spy)
    for body in ({}, {"full": True}):
        started = client.post(f"/api/sources/{account_id}/sync", json=body)
        assert started.status_code == 202
        wait_for(client, started.json()["job_id"])
    assert seen == [False, True]


def test_a_second_sync_for_the_same_account_is_refused(
    client: TestClient, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = seed(db)
    runner = client.app.state.jobs  # type: ignore[attr-defined]
    assert isinstance(runner, JobRunner)
    gate = __import__("threading").Event()
    runner.start(
        "sync", account_id, lambda job: gate.wait(2) and None, source=f"gmail:{account_id}"
    )
    try:
        r = client.post(f"/api/sources/{account_id}/sync", json={})
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "job_running"
    finally:
        gate.set()


def test_a_missing_client_secret_is_a_422_not_a_crash(
    client: TestClient, db: sqlite3.Connection
) -> None:
    seed(db)
    r = client.post("/api/sources/google/auth", json={})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "client_secret_missing"


def test_an_unknown_job_is_404(client: TestClient) -> None:
    r = client.get("/api/jobs/does-not-exist")
    assert r.status_code == 404


def test_job_state_does_not_leak_between_apps(
    settings: Settings, tmp_path: Path, db: sqlite3.Connection
) -> None:
    """The runner lives on app.state, so a second TestClient starts with an empty slate."""
    account_id = seed(db)
    first = create_app(settings, dist_dir=tmp_path / "no-dist")
    with TestClient(first, base_url="http://127.0.0.1") as c1:
        job_id = c1.post(f"/api/sources/{account_id}/sync", json={}).json()["job_id"]
        wait_for(c1, job_id)

    second = create_app(settings, dist_dir=tmp_path / "no-dist")
    with TestClient(second, base_url="http://127.0.0.1") as c2:
        assert c2.get(f"/api/jobs/{job_id}").status_code == 404
        # ... and the account is free to sync again rather than looking busy.
        assert c2.post(f"/api/sources/{account_id}/sync", json={}).status_code == 202


def test_a_running_job_is_attached_to_its_account(
    client: TestClient, db: sqlite3.Connection
) -> None:
    account_id = seed(db)
    runner = client.app.state.jobs  # type: ignore[attr-defined]
    gate = __import__("threading").Event()
    runner.start(
        "sync", account_id, lambda job: gate.wait(2) and None, source=f"gmail:{account_id}"
    )
    try:
        row = next(r for r in client.get("/api/sources").json() if r["account_id"] == account_id)
        assert row["job"] is not None
        assert row["job"]["status"] == "running"
    finally:
        gate.set()


def test_the_runner_records_a_successful_result(client: TestClient, db: sqlite3.Connection) -> None:
    account_id = seed(db)
    runner = client.app.state.jobs  # type: ignore[attr-defined]
    job = runner.start("sync", account_id, lambda j: {"mode": "incremental", "landed": 3})
    finished = wait_for(client, job.job_id)
    assert finished["status"] == STATUS_DONE
    assert finished["result"] == {"mode": "incremental", "landed": 3}
    assert finished["error"] is None


# ---------------------------------------------------------------- calendar as its own source


def seed_calendar(db: sqlite3.Connection, email: str = "me@example.com") -> int:
    account = CalendarAccountRepo(db).add(email, token_ref="gcal-test")
    SourceStateRepo(db).mark_enabled(f"gcal:{account.account_id}")
    db.commit()
    return account.account_id


def test_both_kinds_of_source_are_listed_side_by_side(
    client: TestClient, db: sqlite3.Connection
) -> None:
    mailbox = seed(db)
    calendar = seed_calendar(db)
    rows = client.get("/api/sources").json()
    assert [(r["kind"], r["account_id"]) for r in rows] == [
        ("gmail", mailbox),
        ("gcal", calendar),
    ]
    assert [r["source"] for r in rows] == [f"gmail:{mailbox}", f"gcal:{calendar}"]


def test_disabling_a_calendar_leaves_the_mailbox_alone(
    client: TestClient, db: sqlite3.Connection
) -> None:
    seed(db)
    calendar = seed_calendar(db)
    off = client.post(f"/api/sources/calendar/{calendar}/enabled", json={"enabled": False}).json()
    assert off["kind"] == "gcal"
    assert off["enabled"] is False
    mailbox_row = next(r for r in client.get("/api/sources").json() if r["kind"] == "gmail")
    assert mailbox_row["enabled"] is True


def test_the_two_sources_do_not_block_each_other(
    client: TestClient, db: sqlite3.Connection
) -> None:
    """They share a numeric id; a busy mailbox must not make its calendar look busy."""
    account_id = seed(db)
    calendar = seed_calendar(db, "other@example.com")
    assert calendar == account_id  # both tables start at 1: the collision this test is about
    runner = client.app.state.jobs  # type: ignore[attr-defined]
    gate = __import__("threading").Event()
    runner.start(
        "sync", account_id, lambda job: gate.wait(2) and None, source=f"gmail:{account_id}"
    )
    try:
        rows = client.get("/api/sources").json()
        assert next(r for r in rows if r["kind"] == "gmail")["job"] is not None
        assert next(r for r in rows if r["kind"] == "gcal")["job"] is None
    finally:
        gate.set()


def test_an_unmatched_entry_is_placed_by_hand_and_can_be_taken_off_again(
    client: TestClient, db: sqlite3.Connection
) -> None:
    calendar = seed_calendar(db)
    campaign = CampaignRepo(db).add(
        CampaignCreate(name="Cycle A", kind=CampaignKind.NEWGRAD, region_pack="japan")
    )
    company_id = CompanyRepo(db).add(CompanyCreate(name="Acme", name_norm="acme")).company_id
    application = ApplicationRepo(db).add(
        ApplicationCreate(
            campaign_id=campaign.campaign_id,
            company_id=company_id,
            track=Track.NEWGRAD,
            role_norm="",
            origin=Origin.MANUAL,
        ),
        actor="user",
        source="test",
    )
    cal_event_id, _ = CalendarEventRepo(db).upsert(
        CalendarEventCreate(
            account_id=calendar,
            provider_event_id="e1",
            starts_at=datetime(2026, 4, 1, 5, 0, tzinfo=UTC),
            title="Chat",
            title_public="Chat",
        )
    )
    db.commit()

    waiting = client.get("/api/calendar/unmatched").json()
    assert [e["cal_event_id"] for e in waiting] == [cal_event_id]

    placed = client.post(
        f"/api/calendar/{cal_event_id}/assign",
        json={"application_id": application.application_id},
    ).json()
    assert placed["application_id"] == application.application_id
    assert placed["matched_by"] == "manual"
    # A human said this is the one, so it lands on the timeline even though "Chat" names no step.
    events = EventRepo(db).list_for(application.application_id)
    assert [e.event_type for e in events] == [EventType.INTERVIEW]
    assert client.get("/api/calendar/unmatched").json() == []

    client.post(f"/api/calendar/{cal_event_id}/assign", json={"application_id": None})
    assert EventRepo(db).list_for(application.application_id) == []
    assert len(client.get("/api/calendar/unmatched").json()) == 1
