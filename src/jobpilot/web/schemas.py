"""Request / response models of the web API. The frontend's TypeScript types mirror these."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, Field, field_validator

from jobpilot.domain import (
    ApplicationStatus,
    CampaignKind,
    EmailCategory,
    EventSource,
    EventType,
    Origin,
    Outcome,
    Track,
)

_URL_SCHEMES = ("http://", "https://")


def _validate_url(v: str | None) -> str | None:
    """Shared job_url / portal_url rule: strip, empty -> None, else http(s):// and <= 2048 chars."""
    if v is None:
        return None
    v = v.strip()
    if not v:
        return None
    if not v.startswith(_URL_SCHEMES):
        raise ValueError("must start with http:// or https://")
    if len(v) > 2048:
        raise ValueError("must be at most 2048 characters")
    return v


class MetaOut(BaseModel):
    statuses: list[str]
    event_types: list[str]
    # Every value a classification may carry, for the review queue's correction select. The
    # frontend never writes its own copy of an enum: one changed value would silently diverge.
    categories: list[str]
    tracks: list[str]
    kinds: list[str]
    region_packs: list[str]
    tz: str
    # Below this confidence an automatic event waits for a verdict. The frontend reads it here
    # rather than repeating the number, so a changed JOBPILOT_REVIEW_THRESHOLD cannot leave the
    # two disagreeing about which events carry a review tag.
    review_threshold: float


class CampaignIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    kind: CampaignKind
    region_pack: str
    starts_on: date | None = None
    ends_on: date | None = None


class CampaignOut(BaseModel):
    campaign_id: int
    name: str
    kind: CampaignKind
    region_pack: str
    starts_on: date | None
    ends_on: date | None
    is_active: bool
    application_count: int
    tz: str  # region-pack default, overridden by JOBPILOT_TZ


class ApplicationIn(BaseModel):
    campaign_id: int
    company_name: str = Field(min_length=1, max_length=200)
    role: str | None = Field(default=None, max_length=200)
    track: Track
    job_url: str | None = None
    notes: str | None = None
    initial_status: ApplicationStatus | None = None

    @field_validator("company_name")
    @classmethod
    def _strip_company_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("company_name must not be blank")
        return v

    @field_validator("job_url")
    @classmethod
    def _check_job_url(cls, v: str | None) -> str | None:
        return _validate_url(v)


class CompanyPatch(BaseModel):
    """Rename a company. The display name only: matching runs on name_norm, which stays."""

    name: str = Field(min_length=1, max_length=200)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name must not be blank")
        return v


class CompanyOut(BaseModel):
    company_id: int
    name: str


class ApplicationPatch(BaseModel):
    company_name: str = Field(min_length=1, max_length=200)
    role: str | None = Field(default=None, max_length=200)
    track: Track
    job_url: str | None = None
    notes: str | None = None
    portal_url: str | None = None
    deadline_at: AwareDatetime | None = None
    next_action: str | None = Field(default=None, max_length=120)
    next_action_due: AwareDatetime | None = None

    @field_validator("company_name")
    @classmethod
    def _strip_company_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("company_name must not be blank")
        return v

    @field_validator("job_url", "portal_url")
    @classmethod
    def _check_url(cls, v: str | None) -> str | None:
        return _validate_url(v)


class StatusIn(BaseModel):
    user_status: ApplicationStatus | None
    excluded_reason: str | None = None


class EventIn(BaseModel):
    event_type: EventType
    occurred_at: AwareDatetime
    summary: str | None = Field(default=None, max_length=120)


class EventOut(BaseModel):
    event_id: int
    event_type: EventType
    occurred_at: datetime
    source: EventSource
    summary: str | None
    confidence: float
    user_confirmed: bool
    # True while an automatic event still waits for a verdict; such an event is shown with a
    # review tag and contributes nothing to the application's status.
    needs_review: bool = False
    msg_id: int | None = None  # the mail this event came from, for the review actions
    email_subject: str | None = None  # scrubbed subject, shown as a quote under the event


class ApplicationRow(BaseModel):
    application_id: int
    campaign_id: int
    company: str
    company_id: int  # the rename target; the name above is shared by every row of this company
    role: str | None
    track: Track
    auto_status: ApplicationStatus
    user_status: ApplicationStatus | None
    status: ApplicationStatus  # effective: user_status or auto_status
    origin: Origin
    last_event_at: datetime | None
    last_event_type: EventType | None
    next_action: str | None
    next_action_due: datetime | None
    deadline_at: datetime | None
    job_url: str | None
    is_ghosted: bool
    # Every source this application has heard from, for the pipeline badge. A hand-entered row
    # with no events yet still reports ['manual'].
    sources: list[EventSource] = []


class ApplicationDetail(ApplicationRow):
    notes: str | None
    portal_url: str | None
    applied_at: datetime | None
    excluded_reason: str | None
    created_at: datetime
    events: list[EventOut]


class UpcomingItem(BaseModel):
    application_id: int
    company: str
    role: str | None
    kind: str  # 'deadline' | 'next_action'
    due: datetime
    label: str | None  # next_action text when kind == 'next_action'
    overdue: bool


class RecentEvent(BaseModel):
    event_id: int
    application_id: int
    company: str
    event_type: EventType
    occurred_at: datetime
    summary: str | None
    source: EventSource
    needs_review: bool = False


class SourceHealthOut(BaseModel):
    """One dot on the board's source-health strip."""

    account_id: int
    email: str
    health: str
    last_sync_at: datetime | None


class DashboardOut(BaseModel):
    counts_by_status: dict[str, int]
    upcoming: list[UpcomingItem]
    recent_events: list[RecentEvent]
    deadlines_this_week: int
    interviews_next_7d: int
    needs_review: int
    sources: list[SourceHealthOut]


class DeleteOut(BaseModel):
    deleted_events: int


class CampaignDeleteOut(BaseModel):
    deleted_applications: int
    deleted_events: int


# ---------------------------------------------------------------------------- sources


class JobOut(BaseModel):
    job_id: str
    kind: str  # 'auth' | 'sync'
    account_id: int | None
    status: str  # 'running' | 'done' | 'error'
    progress: dict[str, Any] = {}
    result: dict[str, Any] | None = None
    error: str | None = None
    error_code: str | None = None
    detail: str | None = None  # the reason, shown under the translated code
    started_at: str
    finished_at: str | None = None


class SourceOut(BaseModel):
    kind: str  # 'gmail' | 'gcal'
    source: str  # the key both the API and source_state use: '<kind>:<account_id>'
    account_id: int
    email: str
    label: str | None
    enabled: bool
    backfill_done: bool
    has_cursor: bool
    message_count: int  # messages for a mailbox, entries for a calendar
    unmatched_count: int = 0  # calendars only: entries waiting to be placed by hand
    last_sync_at: datetime | None
    health: str  # SourceHealth value
    last_error: str | None
    data_as_of: datetime | None
    job: JobOut | None = None


class CalendarEventOut(BaseModel):
    """One calendar entry on the sources page, scrubbed: only *_public text leaves the store."""

    cal_event_id: int
    account_id: int
    title: str
    starts_at: datetime
    ends_at: datetime | None
    is_all_day: bool
    organizer_domain: str | None
    attendee_domains: list[str]
    application_id: int | None
    matched_by: str | None


class AssignIn(BaseModel):
    application_id: int | None  # None detaches the entry again


class AuthIn(BaseModel):
    login_hint: str | None = Field(default=None, max_length=320)
    label: str | None = Field(default=None, max_length=120)


class SyncIn(BaseModel):
    backfill_days: int | None = Field(default=None, ge=1, le=3650)
    # Re-list the whole cycle instead of walking on from the cursor, and re-read every message
    # in that window. Adds and updates only; nothing is deleted either way.
    full: bool = False


class EnabledIn(BaseModel):
    enabled: bool


# ---------------------------------------------------------------------------- review queue


class ReviewCandidate(BaseModel):
    application_id: int
    company: str
    role: str | None


class ReviewItemOut(BaseModel):
    msg_id: int
    account_id: int
    account_email: str
    subject: str
    from_domain: str | None
    received_at: str
    category: str
    outcome: str | None = None
    mail_state: str | None = None
    step_kind: str | None = None
    confidence: float
    company: str | None
    stage: str | None
    review_reason: str | None
    application_id: int | None
    candidates: list[ReviewCandidate]


class ReviewCountOut(BaseModel):
    count: int


class VerdictIn(BaseModel):
    verdict: Literal["accept", "correct", "ignore"]
    application_id: int | None = None
    company_name: str | None = Field(default=None, max_length=200)
    track: Track | None = None
    # What the message actually is, when the rules read it wrong. Only a correction may carry
    # it: accepting means the guess was right, so there would be nothing to replace.
    category: EmailCategory | None = None
    # How a `result` came out. Under the six categories a rejection and an offer are both
    # `result`, so a correction to one of them is not complete without this.
    outcome: Outcome | None = None
