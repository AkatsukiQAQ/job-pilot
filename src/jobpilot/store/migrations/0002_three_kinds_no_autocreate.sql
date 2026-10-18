-- 0002: three campaign kinds (decision D41) and the review reason the pipeline needs once no
-- automatic pass may open an application (decision D40).
--
-- Both changes are CHECK lists, and SQLite only changes a CHECK by rebuilding the table, so each
-- table is copied into a new one that differs from the 0001 definition in that one line. No
-- BEGIN/COMMIT: the runner wraps the whole file in one transaction. PRAGMA defer_foreign_keys
-- moves the foreign-key check to that COMMIT, which is what lets a parent table be dropped
-- mid-transaction; by then application.campaign_id points at the rebuilt campaign again.

PRAGMA defer_foreign_keys = ON;

-- ---------------------------------------------------------------- campaign.kind

-- 'intern' folds into 'newgrad': an internship runs on the same calendar, at the same employers,
-- often in the same mail thread as the school-leaver cycle it feeds. 'other' becomes 'contract',
-- which is now the kind for work that is commissioned rather than applied for.
CREATE TABLE campaign_new (
    campaign_id INTEGER PRIMARY KEY,
    name        TEXT    NOT NULL UNIQUE,
    kind        TEXT    NOT NULL CHECK (kind IN ('newgrad', 'midcareer', 'contract')),
    region_pack TEXT    NOT NULL,                 -- key in the jobpilot.regions registry
    starts_on   TEXT,                             -- nullable ISO date
    ends_on     TEXT,                             -- nullable ISO date
    flags_json  TEXT    NOT NULL DEFAULT '{}',    -- e.g. {"international_student": true}
    is_active   INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
INSERT INTO campaign_new (campaign_id, name, kind, region_pack, starts_on, ends_on, flags_json,
                          is_active, created_at)
SELECT campaign_id,
       name,
       CASE kind WHEN 'intern' THEN 'newgrad' WHEN 'other' THEN 'contract' ELSE kind END,
       region_pack, starts_on, ends_on, flags_json, is_active, created_at
FROM campaign;
DROP TABLE campaign;
ALTER TABLE campaign_new RENAME TO campaign;
CREATE INDEX campaign_is_active_idx ON campaign (is_active);

-- ---------------------------------------------------------------- email_classification.review_reason

-- 'no_application' is the common case under D40: the company is known, the mail is job-related,
-- and there is no application it belongs to yet.
CREATE TABLE email_classification_new (
    msg_id               INTEGER PRIMARY KEY REFERENCES email_message (msg_id) ON DELETE CASCADE,
    is_job_related       INTEGER NOT NULL CHECK (is_job_related IN (0, 1)),
    category             TEXT    NOT NULL CHECK (category IN (
                           'application_ack','viewed','screening_pass','assessment_invite','scheduling_request','interview_confirmed',
                           'result_notice','offer','offer_docs','rejection','withdrawal_ack','portal_update','reminder','event',
                           'outreach','newsletter','system','other')),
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
    review_reason        TEXT    CHECK (review_reason IS NULL OR review_reason IN
                           ('low_confidence','ambiguous_company','thread_company_conflict','unknown_company','no_application',
                            'current_employer','unverified_rule','llm_error','injection_suspected')),
    candidates_json      TEXT,                           -- [{company_id, name, score}] when ambiguous
    application_id       INTEGER REFERENCES application (application_id) ON DELETE SET NULL,
    event_id             INTEGER REFERENCES application_event (event_id) ON DELETE SET NULL,
    user_verdict         TEXT    CHECK (user_verdict IS NULL OR user_verdict IN ('accepted', 'rejected', 'corrected')),
    classified_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
INSERT INTO email_classification_new SELECT * FROM email_classification;
DROP TABLE email_classification;
ALTER TABLE email_classification_new RENAME TO email_classification;
CREATE INDEX email_classification_review_idx ON email_classification (needs_review) WHERE needs_review = 1;
CREATE INDEX email_classification_app_idx    ON email_classification (application_id);
