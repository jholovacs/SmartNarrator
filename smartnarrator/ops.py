"""Shared job operations used by CLI and MCP."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from smartnarrator.config import AppConfig, load_config
from smartnarrator.db.connection import connect
from smartnarrator.db import repos
from smartnarrator.log import EventLogger, utc_now
from smartnarrator.pipeline.machine import ChunkStatus, transition


def resolve_work_dir(
    config: AppConfig | None = None,
    config_path: Path | str | None = None,
    work_dir: Path | str | None = None,
) -> Path:
    cfg = config or load_config(config_path)
    return Path(work_dir) if work_dir is not None else Path(cfg.paths.work_dir)


def list_jobs(work_dir: Path | str | None = None, config_path: Path | str | None = None) -> list[dict[str, Any]]:
    root = resolve_work_dir(config_path=config_path, work_dir=work_dir)
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        db = child / "pipeline.db"
        if not db.is_file():
            continue
        conn = connect(db)
        try:
            job = conn.execute("SELECT * FROM pipeline_jobs WHERE id = ?", (child.name,)).fetchone()
            if not job:
                continue
            counts = {
                r["status"]: r["n"]
                for r in conn.execute(
                    "SELECT status, COUNT(*) AS n FROM chunks WHERE job_id = ? GROUP BY status",
                    (child.name,),
                )
            }
            out.append(
                {
                    "job_id": job["id"],
                    "title": job["title"],
                    "status": job["status"],
                    "stop_requested": bool(job["stop_requested"]),
                    "updated_at": job["updated_at"],
                    "chunk_status_counts": counts,
                }
            )
        finally:
            conn.close()
    return out


def get_status(
    job_id: str,
    *,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> dict[str, Any]:
    root = resolve_work_dir(config_path=config_path, work_dir=work_dir)
    db_path = repos.job_db_path(root, job_id)
    if not db_path.is_file():
        raise FileNotFoundError(f"job not found: {job_id}")
    conn = connect(db_path)
    try:
        job = repos.get_job(conn, job_id)
        if job is None:
            raise FileNotFoundError(f"job not found: {job_id}")
        chapters = repos.list_chapters(conn, job_id)
        chunks = repos.list_chunks(conn, job_id)
        status_counts: dict[str, int] = {}
        for c in chunks:
            status_counts[c["status"]] = status_counts.get(c["status"], 0) + 1
        n_chars = conn.execute(
            "SELECT COUNT(*) AS n FROM characters WHERE job_id = ?", (job_id,)
        ).fetchone()["n"]
        n_beats = conn.execute(
            "SELECT COUNT(*) AS n FROM audio_beats WHERE job_id = ?", (job_id,)
        ).fetchone()["n"]
        return {
            "job_id": job["id"],
            "title": job["title"],
            "status": job["status"],
            "stop_requested": bool(job["stop_requested"]),
            "updated_at": job["updated_at"],
            "chapters": [
                {
                    "index": ch["chapter_index"],
                    "title": ch["title"],
                    "kind": ch["kind"],
                    "pov": ch["pov"],
                    "start_offset": ch["start_offset"],
                    "end_offset": ch["end_offset"],
                }
                for ch in chapters
            ],
            "chunk_count": len(chunks),
            "chunk_status_counts": status_counts,
            "character_count": n_chars,
            "beat_count": n_beats,
        }
    finally:
        conn.close()


def list_chunks(
    job_id: str,
    *,
    status: str | None = None,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    root = resolve_work_dir(config_path=config_path, work_dir=work_dir)
    conn = connect(repos.job_db_path(root, job_id))
    try:
        rows = repos.list_chunks(conn, job_id)
        out = []
        for r in rows:
            if status and r["status"] != status:
                continue
            out.append(
                {
                    "chunk_id": r["id"],
                    "chunk_index": r["chunk_index"],
                    "chapter_id": r["chapter_id"],
                    "status": r["status"],
                    "retry_count": r["retry_count"],
                    "start_offset": r["start_offset"],
                    "end_offset": r["end_offset"],
                    "chars": r["end_offset"] - r["start_offset"],
                    "last_error": r["last_error"],
                    "scene_break_before": bool(r["scene_break_before"]),
                }
            )
        return out
    finally:
        conn.close()


def get_chunk_detail(
    job_id: str,
    chunk_index: int,
    *,
    preview_chars: int = 800,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> dict[str, Any]:
    root = resolve_work_dir(config_path=config_path, work_dir=work_dir)
    db_path = repos.job_db_path(root, job_id)
    conn = connect(db_path)
    try:
        job = repos.get_job(conn, job_id)
        if job is None:
            raise FileNotFoundError(f"job not found: {job_id}")
        chunk = conn.execute(
            """
            SELECT * FROM chunks
            WHERE job_id = ? AND chunk_index = ?
            ORDER BY chapter_id LIMIT 1
            """,
            (job_id, chunk_index),
        ).fetchone()
        if chunk is None:
            raise FileNotFoundError(f"chunk_index {chunk_index} not found")
        source = Path(job["canonical_text_path"]).read_text(encoding="utf-8")
        text = source[chunk["start_offset"] : chunk["end_offset"]]
        calls = [
            {
                "stage": r["stage"],
                "status": r["status"],
                "created_at": r["created_at"],
                "error": r["error"],
                "raw_len": len(r["response_raw"] or ""),
                "response_preview": (r["response_raw"] or "")[:1200],
            }
            for r in conn.execute(
                """
                SELECT * FROM llm_calls
                WHERE chunk_id = ?
                ORDER BY created_at DESC LIMIT 5
                """,
                (chunk["id"],),
            )
        ]
        beats = [
            {
                "beat_order": b["beat_order"],
                "beat_type": b["beat_type"],
                "speaker_label": b["speaker_label"],
                "raw_text": b["raw_text"][:200],
                "status": b["status"],
            }
            for b in conn.execute(
                """
                SELECT * FROM audio_beats
                WHERE chunk_id = ?
                ORDER BY beat_order
                """,
                (chunk["id"],),
            )
        ]
        return {
            "chunk_id": chunk["id"],
            "chunk_index": chunk["chunk_index"],
            "status": chunk["status"],
            "retry_count": chunk["retry_count"],
            "last_error": chunk["last_error"],
            "start_offset": chunk["start_offset"],
            "end_offset": chunk["end_offset"],
            "text_preview": text[:preview_chars],
            "text_len": len(text),
            "llm_calls": calls,
            "beats": beats,
        }
    finally:
        conn.close()


def get_events(
    job_id: str,
    *,
    limit: int = 40,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    root = resolve_work_dir(config_path=config_path, work_dir=work_dir)
    path = root / job_id / "events.jsonl"
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    out: list[dict[str, Any]] = []
    for line in lines[-max(1, limit) :]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def request_stop(
    job_id: str,
    *,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> dict[str, Any]:
    root = resolve_work_dir(config_path=config_path, work_dir=work_dir)
    conn = connect(repos.job_db_path(root, job_id))
    try:
        conn.execute(
            "UPDATE pipeline_jobs SET stop_requested = 1, updated_at = ? WHERE id = ?",
            (utc_now(), job_id),
        )
        return {"job_id": job_id, "stop_requested": True}
    finally:
        conn.close()


def requeue_chunks(
    job_id: str,
    *,
    statuses: list[str] | None = None,
    chunk_indexes: list[int] | None = None,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> dict[str, Any]:
    """Rewind selected chunks toward PENDING for another analysis attempt."""
    statuses = statuses or ["FAILED", "PASS1_RUNNING", "PASS2_RUNNING"]
    root = resolve_work_dir(config_path=config_path, work_dir=work_dir)
    conn = connect(repos.job_db_path(root, job_id))
    logger = EventLogger(conn, job_id, root / job_id / "events.jsonl")
    rewound: list[int] = []
    try:
        rows = list(
            conn.execute(
                "SELECT * FROM chunks WHERE job_id = ? ORDER BY chunk_index", (job_id,)
            )
        )
        for r in rows:
            if chunk_indexes is not None and r["chunk_index"] not in chunk_indexes:
                continue
            if chunk_indexes is None and r["status"] not in statuses:
                continue

            current = r["status"]
            if current == "PASS2_RUNNING":
                target: str = ChunkStatus.PASS1_DONE
            elif current in {"FAILED", "PASS1_RUNNING"}:
                target = ChunkStatus.PENDING
            elif chunk_indexes is not None and current in {
                "PASS1_DONE",
                "PASS2_DONE",
                "PENDING",
            }:
                # Explicit selection can force a full re-extract.
                target = ChunkStatus.PENDING
            else:
                continue
            if current == target:
                continue

            conn.execute("BEGIN IMMEDIATE")
            try:
                if current == "PASS2_DONE" and target == ChunkStatus.PENDING:
                    conn.execute(
                        "DELETE FROM audio_beats WHERE chunk_id = ? AND is_user_locked = 0",
                        (r["id"],),
                    )
                    conn.execute(
                        """
                        UPDATE chunks
                        SET status = 'PENDING', claim_token = NULL,
                            last_error = NULL, retry_count = 0
                        WHERE id = ?
                        """,
                        (r["id"],),
                    )
                    logger.emit(
                        entity_type="chunk",
                        entity_id=r["id"],
                        from_status=current,
                        to_status="PENDING",
                        detail={"event": "force_requeue"},
                    )
                else:
                    transition(
                        conn,
                        logger,
                        entity_type="chunk",
                        entity_id=r["id"],
                        to_status=target,
                        detail={"event": "mcp_requeue"},
                    )
                    conn.execute(
                        """
                        UPDATE chunks
                        SET claim_token = NULL, last_error = NULL, retry_count = 0
                        WHERE id = ?
                        """,
                        (r["id"],),
                    )
                if target == ChunkStatus.PENDING:
                    conn.execute(
                        """
                        DELETE FROM llm_calls
                        WHERE chunk_id = ? AND status IN ('started', 'invalid')
                        """,
                        (r["id"],),
                    )
                conn.execute("COMMIT")
                rewound.append(r["chunk_index"])
            except Exception:
                conn.execute("ROLLBACK")
                raise
        conn.execute(
            """
            UPDATE pipeline_jobs
            SET status = 'pending', stop_requested = 0, updated_at = ?
            WHERE id = ?
            """,
            (utc_now(), job_id),
        )
        return {"job_id": job_id, "rewound_chunk_indexes": rewound, "count": len(rewound)}
    finally:
        conn.close()


def list_characters(
    job_id: str,
    *,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    root = resolve_work_dir(config_path=config_path, work_dir=work_dir)
    conn = connect(repos.job_db_path(root, job_id))
    try:
        rows = conn.execute(
            """
            SELECT id, entity_key, canonical_name, gender, age_bracket, accent,
                   speaks_audible_dialogue, voices_chapter_narration, is_narrator, is_user_locked
            FROM characters
            WHERE job_id = ? AND merged_into_id IS NULL
            ORDER BY entity_key
            """,
            (job_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_config_summary(config_path: Path | str | None = None) -> dict[str, Any]:
    cfg = load_config(config_path)
    roles: dict[str, Any] = {}
    for role in ("director", "casting", "normalize", "proof"):
        rcfg = cfg.llm_for(role)
        if rcfg.endpoints != cfg.llm.endpoints or rcfg.model_name != cfg.llm.model_name:
            roles[role] = {
                "base_url": rcfg.base_url,
                "endpoints": list(rcfg.endpoints),
                "model_name": rcfg.model_name,
            }
    return {
        "llm": {
            "base_url": cfg.llm.base_url,
            "endpoints": list(cfg.llm.endpoints),
            "model_name": cfg.llm.model_name,
            "temperature": cfg.llm.temperature,
            "timeout_s": cfg.llm.timeout_s,
            "max_retries": cfg.llm.max_retries,
            "json_mode": cfg.llm.json_mode,
            "roles": roles,
        },
        "ingest": {"max_chunk_chars": cfg.ingest.max_chunk_chars},
        "pipeline": {
            "stop_after": cfg.pipeline.stop_after,
            "prompt_version": cfg.pipeline.prompt_version,
        },
        "paths": {"work_dir": str(cfg.paths.work_dir)},
    }


def set_llm_model(
    model_name: str,
    *,
    config_path: Path | str | None = None,
) -> dict[str, Any]:
    """Update model_name in config.yaml (or config.example.yaml fallback)."""
    path = Path(config_path) if config_path else None
    if path is None:
        for candidate in (Path("config.yaml"), Path("config.example.yaml")):
            if candidate.is_file():
                path = candidate
                break
    if path is None or not path.is_file():
        raise FileNotFoundError("no config.yaml found")
    import re

    text = path.read_text(encoding="utf-8")
    new_text, n = re.subn(
        r'(?m)^(  model_name:\s*)["\'].*["\']\s*$',
        rf'\1"{model_name}"',
        text,
        count=1,
    )
    if n != 1:
        raise RuntimeError("could not locate llm.model_name in config")
    path.write_text(new_text, encoding="utf-8")
    return {"config_path": str(path.resolve()), "model_name": model_name}


def export_review(
    job_id: str,
    *,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> dict[str, Any]:
    from smartnarrator.review.export_bundle import export_review_bundle

    return export_review_bundle(
        job_id, work_dir=work_dir, config_path=config_path
    )


def import_review(
    job_id: str,
    *,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    review_dir: Path | str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    from smartnarrator.review.import_bundle import import_review_bundle

    return import_review_bundle(
        job_id,
        work_dir=work_dir,
        config_path=config_path,
        review_dir=review_dir,
        force=force,
    )


def approve(
    job_id: str,
    *,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    chapter_index: int | None = None,
    allow_unknown_speakers: bool | None = None,
) -> dict[str, Any]:
    from smartnarrator.review.approve import approve_job

    return approve_job(
        job_id,
        work_dir=work_dir,
        config_path=config_path,
        chapter_index=chapter_index,
        allow_unknown_speakers=allow_unknown_speakers,
    )


def normalize(
    job_id: str,
    *,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    max_beats: int | None = None,
    chapter_index: int | None = None,
    force: bool = False,
) -> dict[str, Any]:
    from smartnarrator.normalize.pipeline import normalize_job

    return normalize_job(
        job_id,
        work_dir=work_dir,
        config_path=config_path,
        max_beats=max_beats,
        chapter_index=chapter_index,
        force=force,
    )


def synth(
    job_id: str,
    *,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    max_beats: int | None = None,
    chapter_index: int | None = None,
    beat_ids: list[str] | None = None,
    entity_keys: list[str] | None = None,
    force: bool = False,
    target_lufs: float | None = None,
) -> dict[str, Any]:
    from smartnarrator.audio.synth import synth_job

    return synth_job(
        job_id,
        work_dir=work_dir,
        config_path=config_path,
        max_beats=max_beats,
        chapter_index=chapter_index,
        beat_ids=beat_ids,
        entity_keys=entity_keys,
        force=force,
        target_lufs=target_lufs,
    )


def cast_voices(
    job_id: str,
    *,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    from smartnarrator.voices.service import cast_voices as _cast_voices

    return _cast_voices(job_id, work_dir=work_dir, config_path=config_path, **kwargs)


def master(
    job_id: str,
    *,
    work_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    chapter_index: int | None = None,
    force: bool = False,
    build_book: bool | None = None,
    encode_mp3_output: bool | None = None,
    keep_chapter_wavs: bool | None = None,
    target_lufs: float | None = None,
    true_peak_dbfs: float | None = None,
    skip_proof: bool = False,
) -> dict[str, Any]:
    from smartnarrator.audio.master import master_job

    return master_job(
        job_id,
        work_dir=work_dir,
        config_path=config_path,
        chapter_index=chapter_index,
        force=force,
        build_book=build_book,
        encode_mp3_output=encode_mp3_output,
        keep_chapter_wavs=keep_chapter_wavs,
        target_lufs=target_lufs,
        true_peak_dbfs=true_peak_dbfs,
        skip_proof=skip_proof,
    )
