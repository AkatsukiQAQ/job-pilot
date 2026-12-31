// Mirrors src/jobpilot/web/schemas.py. Enum string values match jobpilot/domain.py.

export type Status =
  | 'unrecorded' | 'considering' | 'preparing'
  | 'applied' | 'assessment' | 'interviewing'
  | 'offer' | 'accepted' | 'joined'
  | 'unsuitable' | 'withdrawn' | 'rejected';

export type Track = 'intern' | 'newgrad' | 'midcareer' | 'other';
export type Kind = 'newgrad' | 'midcareer' | 'contract';

/** Which track a new application starts on, by cycle kind. Mirrors domain.KIND_DEFAULT_TRACK.
 *  A new-grad cycle runs internships alongside new-grad processes, so the kind is a default
 *  rather than a constraint -- the form lets either be chosen. */
export const KIND_DEFAULT_TRACK: Record<Kind, Track> = {
  newgrad: 'newgrad',
  midcareer: 'midcareer',
  contract: 'other',
};
export type Source = 'gmail' | 'gcal' | 'linkedin_export' | 'chat' | 'manual' | 'import' | 'system';
export type EventType =
  | 'entry' | 'es_submitted' | 'document_screening' | 'ack' | 'viewed'
  | 'casual_interview' | 'web_test' | 'assessment' | 'interview' | 'final_interview' | 'scheduling'
  | 'pass' | 'rejection' | 'offer_informal' | 'offer' | 'offer_meeting' | 'accepted'
  | 'resignation_negotiation' | 'joined' | 'withdrawn'
  | 'portal_check_required' | 'followup_needed' | 'note';

export interface Meta {
  statuses: Status[];
  event_types: EventType[];
  categories: EmailCategory[];
  tracks: Track[];
  kinds: Kind[];
  region_packs: string[];
  tz: string;
  // Below this confidence an automatic event waits for a verdict. Read from the server so the
  // UI and the status engine cannot disagree about which events carry a review tag.
  review_threshold: number;
}

export interface Campaign {
  campaign_id: number;
  name: string;
  kind: Kind;
  region_pack: string;
  starts_on: string | null;
  ends_on: string | null;
  is_active: boolean;
  application_count: number;
  tz: string;
}

export interface CampaignIn {
  name: string;
  kind: Kind;
  region_pack: string;
  starts_on?: string | null;
  ends_on?: string | null;
}

export interface ApplicationRow {
  application_id: number;
  campaign_id: number;
  company: string;
  company_id: number;
  role: string | null;
  track: Track;
  auto_status: Status;
  user_status: Status | null;
  status: Status;
  origin: 'auto' | 'manual' | 'import';
  last_event_at: string | null;
  last_event_type: EventType | null;
  next_action: string | null;
  next_action_due: string | null;
  deadline_at: string | null;
  job_url: string | null;
  is_ghosted: boolean;
  sources: Source[];
}

export interface EventIn {
  event_type: EventType;
  occurred_at: string;
  summary: string | null;
}

export interface EventOut {
  event_id: number;
  event_type: EventType;
  occurred_at: string;
  source: Source;
  summary: string | null;
  confidence: number;
  user_confirmed: boolean;
  needs_review: boolean;
  msg_id: number | null;
  email_subject: string | null;
}

export interface ApplicationDetail extends ApplicationRow {
  notes: string | null;
  portal_url: string | null;
  applied_at: string | null;
  excluded_reason: string | null;
  created_at: string;
  events: EventOut[];
}

export interface ApplicationIn {
  campaign_id: number;
  company_name: string;
  role?: string | null;
  track: Track;
  job_url?: string | null;
  notes?: string | null;
  initial_status?: Status | null;
}

export interface ApplicationPatch {
  company_name: string;
  role: string | null;
  track: Track;
  job_url: string | null;
  notes: string | null;
  portal_url: string | null;
  deadline_at: string | null;
  next_action: string | null;
  next_action_due: string | null;
}

export interface DeleteOut {
  deleted_events: number;
}

export interface CampaignDeleteOut {
  deleted_applications: number;
  deleted_events: number;
}

export interface UpcomingItem {
  application_id: number;
  company: string;
  role: string | null;
  kind: 'deadline' | 'next_action';
  due: string;
  label: string | null;
  overdue: boolean;
}

export interface RecentEvent {
  event_id: number;
  application_id: number;
  company: string;
  event_type: EventType;
  occurred_at: string;
  summary: string | null;
  source: Source;
  needs_review: boolean;
}

export interface SourceHealthRow {
  account_id: number;
  email: string;
  health: Health;
  last_sync_at: string | null;
}

export interface Dashboard {
  counts_by_status: Partial<Record<Status, number>>;
  upcoming: UpcomingItem[];
  recent_events: RecentEvent[];
  deadlines_this_week: number;
  interviews_next_7d: number;
  needs_review: number;
  sources: SourceHealthRow[];
}

// ---------------------------------------------------------------------------- sources

export type Health = 'healthy' | 'degraded' | 'auth_required' | 'unavailable' | 'disabled';
export type JobKind = 'auth' | 'sync';
export type JobStatus = 'running' | 'done' | 'error';

export interface JobProgress {
  phase?: string;
  total?: number;
  done?: number;
  landed?: number;
  classified?: number;
  created_events?: number;
  needs_review?: number;
  errors?: number;
  email?: string;
}

export interface JobOut {
  job_id: string;
  kind: JobKind;
  account_id: number | null;
  status: JobStatus;
  progress: JobProgress;
  result: Record<string, unknown> | null;
  source: string | null;
  error: string | null;
  error_code: string | null;
  detail: string | null;
  started_at: string;
  finished_at: string | null;
}

/** A mailbox or a calendar: authorised, synced and switched off one at a time. */
export type SourceKind = 'gmail' | 'gcal';

export interface SourceOut {
  kind: SourceKind;
  source: string; // '<kind>:<account_id>', the key the API and source_state share
  account_id: number;
  email: string;
  label: string | null;
  enabled: boolean;
  backfill_done: boolean;
  has_cursor: boolean;
  message_count: number;
  unmatched_count: number; // calendars only
  last_sync_at: string | null;
  health: Health;
  last_error: string | null;
  data_as_of: string | null;
  job: JobOut | null;
}

export interface CalendarEventOut {
  cal_event_id: number;
  account_id: number;
  title: string;
  starts_at: string;
  ends_at: string | null;
  is_all_day: boolean;
  organizer_domain: string | null;
  attendee_domains: string[];
  application_id: number | null;
  matched_by: string | null;
}

// ---------------------------------------------------------------------------- review queue

/** What one message does to a selection process. Mirrors domain.EmailCategory (migration 0004). */
export type EmailCategory = 'applied' | 'interview' | 'task' | 'result' | 'portal' | 'other';

export type StepKind =
  | 'screening' | 'task' | 'casual' | 'intro' | 'hr' | 'technical' | 'live_coding' | 'final'
  | 'offer_meeting';
export type StepState = 'scheduling' | 'set' | 'passed' | 'failed' | 'cancelled';
export type Outcome = 'pass' | 'fail' | 'offer' | 'pending' | 'withdrawn';
export const OUTCOMES: Outcome[] = ['pass', 'fail', 'offer', 'pending', 'withdrawn'];

/** Categories that are part of no selection process, so a correction to one of them needs no
 *  application to point at. Mirrors domain.NON_PROCESS_CATEGORIES; the server enforces it
 *  either way and answers 422 target_required, which the page shows as the reason. */
export const NON_PROCESS_CATEGORIES: EmailCategory[] = ['other'];

export type ReviewReason =
  | 'low_confidence' | 'ambiguous_company' | 'thread_company_conflict' | 'unknown_company'
  | 'no_application' | 'current_employer' | 'unverified_rule' | 'llm_error'
  | 'injection_suspected' | 'unreadable';

export interface ReviewCandidate {
  application_id: number;
  company: string;
  role: string | null;
}

export interface ReviewItem {
  msg_id: number;
  account_id: number;
  account_email: string;
  subject: string;
  from_domain: string | null;
  received_at: string;
  category: EmailCategory;
  outcome: Outcome | null;
  mail_state: string | null;
  step_kind: StepKind | null;
  confidence: number;
  company: string | null;
  stage: string | null;
  review_reason: ReviewReason | null;
  application_id: number | null;
  candidates: ReviewCandidate[];
}

export type Verdict = 'accept' | 'correct' | 'ignore';

export interface VerdictIn {
  verdict: Verdict;
  application_id?: number | null;
  company_name?: string | null;
  track?: Track | null;
  // What the message really is, when the rules read it wrong. Corrections only.
  category?: EmailCategory | null;
  /** Required with category=result: a rejection and an offer are both `result`. */
  outcome?: Outcome | null;
}
