from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from jobpilot.domain import (
    ApplicationCreate,
    ApplicationEvent,
    ApplicationStatus,
    CampaignCreate,
    CampaignKind,
    CompanyCreate,
    EventCreate,
    EventSource,
    EventType,
    StatusSetBy,
    Track,
)
from jobpilot.services import manual, status
from jobpilot.store.repo import ApplicationRepo, AutoUpdate, CampaignRepo, CompanyRepo, EventRepo

T0 = datetime(2030, 3, 1, tzinfo=UTC)


def _ev(event_type: EventType, days: int) -> ApplicationEvent:
    return ApplicationEvent(
        event_id=days,
        application_id=1,
        event_type=event_type,
        occurred_at=T0 + timedelta(days=days),
        source=EventSource.MANUAL,
        confidence=1.0,
        created_at=T0,
    )


def test_derive_takes_highest_rank_and_never_regresses() -> None:
    events = [_ev(EventType.ACK, 0), _ev(EventType.INTERVIEW, 5), _ev(EventType.ACK, 9)]
    assert status.derive_auto_status(events) is ApplicationStatus.INTERVIEWING


def test_derive_terminal_outranks_progress() -> None:
    events = [_ev(EventType.OFFER, 0), _ev(EventType.REJECTION, 1)]
    assert status.derive_auto_status(events) is ApplicationStatus.REJECTED


def test_derive_ignores_events_without_status() -> None:
    assert status.derive_auto_status([]) is ApplicationStatus.UNRECORDED
    assert status.derive_auto_status([_ev(EventType.NOTE, 0)]) is ApplicationStatus.UNRECORDED


@pytest.fixture
def application(conn: sqlite3.Connection) -> int:
    campaign = CampaignRepo(conn).add(
        CampaignCreate(name="demo", kind=CampaignKind.CONTRACT, region_pack="global_en")
    )
    company = CompanyRepo(conn).add(CompanyCreate(name="Acme", name_norm="acme"))
    app = ApplicationRepo(conn).add(
        ApplicationCreate(
            campaign_id=campaign.campaign_id, company_id=company.company_id, track=Track.OTHER
        )
    )
    return app.application_id


def test_recompute_writes_auto_fields(conn: sqlite3.Connection, application: int) -> None:
    repo = EventRepo(conn)
    for et, days in ((EventType.ACK, 0), (EventType.INTERVIEW, 5), (EventType.NOTE, 9)):
        repo.add_idempotent(
            EventCreate(
                application_id=application,
                event_type=et,
                occurred_at=T0 + timedelta(days=days),
                source=EventSource.MANUAL,
            )
        )
    app = status.recompute(conn, application)
    assert app.auto_status is ApplicationStatus.INTERVIEWING
    assert app.applied_at == T0
    assert app.last_event_at == T0 + timedelta(days=5)  # the note does not count
    assert status.is_ghosted(app, T0 + timedelta(days=36))
    assert not status.is_ghosted(app, T0 + timedelta(days=20))


def test_an_open_portal_to_do_is_not_silence(conn: sqlite3.Connection, application: int) -> None:
    """The company did answer -- in a mailbox on its own site that we cannot read.

    Calling that "ghosted" would tell the user the opposite of what to do. A follow-up to-do is
    the reverse case and must keep counting as silence.
    """
    manual.log_event(
        conn, application_id=application, event_type=EventType.INTERVIEW, occurred_at=T0
    )
    repo = ApplicationRepo(conn)
    app = repo.update_auto(
        application, AutoUpdate(next_action=status.NEXT_ACTION_PORTAL, next_action_due=T0)
    )
    assert not status.is_ghosted(app, T0 + timedelta(days=90))

    followed_up = repo.update_auto(application, AutoUpdate(next_action="follow_up"))
    assert status.is_ghosted(followed_up, T0 + timedelta(days=90))


def test_user_status_wins_and_is_audited(conn: sqlite3.Connection, application: int) -> None:
    manual.log_event(
        conn, application_id=application, event_type=EventType.INTERVIEW, occurred_at=T0
    )
    app = manual.set_status(
        conn, application_id=application, user_status=ApplicationStatus.REJECTED
    )
    assert app.auto_status is ApplicationStatus.INTERVIEWING
    assert app.status is ApplicationStatus.REJECTED
    # a later automatic event does not change what the user sees
    app, inserted = manual.log_event(
        conn, application_id=application, event_type=EventType.OFFER, occurred_at=T0
    )
    assert inserted
    assert app.auto_status is ApplicationStatus.OFFER
    assert app.status is ApplicationStatus.REJECTED
    audit = conn.execute(
        "SELECT before_json, after_json FROM audit_log WHERE action = 'application.set_user_status'"
    ).fetchone()
    assert '"user_status": null' in audit["before_json"]
    assert '"user_status": "rejected"' in audit["after_json"]


def test_delete_event_clears_derived_fields(conn: sqlite3.Connection, application: int) -> None:
    app, inserted = manual.log_event(
        conn, application_id=application, event_type=EventType.INTERVIEW, occurred_at=T0
    )
    assert inserted
    assert app.auto_status is ApplicationStatus.INTERVIEWING
    event_id = EventRepo(conn).list_for(application)[0].event_id

    app = manual.delete_event(conn, event_id=event_id)
    assert app.auto_status is ApplicationStatus.UNRECORDED
    assert app.last_event_at is None
    assert app.applied_at is None

    with pytest.raises(KeyError):
        manual.delete_event(conn, event_id=event_id)


def test_applied_at_ignores_terminal_only_ledger(
    conn: sqlite3.Connection, application: int
) -> None:
    app, _ = manual.log_event(
        conn, application_id=application, event_type=EventType.REJECTION, occurred_at=T0
    )
    assert app.auto_status is ApplicationStatus.REJECTED
    assert app.applied_at is None
    assert app.last_event_at == T0


def test_pass_advances_last_event_at(conn: sqlite3.Connection, application: int) -> None:
    manual.log_event(conn, application_id=application, event_type=EventType.ACK, occurred_at=T0)
    app, _ = manual.log_event(
        conn,
        application_id=application,
        event_type=EventType.PASS,
        occurred_at=T0 + timedelta(days=3),
    )
    assert app.last_event_at == T0 + timedelta(days=3)
    assert app.auto_status is ApplicationStatus.APPLIED


def test_recompute_keeps_user_override_marker(conn: sqlite3.Connection, application: int) -> None:
    manual.set_status(conn, application_id=application, user_status=ApplicationStatus.WITHDRAWN)
    app, _ = manual.log_event(
        conn, application_id=application, event_type=EventType.INTERVIEW, occurred_at=T0
    )
    assert app.status_set_by is StatusSetBy.USER
    assert app.auto_status is ApplicationStatus.INTERVIEWING
    assert app.status is ApplicationStatus.WITHDRAWN


def test_duplicate_log_event_is_a_pure_noop(conn: sqlite3.Connection, application: int) -> None:
    manual.log_event(
        conn, application_id=application, event_type=EventType.INTERVIEW, occurred_at=T0
    )
    n_audit = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
    updated = ApplicationRepo(conn).get(application)
    assert updated is not None
    app, inserted = manual.log_event(
        conn, application_id=application, event_type=EventType.INTERVIEW, occurred_at=T0
    )
    assert not inserted
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == n_audit
    assert app.updated_at == updated.updated_at


def test_update_auto_skips_no_change(conn: sqlite3.Connection, application: int) -> None:
    repo = ApplicationRepo(conn)
    n_audit = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
    before = repo.get(application)
    after = repo.update_auto(application, AutoUpdate(auto_status=ApplicationStatus.UNRECORDED))
    assert before is not None and after.updated_at == before.updated_at
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == n_audit


def test_update_event_rederives(conn: sqlite3.Connection, application: int) -> None:
    manual.log_event(
        conn, application_id=application, event_type=EventType.INTERVIEW, occurred_at=T0
    )
    event_id = EventRepo(conn).list_for(application)[0].event_id
    app = manual.update_event(
        conn,
        event_id=event_id,
        event_type=EventType.REJECTION,
        occurred_at=T0 + timedelta(days=1),
        summary="declined",
    )
    assert app.auto_status is ApplicationStatus.REJECTED
    assert app.last_event_at == T0 + timedelta(days=1)
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE action = 'application_event.update'"
        ).fetchone()[0]
        == 1
    )
    with pytest.raises(KeyError):
        manual.update_event(
            conn, event_id=999, event_type=EventType.ACK, occurred_at=T0, summary=None
        )


def test_add_application_dedupes_company_and_natural_key(conn: sqlite3.Connection) -> None:
    campaign = CampaignRepo(conn).add(
        CampaignCreate(name="demo", kind=CampaignKind.CONTRACT, region_pack="global_en")
    )
    a, created = manual.add_application(
        conn, campaign_id=campaign.campaign_id, company_name="Acme", track=Track.OTHER, role="SWE"
    )
    b, created_again = manual.add_application(
        conn, campaign_id=campaign.campaign_id, company_name=" ACME ", track=Track.OTHER, role="swe"
    )
    assert created and not created_again
    assert a.application_id == b.application_id
    assert conn.execute("SELECT COUNT(*) FROM company").fetchone()[0] == 1
