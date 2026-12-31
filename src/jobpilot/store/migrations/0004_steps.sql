-- 0004: a message is classified by what it does to a process, and a process is a list of steps.
--
-- The eighteen categories of 0001 answered four questions at once -- what kind of mail it is,
-- which stage it announces, how that stage came out, and what the reader must now do. Six answer
-- one question; the rest moved into columns that can hold them (direction, step_kind, mail_state,
-- outcome). The step table is the mutable half the board reads; application_event stays the
-- append-only ledger underneath it.
--
-- Both changes are CHECK lists, and SQLite only changes a CHECK by rebuilding the table, so the
-- table is copied into a new one. No BEGIN/COMMIT: the runner wraps the file in one transaction
-- with foreign keys off and verifies with PRAGMA foreign_key_check before committing.

-- ---------------------------------------------------------------- email_classification

CREATE TABLE email_classification_new (
    msg_id               INTEGER PRIMARY KEY REFERENCES email_message (msg_id) ON DELETE CASCADE,
    is_job_related       INTEGER NOT NULL CHECK (is_job_related IN (0, 1)),
    category             TEXT    NOT NULL CHECK (category IN (
                           'applied','interview','task','result','portal','other')),
    direction            TEXT    NOT NULL DEFAULT 'inbound' CHECK (direction IN ('inbound', 'outbound')),
    step_kind            TEXT    CHECK (step_kind IS NULL OR step_kind IN (
                           'screening','task','casual','intro','hr','technical','live_coding','final','offer_meeting')),
    mail_state           TEXT    CHECK (mail_state IS NULL OR mail_state IN (
                           'scheduling','set','changed','cancelled','reminder')),
    outcome              TEXT    CHECK (outcome IS NULL OR outcome IN ('pass', 'fail', 'offer', 'pending')),
    company              TEXT,                           -- as written in the mail; never derived from a relay/ATS domain
    company_slug         TEXT,                           -- '<platform>/<tenant>' when the sender/URL encodes the tenant
    role                 TEXT,
    ats                  TEXT,                           -- platform id from rules (greenhouse, sonar, ...)
    stage                TEXT,                           -- region-pack stage code (stages.yaml) or NULL
    event_type           TEXT    CHECK (event_type IS NULL OR event_type IN (
                           'entry','es_submitted','document_screening','ack','viewed','casual_interview','web_test','assessment',
                           'interview','final_interview','scheduling','pass','rejection','offer_informal','offer','offer_meeting',
                           'accepted','resignation_negotiation','joined','withdrawn','portal_check_required','followup_needed','note')),
    action_required      INTEGER NOT NULL DEFAULT 0 CHECK (action_required IN (0, 1)),
    deadline_iso         TEXT,
    event_start_iso      TEXT,
    event_end_iso        TEXT,
    meeting_url          TEXT,                           -- real URL, local only (de-aliased after the LLM call)
    meeting_link_pending INTEGER NOT NULL DEFAULT 0 CHECK (meeting_link_pending IN (0, 1)),
    portal_url           TEXT,
    language             TEXT    CHECK (language IS NULL OR language IN ('en', 'ja', 'zh')),
    confidence           REAL    NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    injection_suspected  INTEGER NOT NULL DEFAULT 0 CHECK (injection_suspected IN (0, 1)),
    method               TEXT    NOT NULL CHECK (method IN ('rule', 'llm')),
    rule_id              TEXT,
    model                TEXT,                           -- 'provider:model-id' as configured (D8)
    prompt_version       TEXT,
    input_hash           TEXT,
    scores_json          TEXT,                           -- {category: score} from the phrase tier, for review/debugging
    needs_review         INTEGER NOT NULL DEFAULT 0 CHECK (needs_review IN (0, 1)),
    -- 'unreadable': the platform was recognised and nothing else could be read. It used to be
    -- recorded as a confident "other", which is how 132 messages became invisible.
    review_reason        TEXT    CHECK (review_reason IS NULL OR review_reason IN
                           ('low_confidence','ambiguous_company','thread_company_conflict','unknown_company','no_application',
                            'current_employer','unverified_rule','llm_error','injection_suspected','unreadable')),
    candidates_json      TEXT,                           -- [{company_id, name, score}] when ambiguous
    application_id       INTEGER REFERENCES application (application_id) ON DELETE SET NULL,
    event_id             INTEGER REFERENCES application_event (event_id) ON DELETE SET NULL,
    user_verdict         TEXT    CHECK (user_verdict IS NULL OR user_verdict IN ('accepted', 'rejected', 'corrected')),
    classified_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

INSERT INTO email_classification_new (
    msg_id, is_job_related, category, direction, step_kind, mail_state, outcome,
    company, company_slug, role, ats, stage, event_type, action_required, deadline_iso,
    event_start_iso, event_end_iso, meeting_url, meeting_link_pending, portal_url, language,
    confidence, injection_suspected, method, rule_id, model, prompt_version, input_hash,
    scores_json, needs_review, review_reason, candidates_json, application_id, event_id,
    user_verdict, classified_at)
SELECT c.msg_id,
       -- 'other' is now the only category with no bearing on a process, so this follows it.
       CASE WHEN c.category IN ('event','outreach','newsletter','system','other') THEN 0 ELSE 1 END,
       CASE c.category
           WHEN 'application_ack'     THEN 'applied'
           WHEN 'assessment_invite'   THEN 'task'
           WHEN 'scheduling_request'  THEN 'interview'
           WHEN 'interview_confirmed' THEN 'interview'
           WHEN 'reminder'            THEN 'interview'
           WHEN 'viewed'              THEN 'result'
           WHEN 'screening_pass'      THEN 'result'
           WHEN 'result_notice'       THEN 'result'
           WHEN 'rejection'           THEN 'result'
           WHEN 'offer'               THEN 'result'
           WHEN 'offer_docs'          THEN 'result'
           WHEN 'withdrawal_ack'      THEN 'result'
           WHEN 'portal_update'       THEN 'portal'
           ELSE 'other'
       END,
       -- Direction was never stored; the SENT label is where the pipeline reads it from too.
       CASE WHEN EXISTS (SELECT 1 FROM email_message m
                          WHERE m.msg_id = c.msg_id AND m.label_ids_json LIKE '%"SENT"%')
            THEN 'outbound' ELSE 'inbound' END,
       CASE c.event_type
           WHEN 'casual_interview'  THEN 'casual'
           WHEN 'final_interview'   THEN 'final'
           WHEN 'offer_meeting'     THEN 'offer_meeting'
           WHEN 'web_test'          THEN 'task'
           WHEN 'document_screening' THEN 'screening'
           ELSE NULL
       END,
       CASE c.category
           WHEN 'scheduling_request'  THEN 'scheduling'
           WHEN 'interview_confirmed' THEN 'set'
           WHEN 'reminder'            THEN 'reminder'
           ELSE NULL
       END,
       CASE c.category
           WHEN 'screening_pass' THEN 'pass'
           WHEN 'rejection'      THEN 'fail'
           WHEN 'offer'          THEN 'offer'
           WHEN 'offer_docs'     THEN 'offer'
           WHEN 'result_notice'  THEN 'pending'
           WHEN 'viewed'         THEN 'pending'
           ELSE NULL
       END,
       c.company, c.company_slug, c.role, c.ats, c.stage, c.event_type, c.action_required,
       c.deadline_iso, c.event_start_iso, c.event_end_iso, c.meeting_url, c.meeting_link_pending,
       c.portal_url, c.language, c.confidence, c.injection_suspected, c.method, c.rule_id,
       c.model, c.prompt_version, c.input_hash, c.scores_json, c.needs_review, c.review_reason,
       c.candidates_json, c.application_id, c.event_id, c.user_verdict, c.classified_at
FROM email_classification c;

DROP TABLE email_classification;
ALTER TABLE email_classification_new RENAME TO email_classification;
CREATE INDEX email_classification_review_idx ON email_classification (needs_review) WHERE needs_review = 1;
CREATE INDEX email_classification_app_idx    ON email_classification (application_id);

-- ---------------------------------------------------------------- selection_step

-- One row per step of one process. Mutable on purpose: a result notice does not add a line to
-- the history, it tells you how a step that already existed came out. The history itself stays
-- in application_event, which is still append-only.
CREATE TABLE selection_step (
    step_id        INTEGER PRIMARY KEY,
    application_id INTEGER NOT NULL REFERENCES application (application_id) ON DELETE CASCADE,
    seq            INTEGER NOT NULL CHECK (seq >= 1),    -- order within the process, 1-based
    kind           TEXT    CHECK (kind IS NULL OR kind IN (
                     'screening','task','casual','intro','hr','technical','live_coding','final','offer_meeting')),
    auto_state     TEXT    NOT NULL DEFAULT 'scheduling' CHECK (auto_state IN (
                     'scheduling','set','passed','failed','cancelled')),
    user_state     TEXT    CHECK (user_state IS NULL OR user_state IN (
                     'scheduling','set','passed','failed','cancelled')),   -- beats auto_state
    occurred_on    TEXT,                                 -- local date 'YYYY-MM-DD', never a timestamp
    scheduled_at   TEXT,                                 -- UTC ISO; the only field that keeps a clock time
    deadline_at    TEXT,                                 -- UTC ISO (tasks)
    submitted_on   TEXT,                                 -- local date we handed it in (outbound mail)
    meeting_url    TEXT,
    portal_url     TEXT,
    source_msg_id  INTEGER REFERENCES email_message (msg_id) ON DELETE SET NULL,
    note           TEXT,
    created_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (application_id, seq)
);
CREATE INDEX selection_step_app_idx  ON selection_step (application_id, seq);
CREATE INDEX selection_step_open_idx ON selection_step (application_id)
    WHERE COALESCE(user_state, auto_state) IN ('scheduling', 'set');
