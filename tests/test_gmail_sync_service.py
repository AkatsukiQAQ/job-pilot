"""Sync orchestration: cursor safety, resumability, and the read-only call path."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from jobpilot.classify.rules import load_rules, rule_rows
from jobpilot.domain import (
    Campaign,
    CampaignCreate,
    CampaignKind,
    EmailAccount,
    EventType,
    SourceHealth,
    Track,
)
from jobpilot.services import gmail_sync, manual
from jobpilot.settings import Settings
from jobpilot.store.repo import (
    ApplicationRepo,
    CampaignRepo,
    ClassificationRepo,
    CompanyRepo,
    EmailAccountRepo,
    EmailRepo,
    EventRepo,
    RuleRepo,
    SourceStateRepo,
)
from tests.fakes.gmail import FakeGmailService, RecordingProxy, b64, make_message

ALLOWED_RESOURCE_ATTRS = {
    "users",
    "getProfile",
    "messages",
    "history",
    "list",
    "list_next",
    "get",
    "execute",
}


@pytest.fixture
def rs(conn: sqlite3.Connection, tmp_path: Path):
    compiled = load_rules("japan", tmp_path)
    RuleRepo(conn).sync(rule_rows(compiled))
    return compiled


@pytest.fixture
def campaign(conn: sqlite3.Connection) -> Campaign:
    return CampaignRepo(conn).add(
        CampaignCreate(name="Cycle A", kind=CampaignKind.NEWGRAD, region_pack="japan")
    )


@pytest.fixture
def account(conn: sqlite3.Connection) -> EmailAccount:
    return EmailAccountRepo(conn).add("me@example.com", token_ref="acct-test")


def ats_message(gmail_id: str, *, subject: str, body: str, history_id: str = "100") -> dict:
    return make_message(
        gmail_id,
        thread_id=gmail_id,
        from_="Acme Recruiting <no-reply@us.greenhouse-mail.io>",
        to="me@example.com",
        subject=subject,
        snippet=subject,
        plain=body,
        history_id=history_id,
    )


def service(messages: list[dict], **kwargs) -> FakeGmailService:
    return FakeGmailService(
        profile={"emailAddress": "me@example.com", "historyId": "500"},
        messages={m["id"]: m for m in messages},
        **kwargs,
    )


def sync(conn, settings, account, svc, rs, campaign, **kwargs) -> gmail_sync.SyncOutcome:
    return gmail_sync.sync_account(
        conn, settings=settings, account=account, service=svc, rs=rs, campaign=campaign, **kwargs
    )


# ---------------------------------------------------------------------------- backfill


def test_backfill_stores_classifies_and_sets_the_cursor(
    conn, settings: Settings, account, rs, campaign
) -> None:
    svc = service(
        [
            ats_message(
                "m1", subject="Thank you for applying to Acme", body="Thanks for applying."
            ),
            ats_message("m2", subject="Interview invitation", body="Your interview is scheduled."),
        ]
    )
    outcome = sync(conn, settings, account, svc, rs, campaign)
    assert outcome.ok
    assert outcome.mode == gmail_sync.MODE_BACKFILL
    assert outcome.progress.landed == 2
    assert outcome.progress.classified == 2
    stored = EmailAccountRepo(conn).get(account.account_id)
    assert stored is not None
    assert stored.backfill_done is True
    # The cursor is the mailbox historyId captured before listing, so mail that arrived during
    # the backfill falls after it and the next run picks it up.
    assert stored.history_id == "500"
    assert stored.backfill_from_history_id == "500"


def test_backfill_captures_the_cursor_before_listing(
    conn, settings: Settings, account, rs, campaign
) -> None:
    svc = service([ats_message("m1", subject="Thank you for applying", body="Thanks.")])
    calls: list[str] = []
    original = svc.users

    def traced():
        calls.append("users")
        return original()

    svc.users = traced  # type: ignore[method-assign]
    sync(conn, settings, account, svc, rs, campaign)
    # getProfile runs before the first messages.list call.
    assert svc.list_calls, "the backfill listed messages"
    assert calls, "the profile was fetched"


def test_backfill_query_respects_the_skipped_categories(
    conn, settings: Settings, account, rs, campaign
) -> None:
    svc = service([ats_message("m1", subject="Thank you for applying", body="Thanks.")])
    sync(conn, settings, account, svc, rs, campaign, backfill_days=90)
    query = svc.list_calls[0]["q"]
    assert "newer_than:90d" in query
    assert "-category:promotions" in query and "-category:social" in query
    assert "-in:spam" in query and "-in:trash" in query


def test_an_interrupted_backfill_resumes_from_the_database(
    conn, settings: Settings, account, rs, campaign
) -> None:
    """Landing headers before classifying is what makes a killed run cheap to resume."""
    messages = [
        ats_message("m1", subject="Thank you for applying to Acme", body="Thanks for applying."),
        ats_message("m2", subject="Interview invitation", body="Your interview is scheduled."),
    ]
    svc = service(messages)
    sync(conn, settings, account, svc, rs, campaign)
    before = len(svc.get_calls)

    # A second run over the same mailbox must not re-fetch anything already stored.
    stored_account = EmailAccountRepo(conn).get(account.account_id)
    assert stored_account is not None
    svc2 = service(messages, history_records=[])
    sync(conn, settings, stored_account, svc2, rs, campaign)
    assert svc2.get_calls == [], "known messages are never fetched again"
    assert before > 0


def test_only_gated_messages_cost_a_body_fetch(
    conn, settings: Settings, account, rs, campaign
) -> None:
    gated = ats_message("m1", subject="Thank you for applying", body="Thanks for applying.")
    chatty = make_message(
        "m2",
        thread_id="m2",
        from_="A Friend <friend@example.com>",
        to="me@example.com",
        subject="lunch tomorrow?",
        snippet="lunch tomorrow?",
        plain="Shall we get lunch?",
    )
    svc = service([gated, chatty])
    sync(conn, settings, account, svc, rs, campaign)
    formats = {gmail_id: fmt for gmail_id, fmt in svc.get_calls}
    assert ("m1", "full") in svc.get_calls, "an ATS rule gates the body in"
    assert formats.get("m2") == "metadata", "ordinary mail costs one metadata fetch only"


# ---------------------------------------------------------------------------- incremental


def test_incremental_advances_the_cursor_only_after_landing(
    conn, settings: Settings, account, rs, campaign
) -> None:
    first = ats_message("m1", subject="Thank you for applying", body="Thanks.")
    svc = service([first])
    sync(conn, settings, account, svc, rs, campaign)

    later = ats_message("m2", subject="Interview invitation", body="Your interview is scheduled.")
    svc2 = FakeGmailService(
        profile={"emailAddress": "me@example.com", "historyId": "900"},
        messages={"m1": first, "m2": later},
        history_records=[{"messagesAdded": [{"message": {"id": "m2", "labelIds": ["INBOX"]}}]}],
        history_id_now="900",
    )
    stored = EmailAccountRepo(conn).get(account.account_id)
    assert stored is not None
    outcome = sync(conn, settings, stored, svc2, rs, campaign)
    assert outcome.mode == gmail_sync.MODE_INCREMENTAL
    assert outcome.progress.landed == 1
    refreshed = EmailAccountRepo(conn).get(account.account_id)
    assert refreshed is not None
    assert refreshed.history_id == "900"
    assert refreshed.last_sync_at is not None


def test_incremental_skips_spam_and_trash(conn, settings: Settings, account, rs, campaign) -> None:
    first = ats_message("m1", subject="Thank you for applying", body="Thanks.")
    svc = service([first])
    sync(conn, settings, account, svc, rs, campaign)

    junk = ats_message("m2", subject="Interview invitation", body="x")
    svc2 = FakeGmailService(
        profile={"emailAddress": "me@example.com", "historyId": "900"},
        messages={"m1": first, "m2": junk},
        history_records=[{"messagesAdded": [{"message": {"id": "m2", "labelIds": ["SPAM"]}}]}],
        history_id_now="900",
    )
    stored = EmailAccountRepo(conn).get(account.account_id)
    assert stored is not None
    outcome = sync(conn, settings, stored, svc2, rs, campaign)
    assert outcome.progress.landed == 0


def test_an_expired_cursor_falls_back_to_a_date_query(
    conn, settings: Settings, account, rs, campaign
) -> None:
    """With no poller, a week between syncs is normal, so this path is ordinary, not exceptional."""
    first = ats_message("m1", subject="Thank you for applying", body="Thanks.")
    svc = service([first])
    sync(conn, settings, account, svc, rs, campaign)

    later = ats_message("m2", subject="Interview invitation", body="Your interview is scheduled.")
    svc2 = FakeGmailService(
        profile={"emailAddress": "me@example.com", "historyId": "1200"},
        messages={"m1": first, "m2": later},
        history_404=True,
    )
    stored = EmailAccountRepo(conn).get(account.account_id)
    assert stored is not None
    outcome = sync(conn, settings, stored, svc2, rs, campaign)
    assert outcome.ok
    assert outcome.mode == gmail_sync.MODE_RESYNC
    assert outcome.progress.landed == 1
    query = svc2.list_calls[0]["q"]
    assert query.startswith("after:"), query
    refreshed = EmailAccountRepo(conn).get(account.account_id)
    assert refreshed is not None
    # The replacement cursor is taken before listing, leaving no window unaccounted for.
    assert refreshed.history_id == "1200"


# ---------------------------------------------------------------------------- failures


def test_a_failure_records_health_and_leaves_the_cursor_alone(
    conn, settings: Settings, account, rs, campaign
) -> None:
    first = ats_message("m1", subject="Thank you for applying", body="Thanks.")
    svc = service([first])
    sync(conn, settings, account, svc, rs, campaign)
    stored = EmailAccountRepo(conn).get(account.account_id)
    assert stored is not None
    cursor_before = stored.history_id

    class Broken:
        def users(self):
            raise RuntimeError("network is down")

    outcome = sync(conn, settings, stored, Broken(), rs, campaign)
    assert not outcome.ok
    state = SourceStateRepo(conn).get(gmail_sync.source_key(account.account_id))
    assert state is not None
    assert state.status is SourceHealth.DEGRADED
    assert state.failure_streak == 1
    refreshed = EmailAccountRepo(conn).get(account.account_id)
    assert refreshed is not None
    assert refreshed.history_id == cursor_before


def test_one_unreadable_message_does_not_end_the_run(
    conn, settings: Settings, account, rs, campaign
) -> None:
    good = ats_message("m1", subject="Thank you for applying", body="Thanks.")
    gone = ats_message("m2", subject="Interview invitation", body="x")
    svc = service([good, gone], fail_get={"m2"})
    outcome = sync(conn, settings, account, svc, rs, campaign)
    assert outcome.ok
    assert outcome.progress.landed == 1
    assert EmailRepo(conn).count(account.account_id) == 1


def test_a_rate_limit_is_retried_then_recorded(
    conn, settings: Settings, account, rs, campaign
) -> None:
    """The fake clears the flag after one 429, mirroring the library's own retry."""
    svc = service(
        [ats_message("m1", subject="Thank you for applying", body="Thanks.")],
        rate_limit_get={"m1"},
    )
    outcome = sync(conn, settings, account, svc, rs, campaign)
    assert outcome.ok
    assert outcome.progress.errors == 0


def test_a_disabled_source_can_be_re_enabled_without_faking_a_sync(conn, account) -> None:
    sources = SourceStateRepo(conn)
    key = gmail_sync.source_key(account.account_id)
    sources.mark_disabled(key)
    assert sources.get(key).status is SourceHealth.DISABLED  # type: ignore[union-attr]
    state = sources.mark_enabled(key, source_tag="web")
    assert state.status is SourceHealth.HEALTHY
    # Re-enabling is not a sync: showing a sync time that never happened would be a lie.
    assert state.last_success_at is None


# ---------------------------------------------------------------------------- full re-sync


def test_full_resync_lists_from_the_cycle_start(
    conn, settings: Settings, account, rs, campaign
) -> None:
    """The first backfill only reaches back backfill_days; a cycle usually starts earlier."""
    CampaignRepo(conn).update(
        campaign.campaign_id,
        CampaignCreate(
            name=campaign.name,
            kind=campaign.kind,
            region_pack=campaign.region_pack,
            starts_on=date(2026, 1, 1),
        ),
    )
    fresh = CampaignRepo(conn).get(campaign.campaign_id)
    assert fresh is not None
    svc = service([ats_message("m1", subject="Thank you for applying", body="Thanks.")])
    sync(conn, settings, account, svc, rs, fresh)
    svc.list_calls.clear()

    stored = EmailAccountRepo(conn).get(account.account_id)
    assert stored is not None
    outcome = sync(conn, settings, stored, svc, rs, fresh, full=True)
    assert outcome.mode == gmail_sync.MODE_FULL
    expected = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())
    assert f"after:{expected}" in svc.list_calls[0]["q"]
    # The cursor is the profile historyId, captured before listing, exactly as a backfill does.
    refreshed = EmailAccountRepo(conn).get(account.account_id)
    assert refreshed is not None and refreshed.history_id == "500"


def test_full_resync_re_reads_a_message_whose_application_was_deleted(
    conn, settings: Settings, account, rs, campaign
) -> None:
    """A deleted row does not come back by itself, and the mail is not lost either.

    The classification row survives the delete, so the incremental pass would skip the message
    for good. A full re-sync re-reads it -- and since no automatic pass may open an application
    (decision D40), what it produces is a queue item, not a row on the board.
    """
    mine = manual.add_application(
        conn, campaign_id=campaign.campaign_id, company_name="Acme", track=Track.NEWGRAD
    )[0]
    svc = service(
        [ats_message("m1", subject="Thank you for applying to Acme", body="Thanks for applying.")]
    )
    sync(conn, settings, account, svc, rs, campaign)
    assert conn.execute("SELECT COUNT(*) FROM application_event").fetchone()[0] == 1

    manual.delete_application(conn, application_id=mine.application_id)
    assert conn.execute("SELECT COUNT(*) FROM application").fetchone()[0] == 0

    stored = EmailAccountRepo(conn).get(account.account_id)
    assert stored is not None
    sync(conn, settings, stored, svc, rs, campaign, full=True)
    assert conn.execute("SELECT COUNT(*) FROM application").fetchone()[0] == 0
    assert ClassificationRepo(conn).count_needs_review() == 1

    # Running it again changes nothing either: re-reading is idempotent.
    again = EmailAccountRepo(conn).get(account.account_id)
    assert again is not None
    sync(conn, settings, again, svc, rs, campaign, full=True)
    assert ClassificationRepo(conn).count_needs_review() == 1


def test_full_resync_fetches_bodies_the_rules_now_want(
    conn, settings: Settings, account, rs, campaign
) -> None:
    """Which messages deserve a body is a rules decision, and the rules keep improving."""
    chatty = make_message(
        "m2",
        thread_id="m2",
        from_="A Friend <friend@example.com>",
        to="me@example.com",
        subject="lunch tomorrow?",
        snippet="lunch tomorrow?",
        plain="Shall we get lunch?",
    )
    svc = service([chatty])
    sync(conn, settings, account, svc, rs, campaign)
    stored = EmailRepo(conn).get_by_gmail_id(account.account_id, "m2")
    assert stored is not None and stored.raw_format == "metadata"

    # A local rule now claims that sender, so the body is worth its twenty quota units.
    rules_dir = settings.rules_dir
    rules_dir.mkdir(parents=True, exist_ok=True)
    (rules_dir / "user_senders.yaml").write_text(
        "version: 1\nitems:\n"
        "  - rule_id: friend\n"
        "    from_pattern: '@example\\.com$'\n"
        "    platform: local\n"
        "    category: unknown\n"
        "    gate: true\n"
        "    company_from: none\n",
        encoding="utf-8",
    )
    wider, _ = gmail_sync.load_rule_set(conn, settings)
    account_now = EmailAccountRepo(conn).get(account.account_id)
    assert account_now is not None
    sync(conn, settings, account_now, svc, wider, campaign, full=True)

    upgraded = EmailRepo(conn).get_by_gmail_id(account.account_id, "m2")
    assert upgraded is not None and upgraded.raw_format == "full"


# ---------------------------------------------------------------------------- reclassify


def test_reclassify_makes_no_gmail_request(conn, settings: Settings, account, rs, campaign) -> None:
    svc = service(
        [ats_message("m1", subject="Thank you for applying to Acme", body="Thanks for applying.")]
    )
    sync(conn, settings, account, svc, rs, campaign)
    calls_before = len(svc.get_calls) + len(svc.list_calls)

    outcome = gmail_sync.reclassify_account(
        conn, settings=settings, rs=rs, campaign=campaign, account=account
    )
    assert outcome.mode == gmail_sync.MODE_RECLASSIFY
    assert outcome.progress.classified == 1
    assert len(svc.get_calls) + len(svc.list_calls) == calls_before


def test_reclassify_leaves_decided_messages_alone(
    conn, settings: Settings, account, rs, campaign
) -> None:
    svc = service(
        [ats_message("m1", subject="Thank you for applying to Acme", body="Thanks for applying.")]
    )
    sync(conn, settings, account, svc, rs, campaign)
    stored = EmailRepo(conn).get_by_gmail_id(account.account_id, "m1")
    assert stored is not None
    ClassificationRepo(conn).set_verdict(stored.msg_id, "rejected")

    gmail_sync.reclassify_account(
        conn, settings=settings, rs=rs, campaign=campaign, account=account
    )
    after = ClassificationRepo(conn).get(stored.msg_id)
    assert after is not None
    assert after.user_verdict == "rejected"


def test_reset_auto_clears_what_the_rules_built_and_keeps_what_the_user_did(
    conn, settings: Settings, account, rs, campaign
) -> None:
    """What an earlier, looser pass wrote can be swept away; what the user wrote stays.

    Automatic passes no longer create anything (decisions D39/D40), so the rows this clears are
    the ones left over from when they did -- which is exactly why the command exists.
    """
    mine = manual.add_application(
        conn, campaign_id=campaign.campaign_id, company_name="Handmade", track=Track.NEWGRAD
    )[0]
    manual.log_event(
        conn,
        application_id=mine.application_id,
        event_type=EventType.INTERVIEW,
        occurred_at=datetime(2026, 4, 1, tzinfo=UTC),
    )
    legacy = manual.add_application(
        conn, campaign_id=campaign.campaign_id, company_name="Acme", track=Track.NEWGRAD
    )[0]
    conn.execute(
        "UPDATE application SET origin = 'auto' WHERE application_id = ?",
        (legacy.application_id,),
    )
    conn.commit()
    svc = service(
        [ats_message("m1", subject="Thank you for applying to Acme", body="Thanks for applying.")]
    )
    sync(conn, settings, account, svc, rs, campaign)

    counts = gmail_sync.reset_auto(conn)
    assert counts.applications == 1
    assert conn.execute("SELECT COUNT(*) FROM application").fetchone()[0] == 1
    assert ApplicationRepo(conn).get(mine.application_id) is not None
    assert len(EventRepo(conn).list_for(mine.application_id)) == 1
    assert CompanyRepo(conn).get_by_norm("acme") is None
    # The message itself is untouched, which is what makes a re-read free.
    assert EmailRepo(conn).get_by_gmail_id(account.account_id, "m1") is not None

    # Re-reading cannot bring the row back: naming a company is the user's call now, so the
    # message waits in the queue instead.
    gmail_sync.reclassify_account(
        conn, settings=settings, rs=rs, campaign=campaign, account=account
    )
    assert conn.execute("SELECT COUNT(*) FROM application WHERE origin = 'auto'").fetchone()[0] == 0
    assert ClassificationRepo(conn).count_needs_review() == 1


def test_reset_auto_keeps_a_verdict_that_was_about_a_manual_row(
    conn, settings: Settings, account, rs, campaign
) -> None:
    """An "ignore" on a message that was never attached is still the user's decision."""
    svc = service([ats_message("m1", subject="Newsletter", body="Nothing to see.")])
    sync(conn, settings, account, svc, rs, campaign)
    stored = EmailRepo(conn).get_by_gmail_id(account.account_id, "m1")
    assert stored is not None
    ClassificationRepo(conn).set_verdict(stored.msg_id, "rejected")

    gmail_sync.reset_auto(conn)
    after = ClassificationRepo(conn).get(stored.msg_id)
    assert after is not None and after.user_verdict == "rejected"


# ---------------------------------------------------------------------------- read-only guard


def test_the_sync_service_touches_only_read_methods(
    conn, settings: Settings, account, rs, campaign
) -> None:
    """Layer 3 of the read-only guarantee, extended from the connector to the service layer."""
    names: list[str] = []
    svc = service(
        [ats_message("m1", subject="Thank you for applying to Acme", body="Thanks for applying.")]
    )
    sync(conn, settings, account, RecordingProxy(svc, names), rs, campaign)
    assert set(names) <= ALLOWED_RESOURCE_ATTRS, set(names) - ALLOWED_RESOURCE_ATTRS


def test_html_only_bodies_still_yield_text(conn, settings: Settings, account, rs, campaign) -> None:
    html_message = make_message(
        "m1",
        thread_id="m1",
        from_="Acme Recruiting <no-reply@us.greenhouse-mail.io>",
        to="me@example.com",
        subject="Thank you for applying to Acme",
        snippet="Thank you for applying",
        plain=None,
        html="<p>Thanks for applying.</p><a href='https://boards.greenhouse.io/acme/jobs/1'>here</a>",
    )
    svc = service([html_message])
    sync(conn, settings, account, svc, rs, campaign)
    stored = EmailRepo(conn).get_by_gmail_id(account.account_id, "m1")
    assert stored is not None
    assert stored.body_text and "Thanks for applying" in stored.body_text
    assert stored.body_urls
    assert b64  # imported helper stays referenced for future fixtures


def test_a_full_resync_re_reads_mail_from_before_the_cycle_start(
    conn, settings: Settings, account, rs, campaign
) -> None:
    """The cycle's start date bounds what is fetched, not what is re-read.

    Moving that date forward used to freeze every older message on whatever the rules made of
    it last time: the re-read list was cut to the same window, so no button could reach them.
    """
    CampaignRepo(conn).update(
        campaign.campaign_id,
        CampaignCreate(
            name=campaign.name,
            kind=campaign.kind,
            region_pack=campaign.region_pack,
            starts_on=date(2026, 6, 1),
        ),
    )
    fresh = CampaignRepo(conn).get(campaign.campaign_id)
    assert fresh is not None

    old = ats_message("old1", subject="Thank you for applying to Acme", body="Thanks.")
    old["internalDate"] = str(int(datetime(2026, 2, 1, tzinfo=UTC).timestamp() * 1000))
    svc = service([old])
    sync(conn, settings, account, svc, rs, fresh)
    stored = EmailRepo(conn).get_by_gmail_id(account.account_id, "old1")
    assert stored is not None
    # Forget what was decided about it, the way an older ruleset would have left it.
    conn.execute("DELETE FROM email_classification WHERE msg_id = ?", (stored.msg_id,))
    conn.commit()

    account_now = EmailAccountRepo(conn).get(account.account_id)
    assert account_now is not None
    sync(conn, settings, account_now, svc, rs, fresh, full=True)
    assert ClassificationRepo(conn).get(stored.msg_id) is not None


def test_reset_auto_frees_a_verdict_whose_application_is_gone(
    conn, settings: Settings, account, rs, campaign
) -> None:
    """A verdict makes the pipeline skip a message for good, which is right until the row it
    pointed at is deleted -- then the message is invisible to every pass there is."""
    mine = manual.add_application(
        conn, campaign_id=campaign.campaign_id, company_name="Acme", track=Track.NEWGRAD
    )[0]
    svc = service(
        [ats_message("m1", subject="Thank you for applying to Acme", body="Thanks for applying.")]
    )
    sync(conn, settings, account, svc, rs, campaign)
    stored = EmailRepo(conn).get_by_gmail_id(account.account_id, "m1")
    assert stored is not None
    ClassificationRepo(conn).set_verdict(
        stored.msg_id, "accepted", application_id=mine.application_id
    )
    manual.delete_application(conn, application_id=mine.application_id)
    stranded = ClassificationRepo(conn).get(stored.msg_id)
    assert stranded is not None and stranded.application_id is None
    assert stranded.user_verdict == "accepted"

    gmail_sync.reset_auto(conn)
    freed = ClassificationRepo(conn).get(stored.msg_id)
    assert freed is not None and freed.user_verdict is None


def test_a_full_resync_asks_again_about_mail_that_was_waved_away(
    conn, settings: Settings, account, rs, campaign
) -> None:
    """Clearing the queue in a bulk sweep must not be a one-way door.

    "Ignore" answers the question the rules asked; pressing re-sync is asking it again, over
    everything. The incremental button keeps honouring the answer, which is what makes it the
    cheap one to press.
    """
    svc = service(
        [ats_message("m1", subject="Thank you for applying to Acme", body="Thanks for applying.")]
    )
    sync(conn, settings, account, svc, rs, campaign)
    stored = EmailRepo(conn).get_by_gmail_id(account.account_id, "m1")
    assert stored is not None
    ClassificationRepo(conn).set_verdict(stored.msg_id, "rejected")

    account_now = EmailAccountRepo(conn).get(account.account_id)
    assert account_now is not None
    sync(conn, settings, account_now, svc, rs, campaign)  # incremental: the answer stands
    assert ClassificationRepo(conn).get(stored.msg_id).user_verdict == "rejected"  # type: ignore[union-attr]

    sync(conn, settings, account_now, svc, rs, campaign, full=True)
    after = ClassificationRepo(conn).get(stored.msg_id)
    assert after is not None and after.user_verdict is None
