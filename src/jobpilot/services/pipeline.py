"""One message in, one classification (and maybe one event) out.

The module has two halves, the same split ``services/status.py`` uses:

* ``classify_message`` is pure. Given the compiled rules and a stored message it returns the
  ``EmailClassificationCreate`` the rules imply. That object is the seam a later LLM tier would
  fill (decision D37), so nothing else in the pipeline needs to change when it arrives.
* ``process_message`` is one transaction: resolve the company, find the application the message
  belongs to, append the event, re-derive the status, store the classification. It never opens
  an application of its own (decision D40); a message that matches none waits for a human.

Re-running either half over the same message changes nothing: the event's UNIQUE key includes
the Gmail id, and a message whose classification already carries a human verdict is skipped.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo

from jobpilot import domain
from jobpilot.classify import extract, phrases, pii
from jobpilot.classify import triage as triage_port
from jobpilot.classify.rules import RuleSet, SenderHit, UrlHit, match_sender, match_urls
from jobpilot.classify.rules import phrase_rule_id as _phrase_rule_id
from jobpilot.classify.triage import Triager, TriageRequest, TriageVerdict
from jobpilot.connectors.gmail.parse import get_address, get_body_urls
from jobpilot.domain import (
    DEFAULT_REVIEW_THRESHOLD,
    KIND_DEFAULT_TRACK,
    NON_PROCESS_CATEGORIES,
    STATUS_RANK,
    VERDICT_REJECTED,
    AliasKind,
    Application,
    ApplicationStatus,
    Campaign,
    ClassifyMethod,
    CompanyCreate,
    Direction,
    EmailCategory,
    EmailClassification,
    EmailClassificationCreate,
    EmailMessage,
    EmailMessageCreate,
    EventCreate,
    EventSource,
    EventType,
    MailState,
    Outcome,
    ReviewReason,
    StepKind,
    Track,
)
from jobpilot.services import resolve, status, steps
from jobpilot.store.db import transaction
from jobpilot.store.repo import (
    ApplicationRepo,
    AutoUpdate,
    ClassificationRepo,
    CompanyRepo,
    EmailRepo,
    EventRepo,
    LlmCallRepo,
    RuleRepo,
)

SOURCE = "sync"
# llm_call_log.purpose: which spend this was. The column's comment in 0001 names this one.
LLM_PURPOSE_CLASSIFY = "email_classify"
SUMMARY_MAX = 120  # application_event.summary column limit

# Confidence a deterministic rule alone is worth, before the phrase tier agrees or disagrees.
SENDER_CATEGORY_CONFIDENCE = 0.90
AGREEMENT_BONUS = 0.05
MAX_CONFIDENCE = 0.95
# The sender template and the body disagree: the body usually wins, but never unreviewed.
CONFLICT_CAP = 0.65
PLATFORM_ONLY_CONFIDENCE = 0.40
UNKNOWN_CONFIDENCE = 0.30
NEWSLETTER_CONFIDENCE = 0.80
SELF_SENT_CONFIDENCE = 1.0
# Phrase score -> confidence, highest step first.
SCORE_STEPS: tuple[tuple[float, float], ...] = (
    (4.0, 0.92),
    (2.5, 0.82),
    (1.5, 0.75),
    (0.8, 0.55),
)
FLOOR_CONFIDENCE = 0.40
# A rule needs this many verdicts before its observed precision may demote it (ARCHITECTURE 5.1).
DEMOTION_MIN_VERDICTS = 20
DEMOTION_PRECISION = 0.90

# Lives in status.py because the status engine has to know which to-do means "the ball is with
# the user" (services/status.is_ghosted); re-exported here for the callers that write it.
NEXT_ACTION_PORTAL = status.NEXT_ACTION_PORTAL


@dataclass
class ProcessResult:
    """What one message did to the database."""

    msg_id: int
    category: EmailCategory
    application_id: int | None = None
    event_id: int | None = None
    created_event: bool = False
    needs_review: bool = False
    skipped: bool = False


def _score_confidence(score: float) -> float:
    for threshold, confidence in SCORE_STEPS:
        if score >= threshold:
            return confidence
    return FLOOR_CONFIDENCE


def demoted_rules(conn: sqlite3.Connection) -> frozenset[str]:
    """Rules whose observed precision has fallen below the auto-apply bar.

    Their classifications still record an event, but capped below the review threshold, so the
    event waits for a verdict instead of moving a status (ARCHITECTURE 5.1).
    """
    out: set[str] = set()
    for row in RuleRepo(conn).stats():
        # A rule that has never fired has no rule_stat row, so the outer join yields NULLs.
        confirmed = int(row["n_confirmed"] or 0)
        decided = confirmed + int(row["n_rejected"] or 0)
        if decided < DEMOTION_MIN_VERDICTS:
            continue
        if confirmed / decided < DEMOTION_PRECISION:
            out.add(str(row["rule_id"]))
    return frozenset(out)


def needs_full(
    rs: RuleSet,
    message: EmailMessage | EmailMessageCreate,
    *,
    own_addresses: frozenset[str] = frozenset(),
) -> bool:
    """Decide from headers alone whether the body is worth 20 more quota units.

    URL rules are evaluated against the snippet here, because body URLs only exist once the body
    has been fetched; the snippet is the one place a link shows up before that.
    """
    if _is_self_sent(message, own_addresses):
        # Only the user's own job-related replies, and only when the wording is unmistakable:
        # "I have submitted the assignment" is worth the twenty units, "thanks!" is not.
        outbound = phrases.score(
            rs.phrases, subject=message.subject, body=message.snippet, direction="outbound"
        )
        return bool(outbound.core_hit)
    sender = _sender_hit(rs, message)
    if sender is not None and sender.rule.gate:
        return True
    if any(hit.rule.gate for hit in match_urls(rs, get_body_urls(message.snippet))):
        return True
    result = phrases.score(rs.phrases, subject=message.subject, body=message.snippet)
    return any(
        score >= 1.0
        for category, score in result.scores.items()
        if EmailCategory(category) not in NON_PROCESS_CATEGORIES
    )


def _is_self_sent(
    message: EmailMessage | EmailMessageCreate, own_addresses: frozenset[str]
) -> bool:
    address = (message.from_addr or "").casefold()
    return bool(address and address in own_addresses) or "SENT" in message.label_ids


def _sender_hit(rs: RuleSet, message: EmailMessage | EmailMessageCreate) -> SenderHit | None:
    return match_sender(
        rs,
        from_addr=message.from_addr,
        from_name=message.from_name,
        reply_to_addr=message.reply_to_addr,
        sender_addr=message.sender_addr,
        subject=message.subject,
    )


def _text_body(message: EmailMessage) -> str | None:
    """The most text there is to read. Most messages are only ever fetched as metadata, and the
    snippet is all the body they have; scoring only the subject would waste what we do hold."""
    return message.body_text or message.snippet


def _company_names(
    rs: RuleSet, message: EmailMessage | EmailMessageCreate, sender: SenderHit | None
) -> list[str]:
    """Every spelling of the company this message offers, best first.

    Two names are never taken. A relay's display name and domain belong to the platform, so only
    its subject convention counts. And a display name that reads as a person names the recruiter,
    not the employer: taking it would split one company into a row per person who writes. Such a
    message goes to the review queue instead, where one verdict teaches the sender domain.
    """
    if sender is not None and sender.rule.company:
        return [sender.rule.company]

    # The raw bracket decides whether it is a company at all (a legal form is the proof); the
    # cleaned form is what gets proposed, so a subject prefix does not reach the board with its
    # legal form still attached the way the display name never does.
    subject_raw = resolve.company_from_subject(rs, message.subject)
    subject_name = resolve.clean_display_name(rs, subject_raw) if subject_raw else None
    if sender is not None and (sender.rule.relay or sender.rule.company_from == "subject"):
        return [subject_name] if subject_name else []

    display = resolve.clean_display_name(rs, message.from_name)
    person = pii.looks_like_person(
        message.from_name or "",
        address=message.from_addr,
        suffix_tokens=rs.suffix_tokens(),
        require_all=False,
    ) or resolve.looks_like_mailbox_handle(message.from_name or "", message.from_addr)
    if display and (person or resolve.is_platform_name(rs, display)):
        display = None

    out = [n for n in (display,) if n]
    # A bracketed subject prefix is only a company when it says so itself or agrees with the
    # display name: real inboxes put "important", "closing soon" and a seat count in there too.
    if (
        subject_name
        and subject_raw
        and (
            resolve.has_legal_form(rs, subject_raw)
            or (
                display
                and resolve.normalize_company_name(subject_name, rs.suffixes)
                == resolve.normalize_company_name(display, rs.suffixes)
            )
        )
    ):
        out.append(subject_name)
    # The display name and the subject prefix usually say the same thing; the queue should offer
    # one chip, not the same word twice.
    return list(dict.fromkeys(out))


def classify_message(
    rs: RuleSet,
    message: EmailMessage,
    *,
    own_addresses: frozenset[str] = frozenset(),
    review_threshold: float = DEFAULT_REVIEW_THRESHOLD,
    demoted: frozenset[str] = frozenset(),
    triage: Triager | None = None,
) -> tuple[EmailClassificationCreate, phrases.PhraseResult]:
    """What the rules make of one stored message, with a second opinion when they are unsure.

    Pure and offline unless a ``triage`` backend is injected -- which is the point of injecting
    it rather than importing one: the tests, the region-pack work and every default install run
    the same code path with no network in it.
    """
    sender = _sender_hit(rs, message)
    url_hits = match_urls(rs, message.body_urls)
    result = phrases.score(rs.phrases, subject=message.subject, body=_text_body(message))

    if _is_self_sent(message, own_addresses):
        return _classify_outbound(rs, message, review_threshold=review_threshold)

    # A rejection is only a rejection when a core negative phrase fired: the closing courtesy of
    # a Japanese offer letter shares most of its wording with a rejection.
    fail_key = (EmailCategory.RESULT.value, "outcome", Outcome.FAIL.value)
    if fail_key in result.details and f"{fail_key[0]}:{fail_key[2]}" not in result.core_hit:
        result.drop_detail(*fail_key)

    decision = _decide(sender, url_hits, result)
    category, confidence = decision.category, decision.confidence
    category, confidence, gated = _apply_newsletter_gate(
        category, confidence, message, sender, result
    )
    details = _details(EmailCategory(category), result, None)
    details, confidence = _resolve_outcome(
        EmailCategory(category), details, confidence, result, review_threshold
    )

    review_reason: ReviewReason | None = None
    if not decision.trusted(demoted):
        confidence = min(confidence, review_threshold - 0.01)
        review_reason = ReviewReason.UNVERIFIED_RULE

    # Only what the rules could not settle is worth asking about (decision D45): a confident
    # rule hit is cheaper, faster and auditable, and must not be overturned by a guess.
    second: TriageVerdict | None = None
    if triage is not None and _is_unsettled(category, confidence, review_threshold):
        second = _ask_triage(triage, message)
        if second is not None:
            category, confidence = second.category.value, second.confidence
            review_reason = None

    found = extract.extract(
        rs,
        body=message.body_text,
        url_hits=url_hits,
        received_at=datetime.fromtimestamp(message.internal_date_ms / 1000, tz=UTC),
        result=result,
    )
    resolved = EmailCategory(category)
    is_job_related = resolved not in NON_PROCESS_CATEGORIES
    if second is not None:
        details = _details(resolved, result, second)
    override = result.event_type(category)
    event_type = (
        EventType(override)
        if override
        else domain.default_event(
            resolved,
            state=details.mail_state,
            outcome=details.outcome,
            kind=details.step_kind,
        )
    )
    # A platform we recognise plus nothing we can read is not "no bearing on a job hunt" -- it is
    # a failure to read, and recording it as a confident `other` is how 132 messages became
    # invisible. It keeps the category and goes to a human.
    unreadable = (
        resolved is EmailCategory.OTHER
        and second is None
        and not gated
        and decision.platform_rule_id is not None
        and not result.scores
    )
    needs_review = (is_job_related or unreadable) and confidence < review_threshold
    if unreadable:
        review_reason = ReviewReason.UNREADABLE
    return (
        EmailClassificationCreate(
            msg_id=message.msg_id,
            is_job_related=is_job_related,
            category=resolved,
            direction=Direction.INBOUND,
            step_kind=details.step_kind,
            mail_state=details.mail_state,
            outcome=details.outcome,
            confidence=round(confidence, 3),
            method=ClassifyMethod.LLM if second is not None else ClassifyMethod.RULE,
            model=second.backend if second is not None else None,
            prompt_version=triage_port.PROMPT_VERSION if second is not None else None,
            company=resolve.pick_company_name(
                # The model's name is a proposal of last resort: it only gets a say when the
                # deterministic candidates came up empty, and even then a human confirms it.
                _company_names(rs, message, sender)
                or ([second.company] if second is not None and second.company else [])
            ),
            company_slug=_slug(sender, url_hits),
            ats=sender.rule.platform
            if sender
            else (url_hits[0].rule.platform if url_hits else None),
            event_type=event_type,
            action_required=bool(found.portal_url) or found.meeting_link_pending,
            deadline_iso=found.deadline.isoformat()
            if found.deadline
            else _model_time(second, resolved, EmailCategory.TASK, rs.default_tz),
            event_start_iso=_model_time(second, resolved, EmailCategory.INTERVIEW, rs.default_tz),
            meeting_url=found.meeting_url,
            meeting_link_pending=found.meeting_link_pending,
            portal_url=found.portal_url,
            language=message.language,
            rule_id=None if second is not None else decision.rule_id,
            scores=dict(result.scores) or None,
            needs_review=needs_review,
            review_reason=(review_reason or ReviewReason.LOW_CONFIDENCE) if needs_review else None,
        ),
        result,
    )


def _classify_outbound(
    rs: RuleSet, message: EmailMessage, *, review_threshold: float
) -> tuple[EmailClassificationCreate, phrases.PhraseResult]:
    """What a message the user sent says about a process they are in.

    Their own reply is often the only trace a stage leaves: the company's scheduling mail may
    come from an ATS we do not recognise, but "I'll take the first slot" went out from this
    mailbox and says plainly that the process is live. Nothing here claims anything about the
    company's decision, so the ladder is capped below the review threshold unless a core phrase
    fired -- an outbound message reports the user's own action and is theirs to confirm.
    """
    result = phrases.score(
        rs.phrases, subject=message.subject, body=_text_body(message), direction="outbound"
    )
    best = result.best()
    if best is None:
        quoted = _quoted_topic(rs, message, review_threshold=review_threshold)
        if quoted is not None:
            return quoted
        # Nothing job-related in it: a reply to a friend, a receipt, a mail to oneself.
        return (
            EmailClassificationCreate(
                msg_id=message.msg_id,
                is_job_related=False,
                category=EmailCategory.OTHER,
                direction=Direction.OUTBOUND,
                confidence=SELF_SENT_CONFIDENCE,
                method=ClassifyMethod.RULE,
                language=message.language,
            ),
            result,
        )

    category, score = best
    confidence = _score_confidence(score)
    if category not in result.core_hit:
        confidence = min(confidence, review_threshold - 0.01)
    resolved = EmailCategory(category)
    details = _details(resolved, result, None)
    override = result.event_type(category)
    needs_review = confidence < review_threshold
    return (
        EmailClassificationCreate(
            msg_id=message.msg_id,
            is_job_related=True,
            category=resolved,
            direction=Direction.OUTBOUND,
            step_kind=details.step_kind,
            mail_state=details.mail_state,
            outcome=details.outcome,
            confidence=round(confidence, 3),
            method=ClassifyMethod.RULE,
            event_type=EventType(override)
            if override
            else domain.default_event(
                resolved,
                state=details.mail_state,
                outcome=details.outcome,
                kind=details.step_kind,
                direction=Direction.OUTBOUND,
            ),
            language=message.language,
            scores=dict(result.scores) or None,
            needs_review=needs_review,
            review_reason=ReviewReason.LOW_CONFIDENCE if needs_review else None,
        ),
        result,
    )


def _quoted_topic(
    rs: RuleSet, message: EmailMessage, *, review_threshold: float
) -> tuple[EmailClassificationCreate, phrases.PhraseResult] | None:
    """Which process a reply belongs to, read off the subject the user quoted back.

    A reply's subject is "Re: " plus the company's own wording, so scoring it with the phrases
    written for the user's side finds nothing: measured on one real mailbox, 91 of the 95
    messages the user had sent were filed as unrelated, including replies to interview
    invitations. The subject is the other side's sentence and has to be read as theirs.

    What it is allowed to decide is only *which* process: no state, no outcome, no event, and
    never above the review bar. A message the user wrote is theirs to confirm -- answering
    "understood" must never be what marks an interview as passed.
    """
    theirs = phrases.score(rs.phrases, subject=message.subject, direction="inbound")
    best = theirs.best()
    if best is None:
        return None
    category, score = best
    return (
        EmailClassificationCreate(
            msg_id=message.msg_id,
            is_job_related=True,
            category=EmailCategory(category),
            direction=Direction.OUTBOUND,
            confidence=round(min(_score_confidence(score), review_threshold - 0.01), 3),
            method=ClassifyMethod.RULE,
            language=message.language,
            scores=dict(theirs.scores) or None,
            needs_review=True,
            review_reason=ReviewReason.LOW_CONFIDENCE,
        ),
        theirs,
    )


@dataclass(frozen=True)
class _Details:
    """The three fields the category deliberately does not encode."""

    step_kind: StepKind | None = None
    mail_state: MailState | None = None
    outcome: Outcome | None = None


def _details(
    category: EmailCategory, result: phrases.PhraseResult, second: TriageVerdict | None
) -> _Details:
    """Read the detail fields off the winning phrase, or off the model when it answered.

    The phrase table is the better source when it fired: a casual-chat invitation names the kind in so
    many words, while a model infers it. The model fills the gaps, which is most of them.
    """
    name = category.value
    kind = _enum(StepKind, result.step_kind(name)) or (second.step_kind if second else None)
    state = _enum(MailState, result.mail_state(name)) or (second.mail_state if second else None)
    outcome = _enum(Outcome, result.outcome(name))
    if outcome in (None, Outcome.PENDING) and second is not None and second.outcome is not None:
        # "pending" from the phrase table is the reason the model was asked; its answer is the
        # one thing the phrase could not supply, so it is not outvoted by it.
        outcome = second.outcome
    if category is EmailCategory.INTERVIEW and state is None:
        # An interview message that names no state is announcing one: a time is being proposed.
        state = MailState.SCHEDULING
    return _Details(step_kind=kind, mail_state=state, outcome=outcome)


def _model_time(
    second: TriageVerdict | None, category: EmailCategory, wanted: EmailCategory, tz: str
) -> str | None:
    """The time the model read off the mail, for the one category it belongs to.

    The deterministic extractor only knows deadlines that sit beside a deadline marker, and no
    meeting times at all -- an interview step built from mail would otherwise never have one.
    So the model's ``when`` is used, but only where nothing better exists, only for the category
    it fits (a meeting time for an interview, a deadline for a task), and only when it parses.
    A time written without a zone is read in the region's zone: "14:00" in a Japanese mail is
    14:00 in Tokyo, and reading it as UTC would put the interview nine hours late.
    """
    if second is None or not second.when or category is not wanted:
        return None
    try:
        moment = datetime.fromisoformat(second.when.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        try:
            moment = moment.replace(tzinfo=ZoneInfo(tz))
        except Exception:
            moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat()


def _enum[T: StrEnum](enum: type[T], value: str | None) -> T | None:
    if not value:
        return None
    try:
        return enum(value)
    except ValueError:
        return None


def _is_unsettled(category: str, confidence: float, review_threshold: float) -> bool:
    """Whether the rules left this message open enough to be worth a second opinion."""
    return category == EmailCategory.OTHER.value or confidence < review_threshold


def _ask_triage(triage: Triager, message: EmailMessage) -> TriageVerdict | None:
    """Put the scrubbed message to the backend. A failure there is never a failure here.

    The *_public columns exist for exactly this (REQUIREMENTS 3.8): the recruiter's name,
    address and phone number say nothing about which stage a message announces, so they do not
    leave the machine. Links stay home too -- the URL rules already extracted the meeting and
    portal addresses deterministically.
    """
    request = TriageRequest(
        subject=message.subject_public or "",
        snippet=message.snippet_public or "",
        from_domain=message.from_domain,
        language=message.language,
    )
    if not request.subject and not request.snippet:
        return None
    try:
        return triage.triage(request)
    except Exception:
        return None


def _slug(sender: SenderHit | None, url_hits: list[UrlHit]) -> str | None:
    if sender is not None and sender.company_slug:
        return sender.company_slug
    return next((hit.company_slug for hit in url_hits if hit.company_slug), None)


@dataclass(frozen=True)
class Decision:
    """What the two tiers concluded, and which rules stand behind it."""

    category: str
    confidence: float
    rule_id: str | None  # the rule credited in rule_stat
    platform_rule_id: str | None  # the sender/URL rule that identified the platform, if any
    platform_verified: bool

    def trusted(self, demoted: frozenset[str]) -> bool:
        """Whether this classification may move state without a human looking at it.

        The gate is the *platform* rule, not the phrase. A sender pattern is a checkable claim
        about a vendor, so an unverified one must not auto-apply (regions/base.py says so).
        Phrase wording is different: plain sentences like "thank you for applying" are not in
        doubt, yet almost none of them has a citable page, so gating on phrase provenance would
        send every ordinary message to review and defeat the point of the step.
        """
        if not self.platform_verified:
            return False
        return not ({self.rule_id, self.platform_rule_id} & demoted)


def _decide(
    sender: SenderHit | None,
    url_hits: list[UrlHit],
    result: phrases.PhraseResult,
) -> Decision:
    """Pick the category and how much to trust it, plus the rules that back it."""
    typed_url = next((hit for hit in url_hits if hit.rule.category), None)
    if sender is not None:
        platform_id: str | None = sender.rule_id
        platform_verified = sender.rule.verified
        rule_category = sender.rule.category if sender.rule.category != "unknown" else None
    elif typed_url is not None:
        platform_id = typed_url.rule_id
        platform_verified = typed_url.rule.verified
        rule_category = typed_url.rule.category
    else:
        platform_id, platform_verified, rule_category = None, True, None
    if rule_category is None and typed_url is not None and sender is not None:
        # The sender only named the platform; a typed URL can still name the stage.
        rule_category = typed_url.rule.category

    best = result.best()
    if best is not None:
        phrase_category, score = best
        top = result.top[phrase_category]
        confidence = _score_confidence(score)
        phrase_id = _phrase_rule_id(top.region_pack, phrase_category)
        if rule_category == phrase_category:
            confidence = min(MAX_CONFIDENCE, confidence + AGREEMENT_BONUS)
            credited = platform_id or phrase_id
        elif rule_category is not None:
            # Body and template disagree; the body is more specific but never goes unreviewed.
            confidence = min(confidence, CONFLICT_CAP)
            credited = phrase_id
        else:
            credited = phrase_id
        return Decision(phrase_category, confidence, credited, platform_id, platform_verified)

    if rule_category is not None:
        return Decision(
            rule_category, SENDER_CATEGORY_CONFIDENCE, platform_id, platform_id, platform_verified
        )
    if platform_id is not None:  # platform recognised, stage not stated anywhere we can read
        return Decision(
            EmailCategory.OTHER.value,
            PLATFORM_ONLY_CONFIDENCE,
            platform_id,
            platform_id,
            platform_verified,
        )
    return Decision(EmailCategory.OTHER.value, UNKNOWN_CONFIDENCE, None, None, True)


def _resolve_outcome(
    category: EmailCategory,
    details: _Details,
    confidence: float,
    result: phrases.PhraseResult,
    review_threshold: float,
) -> tuple[_Details, float]:
    """ "The results are out" says nothing by itself; the body has to say which way.

    A core rejection phrase settles it as a failure and the pass marker as a pass. Anything else
    stays ``pending`` and is held under the review threshold, which is also what lets the
    triager be asked: a result with no direction is the clearest case of "the rules cannot say".
    """
    if category is not EmailCategory.RESULT:
        return details, confidence
    if details.outcome not in (None, Outcome.PENDING):
        return details, confidence
    if details.outcome is None and result.event_type(category.value) is not None:
        # The phrase named the event outright -- a withdrawal acknowledged is the end of a
        # process with no pass or fail in it -- so there is no direction left to find.
        return details, confidence
    if f"{EmailCategory.RESULT.value}:{Outcome.FAIL.value}" in result.core_hit:
        return replace(details, outcome=Outcome.FAIL), confidence
    if result.has(phrases.PASS_MARKER):
        return replace(details, outcome=Outcome.PASS), confidence
    return replace(details, outcome=Outcome.PENDING), min(confidence, review_threshold - 0.01)


# A process phrase this strong is real mail even when it arrives with an unsubscribe footer: the
# job boards that relay a company's own deadlines (an entry sheet due Thursday) send every one of
# them as list mail, and the gate used to file them all as newsletters.
GATE_OVERRIDE_SCORE = 2.5


def _apply_newsletter_gate(
    category: str,
    confidence: float,
    message: EmailMessage,
    sender: SenderHit | None,
    result: phrases.PhraseResult,
) -> tuple[str, float, bool]:
    """Bulk mail is dropped, but never at the cost of swallowing real ATS mail.

    All three conditions must hold: the message advertises an unsubscribe link, no verified
    vendor rule claimed it, and it either scored no process category at all, or reads like bulk
    mail *and* no process phrase fired strongly. A Greenhouse template nobody has written a phrase
    for yet therefore goes to review rather than into the bin, and a relayed deadline survives
    its own unsubscribe footer. The third value says whether the gate fired.
    """
    if not message.has_list_unsubscribe:
        return category, confidence, False
    vendor_claimed = sender is not None and sender.rule.verified
    if vendor_claimed:
        return category, confidence, False
    best = result.best()
    strong = best is not None and best[1] >= GATE_OVERRIDE_SCORE
    if not result.scores or (result.has(phrases.NEWSLETTER_MARKER) and not strong):
        return EmailCategory.OTHER.value, NEWSLETTER_CONFIDENCE, True
    return category, confidence, False


# ---------------------------------------------------------------------------- persistence


def process_message(
    conn: sqlite3.Connection,
    *,
    rs: RuleSet,
    message: EmailMessage,
    campaign: Campaign,
    review_threshold: float = DEFAULT_REVIEW_THRESHOLD,
    own_addresses: frozenset[str] = frozenset(),
    demoted: frozenset[str] = frozenset(),
    triage: Triager | None = None,
    honour_verdicts: bool = True,
    source: str = SOURCE,
    tz: str | None = None,
) -> ProcessResult:
    """Classify one stored message and write what it implies, in a single transaction.

    ``tz`` is the user's zone (JOBPILOT_TZ); a step's date is the local date the message arrived
    on, and the region pack's default stands in when the setting is empty.
    """
    classifications = ClassificationRepo(conn)
    existing = classifications.get(message.msg_id)
    if existing is not None and honour_verdicts and _still_decided(conn, existing):
        # A human already decided this one; automatic passes never revisit it.
        return ProcessResult(
            msg_id=message.msg_id,
            category=existing.category,
            skipped=True,
            application_id=existing.application_id,
            event_id=existing.event_id,
        )

    create, result = classify_message(
        rs,
        message,
        own_addresses=own_addresses,
        review_threshold=review_threshold,
        demoted=demoted,
        triage=triage,
    )
    # Before the transaction, and never inside it: the money left the account whether or not
    # what the model said is worth storing, so a rolled-back classification must not also roll
    # back the bill (constraint 5, and the 2a exit criterion that the backfill has a cost).
    spent = _log_llm_calls(conn, triage, msg_id=message.msg_id)
    if _asked_and_unanswered(create, spent):
        # Paid for, and nothing usable came back. Filing this as the rules' `other` would say
        # "no bearing on a job hunt" about a message nobody has actually read.
        create.needs_review = True
        create.review_reason = ReviewReason.LLM_ERROR
    with transaction(conn):
        if not create.is_job_related or EmailCategory(create.category) in NON_PROCESS_CATEGORIES:
            classifications.upsert(create)
            _bump(conn, create.rule_id)
            return ProcessResult(msg_id=message.msg_id, category=create.category)

        outbound = _is_self_sent(message, own_addresses)
        if outbound:
            employer_domain = _recipient_domain(rs, message)
            names = _recipient_names(rs, message)
            # classify_message has no To header to read; the name it would have proposed is the
            # user's own, so the proposal is made here instead.
            create.company = resolve.pick_company_name(names)
        else:
            employer_domain = _employer_domain(rs, message, create, result)
            names = _company_names(rs, message, _sender_hit(rs, message))
        resolution = _resolve(conn, rs, create, domain=employer_domain)
        company_id, blocked_by = _company_id(conn, resolution=resolution)
        if company_id is None and outbound:
            # A reply belongs to the conversation it continues. When that conversation already
            # has an application, the company question is already answered -- and for outbound
            # mail it often cannot be answered any other way, because the reply goes to an ATS
            # address under nobody's name.
            company_id = _thread_company(conn, message)
        if company_id is None:
            # Nothing is written for a company nobody has vouched for yet (decision D39), and
            # nothing is thrown away either: the message waits in the review queue until a human
            # says which company it belongs to (decision D40) -- unless it is the kind of mail
            # that would be noise there anyway (decision D41).
            create.needs_review = EmailCategory(create.category) not in NON_PROCESS_CATEGORIES
            if create.needs_review:
                create.review_reason = blocked_by
                create.candidates = resolution.candidates or [{"name": n} for n in names] or None
            classifications.upsert(create)
            _bump(conn, create.rule_id)
            return ProcessResult(
                msg_id=message.msg_id, category=create.category, needs_review=create.needs_review
            )

        outcome = _attach(
            conn,
            rs=rs,
            message=message,
            create=create,
            result=result,
            campaign=campaign,
            company_id=company_id,
            review_threshold=review_threshold,
            source=source,
            outbound=outbound,
            tz=tz or rs.default_tz,
        )
        if outcome.application_id is not None:
            learn_aliases(
                conn,
                company_id=company_id,
                rs=rs,
                # Every spelling, not just the one on the board: the next mail may carry the
                # other one, and an alias is what keeps that from becoming a second company.
                names=names,
                domain=employer_domain,
                slug=create.company_slug,
            )
        classifications.upsert(create)
        _bump(conn, create.rule_id)
        return outcome


def _thread_company(conn: sqlite3.Connection, message: EmailMessage) -> int | None:
    """The company of the application this thread already belongs to, if it belongs to one."""
    application_id = EmailRepo(conn).thread_application(message.account_id, message.thread_id)
    if application_id is None:
        return None
    application = ApplicationRepo(conn).get(application_id)
    return application.company_id if application is not None else None


def _still_decided(conn: sqlite3.Connection, existing: EmailClassification) -> bool:
    """Whether a past verdict still decides anything, and so should stop a re-read.

    Two kinds of verdict age differently. "Ignore" is about the message, and the message does
    not change: no re-sync should ask again about a newsletter the user has already waved away.
    "Accept" and "correct" are about a *link* to an application, and if the user later deleted
    that application the verdict points at nothing -- it stops being a decision and becomes a
    gag order, which is how a dozen messages went permanently invisible here.
    """
    if existing.user_verdict is None:
        return False
    if existing.user_verdict == VERDICT_REJECTED:
        return True
    if existing.application_id is None:
        return False
    return ApplicationRepo(conn).get(existing.application_id) is not None


def _asked_and_unanswered(
    create: EmailClassificationCreate, spent: list[triage_port.CallUsage]
) -> bool:
    """Whether a backend was paid and still left the rules to answer alone.

    Only when the rules ended up deciding: a first pass that was cut off and a second that
    answered is a success, and the verdict stands.
    """
    return create.method is ClassifyMethod.RULE and any(
        call.status in triage_port.FAILED_CALL_STATUSES for call in spent
    )


def _log_llm_calls(
    conn: sqlite3.Connection, triage: Triager | None, *, msg_id: int
) -> list[triage_port.CallUsage]:
    """One row per backend call, with the tokens it reported and what they cost.

    Pulled from the backend here rather than written by the backend itself: the network half
    has no database and should not grow one. A backend that reports nothing (the rules tier, a
    local stub, a test fake) drains empty and this is a no-op.
    """
    log = LlmCallRepo(conn)
    drained = triage_port.drain_usage(triage)
    for spent in drained:
        log.add(
            purpose=LLM_PURPOSE_CLASSIFY,
            msg_id=msg_id,
            model=spent.model,
            provider=spent.provider,
            prompt_version=triage_port.PROMPT_VERSION,
            input_tokens=spent.input_tokens,
            output_tokens=spent.output_tokens,
            cache_read_tokens=spent.cache_read_tokens,
            cache_write_tokens=spent.cache_write_tokens,
            requests=spent.requests,
            cost_usd=spent.cost_usd,
            price_source=spent.price_source,
            status=spent.status,
        )
    return drained


def _bump(conn: sqlite3.Connection, rule_id: str | None) -> None:
    if rule_id:
        RuleRepo(conn).bump_fired(rule_id)


def _recipient_domain(rs: RuleSet, message: EmailMessage) -> str | None:
    """The employer domain of a message the user sent: who they wrote to.

    Same guard as the inbound side. Replying to an ATS notification address answers the
    platform, not the employer, so any address a sender rule recognises names nobody --
    otherwise one reply to `@...hrmos.co` would teach that domain as an employer for every
    company using it, which is the contamination 51cb114 had to undo.
    The subject is deliberately not passed: it belongs to the thread, not to the recipient.
    """
    _, addr, domain = get_address(message.to_addr)
    if addr is None or domain is None:
        return None
    return None if match_sender(rs, from_addr=addr, subject="") is not None else domain


def _recipient_names(rs: RuleSet, message: EmailMessage) -> list[str]:
    """Every spelling of the company a message the user sent is addressed to.

    The mirror of _company_names, To in place of From, with the same two exclusions: a reply
    carries the recruiter's own name as readily as their mail did, and a platform's display
    name is still the platform's. The subject keeps its bracket through a reply, which is
    often the only place the company is spelled out at all.
    """
    name, addr, _ = get_address(message.to_addr)
    display = resolve.clean_display_name(rs, name)
    person = pii.looks_like_person(
        name or "", address=addr, suffix_tokens=rs.suffix_tokens(), require_all=False
    ) or resolve.looks_like_mailbox_handle(name or "", addr)
    if display and (person or resolve.is_platform_name(rs, display)):
        display = None

    # The bracket goes first and needs no legal form to be believed, unlike the inbound side.
    # A subject the user replied to is one they already read, and "[Acme] Yucheng <> Recruiter"
    # names the company where the To header only has a desk ("Business Recruiter"). Nothing is
    # written from this either way: it is a proposal in the queue (D39).
    subject_raw = resolve.company_from_subject(rs, _without_reply_prefix(message.subject))
    subject_name = resolve.clean_display_name(rs, subject_raw) if subject_raw else None
    return list(dict.fromkeys(n for n in (subject_name, display) if n))


# "Re:", "Fwd:", and the stacked forms mail clients leave behind. The bracketed company prefix
# is anchored to the start of the subject, so a reply hides it until these are stripped.
_REPLY_PREFIX = re.compile(r"^(?:\s*(?:re|fw|fwd)\s*(?:\[\d+\])?\s*:\s*)+", re.IGNORECASE)


def _without_reply_prefix(subject: str) -> str:
    return _REPLY_PREFIX.sub("", subject or "")


def _employer_domain(
    rs: RuleSet,
    message: EmailMessage,
    create: EmailClassificationCreate,
    result: phrases.PhraseResult,
) -> str | None:
    """The sender domain, but only when it actually belongs to the employer.

    A vendor address (an ATS, a navi site, a test provider) identifies the platform, so treating
    it as the company would merge every employer using that vendor into one row. A forwarded
    message's outer domain is the forwarder's, which is usually the user themselves.

    A rule that keyed on the Sender header is the exception, and calendar invitations are why:
    Google puts itself in Sender and leaves the organiser in From, so the address on the
    envelope really is the interviewer's, at the employer's own domain. Discarding it there
    threw away the only identity those messages carry.
    """
    if result.has(phrases.FORWARD_MARKER):
        return None
    hit = _sender_hit(rs, message)
    if hit is not None and hit.rule.header != "sender":
        return None
    return message.from_domain


def _resolve(
    conn: sqlite3.Connection,
    rs: RuleSet,
    create: EmailClassificationCreate,
    *,
    domain: str | None,
) -> resolve.Resolution:
    return resolve.resolve_company(
        conn, rs=rs, name_text=create.company, domain=domain, slug=create.company_slug
    )


def _company_id(
    conn: sqlite3.Connection, *, resolution: resolve.Resolution
) -> tuple[int | None, ReviewReason | None]:
    """The company to attach to -- only ever one that already exists (decision D39).

    Naming an employer is the one judgement the rules are not allowed to make on their own: the
    name lands in a row that is shown on every board, and nothing afterwards ever revisits it.
    A guess that becomes "Acme Recruiting Desk" or a recruiter's own name can only be undone by
    deleting the row. So an unknown company stops here with the reason it stopped, and the queue
    offers the proposal to a human, whose confirmation is what creates the row.
    """
    del conn  # kept for symmetry with the other helpers that take the connection
    if resolution.company is not None:
        if resolution.reason is not None:
            return None, resolution.reason
        return resolution.company.company_id, None
    return None, resolution.reason or ReviewReason.UNKNOWN_COMPANY


def _track(campaign: Campaign, result: phrases.PhraseResult) -> Track:
    """A cycle's default track, unless the wording says this is an internship process."""
    if result.track_hint() == Track.INTERN.value:
        return Track.INTERN
    return KIND_DEFAULT_TRACK[campaign.kind]


def _attach(
    conn: sqlite3.Connection,
    *,
    rs: RuleSet,
    message: EmailMessage,
    create: EmailClassificationCreate,
    result: phrases.PhraseResult,
    campaign: Campaign,
    company_id: int,
    review_threshold: float,
    source: str,
    outbound: bool = False,
    tz: str = "UTC",
) -> ProcessResult:
    """Attach the message to an application it matches, append the event, move its step, and
    re-derive the status."""
    applications = ApplicationRepo(conn)
    emails = EmailRepo(conn)
    track = _track(campaign, result)

    application: Application | None = None
    thread_id = emails.thread_application(message.account_id, message.thread_id)
    if thread_id is not None:
        application = applications.get(thread_id)

    if application is None:
        matches = _matching_applications(conn, campaign.campaign_id, company_id, track)
        if len(matches) == 1:
            application = matches[0]
        elif len(matches) > 1:
            create.needs_review = True
            create.review_reason = ReviewReason.AMBIGUOUS_COMPANY
            create.candidates = [
                {"application_id": a.application_id, "role": a.role} for a in matches[:3]
            ]
            return ProcessResult(msg_id=message.msg_id, category=create.category, needs_review=True)
        elif EmailCategory(create.category) in NON_PROCESS_CATEGORIES:
            # Decision D41: an invitation to a company briefing, a scout mail or a portal stub
            # from a company with no application is not news. It is kept for search and left
            # out of the queue, which exists for messages a human can actually settle.
            return ProcessResult(msg_id=message.msg_id, category=create.category)
        else:
            # Decision D40: no automatic pass ever opens an application. A mail that matches one
            # joins it; a mail that matches none waits in the review queue, whatever it says
            # about itself -- "we received your application" is a claim about a process, not
            # proof the user started one. The queue is also why nothing is silently dropped.
            create.needs_review = True
            create.review_reason = ReviewReason.NO_APPLICATION
            create.candidates = [{"company_id": company_id}]
            return ProcessResult(msg_id=message.msg_id, category=create.category, needs_review=True)

    application_id = application.application_id
    before_status = application.auto_status
    event_id, created_event = _log_event(
        conn,
        message=message,
        create=create,
        application_id=application_id,
        source=source,
        outbound=outbound,
    )
    create.application_id = application_id
    create.event_id = event_id
    # The ledger says the message arrived; the step says what it meant. Both, every time: a
    # result notice is one line of evidence and one change of state, never one without the other.
    # One message can mean two things: "first round passed -- please pick a time for the
    # second" resolves one step and opens the next. The phrase table scores both readings, and
    # the interview reading, when it fired alongside a result, names the round being opened.
    # Only a reading we trust moves a step. A low-confidence one waits for the review queue,
    # where the human's verdict moves it -- a step moved on a wrong guess has no clean undo.
    interview = EmailCategory.INTERVIEW.value
    if not create.needs_review:
        steps.resolve(
            conn,
            application_id=application_id,
            create=create,
            occurred_at=_received_at(message),
            next_round=interview in result.scores,
            next_kind=_enum(StepKind, result.step_kind(interview)),
            tz=tz,
            source=source,
        )
    if created_event:
        application = status.recompute(
            conn, application_id, source=source, review_threshold=review_threshold
        )
    _apply_extras(
        conn,
        application=application,
        create=create,
        before_status=before_status,
        received_at=_received_at(message),
        source=source,
    )
    return ProcessResult(
        msg_id=message.msg_id,
        category=create.category,
        application_id=application_id,
        event_id=event_id,
        created_event=created_event,
        needs_review=create.needs_review,
    )


def _matching_applications(
    conn: sqlite3.Connection, campaign_id: int, company_id: int, track: Track
) -> list[Application]:
    """Every application for this company and track, whatever role it records.

    Deliberately not ApplicationRepo.find_natural: that matches role_norm exactly, and mail
    rarely states a role, so an empty role_norm would miss a hand-entered "Acme - ML Engineer"
    and create a second Acme row next to it.
    """
    rows = conn.execute(
        "SELECT * FROM application WHERE campaign_id = ? AND company_id = ? AND track = ?"
        " ORDER BY application_id",
        (campaign_id, company_id, track.value),
    ).fetchall()
    return [Application.from_row(r) for r in rows]


def matching_applications(
    conn: sqlite3.Connection, campaign_id: int, company_id: int
) -> list[Application]:
    """Every application for this company, whatever track or role it records.

    For sources that carry no track at all. A calendar entry is one: "Interview - Acme" says
    when, not whether this is the internship process or the school-leaver one, and guessing a
    track here would silently miss the row the user actually keeps.
    """
    rows = conn.execute(
        "SELECT * FROM application WHERE campaign_id = ? AND company_id = ? ORDER BY"
        " application_id",
        (campaign_id, company_id),
    ).fetchall()
    return [Application.from_row(r) for r in rows]


def _received_at(message: EmailMessage) -> datetime:
    return datetime.fromtimestamp(message.internal_date_ms / 1000, tz=UTC)


def _log_event(
    conn: sqlite3.Connection,
    *,
    message: EmailMessage,
    create: EmailClassificationCreate,
    application_id: int,
    source: str,
    outbound: bool = False,
) -> tuple[int | None, bool]:
    if create.event_type is None:
        return None, False
    occurred_at = _received_at(message)
    # Whose move it was, on a timeline where every other line is the company's. A symbol rather
    # than a word because the summary is the mail's own subject, in the mail's own language.
    prefix = "↪ " if outbound else ""  # U+21AA RIGHTWARDS ARROW WITH HOOK
    event, inserted = EventRepo(conn).add_idempotent(
        EventCreate(
            application_id=application_id,
            event_type=create.event_type,
            occurred_at=occurred_at,
            source=EventSource.GMAIL,
            source_ref=f"gmail:{message.account_id}:{message.gmail_id}",
            confidence=create.confidence,
            summary=(prefix + (message.subject_public or message.subject))[:SUMMARY_MAX] or None,
        ),
        actor="system",
        source=source,
    )
    return event.event_id, inserted


def _apply_extras(
    conn: sqlite3.Connection,
    *,
    application: Application,
    create: EmailClassificationCreate,
    before_status: ApplicationStatus,
    received_at: datetime,
    source: str,
) -> None:
    """Carry the deadline, portal link and to-do across, without overwriting user intent."""
    deadline = (
        datetime.fromisoformat(create.deadline_iso).astimezone(UTC) if create.deadline_iso else None
    )
    next_action = None
    due = None
    if (
        create.category == EmailCategory.PORTAL
        and application.next_action is None
        and create.portal_url
    ):
        next_action = NEXT_ACTION_PORTAL
        # Due the day the notice arrived, not some future date: the message is already waiting,
        # so the to-do belongs on the board now and its age is how long it has been ignored.
        due = received_at
    progressed = STATUS_RANK.get(application.auto_status, 0) > STATUS_RANK.get(before_status, 0)
    if deadline is None and not create.portal_url and next_action is None and not progressed:
        return
    ApplicationRepo(conn).update_auto(
        application.application_id,
        AutoUpdate(
            deadline_at=deadline,
            portal_url=create.portal_url,
            next_action=next_action,
            next_action_due=due,
            # Reaching a later stage means whatever was pending is done (same rule as manual entry).
            clear_next_action=progressed and next_action is None,
        ),
        actor="system",
        source=source,
    )


def learn_aliases(
    conn: sqlite3.Connection,
    *,
    company_id: int,
    rs: RuleSet,
    name_text: str | None = None,
    names: list[str] | None = None,
    domain: str | None = None,
    slug: str | None = None,
    source: str = "rule",
) -> None:
    """Remember how this company was spelled, so the next mail resolves on the first try."""
    companies = CompanyRepo(conn)
    for text in [name_text, *(names or [])]:
        norm = resolve.normalize_company_name(text, rs.suffixes) if text else ""
        if norm:
            companies.add_alias(AliasKind.NAME, norm, company_id, source=source)
    if domain:
        _learn_domain(companies, domain.casefold(), company_id, source=source)
    if slug:
        companies.add_alias(AliasKind.SLUG, slug.casefold(), company_id, source=source)


def _learn_domain(companies: CompanyRepo, domain: str, company_id: int, *, source: str) -> None:
    """Bind a domain to a company, and unbind it the moment a second company claims it.

    A domain is only evidence of an employer while exactly one employer sends from it. The
    sender rules catch the vendors we know about, but there is always one more -- a smaller
    ATS, a scheduling tool, a regional navi site -- and the first mail through it would
    otherwise teach the resolver that every later employer on that platform is this one.
    Mail that arrives before the collision stays wrong, which is why the rules matter too;
    after it, nobody is wrong.
    """
    owner = companies.find_alias(AliasKind.DOMAIN, domain)
    if owner is None:
        companies.add_alias(AliasKind.DOMAIN, domain, company_id, source=source)
    elif owner.company_id != company_id:
        companies.drop_alias(AliasKind.DOMAIN, domain)


def create_company(
    conn: sqlite3.Connection, *, rs: RuleSet, name: str, source: str = SOURCE
) -> int:
    """Create a company row from a name the mail actually stated. Never from a bare domain."""
    norm = resolve.normalize_company_name(name, rs.suffixes)
    if not norm:
        raise ValueError("company name normalises to nothing")
    companies = CompanyRepo(conn)
    existing = companies.get_by_norm(norm)
    if existing is not None:
        return existing.company_id
    created = companies.add(
        CompanyCreate(name=name.strip(), name_norm=norm), actor="system", source=source
    )
    return created.company_id


__all__ = [
    "Decision",
    "ProcessResult",
    "classify_message",
    "create_company",
    "demoted_rules",
    "learn_aliases",
    "needs_full",
    "process_message",
]
