"""Calendar ingestion: land every entry, place the ones we recognise, invent nothing."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from jobpilot.classify.rules import load_rules
from jobpilot.domain import (
    AliasKind,
    Application,
    ApplicationCreate,
    CalendarAccount,
    Campaign,
    CampaignCreate,
    CampaignKind,
    EventType,
    MatchedBy,
    Origin,
    Track,
)
from jobpilot.services import gcal_sync, pipeline
from jobpilot.settings import Settings
from jobpilot.store.repo import (
    CalendarAccountRepo,
    CalendarEventRepo,
    CampaignRepo,
    CompanyRepo,
    EventRepo,
)
from tests.fakes.gcal import BASE, make_event, make_service


@pytest.fixture
def rs(conn: sqlite3.Connection, tmp_path: Path):
    del conn
    return load_rules("japan", tmp_path)


@pytest.fixture
def campaign(conn: sqlite3.Connection) -> Campaign:
    return CampaignRepo(conn).add(
        CampaignCreate(name="Cycle A", kind=CampaignKind.NEWGRAD, region_pack="japan")
    )


@pytest.fixture
def account(conn: sqlite3.Connection) -> CalendarAccount:
    return CalendarAccountRepo(conn).add("me@example.com", token_ref="gcal-test")


@pytest.fixture
def tracked(conn: sqlite3.Connection, rs, campaign):
    """An application a human created, with the company's domain known."""

    def make(name: str = "Acme", domain: str = "acme.example") -> Application:
        company_id = pipeline.create_company(conn, rs=rs, name=name)
        CompanyRepo(conn).add_alias(AliasKind.DOMAIN, domain, company_id, source="test")
        return pipeline.ApplicationRepo(conn).add(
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

    return make


def run(conn, settings, account, rs, campaign, items, **kwargs):
    return gcal_sync.sync_account(
        conn,
        settings=settings,
        account=account,
        service=make_service(items, **kwargs),
        rs=rs,
        campaign=campaign,
    )


def events_of(conn: sqlite3.Connection, application_id: int):
    return EventRepo(conn).list_for(application_id)


# ---------------------------------------------------------------------------- landing


def test_every_entry_is_stored_even_when_it_matches_nothing(
    conn: sqlite3.Connection, settings: Settings, account, rs, campaign
) -> None:
    """An interview with a company that has no application is exactly what must be visible."""
    out = run(
        conn,
        settings,
        account,
        rs,
        campaign,
        [make_event("e1", summary="一次面接 - Acme", organizer="hr@unknown.example")],
    )
    assert out.ok
    assert out.progress.landed == 1
    assert CalendarEventRepo(conn).count_unmatched(account.account_id) == 1
    assert conn.execute("SELECT COUNT(*) FROM company").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM application").fetchone()[0] == 0


def test_the_organisers_domain_places_the_meeting(
    conn: sqlite3.Connection, settings: Settings, account, rs, campaign, tracked
) -> None:
    application = tracked()
    run(conn, settings, account, rs, campaign, [make_event("e1", summary="一次面接のご案内")])

    stored = CalendarEventRepo(conn).list_unmatched(account.account_id)
    assert stored == []
    timeline = events_of(conn, application.application_id)
    assert [e.event_type for e in timeline] == [EventType.INTERVIEW]
    assert timeline[0].occurred_at == BASE
    assert timeline[0].source == "gcal"


def test_an_attendees_domain_places_it_when_the_organiser_is_the_user(
    conn: sqlite3.Connection, settings: Settings, account, rs, campaign, tracked
) -> None:
    application = tracked()
    run(
        conn,
        settings,
        account,
        rs,
        campaign,
        [
            make_event(
                "e1",
                summary="Interview - Acme",
                organizer="me@example.com",
                attendees=["me@example.com", "interviewer@acme.example"],
            )
        ],
    )
    stored = CalendarEventRepo(conn).get(1)
    assert stored is not None
    assert stored.application_id == application.application_id
    assert stored.matched_by == MatchedBy.ATTENDEE_DOMAIN
    assert len(events_of(conn, application.application_id)) == 1


def test_an_ordinary_meeting_at_a_known_company_is_not_an_interview(
    conn: sqlite3.Connection, settings: Settings, account, rs, campaign, tracked
) -> None:
    """Once a company is known, every stand-up at it would otherwise land on the timeline."""
    application = tracked()
    run(conn, settings, account, rs, campaign, [make_event("e1", summary="Weekly sync")])
    assert events_of(conn, application.application_id) == []
    stored = CalendarEventRepo(conn).get(1)
    assert stored is not None and stored.event_id is None


# ---------------------------------------------------------------------------- changes


def test_a_rescheduled_meeting_leaves_no_ghost(
    conn: sqlite3.Connection, settings: Settings, account, rs, campaign, tracked
) -> None:
    application = tracked()
    run(conn, settings, account, rs, campaign, [make_event("e1", summary="一次面接のご案内")])
    moved = BASE + timedelta(days=2)
    run(
        conn,
        settings,
        account,
        rs,
        campaign,
        [make_event("e1", summary="一次面接のご案内", start=moved)],
    )
    timeline = events_of(conn, application.application_id)
    assert [e.occurred_at for e in timeline] == [moved]


def test_a_cancelled_meeting_is_taken_off_the_timeline(
    conn: sqlite3.Connection, settings: Settings, account, rs, campaign, tracked
) -> None:
    application = tracked()
    run(conn, settings, account, rs, campaign, [make_event("e1", summary="一次面接のご案内")])
    assert len(events_of(conn, application.application_id)) == 1

    run(
        conn,
        settings,
        account,
        rs,
        campaign,
        [make_event("e1", summary="一次面接のご案内", status="cancelled")],
    )
    assert events_of(conn, application.application_id) == []
    assert CalendarEventRepo(conn).count_unmatched(account.account_id) == 0  # cancelled, not open


# ---------------------------------------------------------------------------- cursor


def test_an_expired_sync_token_falls_back_to_the_window(
    conn: sqlite3.Connection, settings: Settings, account, rs, campaign
) -> None:
    """Google drops sync tokens routinely; that is a retry, not a failure."""
    CalendarAccountRepo(conn).set_sync_token(account.account_id, "stale")
    fresh = CalendarAccountRepo(conn).get(account.account_id)
    assert fresh is not None
    service = make_service([make_event("e1")], expire_sync_token=True)
    out = gcal_sync.sync_account(
        conn, settings=settings, account=fresh, service=service, rs=rs, campaign=campaign
    )
    assert out.ok
    assert out.mode == "window"
    assert out.progress.landed == 1
    asked = service.events_resource.calls[-1]
    assert "syncToken" not in asked
    assert asked["timeMin"] < datetime.now(UTC).isoformat()


def test_the_next_sync_token_is_stored_for_the_next_run(
    conn: sqlite3.Connection, settings: Settings, account, rs, campaign
) -> None:
    run(conn, settings, account, rs, campaign, [make_event("e1")])
    stored = CalendarAccountRepo(conn).get(account.account_id)
    assert stored is not None and stored.sync_token == "tok-2"


def test_a_failure_is_reported_on_the_calendars_own_source_row(
    conn: sqlite3.Connection, settings: Settings, account, rs, campaign
) -> None:
    class Broken:
        def events(self):
            raise RuntimeError("calendar is down")

    out = gcal_sync.sync_account(
        conn, settings=settings, account=account, service=Broken(), rs=rs, campaign=campaign
    )
    assert not out.ok
    assert out.error == "RuntimeError"
    assert out.error_detail is not None and "down" in out.error_detail
    row = conn.execute(
        "SELECT status FROM source_state WHERE source = ?",
        (gcal_sync.source_key(account.account_id),),
    ).fetchone()
    assert row["status"] != "healthy"


# ---------------------------------------------------------------------------- grants


def test_a_calendar_grant_never_overwrites_the_mailbox_grant() -> None:
    """Two sources, two SecretStore qualifiers: one must not clobber the other's token."""
    from jobpilot.connectors.gmail.auth import get_token_ref

    assert gcal_sync.calendar_token_ref("me@example.com") != get_token_ref("me@example.com")
    assert gcal_sync.calendar_token_ref("me@example.com").startswith("gcal-")
