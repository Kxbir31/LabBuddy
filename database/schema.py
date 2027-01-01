"""SQLite DDL statements and v2 schema initialization for LabBuddy."""

import sqlite3

SCHEMA_VERSION = 8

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

CREATE_PARAMETER_REGISTRY_TABLE = """
CREATE TABLE IF NOT EXISTS parameter_registry (
    parameter_id TEXT PRIMARY KEY,
    canonical_name TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    category TEXT NOT NULL,
    canonical_unit TEXT NOT NULL,
    plausible_min REAL,
    plausible_max REAL,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    registry_version TEXT NOT NULL,
    parameter_metadata_json TEXT NOT NULL DEFAULT '{}'
        CHECK (json_valid(parameter_metadata_json)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (plausible_min IS NULL OR plausible_max IS NULL OR plausible_min <= plausible_max)
);
"""

CREATE_PARAMETER_ALIASES_TABLE = """
CREATE TABLE IF NOT EXISTS parameter_aliases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parameter_id TEXT NOT NULL REFERENCES parameter_registry(parameter_id) ON DELETE RESTRICT,
    alias_raw TEXT NOT NULL,
    alias_normalized TEXT NOT NULL,
    UNIQUE (parameter_id, alias_normalized)
);
"""

CREATE_PARAMETER_ALIASES_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_parameter_aliases_norm "
    "ON parameter_aliases(alias_normalized);"
)

CREATE_UNIT_CONVERSIONS_TABLE = """
CREATE TABLE IF NOT EXISTS unit_conversions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parameter_id TEXT NOT NULL REFERENCES parameter_registry(parameter_id) ON DELETE RESTRICT,
    unit_raw TEXT NOT NULL,
    unit_normalized_key TEXT NOT NULL,
    scale_factor REAL NOT NULL CHECK (scale_factor > 0),
    offset_value REAL NOT NULL DEFAULT 0.0,
    UNIQUE (parameter_id, unit_normalized_key)
);
"""

CREATE_UNIT_CONVERSIONS_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_unit_conversions_key "
    "ON unit_conversions(parameter_id, unit_normalized_key);"
)

CREATE_LEGACY_PARAMETER_MAPPING_TABLE = """
CREATE TABLE IF NOT EXISTS legacy_parameter_mapping (
    legacy_test_id TEXT PRIMARY KEY,
    canonical_parameter_id TEXT REFERENCES parameter_registry(parameter_id) ON DELETE RESTRICT,
    mapping_status TEXT NOT NULL
        CHECK (mapping_status IN ('mapped', 'unmapped', 'ambiguous')),
    mapping_source TEXT NOT NULL,
    review_metadata_json TEXT NOT NULL DEFAULT '{}'
        CHECK (json_valid(review_metadata_json)),
    migrated_at TEXT NOT NULL
);
"""

CREATE_REPORTS_TABLE = """
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    file_hash TEXT NOT NULL,
    file_name TEXT NOT NULL,
    report_date TEXT NOT NULL,
    date_source TEXT NOT NULL CHECK (date_source IN ('parsed', 'user_confirmed')),
    date_label TEXT,
    lab_name TEXT,
    page_count INTEGER NOT NULL CHECK (page_count >= 1),
    uploaded_at TEXT NOT NULL,
    processing_status TEXT NOT NULL DEFAULT 'processed'
        CHECK (processing_status IN ('pending', 'processed', 'needs_review', 'failed')),
    extraction_metadata_json TEXT NOT NULL DEFAULT '{}'
        CHECK (json_valid(extraction_metadata_json)),
    is_excluded INTEGER NOT NULL DEFAULT 0 CHECK (is_excluded IN (0, 1)),
    UNIQUE (user_id, file_hash),
    UNIQUE (id, user_id)
);
"""

CREATE_RESULTS_TABLE = """
CREATE TABLE IF NOT EXISTS results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    parameter_id TEXT REFERENCES parameter_registry(parameter_id) ON DELETE RESTRICT,
    original_name TEXT NOT NULL,
    canonical_name TEXT,
    value REAL,
    value_text TEXT NOT NULL,
    unit TEXT NOT NULL,
    unit_normalized TEXT,
    value_canonical REAL,
    ref_original_text TEXT NOT NULL,
    ref_type TEXT NOT NULL
        CHECK (ref_type IN ('TWO_SIDED', 'UPPER_ONLY', 'LOWER_ONLY', 'MISSING', 'UNPARSEABLE')),
    ref_low REAL,
    ref_high REAL,
    ref_low_inclusive INTEGER NOT NULL CHECK (ref_low_inclusive IN (0, 1)),
    ref_high_inclusive INTEGER NOT NULL CHECK (ref_high_inclusive IN (0, 1)),
    ref_low_canonical REAL,
    ref_high_canonical REAL,
    status TEXT NOT NULL CHECK (status IN ('LOW', 'HIGH', 'NORMAL', 'UNKNOWN')),
    lab_flag TEXT NOT NULL DEFAULT '',
    is_lab_critical INTEGER NOT NULL DEFAULT 0 CHECK (is_lab_critical IN (0, 1)),
    parse_status TEXT NOT NULL CHECK (parse_status IN ('VERIFIED', 'NEEDS_REVIEW')),
    review_reasons TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(review_reasons)),
    extraction_confidence REAL
        CHECK (extraction_confidence IS NULL OR (extraction_confidence >= 0.0 AND extraction_confidence <= 1.0)),
    source_page INTEGER NOT NULL CHECK (source_page >= 1),
    source_position INTEGER NOT NULL CHECK (source_position >= 1),
    source_method TEXT NOT NULL CHECK (source_method IN ('TABLE', 'TEXT_LINE')),
    source_raw_text TEXT NOT NULL
);
"""

CREATE_RESULTS_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_results_report_id ON results(report_id);",
    "CREATE INDEX IF NOT EXISTS idx_results_parameter_id ON results(parameter_id);",
    "CREATE INDEX IF NOT EXISTS idx_results_report_param_status ON results(report_id, parameter_id, parse_status);",
    "CREATE INDEX IF NOT EXISTS idx_reports_user_excluded_date ON reports(user_id, is_excluded, report_date, id);",
)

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

CREATE_TEST_PROFILES_TABLE = """
CREATE TABLE IF NOT EXISTS test_profiles (
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    parameter_id TEXT NOT NULL REFERENCES parameter_registry(parameter_id) ON DELETE RESTRICT,
    times_seen INTEGER NOT NULL CHECK (times_seen >= 0),
    times_abnormal INTEGER NOT NULL CHECK (times_abnormal >= 0),
    baseline_value_canonical REAL,
    current_status TEXT NOT NULL CHECK (current_status IN ('LOW', 'HIGH', 'NORMAL', 'UNKNOWN')),
    streak_length INTEGER NOT NULL CHECK (streak_length >= 0),
    first_abnormal_date TEXT,
    last_abnormal_date TEXT,
    last_report_id INTEGER REFERENCES reports(id) ON DELETE SET NULL,
    watch_state TEXT NOT NULL
        CHECK (watch_state IN ('normal', 'abnormal', 'persistent_abnormal', 'lab_critical')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, parameter_id)
);
"""

CREATE_TEST_PROFILES_OWNERSHIP_TRIGGERS = (
    """
CREATE TRIGGER IF NOT EXISTS enforce_test_profile_report_ownership_insert
BEFORE INSERT ON test_profiles
WHEN NEW.last_report_id IS NOT NULL
 AND NOT EXISTS (
     SELECT 1 FROM reports WHERE id = NEW.last_report_id AND user_id = NEW.user_id
 )
BEGIN
    SELECT RAISE(ABORT, 'test_profiles.last_report_id must belong to test_profiles.user_id.');
END;
""",
    """
CREATE TRIGGER IF NOT EXISTS enforce_test_profile_report_ownership_update
BEFORE UPDATE OF user_id, last_report_id ON test_profiles
WHEN NEW.last_report_id IS NOT NULL
 AND NOT EXISTS (
     SELECT 1 FROM reports WHERE id = NEW.last_report_id AND user_id = NEW.user_id
 )
BEGIN
    SELECT RAISE(ABORT, 'test_profiles.last_report_id must belong to test_profiles.user_id.');
END;
""",
)

CREATE_CHANGE_LOG_TABLE = """
CREATE TABLE IF NOT EXISTS change_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    report_id INTEGER NOT NULL,
    previous_report_id INTEGER,
    parameter_id TEXT NOT NULL REFERENCES parameter_registry(parameter_id) ON DELETE RESTRICT,
    label TEXT NOT NULL,
    previous_status TEXT,
    current_status TEXT NOT NULL,
    previous_value_canonical REAL,
    current_value_canonical REAL,
    absolute_change REAL,
    percent_change REAL,
    range_differs INTEGER NOT NULL DEFAULT 0 CHECK (range_differs IN (0, 1)),
    created_at TEXT NOT NULL,
    FOREIGN KEY (report_id, user_id) REFERENCES reports(id, user_id) ON DELETE CASCADE,
    FOREIGN KEY (previous_report_id, user_id) REFERENCES reports(id, user_id) ON DELETE CASCADE
);
"""

CREATE_CHANGE_LOG_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_change_log_user_report_param "
    "ON change_log(user_id, report_id, parameter_id);"
)

# Retained for active per-test explanation endpoints until API deprecation phase.
CREATE_ANALYSIS_NOTES_TABLE = """
CREATE TABLE IF NOT EXISTS analysis_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    summary_text TEXT NOT NULL,
    model_name TEXT,
    created_at TEXT NOT NULL
);
"""

CREATE_REPORT_EXPLANATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS report_explanations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    report_id INTEGER NOT NULL,
    report_label TEXT NOT NULL,
    summary_text TEXT NOT NULL,
    source TEXT NOT NULL,
    retried INTEGER NOT NULL DEFAULT 0 CHECK (retried IN (0, 1)),
    validation_status TEXT NOT NULL,
    warnings_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(warnings_json)),
    findings_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(findings_json)),
    report_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(report_ids_json)),
    context_fingerprint TEXT NOT NULL,
    model_name TEXT,
    schema_version TEXT NOT NULL DEFAULT '1.0',
    created_at TEXT NOT NULL,
    FOREIGN KEY (report_id, user_id) REFERENCES reports(id, user_id) ON DELETE CASCADE
);
"""

CREATE_REPORT_EXPLANATIONS_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_report_explanations_user_report "
    "ON report_explanations(user_id, report_id, id DESC);"
)

CREATE_RESULT_REVIEW_EVENTS_TABLE = """
CREATE TABLE IF NOT EXISTS result_review_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    result_id INTEGER NOT NULL REFERENCES results(id) ON DELETE CASCADE,
    report_id INTEGER NOT NULL,
    user_id TEXT NOT NULL,
    previous_parameter_id TEXT REFERENCES parameter_registry(parameter_id) ON DELETE RESTRICT,
    new_parameter_id TEXT NOT NULL REFERENCES parameter_registry(parameter_id) ON DELETE RESTRICT,
    previous_parse_status TEXT NOT NULL CHECK (previous_parse_status IN ('VERIFIED', 'NEEDS_REVIEW')),
    new_parse_status TEXT NOT NULL CHECK (new_parse_status IN ('VERIFIED', 'NEEDS_REVIEW')),
    previous_review_reasons_json TEXT NOT NULL CHECK (json_valid(previous_review_reasons_json)),
    new_review_reasons_json TEXT NOT NULL CHECK (json_valid(new_review_reasons_json)),
    reviewer_note TEXT NOT NULL DEFAULT '',
    reviewed_at TEXT NOT NULL,
    FOREIGN KEY (report_id, user_id) REFERENCES reports(id, user_id) ON DELETE CASCADE
);
"""

CREATE_RESULT_REVIEW_EVENTS_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_result_review_events_result "
    "ON result_review_events(result_id, id DESC);",
    "CREATE INDEX IF NOT EXISTS idx_result_review_events_user_report "
    "ON result_review_events(user_id, report_id, reviewed_at DESC, id DESC);",
)

CREATE_RESULT_REVIEW_EVENTS_TRIGGERS = (
    """
CREATE TRIGGER IF NOT EXISTS enforce_review_event_result_report_match
BEFORE INSERT ON result_review_events
WHEN NOT EXISTS (
    SELECT 1 FROM results WHERE id = NEW.result_id AND report_id = NEW.report_id
)
BEGIN
    SELECT RAISE(ABORT, 'result_review_events.result_id must belong to result_review_events.report_id.');
END;
""",
    """
CREATE TRIGGER IF NOT EXISTS prevent_review_event_updates
BEFORE UPDATE ON result_review_events
BEGIN
    SELECT RAISE(ABORT, 'result_review_events records are append-only and cannot be updated.');
END;
""",
)

CREATE_USER_RESET_OPERATIONS_TABLE_V5 = """
CREATE TABLE IF NOT EXISTS user_reset_operations (
    operation_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN (
            'REQUESTED',
            'CHAT_DELETE_PENDING',
            'CLINICAL_DELETE_PENDING',
            'RECOVERY_REQUIRED',
            'COMPLETED'
        )),
    phase TEXT NOT NULL
        CHECK (phase IN (
            'REQUESTED',
            'CHAT_DELETE',
            'CLINICAL_DELETE',
            'COMPLETED'
        )),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    last_failure_code TEXT,
    worker_id TEXT,
    lease_expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    CHECK (
        (status = 'COMPLETED' AND phase = 'COMPLETED' AND completed_at IS NOT NULL)
        OR (status != 'COMPLETED' AND completed_at IS NULL)
    ),
    UNIQUE (user_id, idempotency_key)
);
"""

CREATE_USER_RESET_OPERATIONS_TABLE_V6 = """
CREATE TABLE IF NOT EXISTS user_reset_operations (
    operation_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN (
            'REQUESTED',
            'CHAT_DELETE_PENDING',
            'CLINICAL_DELETE_PENDING',
            'RECOVERY_REQUIRED',
            'COMPLETED'
        )),
    phase TEXT NOT NULL
        CHECK (phase IN (
            'REQUESTED',
            'CHAT_DELETE',
            'CLINICAL_DELETE',
            'COMPLETED'
        )),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    last_failure_code TEXT,
    worker_id TEXT,
    lease_expires_at TEXT,
    claim_generation INTEGER NOT NULL DEFAULT 0 CHECK (claim_generation >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    CHECK (
        (status = 'COMPLETED' AND phase = 'COMPLETED' AND completed_at IS NOT NULL)
        OR (status != 'COMPLETED' AND completed_at IS NULL)
    ),
    UNIQUE (user_id, idempotency_key)
);
"""

CREATE_USER_RESET_OPERATIONS_TABLE_V7 = """
CREATE TABLE IF NOT EXISTS user_reset_operations (
    operation_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN (
            'REQUESTED',
            'CHAT_DELETE_PENDING',
            'CLINICAL_DELETE_PENDING',
            'RECOVERY_REQUIRED',
            'COMPLETED'
        )),
    phase TEXT NOT NULL
        CHECK (phase IN (
            'REQUESTED',
            'CHAT_DELETE',
            'CLINICAL_DELETE',
            'COMPLETED'
        )),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    last_failure_code TEXT,
    worker_id TEXT,
    lease_expires_at TEXT,
    claim_generation INTEGER NOT NULL DEFAULT 0 CHECK (claim_generation >= 0),
    ownership_state TEXT NOT NULL DEFAULT 'UNCLAIMED'
        CHECK (ownership_state IN ('UNCLAIMED', 'TAKEOVER_PENDING', 'ACTIVE', 'COMPLETED')),
    pending_worker_id TEXT,
    pending_claim_generation INTEGER,
    completion_token TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    CHECK (
        (status = 'COMPLETED' AND phase = 'COMPLETED' AND completed_at IS NOT NULL)
        OR (status != 'COMPLETED' AND completed_at IS NULL)
    ),
    UNIQUE (user_id, idempotency_key)
);
"""

CREATE_USER_RESET_OPERATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS user_reset_operations (
    operation_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN (
            'REQUESTED',
            'CHAT_DELETE_PENDING',
            'CLINICAL_DELETE_PENDING',
            'FINALIZATION_PENDING',
            'RECOVERY_REQUIRED',
            'COMPLETED'
        )),
    phase TEXT NOT NULL
        CHECK (phase IN (
            'REQUESTED',
            'CHAT_DELETE',
            'CLINICAL_DELETE',
            'FINALIZATION',
            'COMPLETED'
        )),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    last_failure_code TEXT,
    worker_id TEXT,
    lease_expires_at TEXT,
    claim_generation INTEGER NOT NULL DEFAULT 0 CHECK (claim_generation >= 0),
    ownership_state TEXT NOT NULL DEFAULT 'UNCLAIMED'
        CHECK (ownership_state IN ('UNCLAIMED', 'TAKEOVER_PENDING', 'ACTIVE', 'COMPLETED')),
    pending_worker_id TEXT,
    pending_claim_generation INTEGER,
    activation_token TEXT,
    completion_token TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    CHECK (
        (status = 'COMPLETED' AND phase = 'COMPLETED' AND completed_at IS NOT NULL)
        OR (status != 'COMPLETED' AND completed_at IS NULL)
    ),
    UNIQUE (user_id, idempotency_key)
);
"""

CREATE_USER_RESET_OPERATIONS_INDEXES = (
    """
CREATE UNIQUE INDEX IF NOT EXISTS uq_user_reset_operations_one_active
    ON user_reset_operations(user_id)
    WHERE status != 'COMPLETED';
""",
    """
CREATE INDEX IF NOT EXISTS idx_user_reset_operations_user_created
    ON user_reset_operations(user_id, created_at DESC, operation_id DESC);
""",
)

V3_DDL_STATEMENTS = (
    CREATE_USERS_TABLE,
    CREATE_USER_SESSIONS_TABLE,
    CREATE_USER_SESSIONS_INDEX,
    CREATE_PARAMETER_REGISTRY_TABLE,
    CREATE_PARAMETER_ALIASES_TABLE,
    CREATE_PARAMETER_ALIASES_INDEX,
    CREATE_UNIT_CONVERSIONS_TABLE,
    CREATE_UNIT_CONVERSIONS_INDEX,
    CREATE_LEGACY_PARAMETER_MAPPING_TABLE,
    CREATE_REPORTS_TABLE,
    CREATE_RESULTS_TABLE,
    *CREATE_RESULTS_INDEXES,
    CREATE_RESULTS_IMMUTABILITY_TRIGGER,
    CREATE_TEST_PROFILES_TABLE,
    *CREATE_TEST_PROFILES_OWNERSHIP_TRIGGERS,
    CREATE_CHANGE_LOG_TABLE,
    CREATE_CHANGE_LOG_INDEX,
    CREATE_ANALYSIS_NOTES_TABLE,
    CREATE_REPORT_EXPLANATIONS_TABLE,
    CREATE_REPORT_EXPLANATIONS_INDEX,
    CREATE_RESULT_REVIEW_EVENTS_TABLE,
    *CREATE_RESULT_REVIEW_EVENTS_INDEXES,
    *CREATE_RESULT_REVIEW_EVENTS_TRIGGERS,
)

V4_DDL_STATEMENTS = (
    *V3_DDL_STATEMENTS,
    CREATE_USER_RESET_OPERATIONS_TABLE_V5,
    *CREATE_USER_RESET_OPERATIONS_INDEXES,
)

CREATE_USER_MUTATION_GATES_TABLE = """
CREATE TABLE IF NOT EXISTS user_mutation_gates (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE RESTRICT,
    admission_closed INTEGER NOT NULL DEFAULT 0 CHECK (admission_closed IN (0, 1)),
    active_operation_id TEXT REFERENCES user_reset_operations(operation_id) ON DELETE SET NULL,
    gate_epoch INTEGER NOT NULL DEFAULT 1 CHECK (gate_epoch >= 1),
    closed_at TEXT,
    updated_at TEXT NOT NULL
);
"""

CREATE_USER_MUTATION_PERMITS_TABLE = """
CREATE TABLE IF NOT EXISTS user_mutation_permits (
    permit_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    operation_name TEXT NOT NULL,
    worker_id TEXT NOT NULL,
    gate_epoch INTEGER NOT NULL CHECK (gate_epoch >= 1),
    state TEXT NOT NULL CHECK (state IN ('ACTIVE', 'RELEASED', 'EXPIRED')),
    acquired_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    released_at TEXT
);
"""

CREATE_USER_MUTATION_PERMITS_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_user_mutation_permits_user_state "
    "ON user_mutation_permits(user_id, state, expires_at);"
)

V5_DDL_STATEMENTS = (
    *V4_DDL_STATEMENTS,
    CREATE_USER_MUTATION_GATES_TABLE,
    CREATE_USER_MUTATION_PERMITS_TABLE,
    CREATE_USER_MUTATION_PERMITS_INDEX,
)

V6_DDL_STATEMENTS = (
    *V3_DDL_STATEMENTS,
    CREATE_USER_RESET_OPERATIONS_TABLE_V6,
    *CREATE_USER_RESET_OPERATIONS_INDEXES,
    CREATE_USER_MUTATION_GATES_TABLE,
    CREATE_USER_MUTATION_PERMITS_TABLE,
    CREATE_USER_MUTATION_PERMITS_INDEX,
)

V7_DDL_STATEMENTS = (
    *V3_DDL_STATEMENTS,
    CREATE_USER_RESET_OPERATIONS_TABLE_V7,
    *CREATE_USER_RESET_OPERATIONS_INDEXES,
    CREATE_USER_MUTATION_GATES_TABLE,
    CREATE_USER_MUTATION_PERMITS_TABLE,
    CREATE_USER_MUTATION_PERMITS_INDEX,
)

V8_DDL_STATEMENTS = (
    *V3_DDL_STATEMENTS,
    CREATE_USER_RESET_OPERATIONS_TABLE,
    *CREATE_USER_RESET_OPERATIONS_INDEXES,
    CREATE_USER_MUTATION_GATES_TABLE,
    CREATE_USER_MUTATION_PERMITS_TABLE,
    CREATE_USER_MUTATION_PERMITS_INDEX,
)


def initialize_schema(connection: sqlite3.Connection) -> None:
    """Create all v8 tables, indexes, and triggers, and record schema version."""
    connection.execute("BEGIN IMMEDIATE;")
    try:
        for statement in V8_DDL_STATEMENTS:
            connection.execute(statement)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
