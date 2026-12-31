"""The steps of a process, and what a message does to them (migration 0004).

Each test is one rule the user stated while designing the model, in the order they stated it:
an interview is one step whose state moves; a result updates the step it is about rather than
adding one; a portal reading is the same news as a result mail; our own mail moves nothing; a
reminder is a safety net; and a date comes from the fact, never from the moment we processed it.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from jobpilot.classify.rules import load_rules, rule_rows
from jobpilot.domain import (
    Application,
    ApplicationCreate,
    ApplicationStatus,
    Campaign,
    CampaignCreate,
    CampaignKind,
    ClassifyMethod,
    Direction,
    EmailCategory,
    EmailClassificationCreate,
    EventSource,
    EventType,
    MailState,
    Origin,
    Outcome,
    SelectionStep,
    StepKind,
    StepState,
    Track,
)
from jobpilot.services import pipeline, review, steps
from jobpilot.store.repo import (
    ApplicationRepo,
    CampaignRepo,
    CompanyRepo,
    EmailAccountRepo,
    EmailRepo,
    EventRepo,
    RuleRepo,
    StepRepo,
)
from tests.fakes.mails import make_record

TZ = "Asia/Tokyo"
JST = timedelta(hours=9)


@pytest.fixture
def rs(conn: sqlite3.Connection, tmp_path: Path):
    compiled = load_rules("japan", tmp_path)
    RuleRepo(conn).sync(rule_rows(compiled))
    return compiled


@pytest.fixture(autouse=True)
def account(conn: sqlite3.Connection):
    return EmailAccountRepo(conn).add("me@example.com", token_ref="acct-test")


@pytest.fixture
def campaign(conn: sqlite3.Connection) -> Campaign:
    return CampaignRepo(conn).add(
        CampaignCreate(name="Cycle A", kind=CampaignKind.NEWGRAD, region_pack="japan")
    )


@pytest.fixture
def app(conn: sqlite3.Connection, rs, campaign) -> Application:
    return _application(conn, rs, campaign, "Acme")


def _application(conn: sqlite3.Connection, rs, campaign: Campaign, name: str) -> Application:
    company_id = pipeline.create_company(conn, rs=rs, name=name)
    return ApplicationRepo(conn).add(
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


_seq = iter(range(1, 10_000))


def mail(
    conn: sqlite3.Connection,
    *,
    category: EmailCategory,
    at: datetime,
    state: MailState | None = None,
    outcome: Outcome | None = None,
    kind: StepKind | None = None,
    when: datetime | None = None,
    direction: Direction = Direction.INBOUND,
    portal_url: str | None = None,
) -> EmailClassificationCreate:
    """A stored message and the reading of it, without going through any phrase table."""
    n = next(_seq)
    msg_id, _ = EmailRepo(conn).upsert(
        make_record(f"s{n}", subject=f"message {n}", from_addr="hr@acme.example")
    )
    return EmailClassificationCreate(
        msg_id=msg_id,
        is_job_related=category is not EmailCategory.OTHER,
        category=category,
        confidence=0.9,
        method=ClassifyMethod.RULE,
        direction=direction,
        step_kind=kind,
        mail_state=state,
        outcome=outcome,
        event_start_iso=when.isoformat() if when else None,
        portal_url=portal_url,
    )


def apply(conn, app: Application, create: EmailClassificationCreate, at: datetime):
    return steps.apply(
        conn, application_id=app.application_id, create=create, occurred_at=at, tz=TZ
    )


def board(conn: sqlite3.Connection, app: Application) -> list[tuple]:
    """What the board would show: kind, state, scheduled time -- in order."""
    return [(s.kind, s.state, s.scheduled_at) for s in StepRepo(conn).list(app.application_id)]


def only(conn: sqlite3.Connection, app: Application) -> SelectionStep:
    rows = StepRepo(conn).list(app.application_id)
    assert len(rows) == 1, rows
    return rows[0]


D1 = datetime(2026, 9, 1, 3, 0, tzinfo=UTC)  # 12:00 in Tokyo
SLOT = datetime(2026, 9, 10, 5, 0, tzinfo=UTC)  # 14:00 in Tokyo


# ------------------------------------------------------------------- an interview is one step


def test_an_invitation_opens_one_step_waiting_for_a_time(conn, app) -> None:
    change = apply(
        conn,
        app,
        mail(conn, category=EmailCategory.INTERVIEW, at=D1, state=MailState.SCHEDULING),
        D1,
    )
    assert change.created and not change.updated
    assert board(conn, app) == [(None, StepState.SCHEDULING, None)]


def test_a_confirmation_moves_the_same_step_instead_of_adding_one(conn, app) -> None:
    """scheduling and set are states of one interview, not two kinds of mail."""
    apply(
        conn,
        app,
        mail(conn, category=EmailCategory.INTERVIEW, at=D1, state=MailState.SCHEDULING),
        D1,
    )
    apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.INTERVIEW,
            at=D1 + timedelta(days=2),
            state=MailState.SET,
            when=SLOT,
        ),
        D1 + timedelta(days=2),
    )
    assert board(conn, app) == [(None, StepState.SET, SLOT)]


def test_the_users_example_hr_passed_and_technical_is_next(conn, app) -> None:
    """HR round set -> "HR passed, next is a technical round" -> its time confirmed.

    The result does not add a line for itself: it closes the HR step and opens the next one,
    which then moves from scheduling to set when the confirmation arrives.
    """
    apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.INTERVIEW,
            at=D1,
            state=MailState.SET,
            kind=StepKind.HR,
            when=SLOT,
        ),
        D1,
    )
    later = SLOT + timedelta(days=2)
    steps.resolve(
        conn,
        application_id=app.application_id,
        create=mail(conn, category=EmailCategory.RESULT, at=later, outcome=Outcome.PASS),
        occurred_at=later,
        next_round=True,
        next_kind=StepKind.TECHNICAL,
        tz=TZ,
    )
    assert board(conn, app) == [
        (StepKind.HR, StepState.PASSED, SLOT),
        (StepKind.TECHNICAL, StepState.SCHEDULING, None),
    ]
    tech_slot = SLOT + timedelta(days=7)
    apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.INTERVIEW,
            at=later + timedelta(days=1),
            state=MailState.SET,
            kind=StepKind.TECHNICAL,
            when=tech_slot,
        ),
        later + timedelta(days=1),
    )
    assert board(conn, app) == [
        (StepKind.HR, StepState.PASSED, SLOT),
        (StepKind.TECHNICAL, StepState.SET, tech_slot),
    ]


def test_being_invited_to_the_next_round_closes_the_one_that_happened(conn, app) -> None:
    """No letter says "you passed"; the next scheduling mail just arrives."""
    apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.INTERVIEW,
            at=D1,
            state=MailState.SET,
            kind=StepKind.CASUAL,
            when=SLOT,
        ),
        D1,
    )
    after = SLOT + timedelta(days=3)
    apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.INTERVIEW,
            at=after,
            state=MailState.SCHEDULING,
            kind=StepKind.TECHNICAL,
        ),
        after,
    )
    assert board(conn, app) == [
        (StepKind.CASUAL, StepState.PASSED, SLOT),
        (StepKind.TECHNICAL, StepState.SCHEDULING, None),
    ]


def test_a_meeting_still_waiting_for_a_time_is_not_closed_by_another(conn, app) -> None:
    """A step with no time may be a parallel track; nothing says it happened."""
    apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.INTERVIEW,
            at=D1,
            state=MailState.SCHEDULING,
            kind=StepKind.CASUAL,
        ),
        D1,
    )
    apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.INTERVIEW,
            at=D1 + timedelta(days=1),
            state=MailState.SCHEDULING,
            kind=StepKind.TECHNICAL,
        ),
        D1 + timedelta(days=1),
    )
    assert [s for _, s, _ in board(conn, app)] == [StepState.SCHEDULING, StepState.SCHEDULING]


# ------------------------------------------------------------------- a result updates a step


def test_a_rejection_fails_the_latest_open_step_and_leaves_history_alone(conn, app) -> None:
    apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.INTERVIEW,
            at=D1,
            state=MailState.SET,
            kind=StepKind.CASUAL,
            when=SLOT,
        ),
        D1,
    )
    steps.override(
        conn,
        only(conn, app).step_id,
        state=StepState.PASSED,
        occurred_at=SLOT + timedelta(days=1),
        tz=TZ,
    )
    apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.INTERVIEW,
            at=SLOT + timedelta(days=2),
            state=MailState.SET,
            kind=StepKind.FINAL,
            when=SLOT + timedelta(days=9),
        ),
        SLOT + timedelta(days=2),
    )
    change = apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.RESULT,
            at=SLOT + timedelta(days=12),
            outcome=Outcome.FAIL,
        ),
        SLOT + timedelta(days=12),
    )
    assert not change.created
    assert [(k, s) for k, s, _ in board(conn, app)] == [
        (StepKind.CASUAL, StepState.PASSED),
        (StepKind.FINAL, StepState.FAILED),
    ]


def test_a_result_that_does_not_say_which_way_changes_nothing(conn, app) -> None:
    apply(
        conn,
        app,
        mail(conn, category=EmailCategory.INTERVIEW, at=D1, state=MailState.SCHEDULING),
        D1,
    )
    change = apply(
        conn, app, mail(conn, category=EmailCategory.RESULT, at=D1, outcome=Outcome.PENDING), D1
    )
    assert change.touched is False
    assert board(conn, app) == [(None, StepState.SCHEDULING, None)]


def test_an_offer_opens_the_offer_meeting_only_when_asked(conn, rs, campaign, app) -> None:
    other = _application(conn, rs, campaign, "Nimbus")
    for target, kind in ((app, None), (other, StepKind.OFFER_MEETING)):
        apply(
            conn,
            target,
            mail(conn, category=EmailCategory.INTERVIEW, at=D1, state=MailState.SET, when=SLOT),
            D1,
        )
        steps.resolve(
            conn,
            application_id=target.application_id,
            create=mail(conn, category=EmailCategory.RESULT, at=D1, outcome=Outcome.OFFER),
            occurred_at=SLOT + timedelta(days=1),
            next_kind=kind,
            tz=TZ,
        )
    assert [s for _, s, _ in board(conn, app)] == [StepState.PASSED]
    assert [(k, s) for k, s, _ in board(conn, other)] == [
        (None, StepState.PASSED),
        (StepKind.OFFER_MEETING, StepState.SCHEDULING),
    ]


# ------------------------------------------------------------------- portal = a result mail


def test_a_portal_reading_and_a_result_mail_move_steps_identically(conn, rs, campaign, app) -> None:
    """The form filled in after reading the portal is the same news as a letter saying it.

    One assertion, two paths: the result arrives by mail for one process, and for the other it
    is the portal notice reclassified by hand as a result -- which is what the portal card's
    form does. Both must leave the board in exactly the same shape.
    """
    by_hand = _application(conn, rs, campaign, "Nimbus")
    for target in (app, by_hand):
        apply(
            conn,
            target,
            mail(
                conn,
                category=EmailCategory.INTERVIEW,
                at=D1,
                state=MailState.SET,
                kind=StepKind.TECHNICAL,
                when=SLOT,
            ),
            D1,
        )
    later = SLOT + timedelta(days=2)

    # By mail: "technical round passed, next is the final round".
    steps.resolve(
        conn,
        application_id=app.application_id,
        create=mail(conn, category=EmailCategory.RESULT, at=later, outcome=Outcome.PASS),
        occurred_at=later,
        next_round=True,
        next_kind=StepKind.FINAL,
        tz=TZ,
    )
    # By portal: the notice carried no result; the human read it on the site.
    notice = mail(
        conn, category=EmailCategory.PORTAL, at=later, portal_url="https://acme.example/mypage"
    )
    apply(conn, by_hand, notice, later)
    read = notice.model_copy(update={"category": EmailCategory.RESULT, "outcome": Outcome.PASS})
    steps.resolve(
        conn,
        application_id=by_hand.application_id,
        create=read,
        occurred_at=later,
        next_round=True,
        next_kind=StepKind.FINAL,
        tz=TZ,
    )

    def shape(target: Application) -> list[tuple]:
        return [(k, s, t) for k, s, t in board(conn, target)]

    assert (
        shape(app)
        == shape(by_hand)
        == [
            (StepKind.TECHNICAL, StepState.PASSED, SLOT),
            (StepKind.FINAL, StepState.SCHEDULING, None),
        ]
    )
    # The one difference is the link: the portal path keeps it on the step it was about.
    assert (
        StepRepo(conn).list(by_hand.application_id)[0].portal_url == "https://acme.example/mypage"
    )


# ------------------------------------------------------------------- our own mail


def test_our_reply_about_a_time_changes_no_state(conn, app) -> None:
    apply(
        conn,
        app,
        mail(conn, category=EmailCategory.INTERVIEW, at=D1, state=MailState.SCHEDULING),
        D1,
    )
    change = apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.INTERVIEW,
            at=D1 + timedelta(hours=3),
            state=MailState.SCHEDULING,
            direction=Direction.OUTBOUND,
        ),
        D1 + timedelta(hours=3),
    )
    assert change.touched is False
    assert board(conn, app) == [(None, StepState.SCHEDULING, None)]


def test_our_mail_handing_in_a_task_records_the_day_and_nothing_else(conn, app) -> None:
    deadline = D1 + timedelta(days=7)
    task = mail(conn, category=EmailCategory.TASK, at=D1, kind=StepKind.TASK)
    task = task.model_copy(update={"deadline_iso": deadline.isoformat()})
    apply(conn, app, task, D1)
    handed_in = datetime(2026, 9, 5, 16, 0, tzinfo=UTC)  # 01:00 on the 6th in Tokyo
    apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.TASK,
            at=handed_in,
            direction=Direction.OUTBOUND,
        ),
        handed_in,
    )
    step = only(conn, app)
    assert step.state is StepState.SET  # still waiting for the company
    assert step.submitted_on == "2026-09-06"  # the local date, not the UTC one
    assert step.deadline_at == deadline


# ------------------------------------------------------------------- a reminder is a safety net


def test_a_reminder_is_ignored_when_the_meeting_is_already_known(conn, app) -> None:
    apply(
        conn,
        app,
        mail(conn, category=EmailCategory.INTERVIEW, at=D1, state=MailState.SET, when=SLOT),
        D1,
    )
    before = board(conn, app)
    change = apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.INTERVIEW,
            at=SLOT - timedelta(days=1),
            state=MailState.REMINDER,
            when=SLOT,
        ),
        SLOT - timedelta(days=1),
    )
    assert change.touched is False
    assert board(conn, app) == before


def test_a_reminder_creates_the_meeting_when_nothing_else_did(conn, app) -> None:
    """How two real interviews reached the board: only the reminder was ever classified."""
    change = apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.INTERVIEW,
            at=SLOT - timedelta(days=1),
            state=MailState.REMINDER,
            when=SLOT,
        ),
        SLOT - timedelta(days=1),
    )
    assert change.created
    assert board(conn, app) == [(None, StepState.SET, SLOT)]


# ------------------------------------------------------------------- dates


def test_a_steps_date_is_the_local_date_the_mail_arrived(conn, app) -> None:
    """08:00 in Tokyo is 23:00 the day before in UTC; the step must not fall back a day."""
    morning = datetime(2026, 9, 2, 8, 0) - JST  # naive JST -> UTC instant
    arrived = morning.replace(tzinfo=UTC)
    apply(
        conn,
        app,
        mail(conn, category=EmailCategory.INTERVIEW, at=arrived, state=MailState.SCHEDULING),
        arrived,
    )
    step = only(conn, app)
    assert arrived.date().isoformat() == "2026-09-01"
    assert step.occurred_on == "2026-09-02"
    # A date, not a timestamp: only scheduled_at keeps a clock time.
    assert len(step.occurred_on) == len("YYYY-MM-DD")


def test_the_date_comes_from_the_mail_not_from_when_it_was_processed(conn, app) -> None:
    old = datetime(2025, 4, 1, 3, 0, tzinfo=UTC)
    apply(
        conn,
        app,
        mail(conn, category=EmailCategory.INTERVIEW, at=old, state=MailState.SCHEDULING),
        old,
    )
    assert only(conn, app).occurred_on == "2025-04-01"


def test_a_hand_entered_state_carries_the_hand_entered_date(conn, app) -> None:
    """And a failure entered by hand ends the process the way a rejection letter would."""
    apply(
        conn,
        app,
        mail(conn, category=EmailCategory.INTERVIEW, at=D1, state=MailState.SET, when=SLOT),
        D1,
    )
    said = datetime(2026, 9, 14, 15, 0, tzinfo=UTC)  # 00:00 on the 15th in Tokyo
    step = steps.override(
        conn, only(conn, app).step_id, state=StepState.FAILED, occurred_at=said, tz=TZ
    )
    assert step.state is StepState.FAILED
    assert step.auto_state is StepState.SET  # the mail's reading is kept; the human's wins
    assert step.occurred_on == "2026-09-15"
    manual = [
        e for e in EventRepo(conn).list_for(app.application_id) if e.source is EventSource.MANUAL
    ]
    assert [(e.event_type, e.occurred_at) for e in manual] == [(EventType.REJECTION, said)]
    after = ApplicationRepo(conn).get(app.application_id)
    assert after is not None and after.auto_status is ApplicationStatus.REJECTED


# ------------------------------------------------------------------- the calendar


def test_a_calendar_entry_gives_the_open_step_its_time(conn, app) -> None:
    apply(
        conn,
        app,
        mail(
            conn,
            category=EmailCategory.INTERVIEW,
            at=D1,
            state=MailState.SCHEDULING,
            kind=StepKind.TECHNICAL,
        ),
        D1,
    )
    steps.calendar_meeting(
        conn,
        application_id=app.application_id,
        kind=StepKind.TECHNICAL,
        starts_at=SLOT,
        tz=TZ,
    )
    assert board(conn, app) == [(StepKind.TECHNICAL, StepState.SET, SLOT)]


# ------------------------------------------------------------------- through the pipeline


def _scheduling_mail(gmail_id: str):
    return make_record(
        gmail_id,
        from_addr="acme@snar.jp",
        from_name="Acme 採用担当",
        subject="【Acme】面接日程調整のお願い",
        body="下記候補日よりご都合のよい日時をお知らせください。",
        language="ja",
    )


def test_a_trusted_reading_moves_its_step_through_the_pipeline(conn, rs, campaign, app) -> None:
    result = pipeline.process_message(
        conn,
        rs=rs,
        message=_stored(conn, _scheduling_mail("p1")),
        campaign=campaign,
        tz=TZ,
    )
    assert result.application_id == app.application_id
    assert result.needs_review is False
    assert board(conn, app) == [(None, StepState.SCHEDULING, None)]


def test_a_low_confidence_reading_waits_for_the_human_to_move_its_step(
    conn, rs, campaign, app
) -> None:
    """A step moved on a wrong guess has no clean undo, so it moves on the verdict instead."""
    message = _stored(conn, _scheduling_mail("p2"))
    result = pipeline.process_message(
        conn,
        rs=rs,
        message=message,
        campaign=campaign,
        demoted=frozenset({"japan:sonar_from"}),  # caps confidence below the threshold
        tz=TZ,
    )
    assert result.application_id == app.application_id
    assert result.needs_review is True
    assert board(conn, app) == []

    review.accept(conn, message.msg_id, rs=rs, campaign=campaign, review_threshold=0.7)
    assert board(conn, app) == [(None, StepState.SCHEDULING, None)]


def _stored(conn: sqlite3.Connection, record):
    msg_id, _ = EmailRepo(conn).upsert(record)
    stored = EmailRepo(conn).get(msg_id)
    assert stored is not None
    return stored


# ------------------------------------------------------------------- company names


def test_renaming_a_company_teaches_both_spellings(conn, rs) -> None:
    """Renaming to M3 says both names mean this company; the next mail saying M3 must resolve."""
    company_id = pipeline.create_company(conn, rs=rs, name="Acme Holdings")
    CompanyRepo(conn).rename(company_id, "AH", actor="user", source="test")
    aliases = {
        str(r["alias_norm"])
        for r in conn.execute(
            "SELECT alias_norm FROM company_alias WHERE company_id = ? AND kind = 'name'",
            (company_id,),
        )
    }
    assert {"acme holdings", "ah"} <= aliases
