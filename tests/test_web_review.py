"""The review routes: queue, count, and the HTTP semantics of the three verdicts."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobpilot.classify.rules import load_rules, rule_rows
from jobpilot.domain import (
    ApplicationCreate,
    Campaign,
    CampaignCreate,
    CampaignKind,
    CompanyCreate,
    Origin,
    Track,
)
from jobpilot.services import pipeline
from jobpilot.settings import Settings
from jobpilot.store.db import connect, run_migrations
from jobpilot.store.repo import (
    ApplicationRepo,
    CampaignRepo,
    CompanyRepo,
    EmailAccountRepo,
    EmailRepo,
    RuleRepo,
)
from jobpilot.web.app import create_app
from tests.fakes.mails import make_record

DEMOTED = frozenset({"japan:sonar_from"})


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


@pytest.fixture
def seeded(db: sqlite3.Connection, settings: Settings, tmp_path: Path) -> Campaign:
    campaign = CampaignRepo(db).add(
        CampaignCreate(name="Cycle A", kind=CampaignKind.NEWGRAD, region_pack="japan")
    )
    EmailAccountRepo(db).add("me@example.com", token_ref="acct-test")
    RuleRepo(db).sync(rule_rows(load_rules("japan", settings.rules_dir)))
    db.commit()
    return campaign


def add_application(db: sqlite3.Connection, campaign: Campaign, name: str) -> int:
    company = CompanyRepo(db).add(CompanyCreate(name=name, name_norm=name.casefold()))
    app = ApplicationRepo(db).add(
        ApplicationCreate(
            campaign_id=campaign.campaign_id,
            company_id=company.company_id,
            track=Track.NEWGRAD,
            origin=Origin.MANUAL,
        )
    )
    db.commit()
    return app.application_id


def queue_one(db: sqlite3.Connection, settings: Settings, campaign: Campaign, gmail_id="s1") -> int:
    """Put one low-confidence Japanese interview mail into the queue. Returns its msg_id."""
    rs = load_rules("japan", settings.rules_dir)
    record = make_record(
        gmail_id,
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="一次面接のご案内",
        body="日時: 9月20日 14:00",
        language="ja",
    )
    msg_id, _ = EmailRepo(db).upsert(record)
    message = EmailRepo(db).get(msg_id)
    assert message is not None
    pipeline.process_message(db, rs=rs, message=message, campaign=campaign, demoted=DEMOTED)
    db.commit()
    return msg_id


# ---------------------------------------------------------------------------- queue


def test_queue_is_empty_at_first(client: TestClient, seeded: Campaign) -> None:
    assert client.get("/api/review").json() == []
    assert client.get("/api/review/count").json() == {"count": 0}


def test_queue_returns_the_row_the_page_needs(
    client: TestClient, db: sqlite3.Connection, settings: Settings, seeded: Campaign
) -> None:
    add_application(db, seeded, "Acme")
    queue_one(db, settings, seeded)
    body = client.get("/api/review").json()
    assert len(body) == 1
    item = body[0]
    assert item["account_email"] == "me@example.com"
    assert item["from_domain"] == "snar.jp"
    assert item["category"] == "interview"
    assert item["confidence"] < 0.7
    assert item["subject"]
    assert item["received_at"]
    assert item["candidates"][0]["company"] == "Acme"
    assert client.get("/api/review/count").json()["count"] == 1


def test_queue_filters(
    client: TestClient, db: sqlite3.Connection, settings: Settings, seeded: Campaign
) -> None:
    add_application(db, seeded, "Acme")
    queue_one(db, settings, seeded)
    assert client.get("/api/review", params={"account_id": 999}).json() == []
    assert client.get("/api/review", params={"category": "result"}).json() == []
    assert client.get("/api/review", params={"category": "interview"}).json()


# ---------------------------------------------------------------------------- verdicts


def test_accept_returns_the_new_count(
    client: TestClient, db: sqlite3.Connection, settings: Settings, seeded: Campaign
) -> None:
    add_application(db, seeded, "Acme")
    msg_id = queue_one(db, settings, seeded)
    r = client.post(f"/api/review/{msg_id}", json={"verdict": "accept"})
    assert r.status_code == 200
    assert r.json() == {"count": 0}
    assert client.get("/api/review").json() == []


def test_correct_moves_the_message(
    client: TestClient, db: sqlite3.Connection, settings: Settings, seeded: Campaign
) -> None:
    add_application(db, seeded, "Acme")
    target = add_application(db, seeded, "Nimbus Labs")
    msg_id = queue_one(db, settings, seeded)
    r = client.post(f"/api/review/{msg_id}", json={"verdict": "correct", "application_id": target})
    assert r.status_code == 200
    detail = client.get(f"/api/applications/{target}").json()
    assert len(detail["events"]) == 1
    assert detail["events"][0]["user_confirmed"] is True
    assert detail["events"][0]["needs_review"] is False


def test_correct_can_send_the_right_reading_with_the_target(
    client: TestClient, db: sqlite3.Connection, settings: Settings, seeded: Campaign
) -> None:
    """The page's own use: the rules read the stage wrong and the user says what it was."""
    target = add_application(db, seeded, "Acme")
    msg_id = queue_one(db, settings, seeded)
    r = client.post(
        f"/api/review/{msg_id}",
        json={
            "verdict": "correct",
            "application_id": target,
            "category": "result",
            "outcome": "fail",
        },
    )
    assert r.status_code == 200
    detail = client.get(f"/api/applications/{target}").json()
    assert [e["event_type"] for e in detail["events"]] == ["rejection"]
    assert detail["status"] == "rejected"


def test_correcting_to_a_newsletter_needs_no_target(
    client: TestClient, db: sqlite3.Connection, settings: Settings, seeded: Campaign
) -> None:
    add_application(db, seeded, "Acme")
    msg_id = queue_one(db, settings, seeded)
    r = client.post(f"/api/review/{msg_id}", json={"verdict": "correct", "category": "other"})
    assert r.status_code == 200
    assert r.json() == {"count": 0}


def test_meta_lists_every_category_the_queue_may_be_corrected_to(client: TestClient) -> None:
    categories = client.get("/api/meta").json()["categories"]
    assert set(categories) == {"applied", "interview", "task", "result", "portal", "other"}
    assert len(categories) == len(set(categories))


def test_correct_without_a_target_is_422(
    client: TestClient, db: sqlite3.Connection, settings: Settings, seeded: Campaign
) -> None:
    add_application(db, seeded, "Acme")
    msg_id = queue_one(db, settings, seeded)
    r = client.post(f"/api/review/{msg_id}", json={"verdict": "correct"})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "target_required"


def test_ignore_clears_the_item(
    client: TestClient, db: sqlite3.Connection, settings: Settings, seeded: Campaign
) -> None:
    add_application(db, seeded, "Acme")
    msg_id = queue_one(db, settings, seeded)
    assert client.post(f"/api/review/{msg_id}", json={"verdict": "ignore"}).json() == {"count": 0}


def test_deciding_twice_is_409(
    client: TestClient, db: sqlite3.Connection, settings: Settings, seeded: Campaign
) -> None:
    add_application(db, seeded, "Acme")
    msg_id = queue_one(db, settings, seeded)
    assert client.post(f"/api/review/{msg_id}", json={"verdict": "ignore"}).status_code == 200
    again = client.post(f"/api/review/{msg_id}", json={"verdict": "accept"})
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "already_decided"


def test_an_unknown_message_is_404(client: TestClient, seeded: Campaign) -> None:
    r = client.post("/api/review/4242", json={"verdict": "ignore"})
    assert r.status_code == 404


def test_an_unknown_verdict_is_rejected(
    client: TestClient, db: sqlite3.Connection, settings: Settings, seeded: Campaign
) -> None:
    add_application(db, seeded, "Acme")
    msg_id = queue_one(db, settings, seeded)
    assert client.post(f"/api/review/{msg_id}", json={"verdict": "maybe"}).status_code == 422


# ---------------------------------------------------------------------------- dashboard wiring


def test_the_dashboard_count_matches_the_sidebar(
    client: TestClient, db: sqlite3.Connection, settings: Settings, seeded: Campaign
) -> None:
    add_application(db, seeded, "Acme")
    queue_one(db, settings, seeded)
    dashboard = client.get(f"/api/campaigns/{seeded.campaign_id}/dashboard").json()
    assert dashboard["needs_review"] == client.get("/api/review/count").json()["count"] == 1
    assert dashboard["sources"][0]["email"] == "me@example.com"
    recent = dashboard["recent_events"][0]
    assert recent["source"] == "gmail"
    assert recent["needs_review"] is True


def test_the_application_detail_quotes_the_mail(
    client: TestClient, db: sqlite3.Connection, settings: Settings, seeded: Campaign
) -> None:
    application_id = add_application(db, seeded, "Acme")
    queue_one(db, settings, seeded)
    detail = client.get(f"/api/applications/{application_id}").json()
    event = detail["events"][0]
    assert event["needs_review"] is True
    assert event["msg_id"] is not None
    assert event["email_subject"]
    assert detail["sources"] == ["gmail"]
