-- 0003: Google Calendar as a source of its own (decision D47).
--
-- Two tables, mirroring the mail side. A calendar is authorised separately from a mailbox, so
-- it needs its own account row rather than a column on email_account: a user may connect one,
-- the other, or both, and revoking either must not disturb the one that is left.
--
-- No BEGIN/COMMIT: the runner wraps the file in one transaction with foreign keys switched off
-- and verifies with PRAGMA foreign_key_check before committing.

-- One authorised calendar. token_ref points into the SecretStore exactly as email_account's
-- does, and may be the *same* qualifier as a mailbox's when one grant already covers both
-- scopes -- the token is the grant, and a grant can serve two sources.
CREATE TABLE calendar_account (
    account_id   INTEGER PRIMARY KEY,
    email        TEXT    NOT NULL UNIQUE,          -- the Google account the calendar belongs to
    label        TEXT,
    provider     TEXT    NOT NULL DEFAULT 'google' CHECK (provider IN ('google')),
    token_ref    TEXT    NOT NULL,                 -- SecretStore qualifier; NOT unique (see above)
    calendar_id  TEXT    NOT NULL DEFAULT 'primary',
    sync_token   TEXT,                             -- events.list nextSyncToken; NULL = list by window
    enabled      INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    last_sync_at TEXT,
    UNIQUE (email, calendar_id)
);

-- Every event we have seen, matched or not. Unmatched rows are the point of the table: an
-- interview with a company that has no application yet is exactly what the user needs shown,
-- and nothing here may create that application (D39/D40 hold for the calendar too).
CREATE TABLE calendar_event (
    cal_event_id      INTEGER PRIMARY KEY,
    account_id        INTEGER NOT NULL REFERENCES calendar_account (account_id) ON DELETE CASCADE,
    provider_event_id TEXT    NOT NULL,            -- events.list item id, stable across edits
    ical_uid          TEXT,                        -- same meeting across calendars and mailboxes
    status            TEXT    NOT NULL DEFAULT 'confirmed'
                      CHECK (status IN ('confirmed', 'tentative', 'cancelled')),
    starts_at         TEXT    NOT NULL,            -- UTC ISO; all-day events start at 00:00Z
    ends_at           TEXT,
    is_all_day        INTEGER NOT NULL DEFAULT 0 CHECK (is_all_day IN (0, 1)),
    title             TEXT    NOT NULL DEFAULT '',
    title_public      TEXT    NOT NULL DEFAULT '', -- alias-scrubbed at ingest, as subject_public is
    organizer_addr    TEXT,
    organizer_domain  TEXT,                        -- registrable domain of organizer_addr
    attendee_domains  TEXT    NOT NULL DEFAULT '[]',  -- JSON array, registrable, own/free-mail removed
    location_public   TEXT,                        -- scrubbed; a meeting URL is a credential
    application_id    INTEGER REFERENCES application (application_id) ON DELETE SET NULL,
    matched_by        TEXT    CHECK (matched_by IS NULL OR matched_by IN
                        ('organizer_domain', 'attendee_domain', 'title_alias', 'manual')),
    event_id          INTEGER REFERENCES application_event (event_id) ON DELETE SET NULL,
    updated_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (account_id, provider_event_id)
);
CREATE INDEX calendar_event_starts_idx  ON calendar_event (starts_at);
CREATE INDEX calendar_event_pending_idx ON calendar_event (application_id, starts_at);
