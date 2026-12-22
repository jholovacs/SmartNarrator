"""Structured JSONL logging mirrored to stage_events."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class EventLogger:
    """Append stage events to SQLite and a per-job JSONL file."""

    def __init__(self, conn: sqlite3.Connection, job_id: str, jsonl_path: Path) -> None:
        self.conn = conn
        self.job_id = job_id
        self.jsonl_path = jsonl_path
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)

    def emit(
        self,
        *,
        entity_type: str,
        entity_id: str,
        to_status: str,
        from_status: str | None = None,
        detail: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> None:
        ts = created_at or utc_now()
        detail_json = json.dumps(detail, ensure_ascii=False, sort_keys=True) if detail else None
        self.conn.execute(
            """
            INSERT INTO stage_events (
                job_id, entity_type, entity_id, from_status, to_status, detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (self.job_id, entity_type, entity_id, from_status, to_status, detail_json, ts),
        )
        record = {
            "ts": ts,
            "job_id": self.job_id,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "from_status": from_status,
            "to_status": to_status,
            "detail": detail or {},
        }
        with self.jsonl_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
