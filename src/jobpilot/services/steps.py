"""The steps of a selection process, and what a message does to them.

The rule this module exists to enforce: **a message either creates a step or changes one; it
never does both by accident, and most messages do neither.** The ledger in ``application_event``
records that the message arrived; this decides what it meant.

Why a step is mutable when an event is not: a result notice does not add a line to the history,
it says how a line that already exists came out. Writing "passed" as a new event and leaving the
interview as an open item is how a board ends up showing four live interviews for a process that
ended in March. So the evidence stays append-only and the step moves.

``user_state`` beats ``auto_state`` everywhere, for the reason ``user_status`` beats
``auto_status``: a human who opened the portal knows more than the mail did.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from jobpilot.domain import (
    Direction,
    EmailCategory,
    EmailClassificationCreate,
    EventCreate,
    EventSource,
    EventType,
    MailState,
    Outcome,
    SelectionStep,
    SelectionStepCreate,
    StepKind,
    StepState,
)
from jobpilot.store.repo import Actor, EventRepo, StepRepo

# How a result lands on the step it resolves.
_OUTCOME_STATE: dict[Outcome, StepState | None] = {
    Outcome.PASS: StepState.PASSED,
    Outcome.FAIL: StepState.FAILED,
    Outcome.OFFER: StepState.PASSED,  # the step that produced the offer is over and was a pass
    Outcome.PENDING: None,  # "a decision exists" settles nothing
    # Withdrawing is not failing: nobody judged the step, it was called off.
    Outcome.WITHDRAWN: StepState.CANCELLED,
}

# What an interview mail says -> what the step becomes.
_MAIL_STATE: dict[MailState, StepState] = {
    MailState.SCHEDULING: StepState.SCHEDULING,
    MailState.SET: StepState.SET,
    MailState.CHANGED: StepState.SET,
    MailState.CANCELLED: StepState.CANCELLED,
    MailState.REMINDER: StepState.SET,
}


@dataclass(frozen=True)
class StepChange:
    """What one message did, for the caller to report and for tests to assert on."""

    created: tuple[int, ...] = ()
    updated: tuple[int, ...] = ()
    ignored_reason: str | None = None

    @property
    def touched(self) -> bool:
        return bool(self.created or self.updated)


def local_date(moment: datetime, tz: str) -> str:
    """The calendar date a moment falls on where the user lives.

    Not a formatting detail: a message that arrives at 08:00 in Tokyo is the previous day in UTC,
    so a date taken from the raw timestamp would file a Monday interview under Sunday.
    """
    try:
        zone = ZoneInfo(tz)
    except Exception:
        zone = ZoneInfo("UTC")
    return moment.astimezone(zone).date().isoformat()


def _open_steps(steps: list[SelectionStep]) -> list[SelectionStep]:
    return [s for s in steps if s.is_open]


def _same_day(step: SelectionStep, when: datetime | None, tz: str) -> bool:
    if when is None or step.scheduled_at is None:
        return False
    return local_date(step.scheduled_at, tz) == local_date(when, tz)


def _match_for_interview(
    steps: list[SelectionStep], *, kind: StepKind | None, when: datetime | None, tz: str
) -> SelectionStep | None:
    """Which open step an interview message is talking about.

    Three readings in order of strength: the same day, the same kind, or -- failing both -- the
    one open step there is. Two open steps and no way to tell them apart means we guess nothing
    and let a new step be created rather than move the wrong one.
    """
    candidates = _open_steps(steps)
    if not candidates:
        return None
    same_day = [s for s in candidates if _same_day(s, when, tz)]
    if same_day:
        return same_day[-1]
    if kind is not None:
        same_kind = [s for s in candidates if s.kind is kind]
        if same_kind:
            return same_kind[-1]
        # A named kind that matches nothing open is a different round: say so by not matching.
        if any(s.kind is not None for s in candidates):
            return None
    return candidates[-1] if len(candidates) == 1 else None


def apply(
    conn: sqlite3.Connection,
    *,
    application_id: int,
    create: EmailClassificationCreate,
    occurred_at: datetime,
    tz: str = "UTC",
    actor: Actor = "system",
    source: str = "sync",
) -> StepChange:
    """Move the process on by one message. Returns what changed.

    ``occurred_at`` is the message's own timestamp -- never the moment we happen to process it.
    """
    repo = StepRepo(conn)
    steps = repo.list(application_id)
    category = EmailCategory(create.category)
    on = local_date(occurred_at, tz)
    when = _parse(create.event_start_iso)
    deadline = _parse(create.deadline_iso)

    if create.direction is Direction.OUTBOUND:
        return _record_reply(repo, steps, create=create, on=on, actor=actor, source=source)

    if category is EmailCategory.INTERVIEW:
        return _interview(
            repo,
            steps,
            application_id=application_id,
            kind=create.step_kind,
            state=create.mail_state or MailState.SCHEDULING,
            when=when,
            meeting_url=create.meeting_url,
            msg_id=create.msg_id,
            on=on,
            occurred_at=occurred_at,
            tz=tz,
            actor=actor,
            source=source,
        )
    if category is EmailCategory.TASK:
        return _task(
            repo,
            steps,
            application_id=application_id,
            create=create,
            on=on,
            deadline=deadline,
            actor=actor,
            source=source,
        )
    if category is EmailCategory.RESULT:
        return _result(repo, steps, create=create, on=on, actor=actor, source=source)
    if category is EmailCategory.PORTAL:
        return _portal(
            repo,
            steps,
            application_id=application_id,
            create=create,
            on=on,
            actor=actor,
            source=source,
        )
    return StepChange(ignored_reason="category changes no step")


def _close_as_passed(repo: StepRepo, step: SelectionStep, *, actor: Actor, source: str) -> int:
    repo.update(step.step_id, actor=actor, source=source, auto_state=StepState.PASSED)
    return step.step_id


def _interview(
    repo: StepRepo,
    steps: list[SelectionStep],
    *,
    application_id: int,
    kind: StepKind | None,
    state: MailState,
    when: datetime | None,
    meeting_url: str | None,
    msg_id: int | None,
    on: str,
    occurred_at: datetime,
    tz: str,
    actor: Actor,
    source: str,
) -> StepChange:
    match = _match_for_interview(steps, kind=kind, when=when, tz=tz)

    if state is MailState.REMINDER:
        # A reminder is a safety net, not news. It speaks only when the meeting it is reminding
        # us of left no other trace -- which is exactly how two interviews reached the board
        # with no invitation ever having been classified.
        if match is not None or any(_same_day(s, when, tz) for s in steps):
            return StepChange(ignored_reason="the meeting is already on the board")
        created = repo.add(
            SelectionStepCreate(
                application_id=application_id,
                seq=repo.next_seq(application_id),
                kind=kind,
                auto_state=StepState.SET if when else StepState.SCHEDULING,
                occurred_on=on,
                scheduled_at=when,
                meeting_url=meeting_url,
                source_msg_id=msg_id,
            ),
            actor=actor,
            source=source,
        )
        return StepChange(created=(created.step_id,))

    if match is None:
        # Being invited to the next round is how a pass usually announces itself: no letter says
        # "you passed", the next scheduling mail just arrives. So a meeting that already took
        # place is closed as passed when a different one is opened after it. Only one that had a
        # time and whose time is over -- a step still waiting for a time may be a parallel track.
        passed = tuple(
            _close_as_passed(repo, s, actor=actor, source=source)
            for s in _open_steps(steps)
            if s.auto_state is StepState.SET
            and s.user_state is None
            and s.scheduled_at is not None
            and s.scheduled_at < occurred_at
        )
        created = repo.add(
            SelectionStepCreate(
                application_id=application_id,
                seq=repo.next_seq(application_id),
                kind=kind,
                auto_state=_MAIL_STATE[state],
                occurred_on=on,
                scheduled_at=when,
                meeting_url=meeting_url,
                source_msg_id=msg_id,
            ),
            actor=actor,
            source=source,
        )
        return StepChange(created=(created.step_id,), updated=passed)

    fields: dict[str, object] = {"auto_state": _MAIL_STATE[state]}
    if when is not None:
        fields["scheduled_at"] = when
    if meeting_url:
        fields["meeting_url"] = meeting_url
    if kind is not None and match.kind is None:
        fields["kind"] = kind
    if msg_id is not None:
        fields["source_msg_id"] = msg_id
    repo.update(match.step_id, actor=actor, source=source, **fields)
    return StepChange(updated=(match.step_id,))


def _task(
    repo: StepRepo,
    steps: list[SelectionStep],
    *,
    application_id: int,
    create: EmailClassificationCreate,
    on: str,
    deadline: datetime | None,
    actor: Actor,
    source: str,
) -> StepChange:
    open_tasks = [s for s in _open_steps(steps) if s.kind is StepKind.TASK]
    if open_tasks:
        step = open_tasks[-1]
        fields: dict[str, object] = {"source_msg_id": create.msg_id}
        if deadline is not None:
            fields["deadline_at"] = deadline
        repo.update(step.step_id, actor=actor, source=source, **fields)
        return StepChange(updated=(step.step_id,))
    created = repo.add(
        SelectionStepCreate(
            application_id=application_id,
            seq=repo.next_seq(application_id),
            kind=create.step_kind or StepKind.TASK,
            auto_state=StepState.SET,
            occurred_on=on,
            deadline_at=deadline,
            portal_url=create.portal_url,
            source_msg_id=create.msg_id,
        ),
        actor=actor,
        source=source,
    )
    return StepChange(created=(created.step_id,))


def _result(
    repo: StepRepo,
    steps: list[SelectionStep],
    *,
    create: EmailClassificationCreate,
    on: str,
    actor: Actor,
    source: str,
) -> StepChange:
    """Resolve the most recent open step. Never adds one: a result is about a step that ran."""
    state = _OUTCOME_STATE.get(create.outcome) if create.outcome else None
    if state is None:
        return StepChange(ignored_reason="the result does not say which way it went")
    candidates = _open_steps(steps)
    if not candidates:
        return StepChange(ignored_reason="no open step to resolve")
    step = candidates[-1]
    repo.update(
        step.step_id,
        actor=actor,
        source=source,
        auto_state=state,
        occurred_on=step.occurred_on or on,
    )
    return StepChange(updated=(step.step_id,))


def _portal(
    repo: StepRepo,
    steps: list[SelectionStep],
    *,
    application_id: int,
    create: EmailClassificationCreate,
    on: str,
    actor: Actor,
    source: str,
) -> StepChange:
    """A portal notice changes no state -- the answer is on the site, and only a human can read
    it. It attaches the link to the step it is about so there is one click between the board and
    the page that actually says something."""
    if not create.portal_url:
        return StepChange(ignored_reason="portal notice with no link")
    candidates = _open_steps(steps)
    if candidates:
        step = candidates[-1]
        if step.portal_url == create.portal_url:
            return StepChange(ignored_reason="the link is already on the step")
        repo.update(step.step_id, actor=actor, source=source, portal_url=create.portal_url)
        return StepChange(updated=(step.step_id,))
    created = repo.add(
        SelectionStepCreate(
            application_id=application_id,
            seq=repo.next_seq(application_id),
            kind=create.step_kind,
            auto_state=StepState.SCHEDULING,
            occurred_on=on,
            portal_url=create.portal_url,
            source_msg_id=create.msg_id,
        ),
        actor=actor,
        source=source,
    )
    return StepChange(created=(created.step_id,))


def _record_reply(
    repo: StepRepo,
    steps: list[SelectionStep],
    *,
    create: EmailClassificationCreate,
    on: str,
    actor: Actor,
    source: str,
) -> StepChange:
    """Our own mail never changes a state.

    Replying with three possible times does not fix a time -- the company still has to answer.
    What our mail does settle is when we handed a task in, and that the ball is in their court,
    which is what a follow-up rule needs to tell "they are slow" from "I never replied".
    """
    if EmailCategory(create.category) is not EmailCategory.TASK:
        return StepChange(ignored_reason="our reply changes no state")
    open_tasks = [s for s in _open_steps(steps) if s.kind is StepKind.TASK]
    if not open_tasks:
        return StepChange(ignored_reason="no task to mark as handed in")
    step = open_tasks[-1]
    repo.update(step.step_id, actor=actor, source=source, submitted_on=on)
    return StepChange(updated=(step.step_id,))


def calendar_meeting(
    conn: sqlite3.Connection,
    *,
    application_id: int,
    kind: StepKind | None,
    starts_at: datetime,
    meeting_url: str | None = None,
    tz: str = "UTC",
    actor: Actor = "system",
    source: str = "gcal",
) -> StepChange:
    """A calendar entry for this process: the meeting is fixed, and this is its time.

    The calendar is the one source that reliably knows when an interview is -- the mail that set
    it up often only says "as agreed" -- so it moves the step exactly the way a confirmation mail
    would, through the same matching: same day, then same kind, then the one open step.
    """
    repo = StepRepo(conn)
    return _interview(
        repo,
        repo.list(application_id),
        application_id=application_id,
        kind=kind,
        state=MailState.SET,
        when=starts_at,
        meeting_url=meeting_url,
        msg_id=None,
        on=local_date(starts_at, tz),
        occurred_at=starts_at,
        tz=tz,
        actor=actor,
        source=source,
    )


def open_next(
    conn: sqlite3.Connection,
    *,
    application_id: int,
    kind: StepKind | None,
    occurred_at: datetime,
    tz: str = "UTC",
    msg_id: int | None = None,
    actor: Actor = "system",
    source: str = "sync",
) -> StepChange:
    """Open the round a result announced, waiting for a time.

    Skipped when an open step of that kind already exists: the scheduling mail for the next round
    often arrives before the result that implied it, and the round must not appear twice.
    """
    repo = StepRepo(conn)
    if any(s.is_open and (kind is None or s.kind is kind) for s in repo.list(application_id)):
        return StepChange(ignored_reason="the next round is already open")
    created = repo.add(
        SelectionStepCreate(
            application_id=application_id,
            seq=repo.next_seq(application_id),
            kind=kind,
            auto_state=StepState.SCHEDULING,
            occurred_on=local_date(occurred_at, tz),
            source_msg_id=msg_id,
        ),
        actor=actor,
        source=source,
    )
    return StepChange(created=(created.step_id,))


def resolve(
    conn: sqlite3.Connection,
    *,
    application_id: int,
    create: EmailClassificationCreate,
    occurred_at: datetime,
    next_round: bool = False,
    next_kind: StepKind | None = None,
    tz: str = "UTC",
    actor: Actor = "system",
    source: str = "sync",
) -> StepChange:
    """A result, and the round it opens if it opens one.

    The single entry point for "this step came out like this": a result notice in the mail, and
    the form a human fills in after reading the portal, both come here -- so the two cannot drift
    into two different behaviours for the same news. A pass opens the next round when one is
    named; an offer opens the offer meeting only when asked to, because most offers have none.
    """
    first = apply(
        conn,
        application_id=application_id,
        create=create,
        occurred_at=occurred_at,
        tz=tz,
        actor=actor,
        source=source,
    )
    outcome = create.outcome
    opens = (outcome is Outcome.PASS and next_round) or (
        outcome is Outcome.OFFER and next_kind is StepKind.OFFER_MEETING
    )
    if not opens:
        return first
    second = open_next(
        conn,
        application_id=application_id,
        kind=next_kind,
        occurred_at=occurred_at,
        tz=tz,
        msg_id=create.msg_id,
        actor=actor,
        source=source,
    )
    return StepChange(
        created=first.created + second.created,
        updated=first.updated + second.updated,
        ignored_reason=first.ignored_reason if not (first.touched or second.touched) else None,
    )


def override(
    conn: sqlite3.Connection,
    step_id: int,
    *,
    state: StepState,
    occurred_at: datetime,
    tz: str = "UTC",
    actor: Actor = "user",
    source: str = "web",
) -> SelectionStep:
    """What the human says this step came to. Beats anything a message decided.

    ``occurred_at`` is required and comes from the human: a hand-entered fact carries the date
    the human gave it, never the moment the button was pressed. A decisive state also goes into
    the ledger as a manual event, so the application's status -- derived from the ledger --
    follows without a second source of truth: a step marked failed by hand makes the process
    rejected the same way a rejection letter does.
    """
    repo = StepRepo(conn)
    step = repo.update(
        step_id,
        actor=actor,
        source=source,
        user_state=state,
        occurred_on=local_date(occurred_at, tz),
    )
    event = _OVERRIDE_EVENT.get(state)
    if event is not None:
        from jobpilot.services import status

        EventRepo(conn).add_idempotent(
            EventCreate(
                application_id=step.application_id,
                event_type=event,
                occurred_at=occurred_at,
                source=EventSource.MANUAL,
                source_ref=f"step:{step.step_id}:{state.value}",
                confidence=1.0,
                summary=None,
                user_confirmed=True,
            ),
            actor=actor,
            source=source,
        )
        status.recompute(conn, step.application_id, source=source)
    return step


_OVERRIDE_EVENT: dict[StepState, EventType] = {
    StepState.PASSED: EventType.PASS,
    StepState.FAILED: EventType.REJECTION,
}


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


__all__ = [
    "StepChange",
    "apply",
    "calendar_meeting",
    "local_date",
    "open_next",
    "override",
    "resolve",
]
