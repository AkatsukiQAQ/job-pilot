"""The three verdicts, what each writes, and what it teaches the resolver."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from jobpilot.classify.rules import load_rules, rule_rows
from jobpilot.domain import (
    DEFAULT_REVIEW_THRESHOLD,
    AliasKind,
    ApplicationCreate,
    ApplicationStatus,
    Campaign,
    CampaignCreate,
    CampaignKind,
    CompanyCreate,
    EmailCategory,
    EventType,
    Origin,
    Outcome,
    Track,
)
from jobpilot.services import manual, pipeline, resolve, review
from jobpilot.store.repo import (
    ApplicationRepo,
    CampaignRepo,
    ClassificationRepo,
    CompanyRepo,
    EmailAccountRepo,
    EmailRepo,
    EventRepo,
    RuleRepo,
)
from tests.fakes.mails import make_record

THRESHOLD = DEFAULT_REVIEW_THRESHOLD


@pytest.fixture(autouse=True)
def account(conn: sqlite3.Connection):
    return EmailAccountRepo(conn).add("me@example.com", token_ref="acct-test")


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


def ingest(conn, rs, campaign, record, **kwargs) -> pipeline.ProcessResult:
    msg_id, _ = EmailRepo(conn).upsert(record)
    message = EmailRepo(conn).get(msg_id)
    assert message is not None
    return pipeline.process_message(
        conn, rs=rs, message=message, campaign=campaign, own_addresses=frozenset(), **kwargs
    )


def pending_mail(gmail_id: str = "p1", **kwargs):
    """A message whose sender rule is unverified, so it lands in the queue."""
    return make_record(
        gmail_id,
        from_addr="jobs-noreply@linkedin.com",
        from_name="LinkedIn",
        subject="Your application was sent to Acme",
        body="Your application was sent to Acme.",
        **kwargs,
    )


def sonar_mail(gmail_id: str = "s1", **kwargs):
    return make_record(
        gmail_id,
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="一次面接のご案内",
        body="日時: 9月20日 14:00",
        language="ja",
        **kwargs,
    )


def pending_on_existing(conn, rs, campaign, gmail_id: str = "s1", **kwargs):
    """An application that already exists, plus a low-confidence mail attached to it.

    A demoted rule cannot create an application (decision D23 needs confidence above the
    threshold), so the pending-event case only arises once the company is already on the board.
    """
    seed_application(conn, campaign, "Acme")
    return ingest(
        conn,
        rs,
        campaign,
        sonar_mail(gmail_id, **kwargs),
        demoted=frozenset({"japan:sonar_from"}),
    )


def seed_application(conn, campaign, name: str = "Acme", role: str | None = None) -> int:
    company = CompanyRepo(conn).add(CompanyCreate(name=name, name_norm=name.casefold()))
    app = ApplicationRepo(conn).add(
        ApplicationCreate(
            campaign_id=campaign.campaign_id,
            company_id=company.company_id,
            track=Track.NEWGRAD,
            role=role,
            role_norm=(role or "").casefold(),
            origin=Origin.MANUAL,
        )
    )
    return app.application_id


def audit_rows(conn, action: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM audit_log WHERE action = ?", (action,)).fetchall()


# ---------------------------------------------------------------------------- queue


def test_queue_lists_undecided_items_with_candidates(conn, rs, campaign) -> None:
    seed_application(conn, campaign, "Acme", "Machine Learning Engineer")
    ingest(conn, rs, campaign, sonar_mail(), demoted=frozenset({"japan:sonar_from"}))
    items = review.list_queue(conn, rs=rs, campaign=campaign)
    assert len(items) == 1
    item = items[0]
    assert item.subject
    assert item.from_domain == "snar.jp"
    assert item.confidence < THRESHOLD
    assert item.candidates, "the application this mail already attached to is offered first"
    assert item.candidates[0].company == "Acme"


def test_queue_filters_by_account_and_category(conn, rs, campaign) -> None:
    ingest(conn, rs, campaign, sonar_mail(), demoted=frozenset({"japan:sonar_from"}))
    assert review.list_queue(conn, rs=rs, campaign=campaign, account_id=999) == []
    assert review.list_queue(conn, rs=rs, campaign=campaign, category="result") == []
    assert review.list_queue(conn, rs=rs, campaign=campaign, category="interview")


def test_count_matches_the_queue(conn, rs, campaign) -> None:
    ingest(conn, rs, campaign, sonar_mail("s1"), demoted=frozenset({"japan:sonar_from"}))
    ingest(conn, rs, campaign, pending_mail("p1"))
    assert review.count_pending(conn) == len(review.list_queue(conn, rs=rs, campaign=campaign))


# ---------------------------------------------------------------------------- accept


def test_accept_releases_the_event_to_the_status_engine(conn, rs, campaign) -> None:
    result = pending_on_existing(conn, rs, campaign)
    assert result.application_id is not None
    before = ApplicationRepo(conn).get(result.application_id)
    assert before is not None
    assert before.auto_status is ApplicationStatus.UNRECORDED

    review.accept(conn, result.msg_id, rs=rs, campaign=campaign, review_threshold=THRESHOLD)
    after = ApplicationRepo(conn).get(result.application_id)
    assert after is not None
    assert after.auto_status is ApplicationStatus.INTERVIEWING
    assert after.last_event_at is not None
    stored = ClassificationRepo(conn).get(result.msg_id)
    assert stored is not None
    assert stored.user_verdict == "accepted"
    assert stored.needs_review is False


def test_accept_creates_the_rows_when_nothing_was_written(conn, rs, campaign) -> None:
    """A named but unknown company writes nothing until a human says yes, then everything."""
    result = ingest(conn, rs, campaign, sonar_mail(), demoted=frozenset({"japan:sonar_from"}))
    assert result.application_id is None
    assert conn.execute("SELECT COUNT(*) FROM application").fetchone()[0] == 0

    review.accept(conn, result.msg_id, rs=rs, campaign=campaign, review_threshold=THRESHOLD)
    stored = ClassificationRepo(conn).get(result.msg_id)
    assert stored is not None
    assert stored.application_id is not None
    app = ApplicationRepo(conn).get(stored.application_id)
    assert app is not None
    assert app.origin is Origin.AUTO
    events = EventRepo(conn).list_for(app.application_id)
    assert len(events) == 1
    assert events[0].user_confirmed is True


def test_accept_needs_a_company_to_accept_into(conn, rs, campaign) -> None:
    """A relay mail that names no company cannot be accepted as-is.

    The review page offers "new application" for exactly this case, which goes through the
    correction path with a company name the user types.
    """
    result = ingest(conn, rs, campaign, pending_mail())
    assert result.application_id is None
    with pytest.raises(review.TargetRequired):
        review.accept(conn, result.msg_id, rs=rs, campaign=campaign, review_threshold=THRESHOLD)


def test_accept_teaches_the_resolver(conn, rs, campaign) -> None:
    result = pending_on_existing(conn, rs, campaign)
    review.accept(conn, result.msg_id, rs=rs, campaign=campaign, review_threshold=THRESHOLD)
    # The tenant slug is now an alias, so the next mail from the same tenant resolves at once.
    found = resolve.resolve_company(conn, rs=rs, slug="sonar/acme")
    assert found.company is not None


def test_accept_credits_the_rule(conn, rs, campaign) -> None:
    result = pending_on_existing(conn, rs, campaign)
    review.accept(conn, result.msg_id, rs=rs, campaign=campaign, review_threshold=THRESHOLD)
    stats = {r["rule_id"]: r for r in RuleRepo(conn).stats()}
    stored = ClassificationRepo(conn).get(result.msg_id)
    assert stored is not None and stored.rule_id
    assert int(stats[stored.rule_id]["n_confirmed"] or 0) == 1


# ---------------------------------------------------------------------------- correct


def test_correct_moves_the_event_and_audits_the_deletion(conn, rs, campaign) -> None:
    wrong = pending_on_existing(conn, rs, campaign)
    assert wrong.application_id is not None and wrong.event_id is not None
    target = seed_application(conn, campaign, "Nimbus Labs")

    review.correct(
        conn,
        wrong.msg_id,
        rs=rs,
        campaign=campaign,
        review_threshold=THRESHOLD,
        application_id=target,
    )
    # The misattributed event is gone from the wrong application. Asserting on the id would be
    # wrong: SQLite recycles the rowid of a deleted row, so the replacement can reuse it.
    assert EventRepo(conn).list_for(wrong.application_id) == []
    # ... and the audit row still carries the whole deleted row (decision D38).
    deleted = audit_rows(conn, "application_event.delete")
    assert len(deleted) == 1
    assert deleted[0]["before_json"] is not None

    moved = EventRepo(conn).list_for(target)
    assert len(moved) == 1
    assert moved[0].user_confirmed is True
    stored = ClassificationRepo(conn).get(wrong.msg_id)
    assert stored is not None
    assert stored.user_verdict == "corrected"
    assert stored.application_id == target


def test_correct_recomputes_both_sides(conn, rs, campaign) -> None:
    wrong = pending_on_existing(conn, rs, campaign)
    assert wrong.application_id is not None
    target = seed_application(conn, campaign, "Nimbus Labs")
    review.correct(
        conn,
        wrong.msg_id,
        rs=rs,
        campaign=campaign,
        review_threshold=THRESHOLD,
        application_id=target,
    )
    source = ApplicationRepo(conn).get(wrong.application_id)
    moved_to = ApplicationRepo(conn).get(target)
    assert source is not None and moved_to is not None
    assert source.auto_status is ApplicationStatus.UNRECORDED
    assert source.last_event_at is None
    assert moved_to.auto_status is ApplicationStatus.INTERVIEWING


def test_correct_can_create_the_target(conn, rs, campaign) -> None:
    wrong = pending_on_existing(conn, rs, campaign)
    review.correct(
        conn,
        wrong.msg_id,
        rs=rs,
        campaign=campaign,
        review_threshold=THRESHOLD,
        company_name="Northwind Systems",
        track=Track.MIDCAREER,
    )
    stored = ClassificationRepo(conn).get(wrong.msg_id)
    assert stored is not None and stored.application_id is not None
    created = ApplicationRepo(conn).get(stored.application_id)
    assert created is not None
    assert created.track is Track.MIDCAREER
    company = CompanyRepo(conn).get(created.company_id)
    assert company is not None and company.name == "Northwind Systems"


def test_correct_without_a_target_is_refused(conn, rs, campaign) -> None:
    wrong = ingest(conn, rs, campaign, pending_mail())
    with pytest.raises(review.TargetRequired):
        review.correct(conn, wrong.msg_id, rs=rs, campaign=campaign, review_threshold=THRESHOLD)


def test_correct_counts_against_the_rule(conn, rs, campaign) -> None:
    wrong = pending_on_existing(conn, rs, campaign)
    target = seed_application(conn, campaign, "Nimbus Labs")
    review.correct(
        conn,
        wrong.msg_id,
        rs=rs,
        campaign=campaign,
        review_threshold=THRESHOLD,
        application_id=target,
    )
    stored = ClassificationRepo(conn).get(wrong.msg_id)
    assert stored is not None and stored.rule_id
    stats = {r["rule_id"]: r for r in RuleRepo(conn).stats()}
    assert int(stats[stored.rule_id]["n_rejected"] or 0) == 1


def test_correct_can_replace_the_reading_itself(conn, rs, campaign) -> None:
    """The rules called it a scheduling mail; it is a rejection. That is the common correction."""
    wrong = pending_on_existing(conn, rs, campaign)
    assert wrong.application_id is not None
    review.correct(
        conn,
        wrong.msg_id,
        rs=rs,
        campaign=campaign,
        review_threshold=THRESHOLD,
        application_id=wrong.application_id,
        category=EmailCategory.RESULT,
        outcome=Outcome.FAIL,
    )
    events = EventRepo(conn).list_for(wrong.application_id)
    assert [e.event_type for e in events] == [EventType.REJECTION]
    stored = ClassificationRepo(conn).get(wrong.msg_id)
    assert stored is not None
    # Stored, not just applied: the queue, the search and every later re-read show this row.
    assert stored.category == EmailCategory.RESULT
    assert stored.event_type is EventType.REJECTION
    application = ApplicationRepo(conn).get(wrong.application_id)
    assert application is not None and application.auto_status is ApplicationStatus.REJECTED


def test_correct_changes_the_reading_and_the_target_at_once(conn, rs, campaign) -> None:
    wrong = pending_on_existing(conn, rs, campaign)
    assert wrong.application_id is not None
    target = seed_application(conn, campaign, "Nimbus Labs")
    review.correct(
        conn,
        wrong.msg_id,
        rs=rs,
        campaign=campaign,
        review_threshold=THRESHOLD,
        application_id=target,
        category=EmailCategory.RESULT,
        outcome=Outcome.OFFER,
    )
    assert EventRepo(conn).list_for(wrong.application_id) == []
    moved = EventRepo(conn).list_for(target)
    assert [e.event_type for e in moved] == [EventType.OFFER]
    application = ApplicationRepo(conn).get(target)
    assert application is not None and application.auto_status is ApplicationStatus.OFFER


def test_correcting_to_a_category_with_no_process_needs_no_target(conn, rs, campaign) -> None:
    """ "This is a newsletter" is an answer. Unlike ignore, it is recorded as one."""
    wrong = pending_on_existing(conn, rs, campaign)
    assert wrong.application_id is not None
    review.correct(
        conn,
        wrong.msg_id,
        rs=rs,
        campaign=campaign,
        review_threshold=THRESHOLD,
        category=EmailCategory.OTHER,
    )
    assert EventRepo(conn).list_for(wrong.application_id) == []
    stored = ClassificationRepo(conn).get(wrong.msg_id)
    assert stored is not None
    assert stored.category == EmailCategory.OTHER
    assert stored.user_verdict == "corrected"
    assert stored.application_id is None
    assert stored.is_job_related is False
    assert review.count_pending(conn) == 0


# ---------------------------------------------------------------------------- ignore


def test_ignore_drops_the_event_and_the_queue_entry(conn, rs, campaign) -> None:
    result = pending_on_existing(conn, rs, campaign)
    assert result.event_id is not None
    before = review.count_pending(conn)

    review.ignore(conn, result.msg_id, review_threshold=THRESHOLD)
    assert EventRepo(conn).get(result.event_id) is None
    assert review.count_pending(conn) == before - 1
    stored = ClassificationRepo(conn).get(result.msg_id)
    assert stored is not None
    assert stored.user_verdict == "rejected"
    assert stored.application_id is None


def test_ignore_affects_only_this_message(conn, rs, campaign) -> None:
    """Ignoring is a verdict on one mail, not a filter on its sender."""
    first = pending_on_existing(conn, rs, campaign, "s1")
    second = ingest(
        conn,
        rs,
        campaign,
        sonar_mail("s2", thread_id="other", day=1),
        demoted=frozenset({"japan:sonar_from"}),
    )
    review.ignore(conn, first.msg_id, review_threshold=THRESHOLD)
    still_there = ClassificationRepo(conn).get(second.msg_id)
    assert still_there is not None
    assert still_there.user_verdict is None
    assert still_there.needs_review is True


# ---------------------------------------------------------------------------- guards


def test_a_decided_message_cannot_be_decided_twice(conn, rs, campaign) -> None:
    result = pending_on_existing(conn, rs, campaign)
    review.accept(conn, result.msg_id, rs=rs, campaign=campaign, review_threshold=THRESHOLD)
    with pytest.raises(review.AlreadyDecided):
        review.ignore(conn, result.msg_id, review_threshold=THRESHOLD)


def test_an_unknown_message_is_missing(conn, rs, campaign) -> None:
    with pytest.raises(review.ReviewItemMissing):
        review.ignore(conn, 4242, review_threshold=THRESHOLD)


def test_a_verdict_survives_reclassification(conn, rs, campaign) -> None:
    result = pending_on_existing(conn, rs, campaign)
    review.accept(conn, result.msg_id, rs=rs, campaign=campaign, review_threshold=THRESHOLD)
    message = EmailRepo(conn).get(result.msg_id)
    assert message is not None
    again = pipeline.process_message(conn, rs=rs, message=message, campaign=campaign)
    assert again.skipped is True
    stored = ClassificationRepo(conn).get(result.msg_id)
    assert stored is not None
    assert stored.user_verdict == "accepted"


def test_one_verdict_settles_the_rest_of_that_company(conn, rs, campaign) -> None:
    """The expensive click is naming the company; its other mail should follow for free.

    A mailbox holds a dozen messages per employer, so asking once per message would make the
    queue a transcription job. The alias the verdict just learned is enough for the siblings to
    resolve themselves, which is what settle_pending walks the queue for.
    """
    first = ingest(conn, rs, campaign, sonar_mail("s1"))
    second = ingest(conn, rs, campaign, sonar_mail("s2", day=1))
    third = ingest(conn, rs, campaign, sonar_mail("s3", day=2))
    assert ClassificationRepo(conn).count_needs_review() == 3

    application_id = seed_application(conn, campaign)
    review.correct(
        conn,
        first.msg_id,
        rs=rs,
        campaign=campaign,
        review_threshold=THRESHOLD,
        application_id=application_id,
    )
    settled = review.settle_pending(conn, rs=rs, campaign=campaign, review_threshold=THRESHOLD)

    assert settled == 2
    assert ClassificationRepo(conn).count_needs_review() == 0
    for msg_id in (second.msg_id, third.msg_id):
        row = ClassificationRepo(conn).get(msg_id)
        assert row is not None and row.application_id == application_id
        # Settled by the resolver, not by a human: no verdict is invented on the user's behalf.
        assert row.user_verdict is None


def test_settling_leaves_an_ignored_message_alone(conn, rs, campaign) -> None:
    kept = ingest(conn, rs, campaign, sonar_mail("s1"))
    review.ignore(conn, kept.msg_id, review_threshold=THRESHOLD)
    seed_application(conn, campaign)
    review.settle_pending(conn, rs=rs, campaign=campaign, review_threshold=THRESHOLD)
    row = ClassificationRepo(conn).get(kept.msg_id)
    assert row is not None and row.user_verdict == "rejected"
    assert row.application_id is None


def test_a_user_confirmed_event_is_never_dropped_by_a_verdict(conn, rs, campaign) -> None:
    """Ignoring must not delete an event the user already edited or confirmed."""
    result = pending_on_existing(conn, rs, campaign)
    assert result.event_id is not None
    EventRepo(conn).confirm(result.event_id)
    review.ignore(conn, result.msg_id, review_threshold=THRESHOLD)
    assert EventRepo(conn).get(result.event_id) is not None


# ---------------------------------------------------------------------------- merging companies


def test_merging_two_rows_for_one_employer_moves_everything(conn, rs, campaign) -> None:
    """One employer under two spellings: the applications live on one row, half the mail on
    the other. Merging has to move the aliases too, or the next message splits them again."""
    keep = CompanyRepo(conn).add(CompanyCreate(name="M3", name_norm="m3"))
    drop = CompanyRepo(conn).add(
        CompanyCreate(name="M3 Inc. People Success", name_norm="m3incpeoplesuccess")
    )
    CompanyRepo(conn).add_alias(AliasKind.DOMAIN, "m3-ats.example", drop.company_id, source="rule")
    moved = ApplicationRepo(conn).add(
        ApplicationCreate(
            campaign_id=campaign.campaign_id,
            company_id=drop.company_id,
            track=Track.NEWGRAD,
            role_norm="",
            origin=Origin.MANUAL,
        )
    )

    result = manual.merge_companies(conn, keep_id=keep.company_id, drop_id=drop.company_id)

    assert result.applications == 1
    assert result.dropped_name == "M3 Inc. People Success"
    assert CompanyRepo(conn).get(drop.company_id) is None
    after = ApplicationRepo(conn).get(moved.application_id)
    assert after is not None and after.company_id == keep.company_id
    # Both the domain the duplicate owned and its own name now point at the survivor.
    assert CompanyRepo(conn).find_alias(AliasKind.DOMAIN, "m3-ats.example") == keep
    assert CompanyRepo(conn).find_alias(AliasKind.NAME, "m3incpeoplesuccess") == keep
    assert audit_rows(conn, "company.merge")


def test_merging_refuses_when_both_rows_hold_the_same_application(conn, rs, campaign) -> None:
    keep = CompanyRepo(conn).add(CompanyCreate(name="M3", name_norm="m3"))
    drop = CompanyRepo(conn).add(CompanyCreate(name="M3 K.K.", name_norm="m3kk"))
    for company_id in (keep.company_id, drop.company_id):
        ApplicationRepo(conn).add(
            ApplicationCreate(
                campaign_id=campaign.campaign_id,
                company_id=company_id,
                track=Track.NEWGRAD,
                role_norm="",
                origin=Origin.MANUAL,
            )
        )
    with pytest.raises(manual.MergeConflict):
        manual.merge_companies(conn, keep_id=keep.company_id, drop_id=drop.company_id)
    # Refused means nothing moved.
    assert CompanyRepo(conn).get(drop.company_id) is not None


def test_a_verdict_pointing_at_a_deleted_application_stops_counting(conn, rs, campaign) -> None:
    """Accepting says "this belongs to that application". Delete the application and the
    sentence has no object left -- it must not go on silencing the message."""
    result = pending_on_existing(conn, rs, campaign)
    review.accept(conn, result.msg_id, rs=rs, campaign=campaign, review_threshold=THRESHOLD)
    row = ClassificationRepo(conn).get(result.msg_id)
    assert row is not None and row.application_id is not None
    manual.delete_application(conn, application_id=row.application_id)

    message = EmailRepo(conn).get(result.msg_id)
    assert message is not None
    again = pipeline.process_message(conn, rs=rs, message=message, campaign=campaign)
    assert again.skipped is False


def test_an_ignored_message_is_never_asked_about_twice(conn, rs, campaign) -> None:
    """The other half of the same rule: "ignore" is about the mail, and mail does not change."""
    result = ingest(conn, rs, campaign, sonar_mail("s1"))
    review.ignore(conn, result.msg_id, review_threshold=THRESHOLD)
    seed_application(conn, campaign)
    message = EmailRepo(conn).get(result.msg_id)
    assert message is not None
    again = pipeline.process_message(conn, rs=rs, message=message, campaign=campaign)
    assert again.skipped is True
