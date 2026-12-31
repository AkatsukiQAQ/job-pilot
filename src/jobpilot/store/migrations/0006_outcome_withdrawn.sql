-- 0006: a result may be 'withdrawn' (decision D49).
--
-- 0004 gave a result four outcomes -- pass, fail, offer, pending -- and left no value for the
-- candidate stepping out. A 辞退 / 取り下げ mail therefore had to be filed as something it was
-- not: measured on the author's mailbox, "応募を取り下げました" came back as `applied`, so the
-- board showed a live process the user had already left. Withdrawing is not failing (nobody
-- judged anything) and the ledger has had EventType.WITHDRAWN since 0001; this is the
-- mail-level half of it.
--
-- SQLite only changes a CHECK by rebuilding the table. No BEGIN/COMMIT: the runner wraps the
-- file in one transaction with foreign keys off and verifies with PRAGMA foreign_key_check.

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
    outcome              TEXT    CHECK (outcome IS NULL OR outcome IN (
                           'pass', 'fail', 'offer', 'pending', 'withdrawn')),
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
INSERT INTO email_classification_new SELECT * FROM email_classification;
DROP TABLE email_classification;
ALTER TABLE email_classification_new RENAME TO email_classification;
CREATE INDEX email_classification_review_idx ON email_classification (needs_review) WHERE needs_review = 1;
CREATE INDEX email_classification_app_idx    ON email_classification (application_id);
