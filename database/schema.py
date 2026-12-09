"""SQLite DDL statements and schema initialization for LabBuddy."""

import sqlite3

SCHEMA_VERSION = 1

# Two different reports may share a date; ordering later uses report_date then id.
CREATE_REPORTS_TABLE = """
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    file_hash TEXT NOT NULL,
    file_name TEXT NOT NULL,
    report_date TEXT NOT NULL,
    date_source TEXT NOT NULL CHECK (date_source IN ('parsed', 'user_confirmed')),
    date_label TEXT,
    lab_name TEXT,
    page_count INTEGER NOT NULL,
    uploaded_at TEXT NOT NULL,
    is_excluded INTEGER NOT NULL DEFAULT 0 CHECK (is_excluded IN (0, 1)),
    UNIQUE (user_id, file_hash)
);
"""

# No uniqueness on (report_id, test_id) because conflicting duplicates are stored.
CREATE_RESULTS_TABLE = """
CREATE TABLE IF NOT EXISTS results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    original_name TEXT NOT NULL,
    test_id TEXT,
    canonical_name TEXT,
    value REAL,
    value_text TEXT NOT NULL,
    unit TEXT NOT NULL,
    unit_normalized TEXT,
    value_canonical REAL,
    ref_original_text TEXT NOT NULL,
    ref_type TEXT NOT NULL,
    ref_low REAL,
    ref_high REAL,
    ref_low_inclusive INTEGER NOT NULL,
    ref_high_inclusive INTEGER NOT NULL,
    ref_low_canonical REAL,
    ref_high_canonical REAL,
    status TEXT NOT NULL,
    lab_flag TEXT NOT NULL DEFAULT '',
    is_lab_critical INTEGER NOT NULL DEFAULT 0,
    parse_status TEXT NOT NULL,
    review_reasons TEXT NOT NULL,
    source_page INTEGER NOT NULL,
    source_position INTEGER NOT NULL,
    source_method TEXT NOT NULL,
    source_raw_text TEXT NOT NULL
);
"""

CREATE_RESULTS_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_results_report_id ON results(report_id);",
    "CREATE INDEX IF NOT EXISTS idx_results_test_id ON results(test_id);",
    "CREATE INDEX IF NOT EXISTS idx_results_report_test_status ON results(report_id, test_id, parse_status);",
    "CREATE INDEX IF NOT EXISTS idx_reports_user_excluded_date ON reports(user_id, is_excluded, report_date, id);",
)

# A historical result is a fact about what the lab printed; a later report's range
# must never rewrite it, while human-review mapping fields may still be updated.
CREATE_RESULTS_IMMUTABILITY_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS prevent_immutable_result_updates
BEFORE UPDATE ON results
WHEN OLD.original_name IS NOT NEW.original_name
  OR OLD.value IS NOT NEW.value
  OR OLD.value_text IS NOT NEW.value_text
  OR OLD.unit IS NOT NEW.unit
  OR OLD.ref_original_text IS NOT NEW.ref_original_text
  OR OLD.ref_type IS NOT NEW.ref_type
  OR OLD.ref_low IS NOT NEW.ref_low
  OR OLD.ref_high IS NOT NEW.ref_high
  OR OLD.ref_low_inclusive IS NOT NEW.ref_low_inclusive
  OR OLD.ref_high_inclusive IS NOT NEW.ref_high_inclusive
  OR OLD.status IS NOT NEW.status
  OR OLD.lab_flag IS NOT NEW.lab_flag
  OR OLD.is_lab_critical IS NOT NEW.is_lab_critical
  OR OLD.source_page IS NOT NEW.source_page
  OR OLD.source_position IS NOT NEW.source_position
  OR OLD.source_method IS NOT NEW.source_method
  OR OLD.source_raw_text IS NOT NEW.source_raw_text
BEGIN
    SELECT RAISE(ABORT, 'Immutable historical result fields cannot be modified.');
END;
"""

# change_log, test_profiles, and analysis_notes are created now so deletion rules
# are complete; later phases own their contents.
CREATE_CHANGE_LOG_TABLE = """
CREATE TABLE IF NOT EXISTS change_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    previous_report_id INTEGER REFERENCES reports(id) ON DELETE CASCADE,
    test_id TEXT NOT NULL,
    label TEXT NOT NULL,
    previous_status TEXT,
    current_status TEXT NOT NULL,
    previous_value_canonical REAL,
    current_value_canonical REAL,
    absolute_change REAL,
    percent_change REAL,
    range_differs INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""

CREATE_TEST_PROFILES_TABLE = """
CREATE TABLE IF NOT EXISTS test_profiles (
    user_id TEXT NOT NULL,
    test_id TEXT NOT NULL,
    times_seen INTEGER NOT NULL,
    times_abnormal INTEGER NOT NULL,
    baseline_value_canonical REAL,
    current_status TEXT NOT NULL,
    streak_length INTEGER NOT NULL,
    first_abnormal_date TEXT,
    last_abnormal_date TEXT,
    last_report_id INTEGER REFERENCES reports(id) ON DELETE SET NULL,
    watch_state TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, test_id)
);
"""

CREATE_ANALYSIS_NOTES_TABLE = """
CREATE TABLE IF NOT EXISTS analysis_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    summary_text TEXT NOT NULL,
    model_name TEXT,
    created_at TEXT NOT NULL
);
"""

CREATE_USERS_TABLE = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    full_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL
);
"""

CREATE_USER_SESSIONS_TABLE = """
CREATE TABLE IF NOT EXISTS user_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);
"""

CREATE_USER_SESSIONS_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_user_sessions_user_id ON user_sessions(user_id);"
)

CREATE_REPORT_EXPLANATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS report_explanations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    report_label TEXT NOT NULL,
    summary_text TEXT NOT NULL,
    source TEXT NOT NULL,
    retried INTEGER NOT NULL DEFAULT 0 CHECK (retried IN (0, 1)),
    validation_status TEXT NOT NULL,
    warnings_json TEXT NOT NULL DEFAULT '[]',
    findings_json TEXT NOT NULL DEFAULT '[]',
    report_ids_json TEXT NOT NULL DEFAULT '[]',
    context_fingerprint TEXT NOT NULL,
    model_name TEXT,
    schema_version TEXT NOT NULL DEFAULT '1.0',
    created_at TEXT NOT NULL
);
"""

CREATE_REPORT_EXPLANATIONS_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_report_explanations_user_report "
    "ON report_explanations(user_id, report_id, id DESC);"
)

CREATE_REPORT_CHUNKS_TABLE = """
CREATE TABLE IF NOT EXISTS report_chunks (
    chunk_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    section_name TEXT NOT NULL,
    document_type TEXT NOT NULL,
    content_type TEXT NOT NULL,
    source_reference TEXT NOT NULL,
    report_date TEXT NOT NULL,
    test_ids_json TEXT NOT NULL DEFAULT '[]',
    content_hash TEXT NOT NULL,
    chunk_text TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    embedding_json TEXT NOT NULL,
    embedding_model TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

CREATE_REPORT_CHUNKS_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_report_chunks_user_report "
    "ON report_chunks(user_id, report_id, chunk_index);"
)


def initialize_schema(connection: sqlite3.Connection) -> None:
    """Create all tables, indexes, and triggers, and record schema version."""
    statements = (
        CREATE_REPORTS_TABLE,
        CREATE_RESULTS_TABLE,
        *CREATE_RESULTS_INDEXES,
        CREATE_RESULTS_IMMUTABILITY_TRIGGER,
        CREATE_CHANGE_LOG_TABLE,
        CREATE_TEST_PROFILES_TABLE,
        CREATE_ANALYSIS_NOTES_TABLE,
        CREATE_USERS_TABLE,
        CREATE_USER_SESSIONS_TABLE,
        CREATE_USER_SESSIONS_INDEX,
        CREATE_REPORT_EXPLANATIONS_TABLE,
        CREATE_REPORT_EXPLANATIONS_INDEX,
        CREATE_REPORT_CHUNKS_TABLE,
        CREATE_REPORT_CHUNKS_INDEX,
    )
    connection.execute("BEGIN IMMEDIATE;")
    try:
        for statement in statements:
            connection.execute(statement)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
