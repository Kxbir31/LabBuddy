"""SQLite connection factory with foreign keys enabled."""

import sqlite3
from pathlib import Path


def open_connection(db_path: Path) -> sqlite3.Connection:
    """Open a SQLite connection, creating parent directories and enabling FKs."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path, timeout=5.0)
    connection.row_factory = sqlite3.Row
    # SQLite disables foreign-key enforcement unless enabled on every connection.
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def enable_wal_mode(connection: sqlite3.Connection) -> str:
    """Enable persistent WAL journal mode on initialization/migration and verify."""
    row = connection.execute("PRAGMA journal_mode = WAL").fetchone()
    mode = str(row[0]).lower() if row is not None else ""
    if mode not in {"wal", "memory"}:
        raise RuntimeError(f"Failed to activate WAL journal mode (got '{mode}').")
    return mode
