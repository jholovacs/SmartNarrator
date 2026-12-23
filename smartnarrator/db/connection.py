"""SQLite connection helpers."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def connect(db_path: Path | str) -> sqlite3.Connection:
    """Open a SQLite connection with WAL and strict FK settings."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = FULL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Apply schema.sql then idempotent migrations for existing job DBs."""
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    conn.executescript(sql)
    migrate_db(conn)


def migrate_db(conn: sqlite3.Connection) -> None:
    """Additive migrations that CREATE IF NOT EXISTS cannot cover."""
    cols = {
        row[1]
        for row in conn.execute("PRAGMA table_info(audio_beats)").fetchall()
    }
    if "proof_ok" not in cols:
        conn.execute(
            "ALTER TABLE audio_beats ADD COLUMN proof_ok INTEGER NOT NULL DEFAULT 0"
        )

    if "acting_json" not in cols:
        try:
            conn.execute("ALTER TABLE audio_beats ADD COLUMN acting_json TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError as exc:  # another thread / process migrated first
            if "duplicate column" not in str(exc):
                raise

    render_cols = {
        row[1]
        for row in conn.execute("PRAGMA table_info(audio_renders)").fetchall()
    }
    if render_cols:
        if "sample_rate" not in render_cols:
            conn.execute("ALTER TABLE audio_renders ADD COLUMN sample_rate INTEGER")
        if "norm_version" not in render_cols:
            conn.execute("ALTER TABLE audio_renders ADD COLUMN norm_version TEXT")

    # Relax / rebuild pipeline_jobs CHECK so awaiting_proof / proofed are legal.
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='pipeline_jobs'"
    ).fetchone()
    create_sql = (row[0] or "") if row else ""
    if "awaiting_proof" not in create_sql and create_sql:
        _rebuild_pipeline_jobs_status_check(conn)

    # llm_calls.stage may need 'proof'
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='llm_calls'"
    ).fetchone()
    create_sql = (row[0] or "") if row else ""
    if create_sql and "'proof'" not in create_sql:
        _rebuild_llm_calls_stage_check(conn)


def _rebuild_pipeline_jobs_status_check(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.executescript(
        """
        CREATE TABLE pipeline_jobs_new (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            source_path TEXT NOT NULL,
            source_sha256 TEXT NOT NULL,
            canonical_text_path TEXT NOT NULL,
            status TEXT NOT NULL CHECK (
                status IN (
                    'pending', 'running', 'awaiting_review', 'partial',
                    'synthesizing', 'awaiting_proof', 'proofed',
                    'mastering', 'completed', 'failed'
                )
            ),
            config_snapshot TEXT NOT NULL,
            stop_requested INTEGER NOT NULL DEFAULT 0 CHECK (stop_requested IN (0, 1)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO pipeline_jobs_new
            SELECT id, title, source_path, source_sha256, canonical_text_path,
                   status, config_snapshot, stop_requested, created_at, updated_at
            FROM pipeline_jobs;
        DROP TABLE pipeline_jobs;
        ALTER TABLE pipeline_jobs_new RENAME TO pipeline_jobs;
        """
    )
    conn.execute("PRAGMA foreign_keys = ON")


def _rebuild_llm_calls_stage_check(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.executescript(
        """
        CREATE TABLE llm_calls_new (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES pipeline_jobs(id) ON DELETE CASCADE,
            chunk_id TEXT REFERENCES chunks(id) ON DELETE CASCADE,
            beat_id TEXT REFERENCES audio_beats(id) ON DELETE CASCADE,
            stage TEXT NOT NULL CHECK (stage IN ('pass1', 'pass2', 'normalize', 'proof')),
            prompt_version TEXT NOT NULL,
            input_hash TEXT NOT NULL,
            request_json TEXT,
            response_raw TEXT,
            response_json TEXT,
            status TEXT NOT NULL CHECK (status IN ('started', 'valid', 'invalid', 'error')),
            error TEXT,
            created_at TEXT NOT NULL,
            UNIQUE (chunk_id, beat_id, stage, input_hash, prompt_version)
        );
        INSERT INTO llm_calls_new
            SELECT id, job_id, chunk_id, beat_id, stage, prompt_version, input_hash,
                   request_json, response_raw, response_json, status, error, created_at
            FROM llm_calls;
        DROP TABLE llm_calls;
        ALTER TABLE llm_calls_new RENAME TO llm_calls;
        CREATE INDEX IF NOT EXISTS idx_llm_calls_chunk_stage ON llm_calls(chunk_id, stage);
        """
    )
    conn.execute("PRAGMA foreign_keys = ON")
