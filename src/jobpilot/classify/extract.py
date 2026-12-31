"""Pull a due date, a meeting link and a portal link out of a message body.

Only two things are extracted in step 2a: the deadline that feeds the board's "due this week"
list, and the meeting URL that an interview mail pastes inline. Interview start times are left
to the calendar connector in step 2c, where an .ics part carries them exactly instead of being
guessed from prose.

Date *shapes* are market knowledge, so they live in the region packs as ``date_pattern`` phrase
entries with named groups; this module only turns a match into a date.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from jobpilot.classify import phrases
from jobpilot.classify.rules import RuleSet, UrlHit
from jobpilot.domain import EmailCategory

DATE_PATTERN = "date_pattern"
PORTAL_CATEGORY = EmailCategory.PORTAL.value
# How far from a deadline marker a date may sit and still be read as that deadline.
DEADLINE_WINDOW = 60
# A due date further out than this is almost certainly something else (a start date, a fiscal
# year); a date before the mail arrived is never a deadline.
MAX_DAYS_AHEAD = 245
MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
# Japanese era in the region pack's date patterns: era year 1 is 2019.
ERA_EPOCH_YEAR = 2018


@dataclass(frozen=True)
class Extracted:
    deadline: datetime | None = None
    meeting_url: str | None = None
    meeting_link_pending: bool = False
    portal_url: str | None = None


def extract(
    rs: RuleSet,
    *,
    body: str | None,
    url_hits: list[UrlHit],
    received_at: datetime,
    result: phrases.PhraseResult,
) -> Extracted:
    """Deadline, meeting link and portal link for one message."""
    meeting_url = next((h.url for h in url_hits if h.is_meeting), None)
    portal_url = _portal_url(url_hits, result)
    return Extracted(
        deadline=find_deadline(rs, body=body, received_at=received_at, result=result),
        meeting_url=meeting_url,
        # "The link follows tomorrow" only matters while no link is present yet.
        meeting_link_pending=meeting_url is None and result.has(phrases.LINK_PENDING),
        portal_url=portal_url,
    )


def _portal_url(url_hits: list[UrlHit], result: phrases.PhraseResult) -> str | None:
    """The link a "check your portal" stub is pointing at.

    Some vendors host nothing but portals, so their URL rule names the category outright. Others
    (an ATS whose domain also serves public job pages) cannot say so per host, and there the
    wording of the mail decides: if the phrase tier scored portal_update, the first link that is
    not a meeting link is the portal.
    """
    tagged = next((h.url for h in url_hits if h.rule.category == PORTAL_CATEGORY), None)
    if tagged is not None:
        return tagged
    if PORTAL_CATEGORY not in result.scores:
        return None
    return next((h.url for h in url_hits if not h.is_meeting), None)


def find_deadline(
    rs: RuleSet,
    *,
    body: str | None,
    received_at: datetime,
    result: phrases.PhraseResult,
) -> datetime | None:
    """Earliest plausible date sitting next to a deadline marker, as end of day in the pack's tz."""
    if not body or not result.has(phrases.DEADLINE_MARKER):
        return None
    text = phrases.normalize(body)[: phrases.BODY_SCAN_CHARS]
    spans = [
        m.span()
        for p in rs.phrases
        if p.entry.category == phrases.DEADLINE_MARKER
        for m in p.pattern.finditer(text)
    ]
    if not spans:
        return None
    tz = ZoneInfo(rs.default_tz)
    received_local = received_at.astimezone(tz).date()
    best: date | None = None
    for compiled in rs.phrases:
        if compiled.entry.category != DATE_PATTERN:
            continue
        for match in compiled.pattern.finditer(text):
            if not _near(match.span(), spans):
                continue
            found = _to_date(match, received_local)
            if found is not None and (best is None or found < best):
                best = found
    if best is None:
        return None
    end_of_day = datetime.combine(best, datetime.max.time().replace(microsecond=0), tzinfo=tz)
    return end_of_day.astimezone(UTC)


def _near(span: tuple[int, int], markers: list[tuple[int, int]]) -> bool:
    start, end = span
    return any(
        start <= m_end + DEADLINE_WINDOW and end >= m_start - DEADLINE_WINDOW
        for m_start, m_end in markers
    )


def _group(match: object, name: str) -> str | None:
    try:
        return match.group(name)  # type: ignore[attr-defined]
    except IndexError:  # this pattern does not define the group
        return None


def _to_date(match: object, received: date) -> date | None:
    """Build a date from a region-pack match, inferring a missing year as the next occurrence."""
    day_text = _group(match, "d")
    if not day_text:
        return None
    month_text, month_name = _group(match, "m"), _group(match, "mon")
    if month_text:
        month = int(month_text)
    elif month_name:
        month = MONTHS.get(month_name[:3].lower(), 0)
    else:
        return None
    day = int(day_text)
    era, year_text = _group(match, "g"), _group(match, "y")
    candidates: list[int] = []
    if era:
        candidates = [ERA_EPOCH_YEAR + int(era)]
    elif year_text:
        value = int(year_text)
        candidates = [value + 2000 if value < 100 else value]
    else:
        candidates = [received.year, received.year + 1]
    for year in candidates:
        try:
            found = date(year, month, day)
        except ValueError:
            continue
        if received <= found <= received + timedelta(days=MAX_DAYS_AHEAD):
            return found
    return None
