"""The per-message pipeline: classify, resolve, attach, and never overstate confidence."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from jobpilot.classify.rules import load_rules, rule_rows
from jobpilot.domain import (
    AliasKind,
    Application,
    ApplicationCreate,
    ApplicationStatus,
    Campaign,
    CampaignCreate,
    CampaignKind,
    CompanyCreate,
    Direction,
    EmailCategory,
    EmailMessage,
    EmailMessageCreate,
    EventType,
    Origin,
    ReviewReason,
    Track,
)
from jobpilot.services import pipeline, resolve, status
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
from tests.fakes.mails import corpus, make_record


@pytest.fixture
def rs(conn: sqlite3.Connection, tmp_path: Path):
    """Compiled rules, mirrored into classification_rule exactly as a real run does.

    rule_stat carries a foreign key to that table, so skipping the mirror here would make the
    tests diverge from production on the first rule_stat write.
    """
    compiled = load_rules("japan", tmp_path)
    RuleRepo(conn).sync(rule_rows(compiled))
    return compiled


@pytest.fixture(autouse=True)
def account(conn: sqlite3.Connection):
    """email_message.account_id is a foreign key, so every stored message needs a mailbox."""
    return EmailAccountRepo(conn).add("me@example.com", token_ref="acct-test")


@pytest.fixture
def campaign(conn: sqlite3.Connection) -> Campaign:
    return CampaignRepo(conn).add(
        CampaignCreate(name="Cycle A", kind=CampaignKind.NEWGRAD, region_pack="japan")
    )


def store(conn: sqlite3.Connection, record: EmailMessageCreate) -> EmailMessage:
    msg_id, _ = EmailRepo(conn).upsert(record)
    stored = EmailRepo(conn).get(msg_id)
    assert stored is not None
    return stored


def run(conn, rs, campaign, record, **kwargs) -> pipeline.ProcessResult:
    return pipeline.process_message(
        conn,
        rs=rs,
        message=store(conn, record),
        campaign=campaign,
        own_addresses=frozenset({"me@example.com"}),
        **kwargs,
    )


@pytest.fixture
def known(conn: sqlite3.Connection, rs):
    """A company the user has confirmed once, with nothing on the board for it yet."""

    def make(name: str = "Acme") -> int:
        return pipeline.create_company(conn, rs=rs, name=name)

    return make


@pytest.fixture
def tracked(conn: sqlite3.Connection, rs, campaign):
    """An application that already exists, the way the user's own entry would.

    Automatic passes never open one (decision D40) and never name a company (D39), so a test
    about attaching, events or status has to start from a row a human put there.
    """

    def make(name: str = "Acme", track: Track = Track.NEWGRAD) -> Application:
        company_id = pipeline.create_company(conn, rs=rs, name=name)
        return ApplicationRepo(conn).add(
            ApplicationCreate(
                campaign_id=campaign.campaign_id,
                company_id=company_id,
                track=track,
                role_norm="",
                origin=Origin.MANUAL,
            ),
            actor="user",
            source="test",
        )

    return make


def counts(conn: sqlite3.Connection) -> tuple[int, int]:
    apps = conn.execute("SELECT COUNT(*) FROM application").fetchone()[0]
    events = conn.execute("SELECT COUNT(*) FROM application_event").fetchone()[0]
    return int(apps), int(events)


# ---------------------------------------------------------------------------- classification


def test_corpus_is_classified_correctly(conn: sqlite3.Connection, rs, campaign) -> None:
    """Every fixture message must land on its expected category and event.

    The step's real bar is 27 of 30 messages from the author's own inbox. This corpus is
    synthetic and written against the packs, so anything less than all of it means a rule
    regressed rather than that reality is messy.
    """
    wrong: list[str] = []
    for case in corpus():
        message = store(conn, case.record)
        create, _ = pipeline.classify_message(
            rs, message, own_addresses=frozenset({"me@example.com"})
        )
        if create.category != case.category:
            wrong.append(f"{case.name}: {create.category} != {case.category}")
        elif case.event_type is not None and create.event_type != case.event_type:
            wrong.append(f"{case.name}: event {create.event_type} != {case.event_type}")
    assert wrong == []


def test_corpus_extras_land_where_expected(conn: sqlite3.Connection, rs) -> None:
    by_name = {c.name: c for c in corpus()}
    for name, check in [
        ("ashby_interview", lambda c: c.meeting_url is not None),
        ("ja_interview_invite", lambda c: c.meeting_link_pending is True),
        ("ja_web_test", lambda c: c.deadline_iso is not None),
        ("ja_offer_docs", lambda c: c.deadline_iso is not None),
        ("ja_relay_scout", lambda c: c.company == "Nimbus Labs"),
        ("self_sent", lambda c: c.is_job_related is False),
    ]:
        case = by_name[name]
        create, _ = pipeline.classify_message(
            rs, store(conn, case.record), own_addresses=frozenset({"me@example.com"})
        )
        assert check(create), f"{name}: {create!r}"


def test_a_verified_vendor_template_never_becomes_newsletter(conn: sqlite3.Connection, rs) -> None:
    """An ATS mail no phrase covers yet must reach the review queue, not the bin."""
    record = make_record(
        "gh-unknown",
        from_addr="no-reply@us.greenhouse-mail.io",
        from_name="Acme",
        subject="A template nobody has written a phrase for",
        body="Some wording the packs do not know yet.",
        list_unsubscribe=True,
    )
    create, _ = pipeline.classify_message(rs, store(conn, record))
    # It is `other` -- nothing could be read -- but not a confident `other`: the vendor was
    # recognised, so it is a failure to read and goes to a human (review_reason=unreadable).
    assert create.needs_review is True
    assert create.review_reason is ReviewReason.UNREADABLE


def test_bulk_mail_from_an_unknown_sender_is_newsletter(conn: sqlite3.Connection, rs) -> None:
    record = make_record(
        "bulk1",
        from_addr="news@unknown-vendor.example",
        from_name="Some Newsletter",
        subject="Weekly digest",
        body="Recommended for you. Unsubscribe any time.",
        list_unsubscribe=True,
    )
    create, _ = pipeline.classify_message(rs, store(conn, record))
    assert create.category == EmailCategory.OTHER
    assert create.is_job_related is False


def test_an_unverified_platform_rule_cannot_reach_the_auto_apply_bar(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    """regions/base.py: unverified items may propose, never auto-apply.

    The gate is the sender rule, which makes a checkable claim about a vendor address. The
    wording that scored the category is beside the point here.
    """
    record = make_record(
        "unver1",
        from_addr="jobs-noreply@linkedin.com",  # this sender rule is verified: false
        from_name="LinkedIn",
        subject="Your application was sent to Acme",
        body="Your application was sent to Acme.",
    )
    create, _ = pipeline.classify_message(rs, store(conn, record), review_threshold=0.7)
    assert create.confidence < 0.7
    assert create.review_reason is ReviewReason.UNVERIFIED_RULE


def test_a_verified_platform_rule_carries_unverified_wording(conn: sqlite3.Connection, rs) -> None:
    """Plain English wording has no citable source, so gating on it would stall the whole step."""
    record = make_record(
        "ver1",
        from_addr="no-reply@us.greenhouse-mail.io",  # this sender rule is verified: true
        from_name="Acme",
        subject="Thank you for applying to Acme",
        body="Thanks for applying.",
    )
    create, _ = pipeline.classify_message(rs, store(conn, record), review_threshold=0.7)
    assert create.confidence >= 0.7
    assert create.needs_review is False


def test_a_demoted_rule_is_capped_too(conn: sqlite3.Connection, rs) -> None:
    """A rule the user keeps correcting stops auto-applying, without any YAML edit."""
    record = make_record(
        "demote1",
        from_addr="no-reply@us.greenhouse-mail.io",
        from_name="Acme",
        subject="Thank you for applying to Acme",
        body="Thanks for applying.",
    )
    good, _ = pipeline.classify_message(rs, store(conn, record))
    assert good.confidence >= 0.7
    demoted, _ = pipeline.classify_message(
        rs, store(conn, record), demoted=frozenset({"global_en:greenhouse_from"})
    )
    assert demoted.confidence < 0.7
    assert demoted.review_reason is ReviewReason.UNVERIFIED_RULE


def test_ambiguous_result_notice_waits_for_a_human(conn: sqlite3.Connection, rs) -> None:
    record = make_record(
        "amb1",
        from_addr="acme@snar.jp",
        subject="選考結果のご連絡",
        body="選考結果をお知らせします。",
        language="ja",
    )
    create, _ = pipeline.classify_message(rs, store(conn, record), review_threshold=0.7)
    assert create.category == EmailCategory.RESULT
    assert create.confidence < 0.7


# ---------------------------------------------------------------------------- persistence


def test_an_application_and_event_are_created(
    conn: sqlite3.Connection, rs, campaign, tracked
) -> None:
    tracked()
    record = make_record(
        "new1",
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="【Acme】エントリー受付完了のお知らせ",
        body="エントリーを受け付けました。",
        language="ja",
    )
    result = run(conn, rs, campaign, record)
    assert result.created_event
    assert result.application_id is not None
    app = ApplicationRepo(conn).get(result.application_id)
    assert app is not None
    # The row stays the user's; sync only adds to it (decision D40).
    assert app.origin is Origin.MANUAL
    assert app.auto_status is ApplicationStatus.PREPARING


def test_reprocessing_the_same_message_changes_nothing(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    record = make_record(
        "idem1",
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="一次面接のご案内",
        body="日時: 9月20日 14:00",
        language="ja",
    )
    run(conn, rs, campaign, record)
    before = counts(conn)
    run(conn, rs, campaign, record)
    run(conn, rs, campaign, record)
    assert counts(conn) == before


def test_a_pending_event_moves_nothing(conn: sqlite3.Connection, rs, campaign) -> None:
    """The load-bearing rule: a low-confidence guess is recorded but derives no state."""
    company = CompanyRepo(conn).add(CompanyCreate(name="Acme", name_norm="acme"))
    app = ApplicationRepo(conn).add(
        ApplicationCreate(
            campaign_id=campaign.campaign_id,
            company_id=company.company_id,
            track=Track.NEWGRAD,
            origin=Origin.MANUAL,
        )
    )
    record = make_record(
        "pend1",
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="【Acme】エントリー受付完了のお知らせ",
        body="エントリーを受け付けました。",
        language="ja",
    )
    # Demoting the sender rule is the same code path an unverified rule takes: the confidence
    # is capped below the threshold, so the event lands but stays pending.
    result = run(conn, rs, campaign, record, demoted=frozenset({"japan:sonar_from"}))
    assert result.event_id is not None, "the event is still written, with a review tag"
    after = ApplicationRepo(conn).get(app.application_id)
    assert after is not None
    assert after.auto_status is ApplicationStatus.UNRECORDED
    assert after.last_event_at is None
    assert after.applied_at is None
    assert status.is_ghosted(after, datetime.now(UTC)) is False

    # Accepting it releases the event to the status engine.
    EventRepo(conn).confirm(result.event_id)
    released = status.recompute(conn, app.application_id)
    assert released.auto_status is ApplicationStatus.PREPARING
    assert released.last_event_at is not None


def test_an_existing_application_is_reused_whatever_role_it_records(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    """A hand-entered row names a role; mail usually does not. Exact role matching would split."""
    company = CompanyRepo(conn).add(CompanyCreate(name="Acme", name_norm="acme"))
    existing = ApplicationRepo(conn).add(
        ApplicationCreate(
            campaign_id=campaign.campaign_id,
            company_id=company.company_id,
            track=Track.NEWGRAD,
            role="Machine Learning Engineer",
            role_norm="machine learning engineer",
            origin=Origin.MANUAL,
        )
    )
    record = make_record(
        "reuse1",
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="一次面接のご案内",
        body="日時: 9月20日 14:00",
        language="ja",
    )
    result = run(conn, rs, campaign, record)
    assert result.application_id == existing.application_id
    assert counts(conn)[0] == 1


def test_two_applications_for_one_company_go_to_review(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    company = CompanyRepo(conn).add(CompanyCreate(name="Acme", name_norm="acme"))
    for role in ("Role A", "Role B"):
        ApplicationRepo(conn).add(
            ApplicationCreate(
                campaign_id=campaign.campaign_id,
                company_id=company.company_id,
                track=Track.NEWGRAD,
                role=role,
                role_norm=role.casefold(),
                origin=Origin.MANUAL,
            )
        )
    record = make_record(
        "multi1",
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="一次面接のご案内",
        body="日時: 9月20日 14:00",
        language="ja",
    )
    result = run(conn, rs, campaign, record)
    assert result.needs_review is True
    assert counts(conn)[1] == 0, "an ambiguous match writes no event"
    stored = ClassificationRepo(conn).get(result.msg_id)
    assert stored is not None
    assert stored.review_reason is ReviewReason.AMBIGUOUS_COMPANY
    assert stored.candidates


def test_an_unknown_company_writes_only_a_classification(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    record = make_record(
        "unknown1",
        from_addr="no-reply@us.greenhouse-mail.io",
        from_name=None,
        subject="Thank you for applying",
        body="Thanks for applying.",
    )
    result = run(conn, rs, campaign, record)
    assert counts(conn) == (0, 0)
    assert result.needs_review is True
    stored = ClassificationRepo(conn).get(result.msg_id)
    assert stored is not None
    assert stored.review_reason is ReviewReason.UNKNOWN_COMPANY


def test_current_employer_mail_creates_nothing(conn: sqlite3.Connection, rs, campaign) -> None:
    company = CompanyRepo(conn).add(
        CompanyCreate(name="Acme", name_norm="acme", is_current_employer=True)
    )
    CompanyRepo(conn).add_alias(AliasKind.DOMAIN, "acme.example", company.company_id, source="user")
    record = make_record(
        "employer1",
        from_addr="hr@acme.example",
        from_name="Acme",
        subject="Interview invitation",
        body="Your interview is scheduled.",
    )
    result = run(conn, rs, campaign, record)
    assert counts(conn) == (0, 0)
    stored = ClassificationRepo(conn).get(result.msg_id)
    assert stored is not None
    assert stored.review_reason is ReviewReason.CURRENT_EMPLOYER


def test_thread_stickiness_keeps_a_reply_on_its_application(
    conn: sqlite3.Connection, rs, campaign, tracked
) -> None:
    tracked()
    first = make_record(
        "thread1",
        thread_id="t1",
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="【Acme】エントリー受付完了のお知らせ",
        body="エントリーを受け付けました。",
        language="ja",
    )
    opened = run(conn, rs, campaign, first)
    # A reply whose own wording names no company at all still belongs to the same process.
    reply = make_record(
        "thread2",
        thread_id="t1",
        from_addr="acme@snar.jp",
        from_name=None,
        subject="一次面接のご案内",
        body="日時: 9月20日 14:00",
        day=1,
        language="ja",
    )
    followed = run(conn, rs, campaign, reply)
    assert followed.application_id == opened.application_id
    assert counts(conn)[0] == 1


def test_a_decided_message_is_left_alone(conn: sqlite3.Connection, rs, campaign) -> None:
    record = make_record(
        "decided1",
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="一次面接のご案内",
        body="日時: 9月20日 14:00",
        language="ja",
    )
    first = run(conn, rs, campaign, record)
    ClassificationRepo(conn).set_verdict(first.msg_id, "rejected")
    again = run(conn, rs, campaign, record)
    assert again.skipped is True
    stored = ClassificationRepo(conn).get(first.msg_id)
    assert stored is not None
    assert stored.user_verdict == "rejected"


def test_a_deadline_narrows_but_never_widens(
    conn: sqlite3.Connection, rs, campaign, tracked
) -> None:
    tracked()
    record = make_record(
        "deadline1",
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="適性検査受検のご案内",
        body="受検期限は 9月20日 です。",
        language="ja",
    )
    result = run(conn, rs, campaign, record)
    assert result.application_id is not None
    app = ApplicationRepo(conn).get(result.application_id)
    assert app is not None and app.deadline_at is not None
    first_deadline = app.deadline_at

    later = make_record(
        "deadline2",
        thread_id="other",
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="適性検査受検のご案内",
        body="受検期限は 10月30日 です。",
        day=1,
        language="ja",
    )
    run(conn, rs, campaign, later)
    app2 = ApplicationRepo(conn).get(result.application_id)
    assert app2 is not None and app2.deadline_at == first_deadline


def test_a_portal_stub_becomes_a_to_do(conn: sqlite3.Connection, rs, campaign, tracked) -> None:
    tracked()
    record = make_record(
        "portal1",
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="マイページに新着のお知らせがあります",
        body="詳細はマイページをご確認ください。 https://acme.snar.jp/mypage",
        urls=["https://acme.snar.jp/mypage"],
        language="ja",
    )
    result = run(conn, rs, campaign, record)
    assert result.application_id is not None
    app = ApplicationRepo(conn).get(result.application_id)
    assert app is not None
    assert app.next_action == pipeline.NEXT_ACTION_PORTAL
    assert app.portal_url == "https://acme.snar.jp/mypage"
    # Due the day it arrived: the message is already waiting, and the board shows how long.
    assert app.next_action_due == datetime.fromtimestamp(record.internal_date_ms / 1000, tz=UTC)


def test_a_notice_that_only_points_at_the_portal_still_becomes_a_to_do(
    conn: sqlite3.Connection, rs, campaign, tracked
) -> None:
    """The stub that says nothing but "we left you a message on the site".

    Whole processes end this way: the result never reaches the mailbox, so a message like this
    has to leave a visible to-do rather than a silence the board later calls ghosting -- but
    only on a process that already exists, since the stub itself proves nothing.
    """
    tracked()
    record = make_record(
        "portal2",
        from_addr="acme@snar.jp",
        from_name="Acme 新卒採用担当",
        subject="【Acme】 マイページにメッセージをお送りしています。",
        body="マイページへメッセージを送信しましたのでログインして内容をご確認下さい。"
        " https://acme.snar.jp/login.aspx",
        urls=["https://acme.snar.jp/login.aspx"],
        language="ja",
    )
    result = run(conn, rs, campaign, record)
    assert result.category == EmailCategory.PORTAL
    assert result.application_id is not None
    events = EventRepo(conn).list_for(result.application_id)
    assert EventType.PORTAL_CHECK_REQUIRED in [e.event_type for e in events]
    app = ApplicationRepo(conn).get(result.application_id)
    assert app is not None and app.next_action == pipeline.NEXT_ACTION_PORTAL
    assert app.portal_url == "https://acme.snar.jp/login.aspx"


def test_a_recruiters_own_name_never_becomes_a_company(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    """One employer, two recruiters. Taking the display name would make that two companies."""
    first = run(
        conn,
        rs,
        campaign,
        make_record(
            "person1",
            from_addr="jane.doe@nimbus.example",
            from_name="Jane Doe",
            subject="Interview scheduling",
            body="Thank you for applying to Nimbus. Let us set up a first interview.",
        ),
    )
    assert first.application_id is None
    assert first.needs_review is True
    assert counts(conn) == (0, 0)
    assert conn.execute("SELECT COUNT(*) FROM company").fetchone()[0] == 0


def test_a_nickname_in_the_address_is_still_a_person(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    """ "natsu.kogure" does not spell "Nathalie Kogure", but it is plainly the same human."""
    result = run(
        conn,
        rs,
        campaign,
        make_record(
            "person2",
            from_addr="jan.doe@nimbus.example",
            from_name="Janet Doe",
            subject="Re: your application",
            body="Thank you for applying. We would like to set up an interview.",
        ),
    )
    assert result.application_id is None


def test_a_company_in_the_display_name_is_still_used(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    """The person test must not swallow the ordinary case of a two-word company name.

    The proposal is what matters now: the rules never write the company row themselves, so what
    this checks is that the queue offers "Nimbus Labs" for a human to confirm.
    """
    result = run(
        conn,
        rs,
        campaign,
        make_record(
            "org1",
            from_addr="recruiting@nimbus.example",
            from_name="Nimbus Labs",
            subject="Thank you for applying",
            body="Thank you for applying to Nimbus Labs. We have received your application.",
        ),
    )
    assert result.needs_review is True
    assert counts(conn) == (0, 0)
    row = ClassificationRepo(conn).get(result.msg_id)
    assert row is not None
    assert row.company == "Nimbus Labs"
    assert [c.get("name") for c in row.candidates or []] == ["Nimbus Labs"]


def test_the_latin_spelling_is_what_gets_proposed(conn: sqlite3.Connection, rs, campaign) -> None:
    """A company that writes itself both ways in one mail has told us both; the board reads
    better in one script, so the Latin spelling leads the proposal and the other follows it."""
    result = run(
        conn,
        rs,
        campaign,
        make_record(
            "latin1",
            from_addr="recruit@acme.example",
            from_name="エーシーエムイー株式会社",
            subject="【Acme Inc.】カジュアル面談のお礼",
            body="カジュアル面談ありがとうございました。次のステップをご案内します。",
            language="ja",
        ),
    )
    row = ClassificationRepo(conn).get(result.msg_id)
    assert row is not None
    # "Inc." comes off for the same reason the Japanese legal form does: it is not the name.
    assert row.company == "Acme"
    # Both spellings travel to the queue, so confirming one teaches the alias for the other.
    assert [c.get("name") for c in row.candidates or []] == ["エーシーエムイー", "Acme"]


def test_a_seminar_invitation_opens_nothing(
    conn: sqlite3.Connection, rs, campaign, known, tracked
) -> None:
    """Being on a company's event mailing list is not being in its selection process.

    This is where "Acme 前橋オフィス" came from: two 会社説明会 invitations were enough to put a
    branch office on the board as if it were an application. A seminar is `other` and stays
    `other`, whether or not a process exists (decision D50).
    """
    known()  # the company is known; nothing is on the board for it
    seminar = make_record(
        "event1",
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="【Acme】会社説明会のご案内",
        body="会社説明会を開催します。ぜひご参加ください。",
        language="ja",
    )
    result = run(conn, rs, campaign, seminar)
    assert result.category == EmailCategory.OTHER
    assert counts(conn) == (0, 0)
    # Not even a question for the user: there is nothing to decide about a mailing list.
    assert result.needs_review is False
    assert ClassificationRepo(conn).count_needs_review() == 0

    # Nor once the company is on the board: a briefing moves no step of the process, so under the
    # six-category model it stays `other` and stays off the timeline (user decision, 0004).
    tracked()
    again = run(conn, rs, campaign, make_record("event2", **_same_as(seminar)))
    assert again.application_id is None
    assert again.created_event is False


def _same_as(record) -> dict:
    """The same mail arriving a second time, as a new message."""
    return {
        "from_addr": record.from_addr,
        "from_name": record.from_name,
        "subject": record.subject,
        "body": record.body_text,
        "language": record.language,
        "day": 1,
    }


def test_an_unknown_company_writes_nothing_at_all(conn: sqlite3.Connection, rs, campaign) -> None:
    """Decision D39: the name on a board row is the one judgement the rules may not make."""
    result = run(
        conn,
        rs,
        campaign,
        make_record(
            "unknown1",
            from_addr="acme@snar.jp",
            from_name="Acme 採用担当",
            subject="【Acme】エントリー受付完了のお知らせ",
            body="エントリーを受け付けました。",
            language="ja",
        ),
    )
    assert counts(conn) == (0, 0)
    assert conn.execute("SELECT COUNT(*) FROM company").fetchone()[0] == 0
    assert result.needs_review is True
    row = ClassificationRepo(conn).get(result.msg_id)
    assert row is not None and row.review_reason is ReviewReason.UNKNOWN_COMPANY
    assert [c.get("name") for c in row.candidates or []] == ["Acme"]


def test_a_confirmed_company_takes_the_rest_of_its_mail(
    conn: sqlite3.Connection, rs, campaign, tracked
) -> None:
    """The point of the one confirmation: afterwards the alias does the work."""
    application = tracked("Acme Inc.")
    company_id = application.company_id
    pipeline.learn_aliases(conn, company_id=company_id, rs=rs, names=["エーシーエムイー"])
    result = run(
        conn,
        rs,
        campaign,
        make_record(
            "latin2",
            from_addr="recruit@acme.example",
            from_name="エーシーエムイー株式会社",
            subject="一次面接のご案内",
            body="日時: 9月20日 14:00",
            language="ja",
        ),
    )
    assert result.application_id is not None
    app = ApplicationRepo(conn).get(result.application_id)
    assert app is not None and app.company_id == company_id
    assert CompanyRepo(conn).find_alias(AliasKind.NAME, "エーシーエムイー") is not None


def test_a_subject_prefix_that_is_not_a_company_is_not_taken(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    """Real inboxes put "important" and "closing soon" in those brackets too."""
    result = run(
        conn,
        rs,
        campaign,
        make_record(
            "bracket1",
            from_addr="jane.doe@nimbus.example",
            from_name="Jane Doe",
            subject="【重要】選考結果のご連絡",
            body="この度は誠にありがとうございました。今回は見送らせていただきます。",
            language="ja",
        ),
    )
    assert result.application_id is None
    assert conn.execute("SELECT COUNT(*) FROM company").fetchone()[0] == 0


def test_the_snippet_is_read_when_no_body_was_fetched(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    """Most messages are only ever fetched as metadata; the snippet is all the body they have."""
    record = make_record(
        "snip1",
        from_addr="recruiting@acme.example",
        from_name="Acme",
        subject="Acme",
        snippet="Thank you for applying to Acme. We have received your application.",
    )
    assert record.raw_format == "metadata"
    result = run(conn, rs, campaign, record)
    assert result.category == EmailCategory.APPLIED


def test_a_name_in_the_subject_reaches_the_queue_without_its_legal_form(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    """The subject-borne name used to go to the board exactly as written, legal form included.

    Cleaning only ran on the display name, which is why a board row could read "Sansan株式会社"
    while the same company's other mail resolved to the bare name.
    """
    record = make_record(
        "lowconf1",
        from_addr="mbox-1@em.talentio.com",
        from_name="Acme",
        subject="選考結果のご連絡 / Acme株式会社",
        body="選考結果をご連絡いたします。マイページよりご確認ください。",
        language="ja",
    )
    result = run(conn, rs, campaign, record)
    row = ClassificationRepo(conn).get(result.msg_id)
    assert row is not None and row.company == "Acme"
    assert all("株式会社" not in (c.get("name") or "") for c in row.candidates or [])


def test_a_reply_is_placed_by_the_subject_it_quotes(conn: sqlite3.Connection, rs, campaign) -> None:
    """The user's "understood" carries no wording of its own; the quoted subject carries all of it.

    Scoring that subject with the phrases written for the user's side finds nothing -- it is the
    company's sentence, quoted back -- which is how 91 of 95 sent messages came to be filed as
    unrelated. It is read as theirs now, but only to say which process this belongs to.
    """
    record = make_record(
        "sent1",
        from_addr="me@example.com",
        from_name="Me",
        subject="Re: 一次面接のご案内",
        body="承知いたしました。",
        labels=("SENT",),
    )
    result = run(conn, rs, campaign, record)
    assert result.category == EmailCategory.INTERVIEW
    # Placed, not acted on: a reply never moves a step, and nothing is written without a human.
    assert counts(conn) == (0, 0)
    assert result.needs_review is True
    row = ClassificationRepo(conn).get(result.msg_id)
    assert row is not None
    assert row.direction is Direction.OUTBOUND
    assert (row.mail_state, row.outcome, row.event_type) == (None, None, None)


def test_a_courtesy_about_nothing_stays_out_of_everything(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    """No job-related wording on either side: a mail to oneself, a receipt, a note to a friend."""
    record = make_record(
        "sent2",
        from_addr="me@example.com",
        from_name="Me",
        subject="Re: 来週のランチ",
        body="承知いたしました。",
        labels=("SENT",),
    )
    result = run(conn, rs, campaign, record)
    assert counts(conn) == (0, 0)
    assert result.category == EmailCategory.OTHER


# ---------------------------------------------------------------------------- outbound mail


def test_the_users_own_reply_lands_on_the_thread_it_continues(
    conn: sqlite3.Connection, rs, campaign, tracked
) -> None:
    """The reply is often the only trace: the company's mail may come from an ATS we miss."""
    application = tracked()
    inbound = make_record(
        "in1",
        thread_id="t-assignment",
        from_addr="recruiting@acme.example",
        from_name="Acme",
        subject="コーディングテストのご案内",
        body="下記より受験してください。",
    )
    run(conn, rs, campaign, inbound)
    reply = make_record(
        "out1",
        thread_id="t-assignment",
        from_addr="me@example.com",
        from_name="Me",
        to="Acme <recruiting@acme.example>",
        subject="Re: コーディングテストのご案内",
        body="課題を提出いたしました。ご確認のほどよろしくお願いいたします。",
        labels=("SENT",),
        day=1,
    )
    result = run(conn, rs, campaign, reply)

    assert result.application_id == application.application_id
    assert result.category == EmailCategory.TASK
    event = conn.execute(
        "SELECT event_type, summary FROM application_event WHERE event_id = ?", (result.event_id,)
    ).fetchone()
    assert event["event_type"] == EventType.ASSESSMENT.value
    # The timeline says whose move it was; every other line on it is the company's.
    assert event["summary"].startswith("↪ ")


def test_a_reply_to_a_known_company_attaches_without_the_thread(
    conn: sqlite3.Connection, rs, campaign, tracked
) -> None:
    """45 of the 85 sent messages in the author's mailbox resolve by recipient domain alone."""
    application = tracked()
    CompanyRepo(conn).add_alias(
        AliasKind.DOMAIN, "acme.example", application.company_id, source="test"
    )
    reply = make_record(
        "out2",
        from_addr="me@example.com",
        from_name="Me",
        to="Acme <recruiting@acme.example>",
        subject="Re: 日程調整のお願い",
        body="下記の日程でお願いいたします。",
        labels=("SENT",),
    )
    result = run(conn, rs, campaign, reply)
    assert result.application_id == application.application_id
    assert result.category == EmailCategory.INTERVIEW


def test_a_reply_to_an_ats_never_teaches_the_platform_as_an_employer(
    conn: sqlite3.Connection, rs, campaign, tracked
) -> None:
    """The outbound mirror of 51cb114: answering a notification address answers the platform."""
    tracked()
    reply = make_record(
        "out3",
        from_addr="me@example.com",
        from_name="Me",
        to="no-reply@acme.n-ats.hrmos.co",
        subject="Re: 選考のご案内",
        body="下記の日程でお願いいたします。",
        labels=("SENT",),
    )
    run(conn, rs, campaign, reply)
    assert CompanyRepo(conn).find_alias(AliasKind.DOMAIN, "hrmos.co") is None


def test_an_unplaceable_reply_waits_in_the_queue_only_when_it_is_about_a_process(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    """Job-related wording earns a question; a mail to a friend earns silence."""
    about_work = run(
        conn,
        rs,
        campaign,
        make_record(
            "out4",
            from_addr="me@example.com",
            to="hiring@unknown.example",
            subject="Re: ご連絡",
            body="課題を提出いたしました。",
            labels=("SENT",),
        ),
    )
    assert about_work.needs_review is True
    assert about_work.application_id is None

    personal = run(
        conn,
        rs,
        campaign,
        make_record(
            "out5",
            from_addr="me@example.com",
            to="friend@example.com",
            subject="Re: 週末の件",
            body="了解です、またね。",
            labels=("SENT",),
        ),
    )
    assert personal.needs_review is False
    assert personal.category == EmailCategory.OTHER
    assert counts(conn) == (0, 0)


def test_non_process_mail_stores_only_a_classification(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    record = make_record(
        "news1",
        from_addr="jobalerts-noreply@linkedin.com",
        from_name="LinkedIn",
        subject="30 new jobs for you",
        body="New jobs for you. Unsubscribe.",
        list_unsubscribe=True,
    )
    result = run(conn, rs, campaign, record)
    assert counts(conn) == (0, 0)
    assert ClassificationRepo(conn).get(result.msg_id) is not None


def test_aliases_learned_on_confirmation_speed_up_the_next_mail(
    conn: sqlite3.Connection, rs, campaign
) -> None:
    company = CompanyRepo(conn).add(CompanyCreate(name="Acme", name_norm="acme"))
    pipeline.learn_aliases(
        conn, company_id=company.company_id, rs=rs, name_text="Acme Inc.", slug="sonar/acme"
    )
    found = resolve.resolve_company(conn, rs=rs, slug="sonar/acme")
    assert found.company is not None
    assert found.company.company_id == company.company_id


def test_create_company_refuses_an_empty_key(conn: sqlite3.Connection, rs) -> None:
    with pytest.raises(ValueError):
        pipeline.create_company(conn, rs=rs, name="株式会社")


def test_a_broken_message_does_not_stop_the_run(
    conn: sqlite3.Connection, rs, campaign, tracked
) -> None:
    """A per-message failure rolls back that message alone; the caller counts it and moves on."""
    tracked()
    good = make_record(
        "ok1",
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="一次面接のご案内",
        body="日時: 9月20日 14:00",
        language="ja",
    )
    run(conn, rs, campaign, good)
    before = counts(conn)
    stored = store(
        conn,
        make_record(
            "broken1",
            thread_id="broken",
            from_addr="acme@snar.jp",
            from_name="Acme 採用担当",
            subject="一次面接のご案内",
            body="日時: 9月21日 14:00",
            day=2,
            language="ja",
        ),
    )
    # A message that is not in email_message: the classification row's foreign key fails, which
    # stands in for any mid-transaction failure a real mailbox can produce.
    broken = stored.model_copy(update={"msg_id": 9999})
    with pytest.raises(sqlite3.IntegrityError):
        pipeline.process_message(conn, rs=rs, message=broken, campaign=campaign)
    assert counts(conn) == before


def test_follow_up_window_and_ghosting_stay_independent() -> None:
    """Both windows are measured from last_event_at; only ghosting is a display flag."""
    assert status.FOLLOWUP_DAYS < status.GHOSTED_DAYS
    assert timedelta(days=status.FOLLOWUP_DAYS) < timedelta(days=status.GHOSTED_DAYS)


def test_event_summary_is_truncated_to_the_column_limit(
    conn: sqlite3.Connection, rs, campaign, tracked
) -> None:
    tracked()
    long_subject = "一次面接のご案内 " + ("x" * 300)
    record = make_record(
        "long1",
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject=long_subject,
        body="日時: 9月20日 14:00",
        language="ja",
    )
    result = run(conn, rs, campaign, record)
    assert result.event_id is not None
    event = EventRepo(conn).get(result.event_id)
    assert event is not None and event.summary is not None
    assert len(event.summary) <= pipeline.SUMMARY_MAX


def test_event_source_ref_carries_the_gmail_id(
    conn: sqlite3.Connection, rs, campaign, tracked
) -> None:
    tracked()
    record = make_record(
        "ref1",
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="一次面接のご案内",
        body="日時: 9月20日 14:00",
        language="ja",
    )
    result = run(conn, rs, campaign, record)
    assert result.event_id is not None
    event = EventRepo(conn).get(result.event_id)
    assert event is not None
    assert event.source_ref == "gmail:1:ref1"
    assert event.event_type is EventType.INTERVIEW


def test_a_vendor_domain_is_never_learned_as_an_employer(conn: sqlite3.Connection, rs) -> None:
    """One ATS serves many employers, so its domain can only ever mislead.

    The sender rules name the vendors we know of, and this is the net under them: the second
    company to claim a domain proves the domain belongs to neither.
    """
    companies = CompanyRepo(conn)
    first = companies.add(CompanyCreate(name="Acme", name_norm="acme"))
    second = companies.add(CompanyCreate(name="Nimbus", name_norm="nimbus"))

    pipeline.learn_aliases(conn, company_id=first.company_id, rs=rs, domain="small-ats.example")
    assert companies.find_alias(AliasKind.DOMAIN, "small-ats.example") == first

    pipeline.learn_aliases(conn, company_id=second.company_id, rs=rs, domain="small-ats.example")
    assert companies.find_alias(AliasKind.DOMAIN, "small-ats.example") is None


def test_a_calendar_invitation_keeps_the_organisers_domain(conn: sqlite3.Connection, rs) -> None:
    """Google puts itself in Sender and leaves the interviewer in From, so the envelope
    address really is the employer's -- the only identity such a message carries."""
    record = make_record(
        "cal1",
        from_addr="recruiter@nimbus.example",
        from_name="Jane Doe",
        sender="calendar-notification@google.com",
        subject="Invitation: Nimbus interview @ Tue Oct 20",
        body="You have been invited to an interview.",
    )
    message = store(conn, record)
    create, result = pipeline.classify_message(rs, message)
    assert pipeline._employer_domain(rs, message, create, result) == "nimbus.example"


def test_a_relayed_deadline_survives_its_unsubscribe_footer(conn: sqlite3.Connection, rs) -> None:
    """Job boards relay a company's own deadline as list mail; the gate used to bin all of it."""
    record = make_record(
        "relay1",
        from_addr="info@relay-board.example",
        from_name="Relay Board",
        subject="＜Acme＞エントリーシート締切【6/25(木)AM10:00】前日です！",
        body="エントリーシートの提出期限が迫っています。配信停止はこちら。",
        list_unsubscribe=True,
        language="ja",
    )
    create, _ = pipeline.classify_message(rs, store(conn, record))
    assert create.category is EmailCategory.TASK
    assert create.is_job_related is True
