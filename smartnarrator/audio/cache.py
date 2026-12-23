"""Content-hash WAV cache, reference-bank resolution, and render staleness checks."""

from __future__ import annotations

import json
import sqlite3
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from smartnarrator.analysis.hashutil import input_hash
from smartnarrator.tts.emotion import (
    discover_slot_reference_bank,
    normalize_reference_bank,
)

BEAT_NORM_VERSION = "loudnorm-v1"
STUB_NORM_VERSION = "stub-v1"


def build_audio_spec(
    *,
    engine: str,
    sample_rate: int,
    normalize_beats: bool = True,
    target_lufs: float = -23.0,
    true_peak_dbfs: float = -3.0,
    lra: float = 11.0,
    trim_silence: bool = True,
    silence_threshold_db: float = -55.0,
) -> dict[str, Any]:
    """Canonical per-beat audio normalization spec hashed into `content_hash`."""
    if engine == "stub" or not normalize_beats:
        return {
            "norm_version": STUB_NORM_VERSION if engine == "stub" else "raw-v1",
            "sample_rate": int(sample_rate),
        }
    return {
        "norm_version": BEAT_NORM_VERSION,
        "sample_rate": int(sample_rate),
        "target_lufs": round(float(target_lufs), 2),
        "true_peak_dbfs": round(float(true_peak_dbfs), 2),
        "lra": round(float(lra), 2),
        "trim_silence": bool(trim_silence),
        "silence_threshold_db": round(float(silence_threshold_db), 1),
    }


def synthesis_content_hash(
    *,
    speaker_id: str | None,
    voice_profile_id: str,
    voice_profile_version: int,
    tts_ready_text: str,
    delivery_notes: dict[str, Any] | str,
    speed: float,
    pitch: float,
    engine: str,
    tenor_mood_tone: str = "",
    emotion_baseline: str | None = None,
    ref_audio_path: str | None = None,
    ref_audio_fingerprint: str | None = None,
    emotion_controls: dict[str, Any] | None = None,
    audio_spec: dict[str, Any] | str | None = None,
    acting: dict[str, Any] | None = None,
) -> str:
    """
    SHA-256 over canonical JSON of synthesis inputs.

    Editing one beat field or swapping one mood reference clip changes only the
    affected beats' hashes. Optional fields are omitted when None so legacy
    callers remain deterministic.
    """
    if isinstance(delivery_notes, str):
        try:
            delivery_notes = json.loads(delivery_notes or "{}")
        except json.JSONDecodeError:
            delivery_notes = {"raw": delivery_notes}
    payload: dict[str, Any] = {
        "speaker_id": speaker_id,
        "voice_profile_id": voice_profile_id,
        "voice_profile_version": int(voice_profile_version),
        "tts_ready_text": tts_ready_text,
        "delivery_notes": delivery_notes,
        "tenor_mood_tone": tenor_mood_tone or "",
        "emotion_baseline": emotion_baseline or "",
        "speed": float(speed),
        "pitch": float(pitch),
        "engine": engine,
    }
    if ref_audio_path is not None:
        payload["ref_audio_path"] = str(ref_audio_path).replace("\\", "/")
    if ref_audio_fingerprint is not None:
        payload["ref_audio_fingerprint"] = ref_audio_fingerprint
    if emotion_controls is not None:
        payload["emotion_controls"] = emotion_controls
    if audio_spec is not None:
        payload["audio_spec"] = audio_spec
    if acting is not None:
        payload["acting"] = acting
    return input_hash("synth", payload)


def cache_wav_path(job_dir: Path, content_hash: str) -> Path:
    return job_dir / "audio" / "cache" / f"{content_hash}.wav"


def lookup_render(
    conn: sqlite3.Connection, content_hash: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM audio_renders WHERE content_hash = ?",
        (content_hash,),
    ).fetchone()


def is_render_stale(
    render_row: sqlite3.Row | MappingLike | None,
    *,
    expected_sample_rate: int,
    expected_norm_version: str | None = BEAT_NORM_VERSION,
) -> bool:
    """
    Return True when a cached render is missing, pre-ffmpeg unnormalized, or at
    a stale sample rate (such as raw 22,050 Hz IndexTTS output).
    """
    if render_row is None:
        return True
    keys = set(render_row.keys())
    wav_str = render_row["wav_path"] if "wav_path" in keys else None
    if not wav_str:
        return True
    wav = Path(wav_str)
    if not wav.is_file():
        return True

    if expected_norm_version is not None:
        row_norm = render_row["norm_version"] if "norm_version" in keys else None
        if (row_norm or "") != expected_norm_version:
            return True

    row_sr = render_row["sample_rate"] if "sample_rate" in keys else None
    if row_sr is not None and int(row_sr) != int(expected_sample_rate):
        return True

    try:
        with wave.open(str(wav), "rb") as wf:
            actual_rate = wf.getframerate()
            nframes = wf.getnframes()
    except Exception:
        return True

    if nframes <= 0 or actual_rate != int(expected_sample_rate):
        return True
    return False


class MappingLike:
    """Typing helper for sqlite3.Row / dict."""

    def keys(self) -> Any: ...
    def __getitem__(self, key: str) -> Any: ...


def lookup_valid_render(
    conn: sqlite3.Connection,
    content_hash: str,
    *,
    expected_sample_rate: int,
    expected_norm_version: str | None = BEAT_NORM_VERSION,
) -> sqlite3.Row | None:
    row = lookup_render(conn, content_hash)
    if row is None:
        return None
    if is_render_stale(
        row,
        expected_sample_rate=expected_sample_rate,
        expected_norm_version=expected_norm_version,
    ):
        return None
    return row


def default_voice_bank_roots(job_dir: Path | None = None) -> list[Path]:
    roots: list[Path] = []
    candidates: list[Path] = []
    if job_dir is not None:
        candidates.append(job_dir / "voices")
        candidates.append(job_dir / "voices_import")
        if job_dir.parent.name:
            candidates.append(job_dir.parent.parent / "voices")
    candidates.append(Path("voices"))
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if resolved.is_dir() and resolved not in roots:
            roots.append(resolved)
    return roots


def resolve_voice_for_beat(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    beat: sqlite3.Row,
    voice_roots: Sequence[Path] = (),
) -> dict[str, Any] | None:
    """
    Resolve voice assignment (including multi-mood `reference_bank`) for a beat.

    Returns None when missing (caller must not call TTS).
    """
    speaker_id = beat["speaker_id"]
    if not speaker_id:
        # Fall back to narrator for narration/sfx with narrator label.
        if beat["speaker_label"] == "narrator":
            row = conn.execute(
                """
                SELECT id FROM characters
                WHERE job_id = ? AND entity_key = 'narrator' AND merged_into_id IS NULL
                """,
                (job_id,),
            ).fetchone()
            speaker_id = row["id"] if row else None
        if not speaker_id:
            return None

    assign = conn.execute(
        """
        SELECT va.*, vp.name AS profile_name, vp.engine, vp.version,
               vp.speed AS profile_speed, vp.pitch AS profile_pitch,
               vp.reference_audio_path, vp.emotion_baseline, vp.engine_params,
               c.entity_key, c.canonical_name, c.is_narrator
        FROM voice_assignments va
        JOIN voice_profiles vp ON vp.id = va.voice_profile_id
        LEFT JOIN characters c ON c.id = va.character_id
        WHERE va.job_id = ? AND va.character_id = ?
        """,
        (job_id, speaker_id),
    ).fetchone()
    if assign is None:
        return None

    speed = (
        float(assign["speed_override"])
        if assign["speed_override"] is not None
        else float(assign["profile_speed"])
    )
    pitch = (
        float(assign["pitch_override"])
        if assign["pitch_override"] is not None
        else float(assign["profile_pitch"])
    )
    try:
        engine_params = json.loads(assign["engine_params"] or "{}")
    except json.JSONDecodeError:
        engine_params = {}
    if not isinstance(engine_params, dict):
        engine_params = {}

    is_narrator = bool(assign["is_narrator"]) or (
        (assign["entity_key"] or "").casefold() == "narrator"
    )
    explicit_bank = normalize_reference_bank(engine_params.get("reference_bank"))
    discovered_bank: dict[str, str] = {}
    if voice_roots and assign["engine"] != "stub":
        discovered_bank = discover_slot_reference_bank(
            assign["entity_key"] or "",
            canonical_name=assign["canonical_name"],
            is_narrator=is_narrator,
            search_roots=voice_roots,
        )
    merged_bank = {**discovered_bank, **explicit_bank}

    return {
        "speaker_id": speaker_id,
        "entity_key": assign["entity_key"],
        "canonical_name": assign["canonical_name"],
        "is_narrator": is_narrator,
        "voice_profile_id": assign["voice_profile_id"],
        "voice_profile_version": int(assign["version"]),
        "profile_name": assign["profile_name"],
        "engine": assign["engine"],
        "speed": speed,
        "pitch": pitch,
        "reference_audio_path": assign["reference_audio_path"],
        "reference_bank": merged_bank,
        "emotion_baseline": assign["emotion_baseline"],
        "engine_params": engine_params,
    }
