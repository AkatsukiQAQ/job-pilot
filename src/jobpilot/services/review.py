"""The review queue: what the rules were unsure about, and the three ways to settle it.

A verdict touches five tables at once -- application, application_event, email_classification,
company_alias and rule_stat -- so all three paths live here and each runs in one transaction.

Deciding a message is also how the rules improve. Every verdict is credited to the rule that
fired, and a rule whose observed precision falls far enough stops auto-applying without anyone
editing a YAML file (services/pipeline.demoted_rules).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from jobpilot.classify.rules import RuleSet
from jobpilot.domain import (
    KIND_DEFAULT_TRACK,
    NON_PROCESS_CATEGORIES,
    VERDICT_ACCEPTED,
    VERDICT_CORRECTED,
    VERDICT_REJECTED,
    Application,
    ApplicationCreate,
    Campaign,
    EmailCategory,
    EmailClassification,
    EmailMessage,
    EventCreate,
    EventSource,
    EventType,
    Origin,
    Outcome,
    Track,
    default_event,
)
from jobpilot.services import pipeline, resolve, status, steps
from jobpilot.store.db import transaction
from jobpilot.store.repo import (
    ApplicationRepo,
    ClassificationRepo,
    CompanyRepo,
    EmailAccountRepo,
    EmailRepo,
    EventRepo,
    RuleRepo,
)

SOURCE = "web"
MAX_CANDIDATES = 3


class ReviewItemMissing(KeyError):
    """No pending review item for this message."""


class AlreadyDecided(RuntimeError):
    """This message already carries a human verdict."""


class TargetRequired(ValueError):
    """A correction needs either an existing application or a company name to create one."""


@dataclass
class Candidate:
    application_id: int
    company: str
    role: str | None


@dataclass
class ReviewItem:
    """One row of the queue, shaped for the review page."""

    msg_id: int
    account_id: int
    account_email: str
    subject: str
    from_domain: str | None
    received_at: datetime
    category: str
    confidence: float
    company: str | None
    stage: str | None
    review_reason: str | None
    application_id: int | None
    event_id: int | None
    candidates: list[Candidate] = field(default_factory=list)
    # The details the six categories do not carry; without them "result" alone does not say
    # whether the queue is asking about a rejection or an offer.
    outcome: str | None = None
    mail_state: str | None = None
    step_kind: str | None = None


def list_queue(
    conn: sqlite3.Connection,
    *,
    rs: RuleSet,
    campaign: Campaign | None,
    limit: int = 100,
    account_id: int | None = None,
    category: str | None = None,
) -> list[ReviewItem]:
    """Undecided low-confidence classifications, newest first, with candidate applications."""
    emails = EmailRepo(conn)
    accounts = {a.account_id: a.email for a in EmailAccountRepo(conn).list()}
    out: list[ReviewItem] = []
    for classification in ClassificationRepo(conn).list_needs_review(limit=limit):
        message = emails.get(classification.msg_id)
        if message is None:
            continue
        if account_id is not None and message.account_id != account_id:
            continue
        if category is not None and classification.category != category:
            continue
        out.append(
            ReviewItem(
                msg_id=message.msg_id,
                account_id=message.account_id,
                account_email=accounts.get(message.account_id, ""),
                # The scrubbed column: REQUIREMENTS 3.8 keeps recruiter addresses and phone
                # numbers off the screen, and a subject almost never contains either, so this
                # reads identically to the raw subject in practice.
                subject=message.subject_public or message.subject,
                from_domain=message.from_domain,
                received_at=datetime.fromtimestamp(message.internal_date_ms / 1000, tz=UTC),
                category=classification.category.value,
                outcome=classification.outcome.value if classification.outcome else None,
                mail_state=classification.mail_state.value if classification.mail_state else None,
                step_kind=classification.step_kind.value if classification.step_kind else None,
                confidence=classification.confidence,
                company=classification.company,
                stage=classification.stage,
                review_reason=(
                    classification.review_reason.value if classification.review_reason else None
                ),
                application_id=classification.application_id,
                event_id=classification.event_id,
                candidates=_candidates(conn, rs=rs, campaign=campaign, row=classification),
            )
        )
    return out


def count_pending(conn: sqlite3.Connection) -> int:
    return ClassificationRepo(conn).count_needs_review()


def _candidates(
    conn: sqlite3.Connection,
    *,
    rs: RuleSet,
    campaign: Campaign | None,
    row: EmailClassification,
) -> list[Candidate]:
    """Up to three applications this message might belong to, best guess first."""
    if campaign is None:
        return []
    applications = ApplicationRepo(conn)
    companies = CompanyRepo(conn)
    company_ids: list[int] = []
    for entry in row.candidates or []:
        value = entry.get("company_id")
        if isinstance(value, int):
            company_ids.append(value)
    if not company_ids and row.company:
        found = resolve.resolve_company(conn, rs=rs, name_text=row.company, slug=row.company_slug)
        if found.company is not None:
            company_ids.append(found.company.company_id)

    picked: dict[int, Candidate] = {}

    def add(app: Application) -> None:
        if app.application_id in picked or len(picked) >= MAX_CANDIDATES:
            return
        company = companies.get(app.company_id)
        picked[app.application_id] = Candidate(
            application_id=app.application_id,
            company=company.name if company else "",
            role=app.role,
        )

    if row.application_id is not None:
        linked = applications.get(row.application_id)
        if linked is not None:
            add(linked)
    for company_id in company_ids:
        for app in applications.list_for_campaign(campaign.campaign_id):
            if app.company_id == company_id:
                add(app)
    # Candidate applications the classifier already proposed by id.
    for entry in row.candidates or []:
        value = entry.get("application_id")
        if isinstance(value, int):
            app = applications.get(value)
            if app is not None:
                add(app)
    return list(picked.values())


def _pending(conn: sqlite3.Connection, msg_id: int) -> tuple[EmailClassification, EmailMessage]:
    row = ClassificationRepo(conn).get(msg_id)
    if row is None:
        raise ReviewItemMissing(msg_id)
    if row.user_verdict is not None:
        raise AlreadyDecided(msg_id)
    message = EmailRepo(conn).get(msg_id)
    if message is None:
        raise ReviewItemMissing(msg_id)
    return row, message


def _occurred_at(message: EmailMessage) -> datetime:
    return datetime.fromtimestamp(message.internal_date_ms / 1000, tz=UTC)


def _drop_event(
    conn: sqlite3.Connection, row: EmailClassification, review_threshold: float
) -> None:
    """Remove the automatic event this classification wrote, if it is still undecided.

    A hard delete rather than a tombstone (decision D38): leaving a wrong stage on the wrong
    application is worse than a gap in an append-only ledger, and EventRepo.delete keeps the
    whole row in audit_log.before_json so nothing is actually lost.
    """
    if row.event_id is None:
        return
    events = EventRepo(conn)
    event = events.get(row.event_id)
    if event is None or not status.is_pending(event, review_threshold):
        return  # already confirmed or edited by the user; leave it alone
    events.delete(row.event_id, actor="user", source=SOURCE)
    status.recompute(conn, event.application_id, source=SOURCE, review_threshold=review_threshold)


def _write_event(
    conn: sqlite3.Connection,
    *,
    message: EmailMessage,
    row: EmailClassification,
    application_id: int,
    review_threshold: float,
) -> int | None:
    """Append the confirmed event for a decided message and re-derive the status."""
    event_type = row.event_type or EventType.NOTE
    event, _ = EventRepo(conn).add_idempotent(
        EventCreate(
            application_id=application_id,
            event_type=event_type,
            occurred_at=_occurred_at(message),
            source=EventSource.GMAIL,
            source_ref=f"gmail:{message.account_id}:{message.gmail_id}",
            confidence=row.confidence,
            summary=(message.subject_public or message.subject)[: pipeline.SUMMARY_MAX] or None,
            user_confirmed=True,
        ),
        actor="user",
        source=SOURCE,
    )
    if not event.user_confirmed:
        EventRepo(conn).confirm(event.event_id, actor="user", source=SOURCE)
    status.recompute(conn, application_id, source=SOURCE, review_threshold=review_threshold)
    return event.event_id


def _move_step(
    conn: sqlite3.Connection,
    *,
    rs: RuleSet,
    row: EmailClassification,
    message: EmailMessage,
    application_id: int,
) -> None:
    """Move the process on by a message a human just confirmed.

    The pipeline only moves steps on readings it trusts; everything that went through this queue
    reaches its step here, at the moment of the verdict, read the way the human left it. That is
    also why nothing has to be undone on a correction: the wrong reading never moved anything.
    """
    steps.resolve(
        conn,
        application_id=application_id,
        create=row,
        occurred_at=_occurred_at(message),
        next_round=EmailCategory.INTERVIEW.value in (row.scores or {}),
        tz=rs.default_tz,
        actor="user",
        source=SOURCE,
    )


def _candidate_company(row: EmailClassification) -> int | None:
    """The company the classifier resolved, carried in candidates_json alongside the names."""
    for entry in row.candidates or []:
        value = entry.get("company_id")
        if isinstance(value, int):
            return value
    return None


def _target_application(
    conn: sqlite3.Connection,
    *,
    rs: RuleSet,
    campaign: Campaign,
    row: EmailClassification,
    application_id: int | None,
    company_name: str | None,
    track: Track | None,
) -> Application:
    """The application a verdict points at, creating company and row when the user names one."""
    applications = ApplicationRepo(conn)
    if application_id is not None:
        found = applications.get(application_id)
        if found is None:
            raise ReviewItemMissing(application_id)
        return found

    name = (company_name or row.company or "").strip()
    if name:
        company_id = pipeline.create_company(conn, rs=rs, name=name, source=SOURCE)
    else:
        # No name anywhere, but the resolver may already know whose mail this is -- that is the
        # whole of review_reason 'no_application': the company is certain, the application is
        # what is missing. Accepting then means "open one for that company".
        company_id = _candidate_company(row)
        if company_id is None:
            raise TargetRequired("no application chosen and no company name given")
    chosen_track = track or KIND_DEFAULT_TRACK[campaign.kind]
    existing = [
        a
        for a in applications.list_for_campaign(campaign.campaign_id)
        if a.company_id == company_id and a.track is chosen_track
    ]
    if existing:
        return existing[0]
    created = applications.add(
        ApplicationCreate(
            campaign_id=campaign.campaign_id,
            company_id=company_id,
            track=chosen_track,
            role=row.role,
            role_norm="",
            channel=EventSource.GMAIL.value,
            origin=Origin.AUTO,
        ),
        actor="user",
        source=SOURCE,
    )
    return created


def settle_pending(
    conn: sqlite3.Connection,
    *,
    rs: RuleSet,
    campaign: Campaign,
    review_threshold: float,
    own: frozenset[str] = frozenset(),
) -> int:
    """Re-read every undecided message now that one more company is known.

    Confirming a company is the expensive click, and a mailbox holds a dozen messages from each
    one. The alias the verdict just learned is enough for all of its siblings to resolve by
    themselves, so the queue collapses company by company instead of message by message.

    Runs outside the verdict's transaction: ``process_message`` opens its own, and re-reading a
    hundred stored messages is local work measured in milliseconds. Messages a human has ruled
    on are skipped there, and the event's source_ref keeps a second pass from writing twice.
    """
    settled = 0
    demoted = pipeline.demoted_rules(conn)
    for row in ClassificationRepo(conn).list_needs_review(limit=500):
        message = EmailRepo(conn).get(row.msg_id)
        if message is None:
            continue
        try:
            outcome = pipeline.process_message(
                conn,
                rs=rs,
                message=message,
                campaign=campaign,
                review_threshold=review_threshold,
                own_addresses=own,
                demoted=demoted,
                source=SOURCE,
            )
        except Exception:
            continue  # one unreadable message must not block the rest of the queue
        settled += int(not outcome.needs_review)
    return settled


def accept(
    conn: sqlite3.Connection,
    msg_id: int,
    *,
    rs: RuleSet,
    campaign: Campaign,
    review_threshold: float,
    application_id: int | None = None,
    company_name: str | None = None,
) -> None:
    """Confirm the classifier's conclusion, on the target the user picked if they picked one."""
    with transaction(conn):
        row, message = _pending(conn, msg_id)
        events = EventRepo(conn)
        if row.event_id is not None and events.get(row.event_id) is not None:
            events.confirm(row.event_id, actor="user", source=SOURCE)
            event = events.get(row.event_id)
            assert event is not None
            status.recompute(
                conn, event.application_id, source=SOURCE, review_threshold=review_threshold
            )
            target_id: int | None = event.application_id
            event_id: int | None = row.event_id
            if row.needs_review:
                # The pipeline attached it but held the step back (a low-confidence reading);
                # a trusted one already moved its step and must not move a second one.
                _move_step(
                    conn, rs=rs, row=row, message=message, application_id=event.application_id
                )
        else:
            application = _target_application(
                conn,
                rs=rs,
                campaign=campaign,
                row=row,
                application_id=application_id or row.application_id,
                company_name=company_name,
                track=None,
            )
            target_id = application.application_id
            event_id = _write_event(
                conn,
                message=message,
                row=row,
                application_id=target_id,
                review_threshold=review_threshold,
            )
            _move_step(conn, rs=rs, row=row, message=message, application_id=target_id)
            _learn(conn, rs=rs, row=row, message=message, company_id=application.company_id)
        ClassificationRepo(conn).set_verdict(
            msg_id, VERDICT_ACCEPTED, application_id=target_id, event_id=event_id
        )
        _credit(conn, row, confirmed=True)


def correct(
    conn: sqlite3.Connection,
    msg_id: int,
    *,
    rs: RuleSet,
    campaign: Campaign,
    review_threshold: float,
    application_id: int | None = None,
    company_name: str | None = None,
    track: Track | None = None,
    category: EmailCategory | None = None,
    outcome: Outcome | None = None,
) -> None:
    """Fix what a message is, where it belongs, or both.

    Two axes, because the rules get two different things wrong. They misread a rejection as a
    scheduling mail (the category), and they hang a message on the wrong company (the target).
    Correcting only the second left the first wrong forever: the event written here used to
    take its type from the classification the user is disputing.

    A category that stands for no step -- a newsletter, a system notice -- needs no target at
    all. Saying so is worth more than ignoring the message: an ignore teaches nothing, while
    this is recorded as what the message actually was.
    """
    classifications = ClassificationRepo(conn)
    with transaction(conn):
        row, message = _pending(conn, msg_id)
        if category is not None:
            # The details belonged to the reading being replaced. They survive only when the
            # category stays the same -- a scheduling mail corrected to a fixed time keeps its
            # kind -- and a result's outcome always comes from the human, never from the guess.
            same = category is EmailCategory(row.category)
            state = row.mail_state if same else None
            kind = row.step_kind if same else None
            chosen = outcome if category is EmailCategory.RESULT else None
            event_type = default_event(
                category, state=state, outcome=chosen, kind=kind, direction=row.direction
            )
            classifications.set_category(
                msg_id,
                category=category,
                event_type=event_type,
                outcome=chosen,
                mail_state=state,
                step_kind=kind,
            )
            row.category = category
            row.event_type = event_type
            row.outcome = chosen
            row.mail_state = state
            row.step_kind = kind

        # A newsletter, a system notice or plain "none of our business" belongs to no process,
        # so there is nothing to attach it to. Everything else still needs a target, including
        # the categories that write no event of their own: a result notice on the right
        # company's timeline is worth a line, and that is what the NOTE fallback is for.
        needs_target = EmailCategory(row.category) not in NON_PROCESS_CATEGORIES
        if needs_target and application_id is None and not (company_name or "").strip():
            raise TargetRequired("choose an application or name a company")

        _drop_event(conn, row, review_threshold)
        if not needs_target:
            classifications.set_verdict(
                msg_id, VERDICT_CORRECTED, application_id=None, event_id=None
            )
            _credit(conn, row, confirmed=False)
            return

        application = _target_application(
            conn,
            rs=rs,
            campaign=campaign,
            row=row,
            application_id=application_id,
            company_name=company_name,
            track=track,
        )
        event_id = _write_event(
            conn,
            message=message,
            row=row,
            application_id=application.application_id,
            review_threshold=review_threshold,
        )
        _move_step(conn, rs=rs, row=row, message=message, application_id=application.application_id)
        _learn(conn, rs=rs, row=row, message=message, company_id=application.company_id)
        classifications.set_verdict(
            msg_id,
            VERDICT_CORRECTED,
            application_id=application.application_id,
            event_id=event_id,
        )
        _credit(conn, row, confirmed=False)


def ignore(conn: sqlite3.Connection, msg_id: int, *, review_threshold: float) -> None:
    """Drop this one message from the queue without touching the sender's other mail."""
    with transaction(conn):
        row, _ = _pending(conn, msg_id)
        _drop_event(conn, row, review_threshold)
        ClassificationRepo(conn).set_verdict(
            msg_id, VERDICT_REJECTED, application_id=None, event_id=None
        )
        _credit(conn, row, confirmed=False)


def _learn(
    conn: sqlite3.Connection,
    *,
    rs: RuleSet,
    row: EmailClassification,
    message: EmailMessage,
    company_id: int,
) -> None:
    """Remember the spelling the user just confirmed, so the next mail resolves first try.

    The sender domain is only learned for mail the employer sent itself: an ATS or navi-site
    address belongs to the vendor, and binding it to one company would capture every other
    employer on that platform.
    """
    domain = message.from_domain if row.ats is None else None
    pipeline.learn_aliases(
        conn,
        company_id=company_id,
        rs=rs,
        name_text=row.company,
        domain=domain,
        slug=row.company_slug,
        source="user",
    )


def _credit(conn: sqlite3.Connection, row: EmailClassification, *, confirmed: bool) -> None:
    if row.rule_id:
        RuleRepo(conn).bump_verdict(row.rule_id, confirmed=confirmed)


def item_as_dict(item: ReviewItem) -> dict[str, Any]:
    return {
        "msg_id": item.msg_id,
        "account_id": item.account_id,
        "account_email": item.account_email,
        "subject": item.subject,
        "from_domain": item.from_domain,
        "received_at": item.received_at.isoformat(),
        "category": item.category,
        "outcome": item.outcome,
        "mail_state": item.mail_state,
        "step_kind": item.step_kind,
        "confidence": item.confidence,
        "company": item.company,
        "stage": item.stage,
        "review_reason": item.review_reason,
        "application_id": item.application_id,
        "candidates": [
            {"application_id": c.application_id, "company": c.company, "role": c.role}
            for c in item.candidates
        ],
    }


__all__ = [
    "AlreadyDecided",
    "Candidate",
    "ReviewItem",
    "ReviewItemMissing",
    "TargetRequired",
    "accept",
    "correct",
    "count_pending",
    "ignore",
    "item_as_dict",
    "list_queue",
]
