-- 0005: let llm_call_log.price_source say 'config'.
--
-- 0001 expected the rate to come from a pricing library (pydantic_ai / genai_prices). Neither is
-- a dependency and adding one to learn two numbers is not worth it, so the rate is configuration
-- (JOBPILOT_LLM_PRICE_INPUT_PER_MTOK / _OUTPUT_PER_MTOK, USD per million tokens). The older two
-- values stay allowed: a later release may still read a library, and rows written by one source
-- must not become unreadable because another arrived.
--
-- SQLite only changes a CHECK by rebuilding the table. No BEGIN/COMMIT: the runner wraps the
-- file in one transaction with foreign keys off and verifies with PRAGMA foreign_key_check.

CREATE TABLE llm_call_log_new (
    id                 INTEGER PRIMARY KEY,
    ts                 TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    purpose            TEXT    NOT NULL,                 -- 'email_classify'
    msg_id             INTEGER REFERENCES email_message (msg_id) ON DELETE SET NULL,
    model              TEXT    NOT NULL,                 -- configured 'provider:model-id'
    provider           TEXT,
    prompt_version     TEXT    NOT NULL,
    input_tokens       INTEGER NOT NULL DEFAULT 0,
    output_tokens      INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    requests           INTEGER NOT NULL DEFAULT 1,
    cost_usd           TEXT,                             -- NULL when no rate was configured
    price_source       TEXT    NOT NULL CHECK (price_source IN ('config', 'pydantic_ai', 'genai_prices', 'unknown')),
    status             TEXT    NOT NULL                  -- 'ok' | 'truncated' | 'no_reply'
);
INSERT INTO llm_call_log_new SELECT * FROM llm_call_log;
DROP TABLE llm_call_log;
ALTER TABLE llm_call_log_new RENAME TO llm_call_log;
CREATE INDEX llm_call_log_ts_idx ON llm_call_log (ts);
