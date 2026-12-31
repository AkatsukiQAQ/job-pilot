"""The one prompt both LLM backends send, and the parser for what comes back.

Kept apart from the transports so that comparing two providers compares the providers: the
wording, the category list and the parsing are identical, and only the HTTP call differs.

The question it asks changed with migration 0004. It used to be "pick one of seventeen", where
the seventeen mixed what kind of mail it is, which stage it names, how the stage came out and
what the reader must do -- and the model answered `other` to 324 of 510 messages. Now it is the
four questions a reader actually has: does this bear on a selection process, which company,
what does it do to the process, and when.
"""

from __future__ import annotations

import json
import re
from enum import StrEnum
from typing import Any

from jobpilot.classify.triage import TriageRequest, TriageVerdict
from jobpilot.domain import EmailCategory, MailState, Outcome, StepKind

# Spelled out rather than generated from the enums so that a new value cannot silently change the
# prompt without someone reading this file.
CATEGORIES: tuple[str, ...] = ("applied", "interview", "task", "result", "portal", "other")
KINDS: tuple[str, ...] = (
    "screening",
    "task",
    "casual",
    "intro",
    "hr",
    "technical",
    "live_coding",
    "final",
    "offer_meeting",
)
STATES: tuple[str, ...] = ("scheduling", "set", "changed", "cancelled", "reminder")
OUTCOMES: tuple[str, ...] = ("pass", "fail", "offer", "pending", "withdrawn")

SYSTEM = (
    "You read one e-mail from a job-hunting inbox. The mail may be in Japanese, Chinese or"
    " English. Answer four questions about it: does it bear on a selection process, which"
    " company is it about, what does it do to the process, and when.\n\n"
    "Answer with one JSON object and nothing else:\n"
    '{"category": "<one of the list>", "confidence": <0.0-1.0>, "company": "<employer or null>",'
    ' "kind": "<kind or null>", "state": "<state or null>", "outcome": "<outcome or null>",'
    ' "when": "<ISO 8601 date-time of the meeting or deadline, or null>",'
    ' "reason": "<at most 12 words>"}\n\n'
    f"category must be exactly one of: {', '.join(CATEGORIES)}\n"
    f"kind, only when the mail names it: {', '.join(KINDS)}\n"
    f"state, for category=interview: {', '.join(STATES)}\n"
    f"outcome, for category=result: {', '.join(OUTCOMES)}\n\n"
    "What each category means:\n"
    "- applied: the application itself was received or registered.\n"
    "- interview: a meeting is proposed (state=scheduling: the candidate must pick a time),"
    " fixed (set), moved (changed), cancelled, or reminded of shortly before (reminder).\n"
    "- task: something to hand in by a date -- an entry sheet, an assignment, a web or coding"
    " test. Put the deadline in when.\n"
    "- result: a step came out. outcome=pass, fail or offer; pending when the mail only says a"
    " decision exists; withdrawn when the candidate is the one stepping out, in any language --"
    " that is a withdrawal, never a rejection and never an application.\n"
    " Rejections are usually indirect: regret, thanks for your interest, not moving forward.\n"
    "- portal: the answer is on a website and the mail only says to log in and look.\n"
    "- other: no bearing on any selection process -- newsletters, seminars, scouting mail,"
    " receipts, security notices.\n\n"
    "kind describes the step only when the mail names it; use null rather than guess.\n"
    "company is the employer the mail is about, never the agency, the applicant-tracking"
    " vendor or the person who signed it. Use null when the mail does not name one.\n"
)

_JSON_RE = re.compile(r"\{.*\}", re.S)


def user_message(request: TriageRequest, *, with_body: bool) -> str:
    """The mail as the model sees it. The subject alone settles most of them."""
    lines = [f"Subject: {request.subject}"]
    if request.from_domain:
        lines.append(f"From domain: {request.from_domain}")
    if with_body:
        if request.snippet:
            lines.append(f"Preview: {request.snippet}")
        if request.body:
            lines.append(f"Body: {request.body}")
    return "\n".join(lines)


def parse(text: str, *, backend: str) -> TriageVerdict | None:
    """Read the model's answer, or None if it did not answer the question asked.

    Anything unparseable is "no opinion" rather than an error: a triager that can make a sync
    fail is worse than no triager at all. The detail fields are closed sets too -- a value the
    model invented is read as "did not say", never coerced into the nearest real one.
    """
    match = _JSON_RE.search(text or "")
    if match is None:
        return None
    try:
        data: Any = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None

    category = str(data.get("category") or "").strip().casefold()
    if category not in CATEGORIES:
        return None
    try:
        confidence = float(data.get("confidence", 0.0))
    except (TypeError, ValueError):
        return None

    company = data.get("company")
    company = str(company).strip() if isinstance(company, str) and company.strip() else None
    reason = str(data.get("reason") or "").strip()[:120]
    when = data.get("when")
    return TriageVerdict(
        category=EmailCategory(category),
        confidence=min(max(confidence, 0.0), 1.0),
        company=company,
        reason=reason,
        backend=backend,
        step_kind=_pick(StepKind, data.get("kind"), KINDS),
        mail_state=_pick(MailState, data.get("state"), STATES)
        if category == EmailCategory.INTERVIEW.value
        else None,
        outcome=_pick(Outcome, data.get("outcome"), OUTCOMES)
        if category == EmailCategory.RESULT.value
        else None,
        when=(when.strip() or None) if isinstance(when, str) else None,
    )


def _pick[T: StrEnum](enum: type[T], value: Any, allowed: tuple[str, ...]) -> T | None:
    text = str(value or "").strip().casefold()
    return enum(text) if text in allowed else None


__all__ = ["CATEGORIES", "KINDS", "OUTCOMES", "STATES", "SYSTEM", "parse", "user_message"]
