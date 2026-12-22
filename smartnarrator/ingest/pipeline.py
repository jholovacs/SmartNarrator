"""End-to-end ingest: extract → structure → persist."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from smartnarrator.config import AppConfig, load_config
from smartnarrator.db.connection import connect, init_db
from smartnarrator.db import repos
from smartnarrator.ids import new_id
from smartnarrator.ingest.chunker import structure_manuscript
from smartnarrator.ingest.extract import extract_manuscript
from smartnarrator.log import EventLogger, utc_now


def ingest_manuscript(
    source: Path | str,
    *,
    config: AppConfig | None = None,
    config_path: Path | str | None = None,
    work_dir: Path | str | None = None,
    title: str | None = None,
    force_new: bool = False,
) -> dict[str, Any]:
    """
    Ingest a manuscript into a pipeline job.

    Same source bytes (source_sha256) reuse the furthest-along existing job under
    work_dir unless force_new=True. One manuscript → one project.
    """
    cfg = config or load_config(config_path)
    root = Path(work_dir) if work_dir is not None else Path(cfg.paths.work_dir)
    root.mkdir(parents=True, exist_ok=True)
    extracted = extract_manuscript(source)

    if not force_new:
        from smartnarrator.jobs import find_jobs_by_source_sha, pick_canonical_job

        existing = pick_canonical_job(root, extracted.source_sha256)
        if existing is not None:
            duplicates = find_jobs_by_source_sha(root, extracted.source_sha256)
            return {
                "job_id": existing["job_id"],
                "title": existing["title"],
                "db_path": existing["db_path"],
                "canonical_text_path": existing["canonical_text_path"],
                "source_sha256": extracted.source_sha256,
                "status": existing["status"],
                "reused": True,
                "duplicates": [
                    {"job_id": d["job_id"], "status": d["status"]}
                    for d in duplicates
                    if d["job_id"] != existing["job_id"]
                ],
            }

    chapters, chunks = structure_manuscript(
        extracted.text, cfg.ingest, anchors=extracted.anchors
    )

    job_id = new_id()
    job_path = root / job_id
    job_path.mkdir(parents=True, exist_ok=False)
    canonical = job_path / "source.txt"
    canonical.write_text(extracted.text, encoding="utf-8", newline="\n")

    # Re-read to confirm on-disk bytes match the offset space we will store.
    source_text = canonical.read_text(encoding="utf-8")
    if source_text != extracted.text:
        raise RuntimeError("canonical source.txt diverged from extracted text")

    db_path = job_path / "pipeline.db"
    conn = connect(db_path)
    job_title = title or extracted.title
    # executescript() commits; apply schema before opening the data transaction.
    init_db(conn)
    try:
        conn.execute("BEGIN IMMEDIATE")
        now = utc_now()
        conn.execute(
            """
            INSERT INTO pipeline_jobs (
                id, title, source_path, source_sha256, canonical_text_path,
                status, config_snapshot, stop_requested, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'pending', ?, 0, ?, ?)
            """,
            (
                job_id,
                job_title,
                str(extracted.source_path),
                extracted.source_sha256,
                str(canonical.resolve()),
                json.dumps(cfg.to_snapshot(), ensure_ascii=False, sort_keys=True),
                now,
                now,
            ),
        )
        repos.ensure_narrator(conn, job_id)

        chapter_rows = [
            {
                "chapter_index": ch.chapter_index,
                "title": ch.title,
                "kind": ch.kind,
                "start_offset": ch.start_offset,
                "end_offset": ch.end_offset,
                "source_anchor": ch.source_anchor,
            }
            for ch in chapters
        ]
        chapter_ids = repos.insert_chapters(conn, job_id, chapter_rows)
        index_to_id = {ch.chapter_index: chapter_ids[i] for i, ch in enumerate(chapters)}

        chunk_rows = [
            {
                "chapter_id": index_to_id[c.chapter_index],
                "chunk_index": c.chunk_index,
                "start_offset": c.start_offset,
                "end_offset": c.end_offset,
                "text_sha256": c.text_sha256,
                "scene_break_before": c.scene_break_before,
            }
            for c in chunks
        ]
        repos.insert_chunks(conn, job_id, chunk_rows)

        logger = EventLogger(conn, job_id, job_path / "events.jsonl")
        logger.emit(
            entity_type="job",
            entity_id=job_id,
            from_status=None,
            to_status="pending",
            detail={
                "event": "ingested",
                "chapters": len(chapters),
                "chunks": len(chunks),
                "source": str(extracted.source_path),
                "title": job_title,
            },
            created_at=now,
        )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    return {
        "job_id": job_id,
        "title": job_title,
        "db_path": str(db_path.resolve()),
        "canonical_text_path": str(canonical.resolve()),
        "chapters": len(chapters),
        "chunks": len(chunks),
        "source_sha256": extracted.source_sha256,
        "chapter_kinds": [ch.kind for ch in chapters],
        "status": "pending",
        "reused": False,
    }
