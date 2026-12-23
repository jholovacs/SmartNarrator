"""Chapter mastering: concat + two-pass loudnorm + optional MP3/M4B packaging."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import sys
import wave
from pathlib import Path
from typing import Any

from smartnarrator.analysis.hashutil import input_hash
from smartnarrator.audio.ffmpeg_util import (
    LoudnormBackend,
    build_m4b,
    default_loudnorm_backend,
    encode_mp3,
    find_ffmpeg,
    normalize_beat_wav,
)
from smartnarrator.audio.wavutil import concat_wavs
from smartnarrator.config import AppConfig, load_config
from smartnarrator.db import repos
from smartnarrator.db.connection import connect, migrate_db
from smartnarrator.log import EventLogger, utc_now
from smartnarrator.pipeline.machine import BeatStatus, ChunkStatus, transition


def _progress(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def compute_mix_hash(
    *,
    beat_hashes: list[str],
    pause_after_ms: list[int],
    gap_ms: int,
    target_lufs: float,
    true_peak_dbfs: float,
    sample_rate: int,
) -> str:
    return input_hash(
        "master",
        {
            "beat_hashes": beat_hashes,
            "pause_after_ms": pause_after_ms,
            "gap_ms": gap_ms,
            "target_lufs": target_lufs,
            "true_peak_dbfs": true_peak_dbfs,
            "sample_rate": sample_rate,
        },
    )


def _beat_wav(conn: sqlite3.Connection, beat: sqlite3.Row) -> Path | None:
    chash = beat["content_hash"]
    if not chash:
        return None
    row = conn.execute(
        "SELECT wav_path FROM audio_renders WHERE content_hash = ?",
        (chash,),
    ).fetchone()
    if row is None:
        return None
    path = Path(row["wav_path"])
    return path if path.is_file() else None


def _ensure_pipeline_rate_wav(
    wav_path: Path,
    *,
    staged_dir: Path,
    content_hash: str,
    config: AppConfig,
    ffmpeg_path: str | None,
) -> Path:
    """
    Ensure any legacy unnormalized 22,050 Hz beat WAV is normalized/resampled
    before chapter concatenation if `master` is run directly.
    """
    target_rate = int(config.tts.sample_rate)
    try:
        with wave.open(str(wav_path), "rb") as wf:
            rate = wf.getframerate()
            channels = wf.getnchannels()
    except Exception:
        rate, channels = 0, 0
    if rate == target_rate and channels == 1:
        return wav_path
    if not ffmpeg_path:
        return wav_path
    staged_dir.mkdir(parents=True, exist_ok=True)
    staged = staged_dir / f"{content_hash}.{target_rate}.wav"
    if not staged.is_file():
        normalize_beat_wav(
            wav_path,
            staged,
            sample_rate=target_rate,
            target_lufs=config.mastering.target_lufs,
            true_peak_dbfs=config.mastering.true_peak_dbfs,
            lra=config.mastering.lra,
            trim_silence=config.mastering.trim_silence,
            silence_threshold_db=config.mastering.silence_threshold_db,
            normalize_loudness=config.mastering.normalize_beats,
            ffmpeg_path=ffmpeg_path,
        )
    return staged


def master_chapter(
    conn: sqlite3.Connection,
    logger: EventLogger,
    *,
    job_id: str,
    job_dir: Path,
    chapter: sqlite3.Row,
    config: AppConfig,
    loudnorm: LoudnormBackend,
    force: bool = False,
) -> dict[str, Any]:
    """Master one chapter when all its beats are SYNTHESIZED (or already MASTERED)."""
    # beat_order resets per chunk — always concat in manuscript order.
    beats = list(
        conn.execute(
            """
            SELECT * FROM audio_beats
            WHERE chapter_id = ?
            ORDER BY start_offset, beat_order
            """,
            (chapter["id"],),
        )
    )
    if not beats:
        return {"chapter_id": chapter["id"], "status": "skipped", "reason": "no_beats"}

    ready = {"SYNTHESIZED", "MASTERED"}
    if not all(b["status"] in ready for b in beats):
        pending = [b["id"] for b in beats if b["status"] not in ready]
        return {
            "chapter_id": chapter["id"],
            "status": "skipped",
            "reason": "beats_not_ready",
            "pending_count": len(pending),
        }

    source_path = job_dir / "source.txt"
    if source_path.is_file():
        from smartnarrator.pipeline.coverage import find_coverage_gaps

        gaps = find_coverage_gaps(
            source_path.read_text(encoding="utf-8"),
            beats,
            start=int(chapter["start_offset"]),
            end=int(chapter["end_offset"]),
        )
        if gaps:
            return {
                "chapter_id": chapter["id"],
                "status": "skipped",
                "reason": "coverage_gaps",
                "gap_count": len(gaps),
                "gaps": gaps[:20],
            }

    ffmpeg_path = find_ffmpeg()
    staged_dir = job_dir / "masters" / "_staged_beats"
    wavs: list[Path] = []
    hashes: list[str] = []
    pauses: list[int] = []
    parts: list[dict[str, Any]] = []
    for b in beats:
        path = _beat_wav(conn, b)
        if path is None:
            return {
                "chapter_id": chapter["id"],
                "status": "skipped",
                "reason": "missing_render",
                "beat_id": b["id"],
            }
        norm_path = _ensure_pipeline_rate_wav(
            path,
            staged_dir=staged_dir,
            content_hash=b["content_hash"],
            config=config,
            ffmpeg_path=ffmpeg_path,
        )
        wavs.append(norm_path)
        hashes.append(b["content_hash"])
        pauses.append(int(b["pause_after_ms"] or 0))
        parts.append(
            {
                "beat_id": b["id"],
                "start_offset": b["start_offset"],
                "end_offset": b["end_offset"],
                "beat_type": b["beat_type"],
                "speaker_label": b["speaker_label"],
                "content_hash": b["content_hash"],
                "wav_path": str(path.resolve()),
                "pause_after_ms": int(b["pause_after_ms"] or 0),
                "preview": (b["tts_ready_text"] or b["raw_text"] or "")[:80],
            }
        )

    gap_ms = int(config.mastering.gap_ms)
    # Between beats: configured room-tone gap + that beat's pause_after_ms.
    gaps = [gap_ms + p for p in pauses]

    mix = compute_mix_hash(
        beat_hashes=hashes,
        pause_after_ms=pauses,
        gap_ms=gap_ms,
        target_lufs=config.mastering.target_lufs,
        true_peak_dbfs=config.mastering.true_peak_dbfs,
        sample_rate=config.tts.sample_rate,
    )

    existing = conn.execute(
        "SELECT * FROM chapter_masters WHERE chapter_id = ?",
        (chapter["id"],),
    ).fetchone()
    out_wav = job_dir / "masters" / f"{chapter['chapter_index']:04d}.wav"

    if (
        not force
        and existing
        and existing["mix_hash"] == mix
        and existing["status"] == "MASTERED"
        and Path(existing["wav_path"]).is_file()
        and Path(existing["wav_path"]).suffix.lower() == ".wav"
    ):
        logger.emit(
            entity_type="chapter",
            entity_id=chapter["id"],
            to_status="master_cache_hit",
            detail={"event": "mix_hash_unchanged", "mix_hash": mix},
        )
        return {
            "chapter_id": chapter["id"],
            "chapter_index": chapter["chapter_index"],
            "status": "cache_hit",
            "mix_hash": mix,
            "wav_path": existing["wav_path"],
            "integrated_lufs": existing["integrated_lufs"],
            "true_peak_db": existing["true_peak_db"],
        }

    _progress(
        f"[smartnarrator] master chapter {chapter['chapter_index']} "
        f"({len(beats)} beats)…"
    )
    concat_path = job_dir / "masters" / f"{chapter['chapter_index']:04d}.concat.wav"
    concat_wavs(wavs, concat_path, gap_ms_after=gaps)

    measurement = loudnorm.measure_and_normalize(
        concat_path,
        out_wav,
        target_lufs=config.mastering.target_lufs,
        true_peak_dbfs=config.mastering.true_peak_dbfs,
    )

    conn.execute("BEGIN IMMEDIATE")
    try:
        if existing:
            conn.execute(
                """
                UPDATE chapter_masters SET
                    wav_path = ?, integrated_lufs = ?, true_peak_db = ?,
                    mix_hash = ?, status = 'MASTERED'
                WHERE chapter_id = ?
                """,
                (
                    str(out_wav.resolve()),
                    measurement.integrated_lufs,
                    measurement.true_peak_db,
                    mix,
                    chapter["id"],
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO chapter_masters (
                    chapter_id, wav_path, integrated_lufs, true_peak_db, mix_hash, status
                ) VALUES (?, ?, ?, ?, ?, 'MASTERED')
                """,
                (
                    chapter["id"],
                    str(out_wav.resolve()),
                    measurement.integrated_lufs,
                    measurement.true_peak_db,
                    mix,
                ),
            )

        for b in beats:
            if b["status"] == BeatStatus.SYNTHESIZED:
                transition(
                    conn,
                    logger,
                    entity_type="beat",
                    entity_id=b["id"],
                    to_status=BeatStatus.MASTERED,
                    detail={"event": "chapter_mastered", "mix_hash": mix},
                )

        for chunk in conn.execute(
            "SELECT id, status FROM chunks WHERE chapter_id = ?",
            (chapter["id"],),
        ):
            if chunk["status"] == ChunkStatus.SYNTHESIZED:
                # Only advance when every beat in the chunk is MASTERED.
                left = conn.execute(
                    """
                    SELECT COUNT(*) AS n FROM audio_beats
                    WHERE chunk_id = ? AND status != 'MASTERED'
                    """,
                    (chunk["id"],),
                ).fetchone()["n"]
                if left == 0:
                    transition(
                        conn,
                        logger,
                        entity_type="chunk",
                        entity_id=chunk["id"],
                        to_status=ChunkStatus.MASTERED,
                        detail={"event": "chapter_mastered"},
                    )

        conn.execute(
            """
            UPDATE chapters SET status = 'MASTERED' WHERE id = ?
            """,
            (chapter["id"],),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # Clean concat intermediate (keep master).
    try:
        concat_path.unlink(missing_ok=True)  # type: ignore[call-arg]
    except TypeError:
        if concat_path.exists():
            concat_path.unlink()

    # Assemblable parts index: edit one beat WAV / re-synth, then remaster.
    parts_path = job_dir / "masters" / f"{chapter['chapter_index']:04d}.parts.json"
    parts_path.write_text(
        json.dumps(
            {
                "chapter_id": chapter["id"],
                "chapter_index": chapter["chapter_index"],
                "mix_hash": mix,
                "gap_ms": gap_ms,
                "target_lufs": config.mastering.target_lufs,
                "true_peak_dbfs": config.mastering.true_peak_dbfs,
                "lra": config.mastering.lra,
                "sample_rate": config.tts.sample_rate,
                "parts": parts,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    return {
        "chapter_id": chapter["id"],
        "chapter_index": chapter["chapter_index"],
        "status": "mastered",
        "mix_hash": mix,
        "wav_path": str(out_wav.resolve()),
        "parts_path": str(parts_path.resolve()),
        "integrated_lufs": measurement.integrated_lufs,
        "true_peak_db": measurement.true_peak_db,
    }


def master_job(
    job_id: str,
    *,
    config: AppConfig | None = None,
    config_path: Path | str | None = None,
    work_dir: Path | str | None = None,
    loudnorm: LoudnormBackend | None = None,
    chapter_index: int | None = None,
    force: bool = False,
    build_book: bool | None = None,
    encode_mp3_output: bool | None = None,
    keep_chapter_wavs: bool | None = None,
    target_lufs: float | None = None,
    true_peak_dbfs: float | None = None,
    skip_proof: bool = False,
) -> dict[str, Any]:
    """Master all ready chapters with two-pass loudnorm; optionally build MP3/M4B."""
    cfg = config or load_config(config_path)
    mastering_overrides: dict[str, Any] = {}
    if keep_chapter_wavs is not None:
        mastering_overrides["keep_chapter_wavs"] = bool(keep_chapter_wavs)
    if target_lufs is not None:
        mastering_overrides["target_lufs"] = float(target_lufs)
    if true_peak_dbfs is not None:
        mastering_overrides["true_peak_dbfs"] = float(true_peak_dbfs)
    if mastering_overrides:
        cfg = dataclasses.replace(
            cfg,
            mastering=dataclasses.replace(cfg.mastering, **mastering_overrides),
        )

    root = Path(work_dir) if work_dir is not None else Path(cfg.paths.work_dir)
    db_path = repos.job_db_path(root, job_id)
    if not db_path.is_file():
        raise FileNotFoundError(f"job database not found: {db_path}")

    conn = connect(db_path)
    migrate_db(conn)
    job = repos.get_job(conn, job_id)
    if job is None:
        conn.close()
        raise FileNotFoundError(f"job not found: {job_id}")

    if not skip_proof and job["status"] not in {"proofed", "mastering", "completed"}:
        conn.close()
        raise ValueError(
            f"job status is {job['status']!r}; finish proofing first "
            "(smartnarrator proof <job_id>) or pass --skip-proof"
        )

    job_dir = root / job_id
    logger = EventLogger(conn, job_id, job_dir / "events.jsonl")
    backend = loudnorm or default_loudnorm_backend(
        lra=cfg.mastering.lra,
        sample_rate=cfg.tts.sample_rate,
    )

    conn.execute(
        """
        UPDATE pipeline_jobs SET status = 'mastering', updated_at = ? WHERE id = ?
        """,
        (utc_now(), job_id),
    )

    chapters = list(repos.list_chapters(conn, job_id))
    if chapter_index is not None:
        chapters = [c for c in chapters if c["chapter_index"] == chapter_index]

    results: list[dict[str, Any]] = []
    mastered = 0
    cache_hits = 0
    skipped = 0
    job_status = "mastering"
    m4b_path: str | None = None
    mp3_path: str | None = None
    chapter_mp3s: list[str] = []
    removed_wavs: list[str] = []

    total_chapters = len(chapters)
    try:
        for ch_idx, ch in enumerate(chapters, start=1):
            _progress(
                f"[smartnarrator] master — chapter {ch_idx}/{total_chapters} "
                f"(ch {ch['chapter_index']})"
            )
            result = master_chapter(
                conn,
                logger,
                job_id=job_id,
                job_dir=job_dir,
                chapter=ch,
                config=cfg,
                loudnorm=backend,
                force=force,
            )
            results.append(result)
            if result["status"] == "mastered":
                mastered += 1
            elif result["status"] == "cache_hit":
                cache_hits += 1
            else:
                skipped += 1

        out_fmt = cfg.mastering.output_format.casefold()
        want_m4b = (out_fmt == "m4b") if build_book is None else bool(build_book)
        want_mp3 = (
            (out_fmt == "mp3")
            if encode_mp3_output is None
            else bool(encode_mp3_output)
        )

        all_chapters = list(repos.list_chapters(conn, job_id))
        ready_masters: list[tuple[sqlite3.Row, Path]] = []
        for ch in all_chapters:
            row = conn.execute(
                "SELECT * FROM chapter_masters WHERE chapter_id = ? AND status = 'MASTERED'",
                (ch["id"],),
            ).fetchone()
            if row and Path(row["wav_path"]).is_file() and Path(row["wav_path"]).suffix.lower() == ".wav":
                ready_masters.append((ch, Path(row["wav_path"])))

        ffmpeg_bin = find_ffmpeg()

        if want_mp3 and ready_masters:
            if not ffmpeg_bin:
                _progress(
                    "[smartnarrator] MP3 requested but ffmpeg missing — chapter WAVs kept"
                )
            else:
                book_title = job["title"] or "Audiobook"
                masters_dir = job_dir / "masters"
                selected_ids = {c["id"] for c in chapters}
                for ch, wav in ready_masters:
                    if ch["id"] not in selected_ids:
                        continue
                    ch_title = ch["title"] or f"Chapter {ch['chapter_index'] + 1}"
                    ch_mp3 = masters_dir / f"{ch['chapter_index']:04d}.mp3"
                    encode_mp3(
                        [wav],
                        ch_mp3,
                        title=ch_title,
                        album=book_title,
                        track=int(ch["chapter_index"]) + 1,
                        ffmpeg_path=ffmpeg_bin,
                    )
                    chapter_mp3s.append(str(ch_mp3.resolve()))

                if chapter_index is None and len(ready_masters) == len(all_chapters):
                    book_mp3 = masters_dir / "book.mp3"
                    encode_mp3(
                        [w for _, w in ready_masters],
                        book_mp3,
                        title=book_title,
                        album=book_title,
                        ffmpeg_path=ffmpeg_bin,
                    )
                    mp3_path = str(book_mp3.resolve())
                    _progress(f"[smartnarrator] wrote MP3 {mp3_path}")

        if want_m4b and ready_masters and len(ready_masters) == len(all_chapters):
            if not ffmpeg_bin:
                _progress(
                    "[smartnarrator] M4B requested but ffmpeg missing — chapter WAVs kept"
                )
            else:
                m4b_path = str(
                    build_m4b(
                        [
                            (
                                ch["title"] or f"Chapter {ch['chapter_index']}",
                                wav,
                            )
                            for ch, wav in ready_masters
                        ],
                        job_dir / "masters" / "book.m4b",
                        title=job["title"],
                        ffmpeg_path=ffmpeg_bin,
                    )
                )
                _progress(f"[smartnarrator] wrote M4B {m4b_path}")

        # Only delete chapter WAVs when an encoded MP3 deliverable was produced
        # AND keep_chapter_wavs is False.
        if (mp3_path or chapter_mp3s) and not cfg.mastering.keep_chapter_wavs:
            for ch, wav in ready_masters:
                ch_mp3 = job_dir / "masters" / f"{ch['chapter_index']:04d}.mp3"
                replacement = (
                    Path(mp3_path)
                    if mp3_path
                    else (ch_mp3 if ch_mp3.is_file() else None)
                )
                if replacement is None or not replacement.is_file():
                    continue
                try:
                    wav.unlink(missing_ok=True)
                    removed_wavs.append(str(wav))
                    conn.execute(
                        "UPDATE chapter_masters SET wav_path = ? WHERE chapter_id = ?",
                        (str(replacement.resolve()), ch["id"]),
                    )
                except OSError:
                    pass

        # Job complete when every chapter has a MASTERED master row.
        n_ch = len(all_chapters)
        n_done = conn.execute(
            """
            SELECT COUNT(*) AS n FROM chapter_masters cm
            JOIN chapters ch ON ch.id = cm.chapter_id
            WHERE ch.job_id = ? AND cm.status = 'MASTERED'
            """,
            (job_id,),
        ).fetchone()["n"]
        job_status = "completed" if n_ch and n_done == n_ch else "mastering"
        conn.execute(
            "UPDATE pipeline_jobs SET status = ?, updated_at = ? WHERE id = ?",
            (job_status, utc_now(), job_id),
        )
    finally:
        conn.close()

    return {
        "job_id": job_id,
        "mastered": mastered,
        "cache_hits": cache_hits,
        "skipped": skipped,
        "chapters": results,
        "m4b_path": m4b_path,
        "mp3_path": mp3_path,
        "chapter_mp3s": chapter_mp3s,
        "keep_chapter_wavs": cfg.mastering.keep_chapter_wavs,
        "removed_wavs": len(removed_wavs),
        "status": job_status,
        "ffmpeg": find_ffmpeg(),
    }
