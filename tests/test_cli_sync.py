"""The step-2a commands: sync, senders, company employer."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest
from typer.testing import CliRunner

from jobpilot import cli
from jobpilot.domain import CampaignCreate, CampaignKind, CompanyCreate
from jobpilot.settings import Settings
from jobpilot.store.db import connect, run_migrations
from jobpilot.store.repo import (
    CalendarAccountRepo,
    CampaignRepo,
    CompanyRepo,
    EmailAccountRepo,
    EmailRepo,
)
from tests.fakes.gcal import make_event, make_service
from tests.fakes.gmail import FakeGmailService, make_message


@pytest.fixture
def db(settings: Settings) -> sqlite3.Connection:
    settings.ensure_dirs()
    conn = connect(settings.db_path)
    run_migrations(conn)
    return conn


@pytest.fixture
def seeded(db: sqlite3.Connection):
    CampaignRepo(db).add(
        CampaignCreate(name="Cycle A", kind=CampaignKind.NEWGRAD, region_pack="japan")
    )
    account = EmailAccountRepo(db).add("me@example.com", token_ref="acct-test")
    db.commit()
    return account


def fake_service(*messages: dict[str, Any]) -> FakeGmailService:
    return FakeGmailService(
        profile={"emailAddress": "me@example.com", "historyId": "500"},
        messages={m["id"]: m for m in messages},
    )


def ats_message(gmail_id: str, subject: str, body: str) -> dict[str, Any]:
    return make_message(
        gmail_id,
        thread_id=gmail_id,
        from_="Acme Recruiting <no-reply@us.greenhouse-mail.io>",
        to="me@example.com",
        subject=subject,
        snippet=subject,
        plain=body,
    )


def test_sync_reports_what_it_did(
    runner: CliRunner, db, seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = fake_service(
        ats_message("m1", "Thank you for applying to Acme", "Thanks for applying."),
        ats_message("m2", "Interview invitation", "Your interview is scheduled."),
    )
    monkeypatch.setattr(cli.gmail_sync, "get_service", lambda store, account: svc)
    result = runner.invoke(cli.app, ["sync"])
    assert result.exit_code == 0, result.output
    assert "backfill" in result.output
    assert "stored 2" in result.output
    assert EmailRepo(db).count() == 2


def test_sync_without_an_active_campaign_explains_itself(
    runner: CliRunner, db, monkeypatch: pytest.MonkeyPatch
) -> None:
    EmailAccountRepo(db).add("me@example.com", token_ref="acct-test")
    db.commit()
    monkeypatch.setattr(cli.gmail_sync, "get_service", lambda store, account: fake_service())
    result = runner.invoke(cli.app, ["sync"])
    assert result.exit_code == 1
    assert "campaign" in result.output


def test_sync_without_a_mailbox_explains_itself(runner: CliRunner, db) -> None:
    CampaignRepo(db).add(
        CampaignCreate(name="Cycle A", kind=CampaignKind.NEWGRAD, region_pack="japan")
    )
    db.commit()
    result = runner.invoke(cli.app, ["sync"])
    assert result.exit_code == 1
    assert "auth google" in result.output


def test_sync_rejects_an_unknown_account(runner: CliRunner, db, seeded) -> None:
    result = runner.invoke(cli.app, ["sync", "--account", "nobody@example.com"])
    assert result.exit_code == 1
    assert "no account" in result.output


def test_reclassify_makes_no_gmail_call(
    runner: CliRunner, db, seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = fake_service(ats_message("m1", "Thank you for applying to Acme", "Thanks for applying."))
    monkeypatch.setattr(cli.gmail_sync, "get_service", lambda store, account: svc)
    assert runner.invoke(cli.app, ["sync"]).exit_code == 0
    calls_before = len(svc.get_calls) + len(svc.list_calls)

    def explode(store: Any, account: Any) -> Any:  # pragma: no cover - must never run
        raise AssertionError("reclassify must not touch Gmail")

    monkeypatch.setattr(cli.gmail_sync, "get_service", explode)
    result = runner.invoke(cli.app, ["sync", "--reclassify"])
    assert result.exit_code == 0, result.output
    assert "reclassify" in result.output
    assert "classified 1" in result.output, result.output
    assert len(svc.get_calls) + len(svc.list_calls) == calls_before


def test_reset_auto_asks_before_deleting(
    runner: CliRunner, db, seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep for rows an older, looser pass created. It asks first, and it never calls Gmail."""
    svc = fake_service(ats_message("m1", "Thank you for applying to Acme", "Thanks for applying."))
    monkeypatch.setattr(cli.gmail_sync, "get_service", lambda store, account: svc)
    assert runner.invoke(cli.app, ["sync"]).exit_code == 0
    db.execute("INSERT INTO company(name, name_norm) VALUES ('Acme', 'acme')")
    db.execute(
        "INSERT INTO application(campaign_id, company_id, track, role_norm, origin)"
        " SELECT 1, company_id, 'newgrad', '', 'auto' FROM company WHERE name_norm = 'acme'"
    )
    db.commit()

    declined = runner.invoke(cli.app, ["sync", "--reset-auto"], input="n\n")
    assert declined.exit_code == 1
    assert "this deletes 1 auto applications" in declined.output
    assert db.execute("SELECT COUNT(*) FROM application").fetchone()[0] == 1

    monkeypatch.setattr(cli.gmail_sync, "get_service", _no_gmail)
    result = runner.invoke(cli.app, ["sync", "--reset-auto", "--yes"])
    assert result.exit_code == 0, result.output
    assert "classified 1" in result.output
    # Nothing is rebuilt: naming a company is the user's call, so the mail waits in the queue.
    assert db.execute("SELECT COUNT(*) FROM application").fetchone()[0] == 0


def _no_gmail(store: Any, account: Any) -> Any:  # pragma: no cover - must never run
    raise AssertionError("--reset-auto must not touch Gmail")


def test_full_relists_the_cycle(
    runner: CliRunner, db, seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = fake_service(ats_message("m1", "Thank you for applying to Acme", "Thanks for applying."))
    monkeypatch.setattr(cli.gmail_sync, "get_service", lambda store, account: svc)
    assert runner.invoke(cli.app, ["sync"]).exit_code == 0
    svc.list_calls.clear()

    result = runner.invoke(cli.app, ["sync", "--full"])
    assert result.exit_code == 0, result.output
    assert "full" in result.output
    assert svc.list_calls and svc.list_calls[0]["q"].startswith("after:")


def test_full_and_the_offline_passes_are_mutually_exclusive(runner: CliRunner, db, seeded) -> None:
    result = runner.invoke(cli.app, ["sync", "--full", "--reclassify"])
    assert result.exit_code == 1
    assert "cannot be combined" in result.output


def test_senders_groups_the_mailbox(
    runner: CliRunner, db, seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = fake_service(ats_message("m1", "Thank you for applying to Acme", "Thanks for applying."))
    monkeypatch.setattr(cli.gmail_sync, "get_service", lambda store, account: svc)
    runner.invoke(cli.app, ["sync"])
    result = runner.invoke(cli.app, ["senders"])
    assert result.exit_code == 0, result.output
    assert "greenhouse-mail.io" in result.output
    assert "1 messages stored" in result.output


def test_senders_yaml_emits_pastable_local_rules(
    runner: CliRunner, db, seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The output goes to the user's local rules file, never into the repository."""
    unknown = make_message(
        "m1",
        thread_id="m1",
        from_="Acme HR <saiyo@acme.example>",
        to="me@example.com",
        subject="Interview invitation",
        snippet="Interview invitation",
        plain="Your interview is scheduled.",
    )
    monkeypatch.setattr(cli.gmail_sync, "get_service", lambda store, account: fake_service(unknown))
    runner.invoke(cli.app, ["sync"])
    result = runner.invoke(cli.app, ["senders", "--unmatched", "--yaml"])
    assert result.exit_code == 0, result.output
    assert "user_senders.yaml" in result.output
    assert "version: 1" in result.output
    assert "from_pattern" in result.output


def test_company_employer_round_trip(runner: CliRunner, db) -> None:
    CompanyRepo(db).add(CompanyCreate(name="Acme", name_norm="acme"))
    db.commit()
    assert "no current employer" in runner.invoke(cli.app, ["company", "employer"]).output

    set_result = runner.invoke(cli.app, ["company", "employer", "--set", "Acme"])
    assert set_result.exit_code == 0
    assert "is the current employer" in set_result.output
    assert "Acme" in runner.invoke(cli.app, ["company", "employer"]).output

    unset = runner.invoke(cli.app, ["company", "employer", "--unset", "Acme"])
    assert unset.exit_code == 0
    assert "no longer" in unset.output


def test_company_employer_rejects_an_unknown_name(runner: CliRunner, db) -> None:
    result = runner.invoke(cli.app, ["company", "employer", "--set", "Nobody"])
    assert result.exit_code == 1
    assert "no company" in result.output


# ---------------------------------------------------------------- calendar commands


def test_calendar_sync_without_a_calendar_says_how_to_connect_one(
    runner: CliRunner, db: sqlite3.Connection
) -> None:
    result = runner.invoke(cli.app, ["calendar", "sync"])
    assert result.exit_code == 1
    assert "calendar connect" in result.output


def test_calendar_sync_reads_the_calendar_and_reports_what_it_placed(
    runner: CliRunner, db: sqlite3.Connection, seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    CalendarAccountRepo(db).add("me@example.com", token_ref="gcal-test")
    db.commit()
    service = make_service([make_event("e1", summary="Interview - Acme")])
    monkeypatch.setattr(cli.gcal_sync, "get_service", lambda store, account: service)

    result = runner.invoke(cli.app, ["calendar", "sync"])
    assert result.exit_code == 0, result.output
    assert "read 1" in result.output
    # Nothing was placed: no application exists, and the calendar may not create one.
    assert "matched 0" in result.output

    waiting = runner.invoke(cli.app, ["calendar", "unmatched"])
    assert waiting.exit_code == 0
    assert "Interview - Acme" in waiting.output
