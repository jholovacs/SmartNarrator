"""Per-beat synthesis with multi-mood reference banks, ffmpeg normalization, and content-hash cache."""

from __future__ import annotations

import dataclasses
import json
import shutil
import sqlite3
import sys
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from smartnarrator.audio.cache import (
    BEAT_NORM_VERSION,
    STUB_NORM_VERSION,
    build_audio_spec,
    cache_wav_path,
    default_voice_bank_roots,
    is_render_stale,
    lookup_render,
    lookup_valid_render,
    resolve_voice_for_beat,
    synthesis_content_hash,
)
from smartnarrator import acting as acting_mod
from smartnarrator.audio.ffmpeg_util import find_ffmpeg, normalize_beat_wav
from smartnarrator.audio.wavutil import is_digital_silence
from smartnarrator.config import AppConfig, MasteringConfig, load_config
from smartnarrator.db import repos
from smartnarrator.db.connection import connect, migrate_db
from smartnarrator.ids import new_id
from smartnarrator.log import EventLogger, utc_now
from smartnarrator.pipeline.machine import BeatStatus, ChunkStatus, transition
from smartnarrator.textutil import is_speakable_text
from smartnarrator.tts.pauses import split_pause_marks
from smartnarrator.tts.base import SynthRequest, Synthesizer, VoiceParams
from smartnarrator.tts.acting_client import slot_voice_prompt
from smartnarrator.tts.emotion import build_emotion_controls, resolve_reference_clip
from smartnarrator.tts.factory import get_synthesizer


def _progress(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _with_source_path(acting: dict[str, Any], job_dir: Path) -> dict[str, Any]:
    """Point the engine at the operator recording a `source` performance names."""
    if not acting or not acting.get("source"):
        return acting
    path = acting_mod.recording_path(job_dir, acting["source"])
    if not path.is_file():
        raise FileNotFoundError(f"recorded performance missing: {path}")
    return {**acting, "source_path": str(path)}


def _beat_speak_text(beat: sqlite3.Row | dict[str, Any]) -> str:
    text = beat["tts_ready_text"]
    if text is None:
        text = beat["raw_text"]
    return text or ""


def _renumber_chunk_beats(conn: sqlite3.Connection, chunk_id: str) -> None:
    rows = conn.execute(
        """
        SELECT id FROM audio_beats
        WHERE chunk_id = ?
        ORDER BY start_offset, beat_order, id
        """,
        (chunk_id,),
    ).fetchall()
    for i, row in enumerate(rows):
        conn.execute(
            "UPDATE audio_beats SET beat_order = ? WHERE id = ?",
            (i, row["id"]),
        )


def purge_nonspeech_beats(
    conn: sqlite3.Connection,
    logger: EventLogger,
    beats: list[sqlite3.Row],
) -> list[str]:
    """
    Delete beats whose TTS/raw text is empty, whitespace-only, or punctuation-only.

    Returns deleted beat ids. Old cache WAVs are left on disk.
    """
    deleted: list[str] = []
    touched_chunks: set[str] = set()
    for beat in beats:
        if is_speakable_text(_beat_speak_text(beat)):
            continue
        beat_id = beat["id"]
        chunk_id = beat["chunk_id"]
        conn.execute("DELETE FROM audio_beats WHERE id = ?", (beat_id,))
        logger.emit(
            entity_type="beat",
            entity_id=beat_id,
            from_status=beat["status"],
            to_status="deleted",
            detail={
                "event": "purge_nonspeech",
                "preview": _beat_speak_text(beat)[:80],
            },
        )
        deleted.append(beat_id)
        touched_chunks.add(chunk_id)
    for chunk_id in sorted(touched_chunks):
        _renumber_chunk_beats(conn, chunk_id)
    return deleted


def _compute_beat_synth_plan(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    beat: sqlite3.Row,
    text: str,
    engine: str,
    sample_rate: int,
    mastering: MasteringConfig,
    voice_roots: Sequence[Path],
    ffmpeg_available: bool,
    acting_enabled: bool = False,
) -> dict[str, Any] | None:
    voice = resolve_voice_for_beat(
        conn, job_id=job_id, beat=beat, voice_roots=voice_roots
    )
    if voice is None:
        return None

    try:
        delivery = json.loads(beat["delivery_notes"] or "{}")
    except json.JSONDecodeError:
        delivery = {}
    if not isinstance(delivery, dict):
        delivery = {}

    tenor = beat["tenor_mood_tone"] or ""
    is_narrator = bool(voice.get("is_narrator"))
    bank = voice.get("reference_bank") or {}

    # Acting direction only matters when the engine can perform it (tts.acting is on).
    acting: dict[str, Any] = {}
    if acting_enabled and "acting_json" in beat.keys():
        acting = acting_mod.normalize_acting(beat["acting_json"])
        directed = acting_mod.has_direction(acting)
        acting = acting if directed and len(_beat_speak_text(beat)) <= acting_mod.MAX_ACTED_CHARS else {}

    resolved_ref = resolve_reference_clip(
        reference_audio_path=voice["reference_audio_path"],
        reference_bank=bank,
        tenor_mood_tone=tenor,
        delivery_notes=delivery,
        is_narrator=is_narrator,
        emotion_baseline=voice.get("emotion_baseline"),
    )
    emo_controls = build_emotion_controls(
        tenor_mood_tone=tenor,
        delivery_notes=delivery,
        emotion_baseline=voice.get("emotion_baseline"),
        engine_params=voice.get("engine_params"),
        is_narrator=is_narrator,
        matched_mood_clip=resolved_ref.matched_mood_clip,
    )

    use_ffmpeg_norm = (
        engine != "stub"
        and bool(mastering.normalize_beats)
        and ffmpeg_available
    )
    audio_spec = build_audio_spec(
        engine=engine,
        sample_rate=sample_rate,
        normalize_beats=use_ffmpeg_norm,
        target_lufs=mastering.target_lufs,
        true_peak_dbfs=mastering.true_peak_dbfs,
        lra=mastering.lra,
        trim_silence=mastering.trim_silence,
        silence_threshold_db=mastering.silence_threshold_db,
    )
    norm_version = str(audio_spec["norm_version"])

    # Keep hash backward-compatible for pure stub voices without reference audio.
    has_voice_ref = resolved_ref.path is not None or bool(
        voice.get("reference_audio_path") or bank
    )
    chash = synthesis_content_hash(
        speaker_id=voice["speaker_id"],
        voice_profile_id=voice["voice_profile_id"],
        voice_profile_version=voice["voice_profile_version"],
        tts_ready_text=text,
        delivery_notes=delivery,
        speed=voice["speed"],
        pitch=voice["pitch"],
        engine=engine,
        tenor_mood_tone=tenor,
        emotion_baseline=voice.get("emotion_baseline"),
        ref_audio_path=(
            str(resolved_ref.path)
            if resolved_ref.path is not None
            else (voice.get("reference_audio_path") if has_voice_ref else None)
        ),
        ref_audio_fingerprint=resolved_ref.fingerprint,
        emotion_controls=emo_controls if engine != "stub" or has_voice_ref else None,
        audio_spec=audio_spec if engine != "stub" else None,
        acting=acting_mod.hash_payload(acting),
    )

    return {
        "voice": voice,
        "delivery": delivery,
        "tenor": tenor,
        "resolved_ref": resolved_ref,
        "emo_controls": emo_controls,
        "use_ffmpeg_norm": use_ffmpeg_norm,
        "norm_version": norm_version,
        "content_hash": chash,
        "acting": acting,
    }


def _synth_request(plan: dict[str, Any], text: str, sample_rate: int, job_dir: Path) -> SynthRequest:
    voice = plan["voice"]
    text, pauses = split_pause_marks(text)
    return SynthRequest(
        text=text,
        pauses=tuple(pauses),
        voice=VoiceParams(
            profile_id=voice["voice_profile_id"],
            name=voice["profile_name"],
            engine=voice["engine"],
            version=voice["voice_profile_version"],
            speed=voice["speed"],
            pitch=voice["pitch"],
            reference_audio_path=voice["reference_audio_path"],
            emotion_baseline=voice["emotion_baseline"],
            engine_params=voice["engine_params"],
            reference_bank=voice.get("reference_bank") or None,
            is_narrator=bool(voice.get("is_narrator")),
            voice_design_prompt=(
                slot_voice_prompt(voice["reference_audio_path"]) if plan["acting"] else None
            ),
        ),
        delivery_notes=plan["delivery"],
        tenor_mood_tone=plan["tenor"],
        sample_rate=sample_rate,
        acting=_with_source_path(plan["acting"], job_dir) or None,
    )


def _normalize_render(
    path: Path,
    result: Any,
    *,
    sample_rate: int,
    mastering: MasteringConfig,
    ffmpeg_path: str | None,
) -> tuple[int, int]:
    """Trim + loudness-level a fresh engine render in place; returns (duration_ms, sample_rate)."""
    actual_rate = result.sample_rate or sample_rate
    duration_ms = result.duration_ms
    if not ffmpeg_path:
        return duration_ms, actual_rate
    # Skip loudnorm only if a test mock wrote pure digital silence at the
    # target sample rate; real speech/tones always get trimmed + leveled.
    with wave.open(str(path), "rb") as wf:
        raw_rate = wf.getframerate()
    if raw_rate == sample_rate and is_digital_silence(path):
        return duration_ms, raw_rate
    return normalize_beat_wav(
        path,
        path,
        sample_rate=sample_rate,
        target_lufs=mastering.target_lufs,
        true_peak_dbfs=mastering.true_peak_dbfs,
        lra=mastering.lra,
        trim_silence=mastering.trim_silence,
        silence_threshold_db=mastering.silence_threshold_db,
        normalize_loudness=True,
        ffmpeg_path=ffmpeg_path,
    )


def render_beat_take(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    job_dir: Path,
    beat: sqlite3.Row,
    acting: dict[str, Any],
    synthesizer: Synthesizer,
    dest: Path,
    sample_rate: int,
    engine: str,
    mastering: MasteringConfig | None = None,
) -> dict[str, Any]:
    """
    Render `beat` with alternative acting direction to `dest` without touching the job:
    no render is registered and the beat's status is unchanged. `dest` is leveled like a
    real beat render; the engine's raw output is kept next to it as `<dest stem>.raw.wav`.
    """
    text = _beat_speak_text(beat)
    if not is_speakable_text(text):
        raise ValueError("beat has no speakable text")
    if getattr(synthesizer, "performer", None) is None:
        raise ValueError("acting is off (tts.acting) for this engine")
    mcfg = mastering or MasteringConfig()
    ffmpeg_path = find_ffmpeg()
    row = dict(beat)
    row["acting_json"] = json.dumps(acting)
    plan = _compute_beat_synth_plan(
        conn,
        job_id=job_id,
        beat=row,  # type: ignore[arg-type]
        text=text,
        engine=engine,
        sample_rate=sample_rate,
        mastering=mcfg,
        voice_roots=default_voice_bank_roots(job_dir),
        ffmpeg_available=bool(ffmpeg_path),
        acting_enabled=True,
    )
    if plan is None:
        raise ValueError("missing voice assignment")
    if not plan["acting"]:
        raise ValueError("no acting direction to perform, or the line is too long to act")
    dest.parent.mkdir(parents=True, exist_ok=True)
    raw = dest.with_name(f"{dest.stem}.raw.wav")
    result = synthesizer.synthesize(_synth_request(plan, text, sample_rate, job_dir), raw)
    shutil.copyfile(raw, dest)
    duration_ms, rate = _normalize_render(
        dest, result, sample_rate=sample_rate, mastering=mcfg,
        ffmpeg_path=ffmpeg_path if plan["use_ffmpeg_norm"] else None,
    )
    return {"wav_path": str(dest), "raw_path": str(raw), "duration_ms": duration_ms, "sample_rate": rate}


def synthesize_beat(
    conn: sqlite3.Connection,
    logger: EventLogger,
    *,
    job_id: str,
    job_dir: Path,
    beat: sqlite3.Row,
    synthesizer: Synthesizer,
    sample_rate: int,
    engine: str,
    mastering: MasteringConfig | None = None,
    voice_roots: Sequence[Path] | None = None,
) -> dict[str, Any]:
    """
    Synthesize one APPROVED beat (or reuse valid normalized cache).

    Returns a result dict. Raises nothing for missing voice — returns skipped.
    """
    text = _beat_speak_text(beat)
    if not is_speakable_text(text):
        return {"beat_id": beat["id"], "status": "skipped", "reason": "empty_text"}

    mcfg = mastering or MasteringConfig()
    roots = (
        list(voice_roots)
        if voice_roots is not None
        else default_voice_bank_roots(job_dir)
    )
    ffmpeg_path = find_ffmpeg()

    plan = _compute_beat_synth_plan(
        conn,
        job_id=job_id,
        beat=beat,
        text=text,
        engine=engine,
        sample_rate=sample_rate,
        mastering=mcfg,
        voice_roots=roots,
        ffmpeg_available=bool(ffmpeg_path),
        acting_enabled=getattr(synthesizer, "performer", None) is not None,
    )
    if plan is None:
        conn.execute(
            """
            UPDATE audio_beats
            SET last_error = ?
            WHERE id = ?
            """,
            ("missing voice assignment", beat["id"]),
        )
        logger.emit(
            entity_type="beat",
            entity_id=beat["id"],
            to_status="synth_skipped",
            detail={"event": "missing_voice_assignment"},
        )
        return {
            "beat_id": beat["id"],
            "status": "skipped",
            "reason": "missing_voice_assignment",
        }

    voice = plan["voice"]
    delivery = plan["delivery"]
    tenor = plan["tenor"]
    resolved_ref = plan["resolved_ref"]
    use_ffmpeg_norm = plan["use_ffmpeg_norm"]
    norm_version = plan["norm_version"]
    chash = plan["content_hash"]

    existing = lookup_valid_render(
        conn,
        chash,
        expected_sample_rate=sample_rate,
        expected_norm_version=norm_version,
    )
    cache_hit = existing is not None

    if cache_hit:
        wav_path = Path(existing["wav_path"])
        duration_ms = int(existing["duration_ms"])
        actual_rate = int(existing["sample_rate"] or sample_rate)
        called_tts = False
    else:
        dest = cache_wav_path(job_dir, chash)
        tmp = dest.with_suffix(".partial.wav")
        if tmp.exists():
            tmp.unlink()
        result = synthesizer.synthesize(_synth_request(plan, text, sample_rate, job_dir), tmp)
        duration_ms, actual_rate = _normalize_render(
            tmp, result, sample_rate=sample_rate, mastering=mcfg, ffmpeg_path=ffmpeg_path if use_ffmpeg_norm else None
        )

        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest.unlink()
        tmp.replace(dest)
        wav_path = dest
        called_tts = True

    conn.execute("BEGIN IMMEDIATE")
    try:
        if not cache_hit:
            prior = lookup_render(conn, chash)
            if prior is None:
                conn.execute(
                    """
                    INSERT INTO audio_renders (
                        id, beat_id, content_hash, wav_path, duration_ms,
                        sample_rate, norm_version,
                        voice_profile_id, voice_profile_version, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_id(),
                        beat["id"],
                        chash,
                        str(wav_path.resolve()),
                        duration_ms,
                        actual_rate,
                        norm_version,
                        voice["voice_profile_id"],
                        voice["voice_profile_version"],
                        utc_now(),
                    ),
                )
            elif is_render_stale(
                prior,
                expected_sample_rate=sample_rate,
                expected_norm_version=norm_version,
            ):
                conn.execute(
                    """
                    UPDATE audio_renders
                    SET beat_id = ?, wav_path = ?, duration_ms = ?,
                        sample_rate = ?, norm_version = ?,
                        voice_profile_id = ?, voice_profile_version = ?, created_at = ?
                    WHERE content_hash = ?
                    """,
                    (
                        beat["id"],
                        str(wav_path.resolve()),
                        duration_ms,
                        actual_rate,
                        norm_version,
                        voice["voice_profile_id"],
                        voice["voice_profile_version"],
                        utc_now(),
                        chash,
                    ),
                )
            else:
                # Race: another worker inserted a valid render first — reuse path.
                wav_path = Path(prior["wav_path"])
                duration_ms = int(prior["duration_ms"])
                called_tts = False

        conn.execute(
            """
            UPDATE audio_beats
            SET content_hash = ?, last_error = NULL
            WHERE id = ?
            """,
            (chash, beat["id"]),
        )

        # The caller's row may be stale (Proof Studio can render beats mid-run).
        current = conn.execute(
            "SELECT status FROM audio_beats WHERE id = ?", (beat["id"],)
        ).fetchone()
        status = current["status"] if current is not None else beat["status"]
        if status == BeatStatus.APPROVED:
            transition(
                conn,
                logger,
                entity_type="beat",
                entity_id=beat["id"],
                to_status=BeatStatus.SYNTHESIZED,
                detail={
                    "event": "synthesize",
                    "cache_hit": cache_hit or not called_tts,
                    "content_hash": chash,
                    "duration_ms": duration_ms,
                    "mood_bucket": resolved_ref.bucket,
                    "ref_source": resolved_ref.source,
                    "norm_version": norm_version,
                },
            )
        elif status in (BeatStatus.SYNTHESIZED, BeatStatus.MASTERED):
            if status == BeatStatus.MASTERED:
                conn.execute(
                    "UPDATE audio_beats SET status = ? WHERE id = ?",
                    (BeatStatus.SYNTHESIZED, beat["id"]),
                )
            logger.emit(
                entity_type="beat",
                entity_id=beat["id"],
                from_status=status,
                to_status=BeatStatus.SYNTHESIZED,
                detail={
                    "event": "synthesize_refresh",
                    "cache_hit": cache_hit or not called_tts,
                    "content_hash": chash,
                    "duration_ms": duration_ms,
                    "mood_bucket": resolved_ref.bucket,
                    "ref_source": resolved_ref.source,
                    "norm_version": norm_version,
                },
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return {
        "beat_id": beat["id"],
        "status": "synthesized",
        "cache_hit": cache_hit or not called_tts,
        "called_tts": called_tts and not cache_hit,
        "content_hash": chash,
        "wav_path": str(wav_path),
        "duration_ms": duration_ms,
        "sample_rate": actual_rate,
        "norm_version": norm_version,
        "mood_bucket": resolved_ref.bucket,
        "ref_source": resolved_ref.source,
    }


def maybe_advance_chunk_synth(
    conn: sqlite3.Connection,
    logger: EventLogger,
    chunk_id: str,
) -> str | None:
    rows = conn.execute(
        "SELECT status FROM audio_beats WHERE chunk_id = ?",
        (chunk_id,),
    ).fetchall()
    if not rows:
        return None
    done = {"SYNTHESIZED", "MASTERED"}
    # Beats skipped for missing voice stay APPROVED — chunk cannot advance.
    if not all(r["status"] in done for r in rows):
        return None
    chunk = conn.execute("SELECT status FROM chunks WHERE id = ?", (chunk_id,)).fetchone()
    if chunk is None:
        return None
    if chunk["status"] != ChunkStatus.APPROVED:
        return chunk["status"]
    conn.execute("BEGIN IMMEDIATE")
    try:
        transition(
            conn,
            logger,
            entity_type="chunk",
            entity_id=chunk_id,
            to_status=ChunkStatus.SYNTHESIZED,
            detail={"event": "all_beats_synthesized"},
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return ChunkStatus.SYNTHESIZED


def rewind_beats_for_resynth(
    conn: sqlite3.Connection,
    logger: EventLogger,
    beat_ids: list[str],
) -> int:
    """
    Set beats to APPROVED and clear content_hash so synth re-renders them.

    Old cache WAVs (keyed by previous hash) stay on disk for compare/rollback.
    """
    n = 0
    for beat_id in beat_ids:
        row = conn.execute(
            "SELECT id, status FROM audio_beats WHERE id = ?", (beat_id,)
        ).fetchone()
        if row is None:
            continue
        conn.execute(
            """
            UPDATE audio_beats
            SET status = ?, content_hash = NULL, last_error = NULL
            WHERE id = ?
            """,
            (BeatStatus.APPROVED, beat_id),
        )
        logger.emit(
            entity_type="beat",
            entity_id=beat_id,
            from_status=row["status"],
            to_status=BeatStatus.APPROVED,
            detail={"event": "rewind_for_resynth"},
        )
        n += 1
    return n


def synth_job(
    job_id: str,
    *,
    config: AppConfig | None = None,
    config_path: Path | str | None = None,
    work_dir: Path | str | None = None,
    synthesizer: Synthesizer | None = None,
    max_beats: int | None = None,
    chapter_index: int | None = None,
    beat_ids: list[str] | None = None,
    entity_keys: list[str] | None = None,
    force: bool = False,
    target_lufs: float | None = None,
) -> dict[str, Any]:
    """
    Synthesize beats; honor content-hash WAV cache under audio/cache/.

    Automatically invalidates cached beats whose resolved mood clip changed or
    whose cached WAV is a stale pre-ffmpeg 22,050 Hz render.
    """
    cfg = config or load_config(config_path)
    mcfg = (
        dataclasses.replace(cfg.mastering, target_lufs=float(target_lufs))
        if target_lufs is not None
        else cfg.mastering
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

    job_dir = root / job_id
    logger = EventLogger(conn, job_id, job_dir / "events.jsonl")
    if synthesizer is None:
        engine = get_synthesizer(cfg.tts)
        # When per-beat ffmpeg normalization is enabled, let `normalize_beat_wav`
        # perform silence-trim + loudnorm + resample in a single ffmpeg pass.
        if (
            getattr(engine, "engine_name", "") == "indextts2"
            and mcfg.normalize_beats
            and find_ffmpeg()
            and hasattr(engine, "resample_output")
        ):
            engine.resample_output = False
    else:
        engine = synthesizer
    engine_name = getattr(engine, "engine_name", cfg.tts.engine)
    voice_roots = default_voice_bank_roots(job_dir)
    ffmpeg_available = bool(find_ffmpeg())

    sql = """
        SELECT b.* FROM audio_beats b
        JOIN chapters ch ON ch.id = b.chapter_id
        WHERE b.job_id = ?
    """
    params: list[Any] = [job_id]
    if chapter_index is not None:
        sql += " AND ch.chapter_index = ?"
        params.append(chapter_index)
    if beat_ids:
        placeholders = ",".join("?" for _ in beat_ids)
        sql += f" AND b.id IN ({placeholders})"
        params.extend(beat_ids)
    if entity_keys:
        keys = [k.casefold() for k in entity_keys]
        placeholders = ",".join("?" for _ in keys)
        sql += f"""
            AND (
                EXISTS (
                    SELECT 1 FROM characters c
                    WHERE c.id = b.speaker_id
                      AND lower(c.entity_key) IN ({placeholders})
                )
                OR (
                    b.speaker_id IS NULL
                    AND b.beat_type = 'narration'
                    AND EXISTS (
                        SELECT 1 FROM characters n
                        WHERE n.job_id = b.job_id
                          AND n.is_narrator = 1
                          AND n.merged_into_id IS NULL
                          AND lower(n.entity_key) IN ({placeholders})
                    )
                )
            )
        """
        params.extend(keys)
        params.extend(keys)
    sql += " ORDER BY ch.chapter_index, b.start_offset, b.beat_order"

    beats = list(conn.execute(sql, params))
    deleted_nonspeech = purge_nonspeech_beats(conn, logger, beats)
    if deleted_nonspeech:
        _progress(
            f"[smartnarrator] synth — purged {len(deleted_nonspeech)} "
            "empty/punctuation-only beat(s)"
        )
        beats = list(conn.execute(sql, params))

    rewound = 0
    stale_rewound = 0
    if force and beats:
        rewound = rewind_beats_for_resynth(conn, logger, [b["id"] for b in beats])
        beats = list(conn.execute(sql, params))

    processed = 0
    skipped_voice = 0
    skipped_other = 0
    cache_hits = 0
    tts_calls = 0
    touched_chunks: set[str] = set()
    job_status = "synthesizing"

    conn.execute(
        """
        UPDATE pipeline_jobs
        SET status = 'synthesizing', updated_at = ?
        WHERE id = ?
        """,
        (utc_now(), job_id),
    )

    total_beats = len(beats) if max_beats is None else min(len(beats), max_beats)
    try:
        for beat_idx, beat in enumerate(beats, start=1):
            if max_beats is not None and processed >= max_beats:
                break

            fresh = conn.execute(
                "SELECT * FROM audio_beats WHERE id = ?", (beat["id"],)
            ).fetchone()
            if fresh is None:
                skipped_other += 1
                continue
            beat = fresh

            if beat["status"] in (BeatStatus.SYNTHESIZED, BeatStatus.MASTERED) and not force:
                text_check = _beat_speak_text(beat)
                plan = (
                    _compute_beat_synth_plan(
                        conn,
                        job_id=job_id,
                        beat=beat,
                        text=text_check,
                        engine=engine_name,
                        sample_rate=cfg.tts.sample_rate,
                        mastering=mcfg,
                        voice_roots=voice_roots,
                        ffmpeg_available=ffmpeg_available,
                        acting_enabled=getattr(engine, "performer", None) is not None,
                    )
                    if is_speakable_text(text_check)
                    else None
                )
                if plan is None:
                    skipped_other += 1
                    continue
                current_hash = beat["content_hash"] or ""
                valid_render = (
                    lookup_valid_render(
                        conn,
                        current_hash,
                        expected_sample_rate=cfg.tts.sample_rate,
                        expected_norm_version=plan["norm_version"],
                    )
                    if current_hash == plan["content_hash"]
                    else None
                )
                if valid_render is not None:
                    skipped_other += 1
                    continue
                stale_rewound += rewind_beats_for_resynth(conn, logger, [beat["id"]])
                beat = conn.execute(
                    "SELECT * FROM audio_beats WHERE id = ?", (beat["id"],)
                ).fetchone()

            if beat["status"] not in (
                BeatStatus.APPROVED,
                BeatStatus.SYNTHESIZED,
                BeatStatus.MASTERED,
            ):
                skipped_other += 1
                continue

            label = f"beat {beat_idx}/{total_beats} ({beat['id'][:8]}…)"
            _progress(f"[smartnarrator] synth — {label}")
            result = synthesize_beat(
                conn,
                logger,
                job_id=job_id,
                job_dir=job_dir,
                beat=beat,
                synthesizer=engine,
                sample_rate=cfg.tts.sample_rate,
                engine=engine_name,
                mastering=mcfg,
                voice_roots=voice_roots,
            )
            if result["status"] == "skipped":
                if result.get("reason") == "missing_voice_assignment":
                    skipped_voice += 1
                else:
                    skipped_other += 1
                continue

            processed += 1
            touched_chunks.add(beat["chunk_id"])
            if result.get("cache_hit"):
                cache_hits += 1
            if result.get("called_tts"):
                tts_calls += 1

        for chunk_id in sorted(touched_chunks):
            maybe_advance_chunk_synth(conn, logger, chunk_id)

        # If every beat is synthesized/mastered, gate next stage at proofing.
        beat_statuses = [
            r["status"]
            for r in conn.execute(
                "SELECT status FROM audio_beats WHERE job_id = ?", (job_id,)
            )
        ]
        if beat_statuses and all(s in {"SYNTHESIZED", "MASTERED"} for s in beat_statuses):
            job_status = "awaiting_proof"

        conn.execute(
            "UPDATE pipeline_jobs SET status = ?, updated_at = ? WHERE id = ?",
            (job_status, utc_now(), job_id),
        )
    finally:
        conn.close()

    return {
        "job_id": job_id,
        "processed": processed,
        "rewound": rewound,
        "stale_rewound": stale_rewound,
        "deleted_nonspeech": len(deleted_nonspeech),
        "skipped_missing_voice": skipped_voice,
        "skipped_other": skipped_other,
        "cache_hits": cache_hits,
        "tts_calls": tts_calls,
        "status": job_status,
        "filters": {
            "beat_ids": list(beat_ids or []),
            "entity_keys": list(entity_keys or []),
            "chapter_index": chapter_index,
            "force": force,
        },
    }
