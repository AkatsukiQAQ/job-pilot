"""The one prompt both LLM backends send, and the parser for what comes back.

Kept apart from the transports so that comparing two providers compares the providers: the
wording, the category list and the parsing are identical, and only the HTTP call differs.
"""

from __future__ import annotations

import json
import re
from typing import Any

from jobpilot.classify.triage import TriageRequest, TriageVerdict
from jobpilot.domain import EmailCategory

# The model picks one of these. Spelled out rather than generated from the enum so that a new
# category cannot silently change the prompt without someone reading this file.
CATEGORIES: tuple[str, ...] = (
    "application_ack",
    "viewed",
    "screening_pass",
    "assessment_invite",
    "scheduling_request",
    "interview_confirmed",
    "result_notice",
    "offer",
    "offer_docs",
    "rejection",
    "withdrawal_ack",
    "portal_update",
    "reminder",
    "event",
    "outreach",
    "newsletter",
    "other",
)

SYSTEM = (
    "You read one e-mail from a job-hunting inbox and report what stage of a selection process"
    " it announces. The mail may be in Japanese, Chinese or English.\n\n"
    "Answer with one JSON object and nothing else:\n"
    '{"stage": "<one of the list>", "confidence": <0.0-1.0>, "company": "<employer name or'
    ' null>", "reason": "<at most 12 words>"}\n\n'
    f"stage must be exactly one of: {', '.join(CATEGORIES)}\n\n"
    "Notes that decide most cases:\n"
    "- rejection includes the indirect forms these letters prefer: regret, thanks for your"
    " interest, the candidate will not be advancing to the next stage.\n"
    "- result_notice is for a message announcing that a decision exists without saying which"
    " way it went; pick it only when the text really does not say.\n"
    "- scheduling_request asks the candidate to choose a time; interview_confirmed states a"
    " time that is already fixed, including changes to one.\n"
    "- event is a briefing, information session or alumni panel the candidate may attend;"
    " outreach is a recruiter approaching a candidate who did not apply.\n"
    "- newsletter is bulk mail; other is anything with no bearing on a selection process.\n"
    "- company is the employer the mail is about, never the agency, the applicant-tracking"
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
    fail is worse than no triager at all.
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

    stage = str(data.get("stage") or "").strip().casefold()
    if stage not in CATEGORIES:
        return None
    try:
        confidence = float(data.get("confidence", 0.0))
    except (TypeError, ValueError):
        return None

    company = data.get("company")
    company = str(company).strip() if isinstance(company, str) and company.strip() else None
    reason = str(data.get("reason") or "").strip()[:120]
    return TriageVerdict(
        category=EmailCategory(stage),
        confidence=min(max(confidence, 0.0), 1.0),
        company=company,
        reason=reason,
        backend=backend,
    )


__all__ = ["CATEGORIES", "SYSTEM", "parse", "user_message"]
