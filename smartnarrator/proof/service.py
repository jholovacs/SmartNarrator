"""Proof walkthrough domain API (HTTP + MCP + CLI share this)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
from pathlib import Path
from typing import Any

from smartnarrator import acting as acting_mod
from smartnarrator.audio.synth import (
    purge_nonspeech_beats,
    rewind_beats_for_resynth,
    synthesize_beat,
)
from smartnarrator.config import AppConfig, load_config
from smartnarrator.db.connection import connect, migrate_db
from smartnarrator.db import repos
from smartnarrator.ids import new_id
from smartnarrator.log import EventLogger, utc_now
from smartnarrator.pipeline.machine import BeatStatus
from smartnarrator.proof.tasks import RUNS_FILE, read_runs
from smartnarrator.textutil import is_speakable_text, trim_edges, trim_span
from smartnarrator.tts.emotion import (
    CANONICAL_MOOD_BUCKETS,
    discover_slot_reference_bank,
    discover_voice_banks,
    normalize_reference_bank,
    resolve_reference_clip,
)
from smartnarrator.tts.factory import get_synthesizer

_BEAT_TYPES = frozenset(
    {"narration", "dialogue", "internal_monologue", "sfx_cue"}
)


class ProofError(ValueError):
    """User-facing proof operation failure."""


def source_context_window(
    source: str,
    start_offset: int,
    end_offset: int,
    *,
    before_lines: int = 2,
    after_lines: int = 2,
    max_before_chars: int = 280,
    max_after_chars: int = 280,
) -> dict[str, str]:
    """
    Slice manuscript source around a beat span for proof UI.

    Returns before / focus / after pieces from the canonical source text so the
    spoken span can be highlighted against neighboring lines.
    """
    n = len(source)
    start = max(0, min(int(start_offset), n))
    end = max(start, min(int(end_offset), n))
    focus = source[start:end]

    # Expand to whole lines for the before/after margins.
    line_start = source.rfind("\n", 0, start) + 1
    line_end = source.find("\n", end)
    if line_end < 0:
        line_end = n
    else:
        line_end += 1  # keep trailing newline with the focus line block

    before_region = source[:line_start]
    after_region = source[line_end:]

    before_parts = before_region.splitlines(keepends=True)
    after_parts = after_region.splitlines(keepends=True)
    before = "".join(before_parts[-before_lines:]) if before_lines else ""
    after = "".join(after_parts[:after_lines]) if after_lines else ""

    if len(before) > max_before_chars:
        before = before[-max_before_chars:]
        nl = before.find("\n")
        if nl >= 0:
            before = before[nl + 1 :]
        before = "…" + before
    if len(after) > max_after_chars:
        after = after[:max_after_chars]
        nl = after.rfind("\n")
        if nl >= 0:
            after = after[: nl + 1]
        after = after + "…"

    # If the beat is mid-line, include the rest of that line outside the span
    # in before/after so the highlight sits in real manuscript context.
    prefix = source[line_start:start]
    suffix = source[end:line_end]
    return {
        "context_before": before + prefix,
        "context_focus": focus,
        "context_after": suffix + after,
        "context": before + prefix + focus + suffix + after,
    }


def _open_job(
    job_id: str,
    *,
    config_path: Path | str | None = None,
    work_dir: Path | str | None = None,
) -> tuple[AppConfig, Path, sqlite3.Connection, EventLogger]:
    cfg = load_config(config_path)
    root = Path(work_dir) if work_dir is not None else Path(cfg.paths.work_dir)
    db_path = repos.job_db_path(root, job_id)
    if not db_path.is_file():
        raise FileNotFoundError(f"job not found: {job_id}")
    conn = connect(db_path)
    migrate_db(conn)
    job = repos.get_job(conn, job_id)
    if job is None:
        conn.close()
        raise FileNotFoundError(f"job not found: {job_id}")
    logger = EventLogger(conn, job_id, root / job_id / "events.jsonl")
    return cfg, root, conn, logger


def _beat_dict(
    conn: sqlite3.Connection,
    job_id: str,
    beat: sqlite3.Row,
    *,
    source: str | None = None,
) -> dict[str, Any]:
    speaker = None
    if beat["speaker_id"]:
        row = conn.execute(
            "SELECT entity_key, canonical_name FROM characters WHERE id = ?",
            (beat["speaker_id"],),
        ).fetchone()
        if row:
            speaker = {
                "id": beat["speaker_id"],
                "entity_key": row["entity_key"],
                "canonical_name": row["canonical_name"],
            }
    wav = None
    duration_ms = None
    if beat["content_hash"]:
        rend = conn.execute(
            "SELECT wav_path, duration_ms FROM audio_renders WHERE content_hash = ?",
            (beat["content_hash"],),
        ).fetchone()
        if rend and Path(rend["wav_path"]).is_file():
            wav = str(Path(rend["wav_path"]).resolve())
            duration_ms = int(rend["duration_ms"])
    try:
        delivery = json.loads(beat["delivery_notes"] or "{}")
    except json.JSONDecodeError:
        delivery = {}
    text = beat["tts_ready_text"] if beat["tts_ready_text"] is not None else beat["raw_text"]
    empty = not is_speakable_text(text)
    ctx_parts = {
        "context_before": "",
        "context_focus": beat["raw_text"] or "",
        "context_after": "",
        "context": beat["raw_text"] or "",
    }
    if source is not None:
        ctx_parts = source_context_window(
            source, int(beat["start_offset"]), int(beat["end_offset"])
        )
    return {
        "id": beat["id"],
        "chapter_id": beat["chapter_id"],
        "chunk_id": beat["chunk_id"],
        "beat_order": beat["beat_order"],
        "beat_type": beat["beat_type"],
        "speaker_label": beat["speaker_label"],
        "speaker": speaker,
        "start_offset": beat["start_offset"],
        "end_offset": beat["end_offset"],
        "raw_text": beat["raw_text"],
        "tts_ready_text": beat["tts_ready_text"],
        "tenor_mood_tone": beat["tenor_mood_tone"] or "",
        "delivery_notes": delivery,
        "acting": acting_mod.normalize_acting(beat["acting_json"] if "acting_json" in beat.keys() else ""),
        "pause_after_ms": int(beat["pause_after_ms"] or 0),
        "status": beat["status"],
        "content_hash": beat["content_hash"],
        "proof_ok": bool(beat["proof_ok"]) if "proof_ok" in beat.keys() else False,
        "empty": empty,
        "has_audio": wav is not None,
        "wav_path": wav,
        "duration_ms": duration_ms,
        **ctx_parts,
    }


def list_cast(job_id: str, **kwargs: Any) -> list[dict[str, Any]]:
    cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    try:
        search_roots = _voice_search_roots(cfg, root, job_id)
        rows = conn.execute(
            """
            SELECT c.id, c.entity_key, c.canonical_name, c.gender, c.vocal_traits,
                   c.is_narrator, c.speaks_audible_dialogue,
                   (SELECT COUNT(*) FROM audio_beats b
                     WHERE b.job_id = c.job_id AND b.speaker_id = c.id) AS beat_count,
                   vp.id AS voice_profile_id, vp.name AS voice_name,
                   vp.version AS voice_version, vp.reference_audio_path,
                   vp.engine AS voice_engine, vp.speed, vp.pitch,
                   vp.emotion_baseline, vp.engine_params,
                   va.speed_override, va.pitch_override
            FROM characters c
            LEFT JOIN voice_assignments va
              ON va.character_id = c.id AND va.job_id = c.job_id
            LEFT JOIN voice_profiles vp ON vp.id = va.voice_profile_id
            WHERE c.job_id = ? AND c.merged_into_id IS NULL
            ORDER BY c.is_narrator DESC, c.canonical_name
            """,
            (job_id,),
        ).fetchall()
        out = []
        for r in rows:
            try:
                traits = json.loads(r["vocal_traits"] or "[]")
            except json.JSONDecodeError:
                traits = []
            try:
                engine_params = json.loads(r["engine_params"] or "{}")
            except json.JSONDecodeError:
                engine_params = {}
            if not isinstance(engine_params, dict):
                engine_params = {}
            is_narrator = bool(r["is_narrator"])
            explicit_bank = normalize_reference_bank(
                engine_params.get("reference_bank")
            )
            discovered_bank = discover_slot_reference_bank(
                r["entity_key"],
                canonical_name=r["canonical_name"],
                is_narrator=is_narrator,
                search_roots=search_roots,
            )
            merged_bank = {**discovered_bank, **explicit_bank}
            ref = r["reference_audio_path"]
            beat_count = int(r["beat_count"] or 0)
            casting = _casting_summary(
                search_roots,
                r["entity_key"],
                r["canonical_name"],
                is_narrator,
                primary_ref=ref,
            )
            slot = _slot_info(
                r["entity_key"],
                r["canonical_name"],
                is_narrator,
                casting=casting,
                primary_ref=ref,
                discovered_bank=discovered_bank,
                is_slot=is_narrator or beat_count > 0 or bool(r["speaks_audible_dialogue"]),
                beat_count=beat_count,
            )
            speed = (
                float(r["speed_override"])
                if r["speed_override"] is not None
                else float(r["speed"] or 1.0)
            )
            pitch = (
                float(r["pitch_override"])
                if r["pitch_override"] is not None
                else float(r["pitch"] or 0.0)
            )
            out.append(
                {
                    "id": r["id"],
                    "entity_key": r["entity_key"],
                    "canonical_name": r["canonical_name"],
                    "gender": r["gender"],
                    "vocal_traits": traits,
                    "is_narrator": is_narrator,
                    "voice_profile_id": r["voice_profile_id"],
                    "voice_name": r["voice_name"],
                    "voice_version": r["voice_version"],
                    "voice_engine": r["voice_engine"],
                    "reference_audio_path": ref,
                    "reference_label": Path(ref).name if ref else None,
                    "reference_bank": merged_bank,
                    "explicit_reference_bank": explicit_bank,
                    "discovered_reference_bank": discovered_bank,
                    "mood_buckets": list(CANONICAL_MOOD_BUCKETS),
                    "speed": speed,
                    "pitch": pitch,
                    "emotion_baseline": r["emotion_baseline"] or "calm",
                    "engine_params": engine_params,
                    "casting": casting,
                    "slot": slot,
                    "beat_count": beat_count,
                }
            )
        return out
    finally:
        conn.close()


_DIGESTS: dict[tuple[str, int, int], str] = {}


def _file_digest(path: Path | str | None) -> str | None:
    """Content hash of a clip (memoized on path/size/mtime) to spot identical takes."""
    if not path:
        return None
    try:
        p = Path(path)
        st = p.stat()
    except OSError:
        return None
    key = (str(p.resolve()), st.st_size, st.st_mtime_ns)
    if key not in _DIGESTS:
        try:
            _DIGESTS[key] = hashlib.sha1(p.read_bytes()).hexdigest()
        except OSError:
            return None
    return _DIGESTS[key]


def _posix(path: Path | str) -> str:
    try:
        return str(Path(path).resolve()).replace("\\", "/")
    except OSError:
        return str(path).replace("\\", "/")


def _evidence_lines(value: Any, limit: int = 8) -> list[str]:
    out: list[str] = []
    for item in value or []:
        text = item.get("text") if isinstance(item, dict) else item
        text = str(text or "").strip()
        if text:
            out.append(text)
        if len(out) >= limit:
            break
    return out


_SPEC_FIELDS = (
    "age_gender",
    "pitch_timbre",
    "accent_diction",
    "pace_cadence",
    "emotional_baseline",
    "voice_design_prompt",
    "sample_line",
    "rationale",
)
EDITABLE_SPEC_FIELDS = ("voice_design_prompt", "sample_line", "emotional_baseline")


def _casting_summary(
    search_roots: list[Path],
    entity_key: str,
    canonical_name: str,
    is_narrator: bool,
    *,
    primary_ref: str | None = None,
) -> dict[str, Any] | None:
    """Casting spec, validation, evidence and VoiceDesign takes from `voices/<slot>/casting.json`."""
    from smartnarrator.voices.casting import find_casting_doc, is_casting_locked, validate_spec

    found = find_casting_doc(
        search_roots, entity_key, canonical_name, is_narrator=is_narrator
    )
    if found is None:
        return None
    path, doc = found
    spec = doc.get("spec") if isinstance(doc.get("spec"), dict) else {}
    forge = doc.get("forge") if isinstance(doc.get("forge"), dict) else {}
    payload = doc.get("payload") if isinstance(doc.get("payload"), dict) else {}
    slot_type = str(doc.get("slot_type") or ("narration" if is_narrator else "dialogue"))
    validation: dict[str, list[str]] = {"errors": [], "warnings": []}
    if spec:
        check = validate_spec(spec, slot_type=slot_type)
        validation = {"errors": list(check.errors), "warnings": list(check.warnings)}

    neutral = path.parent / "neutral.wav"
    neutral_digest = _file_digest(neutral) if neutral.is_file() else None
    primary_posix = _posix(primary_ref).casefold() if primary_ref else ""
    primary_is_neutral = bool(neutral_digest) and primary_posix == _posix(neutral).casefold()
    chosen_path = _posix(((doc.get("chosen") or {}).get("path")) or "").casefold()
    takes = []
    for t in forge.get("takes") or []:
        if not isinstance(t, dict):
            continue
        tpath = t.get("path")
        exists = bool(tpath) and Path(tpath).is_file()
        if t.get("ok") and not exists:
            continue  # take file was cleaned up since
        tposix = _posix(tpath).casefold() if tpath else ""
        is_current = bool(exists) and (
            tposix == primary_posix
            or (
                primary_is_neutral
                and (
                    (bool(chosen_path) and tposix == chosen_path)
                    or (not chosen_path and _file_digest(tpath) == neutral_digest)
                )
            )
        )
        takes.append(
            {
                "take": t.get("take"),
                "path": _posix(tpath) if tpath else None,
                "ok": bool(t.get("ok")) and exists,
                "duration_ms": t.get("duration_ms"),
                "seed": t.get("seed"),
                "warning": t.get("warning"),
                "error": t.get("error"),
                "is_current": is_current,
            }
        )
    return {
        "slot_slug": doc.get("slot_slug") or path.parent.name,
        "slot_type": slot_type,
        "casting_path": _posix(path),
        "locked": is_casting_locked(doc),
        "compiled_at": doc.get("compiled_at"),
        "edited_at": doc.get("edited_at"),
        "model": doc.get("model"),
        "spec": {k: spec.get(k) for k in _SPEC_FIELDS if spec.get(k) is not None},
        "voice_design_prompt": spec.get("voice_design_prompt"),
        "sample_line": spec.get("sample_line"),
        "validation": validation,
        "evidence": {
            "sample_dialogue_lines": _evidence_lines(payload.get("sample_dialogue_lines")),
            "narration_mentions": _evidence_lines(payload.get("narration_mentions")),
            "top_speech_verbs": [str(v) for v in payload.get("top_speech_verbs") or []][:10],
        },
        "takes": takes,
        "generated_at": forge.get("generated_at"),
        "forge_model": forge.get("model"),
        "chosen": doc.get("chosen") if isinstance(doc.get("chosen"), dict) else None,
    }


def _slot_info(
    entity_key: str,
    canonical_name: str,
    is_narrator: bool,
    *,
    casting: dict[str, Any] | None,
    primary_ref: str | None,
    discovered_bank: dict[str, str],
    is_slot: bool,
    beat_count: int,
) -> dict[str, Any]:
    """Where a cast slot is in the casting workflow (spec -> takes -> chosen voice)."""
    from smartnarrator.tts.emotion import canonical_slot_slug

    slug = (casting or {}).get("slot_slug") or canonical_slot_slug(
        entity_key, canonical_name, is_narrator=is_narrator
    )
    folder = (
        Path(casting["casting_path"]).parent if casting else (Path("voices") / slug)
    )
    neutral = folder / "neutral.wav"
    in_slot = False
    if primary_ref:
        try:
            Path(primary_ref).resolve().relative_to(folder.resolve())
            in_slot = True
        except (ValueError, OSError):
            in_slot = False
    takes_ok = [t for t in (casting or {}).get("takes") or [] if t.get("ok")]
    if in_slot:
        stage = "voice_chosen"
    elif takes_ok:
        stage = "takes_ready"
    elif casting and casting.get("spec"):
        stage = "spec_ready"
    else:
        stage = "needs_spec"
    return {
        "slug": slug,
        "slot_type": "narration" if is_narrator else "dialogue",
        "dir": _posix(folder),
        "neutral_path": _posix(neutral) if neutral.is_file() else None,
        "primary_in_slot": in_slot,
        "primary_label": Path(primary_ref).name if primary_ref else None,
        "mood_clips": sorted(m for m in discovered_bank if m != "neutral"),
        "is_slot": is_slot,
        "beat_count": beat_count,
        "stage": stage,
        "locked": bool(casting and casting.get("locked")),
    }


def _casting_target(job_id: str, entity_key: str, **kwargs: Any) -> tuple[Any, Path, dict[str, Any] | None]:
    """(CastSlot, casting.json path, current doc) for one cast slot of a job."""
    from smartnarrator.voices.casting import (
        CastingError,
        casting_path,
        find_casting_doc,
        list_cast_slots,
    )

    cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    try:
        slots = list_cast_slots(conn, job_id)
        search_roots = _voice_search_roots(cfg, root, job_id)
    finally:
        conn.close()
    key = (entity_key or "").strip().casefold()
    slot = next(
        (s for s in slots if s.entity_key.casefold() == key or s.slot_slug.casefold() == key),
        None,
    )
    if slot is None:
        raise ProofError(f"no cast slot for {entity_key!r}")
    try:
        found = find_casting_doc(
            search_roots, slot.entity_key, slot.canonical_name, is_narrator=slot.is_narrator
        )
    except CastingError as exc:
        raise ProofError(str(exc)) from exc
    if found is not None:
        return slot, found[0], found[1]
    return slot, casting_path(Path("voices"), slot.slot_slug), None


def update_casting_spec(
    job_id: str, entity_key: str, fields: dict[str, Any], **kwargs: Any
) -> dict[str, Any]:
    """Hand-edit the VoiceDesign prompt / sample line / baseline; must pass validation."""
    from smartnarrator.voices.casting import is_casting_locked, save_casting, validate_spec

    slot, path, doc = _casting_target(job_id, entity_key, **kwargs)
    if doc is None or not isinstance(doc.get("spec"), dict):
        raise ProofError("no casting spec yet - compile one first")
    if is_casting_locked(doc):
        raise ProofError("casting is locked - unlock it to edit the spec")
    spec = dict(doc["spec"])
    changed = False
    for key in EDITABLE_SPEC_FIELDS:
        if key in fields and fields[key] is not None:
            value = " ".join(str(fields[key]).split())
            if not value:
                raise ProofError(f"{key} must not be empty")
            if spec.get(key) != value:
                spec[key] = value
                changed = True
    check = validate_spec(spec, slot_type=slot.slot_type)
    if check.errors:
        raise ProofError("spec not saved: " + "; ".join(check.errors))
    if changed:
        doc["spec"] = spec
        doc["validation"] = {"errors": [], "warnings": list(check.warnings)}
        doc["edited_at"] = utc_now()
        save_casting(path, doc)
    return {"slot_slug": slot.slot_slug, "changed": changed, "warnings": list(check.warnings)}


def set_casting_lock(job_id: str, entity_key: str, locked: bool, **kwargs: Any) -> dict[str, Any]:
    """Lock = `cast-voices` never recompiles, re-renders or promotes this slot."""
    from smartnarrator.voices.casting import CASTING_FORMAT, CASTING_VERSION, save_casting

    slot, path, doc = _casting_target(job_id, entity_key, **kwargs)
    if doc is None:
        doc = {
            "format": CASTING_FORMAT,
            "version": CASTING_VERSION,
            "job_id": job_id,
            "entity_key": slot.entity_key,
            "canonical_name": slot.canonical_name,
            "slot_type": slot.slot_type,
            "slot_slug": slot.slot_slug,
        }
    doc["is_user_locked"] = bool(locked)
    doc.pop("locked", None)
    save_casting(path, doc)
    return {"slot_slug": slot.slot_slug, "locked": bool(locked)}


def choose_casting_take(
    job_id: str, entity_key: str, take_path: str, **kwargs: Any
) -> dict[str, Any]:
    """
    Make one VoiceDesign take the slot's voice: copy it to `voices/<slot>/neutral.wav`
    (the previous neutral is kept under `candidates/`) and assign it as the primary clip.
    """
    import shutil

    from smartnarrator.voices.casting import is_casting_locked, save_casting

    slot, path, doc = _casting_target(job_id, entity_key, **kwargs)
    if is_casting_locked(doc):
        raise ProofError("casting is locked - unlock it to change the voice")
    folder = path.parent.resolve()
    cand_dir = folder / "candidates"
    try:
        src = Path(take_path).resolve()
        src.relative_to(cand_dir)
    except (ValueError, OSError) as exc:
        raise ProofError("take must be a clip under this slot's candidates/ folder") from exc
    if src.suffix.lower() != ".wav" or not src.is_file():
        raise ProofError(f"take not found: {take_path}")

    neutral = folder / "neutral.wav"
    prev_chosen = ((doc or {}).get("chosen") or {}).get("path") if isinstance(doc, dict) else None
    same_chosen = (
        bool(prev_chosen)
        and _posix(prev_chosen).casefold() == _posix(src).casefold()
        and neutral.is_file()
    )
    replaced = None
    if neutral.is_file() and not same_chosen:
        stamp = utc_now().replace(":", "").replace("-", "")
        backup = cand_dir / f"neutral_prev_{stamp}.wav"
        shutil.copyfile(neutral, backup)
        replaced = _posix(backup)
    contents_changed = not same_chosen
    if contents_changed or not (folder / "whisper.wav").is_file():
        from smartnarrator.audio.refprep import prepare_slot_reference_clips

        prepare_slot_reference_clips(src, folder, overwrite_whisper=contents_changed)

    result = set_character_voice(
        job_id,
        slot.entity_key,
        reference_audio_path=str(neutral),
        **kwargs,
    )
    if contents_changed:
        # Same neutral.wav path with new audio: bump the profile so cached beats go stale.
        _cfg, _root, conn, _logger = _open_job(job_id, **kwargs)
        try:
            conn.execute(
                """
                UPDATE voice_profiles SET version = version + 1
                WHERE id = (SELECT voice_profile_id FROM voice_assignments
                            WHERE job_id = ? AND character_id = ?)
                """,
                (job_id, slot.character_id),
            )
        finally:
            conn.close()

    take_no = None
    if doc is not None:
        for t in (doc.get("forge") or {}).get("takes") or []:
            if isinstance(t, dict) and t.get("path") and _posix(t["path"]).casefold() == _posix(src).casefold():
                take_no = t.get("take")
        doc["chosen"] = {"take": take_no, "path": _posix(src), "chosen_at": utc_now()}
        save_casting(path, doc)
    return {
        "slot_slug": slot.slot_slug,
        "neutral_path": _posix(neutral),
        "take": take_no,
        "previous_neutral": replaced,
        "audio_changed": contents_changed,
        "voice": result,
    }


def _voice_search_roots(cfg: AppConfig, root: Path, job_id: str | None = None) -> list[Path]:
    roots: list[Path] = []
    candidates: list[Path] = []
    if job_id:
        candidates.append(root / job_id / "voices")
    candidates.extend(
        [
            Path("voices"),
            root.parent / "voices" if root.name else Path("voices"),
            Path("vendor/index-tts/examples"),
        ]
    )
    if job_id:
        candidates.append(root / job_id / "voices_import")
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved.is_dir() and resolved not in roots:
            roots.append(resolved)
    return roots


def _safe_ref_path(
    cfg: AppConfig, root: Path, path_str: str, *, job_id: str | None = None
) -> Path:
    """Resolve a reference WAV and ensure it stays under allowed voice dirs."""
    raw = Path(path_str)
    path = raw.resolve() if raw.is_file() else (Path(path_str)).resolve()
    if not path.is_file():
        rel_clean = path_str.replace("\\", "/").lstrip("/")
        if rel_clean.lower().startswith("voices/"):
            rel_stripped = rel_clean[len("voices/") :]
        else:
            rel_stripped = rel_clean
        # Try relative to known roots by subpath / basename
        for base in _voice_search_roots(cfg, root, job_id):
            for candidate in (
                base / path_str,
                base / rel_stripped,
                base / Path(path_str).name,
            ):
                if candidate.is_file():
                    path = candidate.resolve()
                    break
            else:
                continue
            break
    if not path.is_file():
        raise ProofError(f"reference audio not found: {path_str}")
    allowed = False
    for base in _voice_search_roots(cfg, root, job_id):
        try:
            path.relative_to(base)
            allowed = True
            break
        except ValueError:
            continue
    if not allowed:
        raise ProofError(
            "reference audio must be under voices/, job voices_import/, or IndexTTS examples"
        )
    if path.suffix.lower() != ".wav":
        raise ProofError("reference audio must be a .wav file")
    return path


def list_voice_library(job_id: str, **kwargs: Any) -> dict[str, Any]:
    """Profiles in the job DB plus discoverable flat & mood-bank reference WAV clips."""
    cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    try:
        profiles = [
            {
                "id": r["id"],
                "name": r["name"],
                "engine": r["engine"],
                "version": r["version"],
                "reference_audio_path": r["reference_audio_path"],
                "reference_label": (
                    Path(r["reference_audio_path"]).name
                    if r["reference_audio_path"]
                    else None
                ),
                "is_user_locked": bool(r["is_user_locked"]),
            }
            for r in conn.execute(
                """
                SELECT id, name, engine, version, reference_audio_path, is_user_locked
                FROM voice_profiles
                WHERE engine != 'stub' OR reference_audio_path IS NOT NULL
                ORDER BY name
                """
            )
        ]
        search_roots = _voice_search_roots(cfg, root, job_id)
        refs: list[dict[str, Any]] = []
        seen: set[str] = set()
        skip_dirs = {"probes", "examples", "__pycache__"}
        for base in search_roots:
            # Flat clips in `voices/*.wav` (legacy / neutral defaults)
            for wav in sorted(base.glob("*.wav")):
                key = str(wav.resolve())
                if key in seen:
                    continue
                seen.add(key)
                label = wav.name
                if "index-tts" in str(base).replace("\\", "/"):
                    label = f"indextts/{wav.name}"
                refs.append(
                    {
                        "path": key.replace("\\", "/"),
                        "label": label,
                        "name": wav.stem,
                        "slot": None,
                        "mood": "neutral",
                    }
                )
            # Mood bank clips in `voices/<slot_slug>/<mood>.wav`
            if "index-tts" in str(base).replace("\\", "/"):
                continue
            for sub in sorted(base.iterdir()):
                if (
                    not sub.is_dir()
                    or sub.name.startswith("_")
                    or sub.name.casefold() in skip_dirs
                ):
                    continue
                for wav in sorted(sub.glob("*.wav")):
                    key = str(wav.resolve())
                    if key in seen:
                        continue
                    seen.add(key)
                    stem_low = wav.stem.casefold()
                    mood = stem_low if stem_low in CANONICAL_MOOD_BUCKETS else None
                    refs.append(
                        {
                            "path": key.replace("\\", "/"),
                            "label": f"{sub.name}/{wav.name}",
                            "name": f"{sub.name}/{wav.stem}",
                            "slot": sub.name,
                            "mood": mood,
                        }
                    )
                # VoiceDesign seed takes in `voices/<slot_slug>/candidates/`
                for wav in sorted((sub / "candidates").glob("take_*.wav")):
                    key = str(wav.resolve())
                    if key in seen:
                        continue
                    seen.add(key)
                    refs.append(
                        {
                            "path": key.replace("\\", "/"),
                            "label": f"{sub.name}/candidates/{wav.name}",
                            "name": f"{sub.name}/candidates/{wav.stem}",
                            "slot": sub.name,
                            "mood": None,
                        }
                    )
        return {
            "profiles": profiles,
            "references": refs,
            "banks": discover_voice_banks(search_roots),
            "mood_buckets": list(CANONICAL_MOOD_BUCKETS),
            "cast": list_cast(job_id, **kwargs),
            "engines": engine_placement(cfg),
        }
    finally:
        conn.close()


def engine_placement(cfg: AppConfig) -> dict[str, Any]:
    """Where speech synthesis, VoiceDesign and LLM roles run, for the Voices tab."""
    from smartnarrator.tts.paths import DEFAULT_ENDPOINT
    from smartnarrator.tts.transfer import is_local_endpoint, use_upload

    def _llm_info(role: str) -> dict[str, Any]:
        rcfg = cfg.llm_for(role)
        eps = list(rcfg.endpoints)
        return {
            "model": rcfg.model_name,
            "endpoints": eps,
            "remote": any(not is_local_endpoint(u) for u in eps),
        }

    tts_endpoint = None
    if (cfg.tts.engine or "stub").casefold() != "stub":
        tts_endpoint = cfg.tts.endpoint or (None if cfg.tts.model_dir else DEFAULT_ENDPOINT)
    vd = cfg.voicedesign.endpoint
    return {
        "tts": {
            "engine": cfg.tts.engine,
            "endpoint": tts_endpoint,
            "remote": bool(tts_endpoint) and not is_local_endpoint(tts_endpoint),
            "upload": bool(tts_endpoint) and use_upload(tts_endpoint, cfg.tts.transfer),
        },
        "voicedesign": {
            "endpoint": vd,
            "remote": bool(vd) and not is_local_endpoint(vd),
        },
        "llm": {
            role: _llm_info(role)
            for role in ("default", "director", "casting", "normalize", "proof")
        },
    }


def _persist_voices_yaml(
    root: Path, job_id: str, conn: sqlite3.Connection
) -> Path:
    """Write locked voice profiles/assignments into the job review folder."""
    import yaml

    from smartnarrator.review.export_bundle import _export_voices

    review_dir = root / job_id / "review"
    review_dir.mkdir(parents=True, exist_ok=True)
    profiles, assignments = _export_voices(conn, job_id)
    profiles_path = review_dir / "voice_profiles.yaml"
    assigns_path = review_dir / "voice_assignments.yaml"
    profiles_path.write_text(
        yaml.safe_dump(profiles, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    assigns_path.write_text(
        yaml.safe_dump(assignments, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return review_dir


def _validate_reference_bank_updates(
    cfg: AppConfig,
    root: Path,
    raw_bank: dict[str, Any] | None,
    *,
    job_id: str,
) -> dict[str, str | None] | None:
    """
    Validate optional mood bank updates.

    Returns `{mood: resolved_posix_path_or_None}` (where `None` clears a mood slot).
    """
    if raw_bank is None:
        return None
    if not isinstance(raw_bank, dict):
        raise ProofError("reference_bank must be an object mapping mood -> wav path")
    allowed = set(CANONICAL_MOOD_BUCKETS)
    out: dict[str, str | None] = {}
    for k, v in raw_bank.items():
        mood = str(k).strip().casefold()
        if mood not in allowed:
            raise ProofError(
                f"unknown mood bucket {k!r}; expected one of {', '.join(CANONICAL_MOOD_BUCKETS)}"
            )
        if v is None or str(v).strip() == "":
            out[mood] = None
        else:
            p = _safe_ref_path(cfg, root, str(v).strip(), job_id=job_id)
            out[mood] = str(p).replace("\\", "/")
    return out


def set_character_voice(
    job_id: str,
    entity_key: str,
    *,
    reference_audio_path: str | None = None,
    reference_bank: dict[str, Any] | None = None,
    voice_profile_id: str | None = None,
    also_entity_keys: list[str] | None = None,
    profile_name: str | None = None,
    speed: float | None = None,
    pitch: float | None = None,
    emotion_baseline: str | None = None,
    engine_params: dict[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    Change a character's voice (and/or multi-mood `reference_bank`) and persist
    to the job DB + review YAML.

    Separate cast slots (e.g. `Jenny (narration)` vs `Jenny (dialogue)`) never
    overwrite each other: if an assigned `voice_profile` row is shared with
    another character, a dedicated profile row is forked automatically.
    """
    incoming_params = dict(engine_params) if engine_params is not None else None
    if incoming_params is not None and "reference_bank" in incoming_params and reference_bank is None:
        raw_embedded = incoming_params.pop("reference_bank")
        if isinstance(raw_embedded, dict):
            reference_bank = raw_embedded
    elif incoming_params is not None:
        incoming_params.pop("reference_bank", None)

    params_touch = any(
        v is not None
        for v in (
            speed,
            pitch,
            emotion_baseline,
            incoming_params,
            profile_name,
            reference_bank,
        )
    )
    if not reference_audio_path and not voice_profile_id and not params_touch:
        raise ProofError(
            "provide reference_audio_path, reference_bank, voice_profile_id, or voice parameters"
        )

    cfg, root, conn, logger = _open_job(job_id, **kwargs)
    try:
        keys = [entity_key] + list(also_entity_keys or [])
        # de-dupe, preserve order
        seen: set[str] = set()
        ordered: list[str] = []
        for k in keys:
            lk = k.casefold()
            if lk in seen:
                continue
            seen.add(lk)
            ordered.append(k)

        updated: list[dict[str, Any]] = []
        shared_ref: Path | None = None
        if reference_audio_path:
            shared_ref = _safe_ref_path(
                cfg, root, reference_audio_path, job_id=job_id
            )
        bank_updates = _validate_reference_bank_updates(
            cfg, root, reference_bank, job_id=job_id
        )

        target_chars = [_resolve_character(conn, job_id, k) for k in ordered]
        target_char_ids = {c["id"] for c in target_chars}

        for char in target_chars:
            assign = conn.execute(
                """
                SELECT * FROM voice_assignments
                WHERE job_id = ? AND character_id = ?
                """,
                (job_id, char["id"]),
            ).fetchone()

            if voice_profile_id and not reference_audio_path and not params_touch:
                profile = conn.execute(
                    "SELECT * FROM voice_profiles WHERE id = ?",
                    (voice_profile_id,),
                ).fetchone()
                if profile is None:
                    raise ProofError(f"voice profile not found: {voice_profile_id}")
                if assign is None:
                    conn.execute(
                        """
                        INSERT INTO voice_assignments (
                            id, job_id, character_id, voice_profile_id, is_user_locked
                        ) VALUES (?, ?, ?, ?, 1)
                        """,
                        (new_id(), job_id, char["id"], voice_profile_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE voice_assignments
                        SET voice_profile_id = ?, is_user_locked = 1
                        WHERE id = ?
                        """,
                        (voice_profile_id, assign["id"]),
                    )
                pid = voice_profile_id
            else:
                # Build initial bank if creating a brand-new profile
                new_bank = (
                    {m: p for m, p in bank_updates.items() if p}
                    if bank_updates
                    else {}
                )
                fallback_ref = (
                    str(shared_ref).replace("\\", "/")
                    if shared_ref is not None
                    else (new_bank.get("neutral") or next(iter(new_bank.values()), None))
                )
                if assign is None and fallback_ref is None and not voice_profile_id:
                    raise ProofError(
                        f"{char['entity_key']} has no voice yet — pick a reference clip"
                    )
                if assign is None:
                    pid = voice_profile_id or new_id()
                    if voice_profile_id:
                        exists = conn.execute(
                            "SELECT id FROM voice_profiles WHERE id = ?",
                            (pid,),
                        ).fetchone()
                        if exists is None:
                            raise ProofError(f"voice profile not found: {pid}")
                    else:
                        init_params = dict(incoming_params or {})
                        for dead in [k for k, v in list(init_params.items()) if v is None]:
                            init_params.pop(dead, None)
                        if new_bank:
                            init_params["reference_bank"] = new_bank
                        conn.execute(
                            """
                            INSERT INTO voice_profiles (
                                id, name, engine, reference_audio_path, speed, pitch,
                                emotion_baseline, engine_params, version, is_user_locked
                            ) VALUES (?, ?, 'indextts2', ?, ?, ?, ?, ?, 1, 1)
                            """,
                            (
                                pid,
                                profile_name or f"{char['entity_key']} voice",
                                fallback_ref,
                                float(speed if speed is not None else 1.0),
                                float(pitch if pitch is not None else 0.0),
                                emotion_baseline or "calm",
                                json.dumps(init_params, ensure_ascii=False),
                            ),
                        )
                    conn.execute(
                        """
                        INSERT INTO voice_assignments (
                            id, job_id, character_id, voice_profile_id, is_user_locked
                        ) VALUES (?, ?, ?, ?, 1)
                        """,
                        (new_id(), job_id, char["id"], pid),
                    )
                else:
                    source_pid = voice_profile_id or assign["voice_profile_id"]
                    row = conn.execute(
                        "SELECT * FROM voice_profiles WHERE id = ?",
                        (source_pid,),
                    ).fetchone()
                    if row is None:
                        raise ProofError(f"assigned profile missing: {source_pid}")

                    # Never mutate a voice_profile row shared with another cast slot
                    # (e.g. separate narration vs dialogue slots).
                    other_users = [
                        r["character_id"]
                        for r in conn.execute(
                            "SELECT character_id FROM voice_assignments WHERE voice_profile_id = ?",
                            (source_pid,),
                        ).fetchall()
                        if r["character_id"] not in target_char_ids
                    ]
                    fork_profile = bool(other_users) and voice_profile_id is None

                    name = (
                        profile_name
                        or (f"{char['canonical_name']} voice" if fork_profile else row["name"])
                    )
                    ref_str = (
                        str(shared_ref).replace("\\", "/")
                        if shared_ref is not None
                        else row["reference_audio_path"]
                    )
                    try:
                        existing_params = json.loads(row["engine_params"] or "{}")
                    except json.JSONDecodeError:
                        existing_params = {}
                    if not isinstance(existing_params, dict):
                        existing_params = {}

                    merged_params = dict(existing_params)
                    old_non_bank = {
                        k: v for k, v in existing_params.items() if k != "reference_bank"
                    }
                    if incoming_params is not None:
                        merged_params.update(incoming_params)
                        for dead in [
                            k
                            for k, v in list(merged_params.items())
                            if v is None and k != "reference_bank"
                        ]:
                            merged_params.pop(dead, None)

                    cur_bank = normalize_reference_bank(
                        existing_params.get("reference_bank")
                    )
                    if bank_updates is not None:
                        for mood, mpath in bank_updates.items():
                            if mpath is None:
                                cur_bank.pop(mood, None)
                            else:
                                cur_bank[mood] = mpath
                    if cur_bank:
                        merged_params["reference_bank"] = cur_bank
                    else:
                        merged_params.pop("reference_bank", None)

                    if ref_str is None and cur_bank:
                        ref_str = cur_bank.get("neutral") or next(iter(cur_bank.values()))

                    new_speed = float(speed if speed is not None else row["speed"] or 1.0)
                    new_pitch = float(pitch if pitch is not None else row["pitch"] or 0.0)
                    new_baseline = (
                        emotion_baseline
                        if emotion_baseline is not None
                        else (row["emotion_baseline"] or "calm")
                    )
                    new_non_bank = {
                        k: v for k, v in merged_params.items() if k != "reference_bank"
                    }
                    global_changed = (
                        (ref_str or "") != (row["reference_audio_path"] or "")
                        or abs(new_speed - float(row["speed"] or 1.0)) > 1e-6
                        or abs(new_pitch - float(row["pitch"] or 0.0)) > 1e-6
                        or new_baseline != (row["emotion_baseline"] or "calm")
                        or new_non_bank != old_non_bank
                        or row["engine"] == "stub"
                    )
                    # Keep version stable when only mood-specific clips in
                    # `reference_bank` changed so unaffected mood beats stay cached.
                    new_ver = (
                        int(row["version"] or 1) + 1
                        if global_changed
                        else int(row["version"] or 1)
                    )

                    if fork_profile:
                        pid = new_id()
                        conn.execute(
                            """
                            INSERT INTO voice_profiles (
                                id, name, engine, reference_audio_path, speed, pitch,
                                emotion_baseline, engine_params, version, is_user_locked
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                            """,
                            (
                                pid,
                                name,
                                "indextts2" if row["engine"] == "stub" else row["engine"],
                                ref_str,
                                new_speed,
                                new_pitch,
                                new_baseline,
                                json.dumps(merged_params, ensure_ascii=False),
                                new_ver,
                            ),
                        )
                    else:
                        pid = source_pid
                        conn.execute(
                            """
                            UPDATE voice_profiles SET
                              reference_audio_path = ?,
                              version = ?,
                              name = ?,
                              speed = ?,
                              pitch = ?,
                              emotion_baseline = ?,
                              engine_params = ?,
                              is_user_locked = 1,
                              engine = CASE WHEN engine = 'stub' THEN 'indextts2' ELSE engine END
                            WHERE id = ?
                            """,
                            (
                                ref_str,
                                new_ver,
                                name,
                                new_speed,
                                new_pitch,
                                new_baseline,
                                json.dumps(merged_params, ensure_ascii=False),
                                pid,
                            ),
                        )
                    conn.execute(
                        """
                        UPDATE voice_assignments
                        SET voice_profile_id = ?, is_user_locked = 1,
                            speed_override = NULL, pitch_override = NULL
                        WHERE id = ?
                        """,
                        (pid, assign["id"]),
                    )

            conn.execute(
                """
                UPDATE characters SET is_user_locked = 1
                WHERE id = ?
                """,
                (char["id"],),
            )
            # Clear proof_ok for this character's beats; leave audio until re-synth.
            conn.execute(
                """
                UPDATE audio_beats
                SET proof_ok = 0
                WHERE job_id = ? AND speaker_id = ?
                """,
                (job_id, char["id"]),
            )
            logger.emit(
                entity_type="character",
                entity_id=char["id"],
                to_status="voice_updated",
                detail={
                    "event": "set_character_voice",
                    "entity_key": char["entity_key"],
                    "voice_profile_id": pid,
                    "reference_audio_path": shared_ref and str(shared_ref).replace("\\", "/"),
                },
            )
            updated.append(
                {
                    "entity_key": char["entity_key"],
                    "voice_profile_id": pid,
                }
            )

        review_dir = _persist_voices_yaml(root, job_id, conn)
        conn.execute(
            """
            UPDATE pipeline_jobs
            SET status = 'awaiting_proof', updated_at = ?
            WHERE id = ? AND status IN ('proofed', 'mastering', 'completed')
            """,
            (utc_now(), job_id),
        )
        cast_kw = {
            k: v
            for k, v in {
                "config_path": kwargs.get("config_path"),
                "work_dir": kwargs.get("work_dir") or str(root),
            }.items()
            if v is not None
        }
        return {
            "job_id": job_id,
            "updated": updated,
            "review_dir": str(review_dir),
            "cast": list_cast(job_id, **cast_kw),
        }
    finally:
        conn.close()


def reference_wav_path(job_id: str, path_str: str, **kwargs: Any) -> Path:
    cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    try:
        return _safe_ref_path(cfg, root, path_str, job_id=job_id)
    finally:
        conn.close()


_DEFAULT_PREVIEW_TEXT = (
    "How do we test it? I ask quietly, thinking about what comes next."
)


def preview_voice_sample(
    job_id: str,
    *,
    reference_audio_path: str | None = None,
    reference_bank: dict[str, Any] | None = None,
    is_narrator: bool = False,
    speed: float = 1.0,
    pitch: float = 0.0,
    emotion_baseline: str = "calm",
    engine_params: dict[str, Any] | None = None,
    text: str | None = None,
    tenor_mood_tone: str = "neutral",
    delivery_notes: dict[str, Any] | None = None,
    synthesizer: Any = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    Synthesize a short sample with the given voice params (does not persist).

    Returns wav_path plus the IndexTTS controls and mood clip that were actually
    applied so the UI can show why a tweak did or did not change the sound.
    """
    from smartnarrator.audio.ffmpeg_util import find_ffmpeg, normalize_beat_wav
    from smartnarrator.audio.wavutil import is_digital_silence
    from smartnarrator.tts.base import SynthRequest, VoiceParams
    from smartnarrator.tts.emotion import build_emotion_controls

    cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    try:
        ref = (
            _safe_ref_path(cfg, root, reference_audio_path, job_id=job_id)
            if reference_audio_path
            else None
        )
        bank_updates = _validate_reference_bank_updates(
            cfg, root, reference_bank, job_id=job_id
        )
        valid_bank = (
            {m: p for m, p in bank_updates.items() if p}
            if bank_updates
            else {}
        )
        resolved = resolve_reference_clip(
            reference_audio_path=ref,
            reference_bank=valid_bank,
            tenor_mood_tone=tenor_mood_tone or "neutral",
            delivery_notes=dict(delivery_notes or {}),
            is_narrator=is_narrator,
            emotion_baseline=emotion_baseline or "calm",
        )
        if resolved.path is None:
            raise ProofError("choose a primary reference clip or mood clip first")

        sample = (text or "").strip() or _DEFAULT_PREVIEW_TEXT
        if len(sample) > 400:
            sample = sample[:400]

        params = dict(engine_params or {})
        params.pop("reference_bank", None)
        if "duration_factor" not in params and speed and float(speed) > 0:
            params["duration_factor"] = max(0.5, min(2.0, 1.0 / float(speed)))

        emo = build_emotion_controls(
            tenor_mood_tone=tenor_mood_tone or "neutral",
            delivery_notes=dict(delivery_notes or {}),
            emotion_baseline=emotion_baseline or "calm",
            engine_params=params,
            is_narrator=is_narrator,
            matched_mood_clip=resolved.matched_mood_clip,
        )
        if "duration_factor" not in emo and speed and float(speed) > 0:
            emo["duration_factor"] = max(0.5, min(2.0, 1.0 / float(speed)))

        preview_dir = root / job_id / "audio" / "previews"
        preview_dir.mkdir(parents=True, exist_ok=True)
        dest = preview_dir / f"preview_{new_id()}.wav"

        engine = synthesizer or get_synthesizer(cfg.tts)
        engine_name = getattr(engine, "engine_name", cfg.tts.engine)
        req = SynthRequest(
            text=sample,
            voice=VoiceParams(
                profile_id="preview",
                name="preview",
                engine=engine_name,
                version=0,
                speed=1.0,  # duration already in emo
                pitch=float(pitch),
                reference_audio_path=str(resolved.path),
                emotion_baseline=emotion_baseline or "calm",
                engine_params=emo,
                is_narrator=is_narrator,
            ),
            delivery_notes={},
            tenor_mood_tone="",
            sample_rate=cfg.tts.sample_rate,
        )
        engine.synthesize(req, dest)
        if not dest.is_file() or dest.stat().st_size < 64:
            raise ProofError("preview synthesis produced no audio")
        ffmpeg_bin = find_ffmpeg()
        if (
            engine_name != "stub"
            and cfg.mastering.normalize_beats
            and ffmpeg_bin
            and not is_digital_silence(dest)
        ):
            normalize_beat_wav(
                dest,
                dest,
                sample_rate=cfg.tts.sample_rate,
                target_lufs=cfg.mastering.target_lufs,
                true_peak_dbfs=cfg.mastering.true_peak_dbfs,
                lra=cfg.mastering.lra,
                trim_silence=cfg.mastering.trim_silence,
                silence_threshold_db=cfg.mastering.silence_threshold_db,
                normalize_loudness=True,
                ffmpeg_path=ffmpeg_bin,
            )
        notes: list[str] = []
        if abs(float(pitch or 0.0)) > 1e-6:
            notes.append(
                "pitch is not supported by IndexTTS — change the reference clip instead"
            )
        return {
            "wav_path": dest,
            "text": sample,
            "mood_bucket": resolved.bucket,
            "ref_source": resolved.source,
            "reference_audio_path": str(resolved.path).replace("\\", "/"),
            "applied": emo,
            "notes": notes,
        }
    finally:
        conn.close()


def resynth_character(
    job_id: str,
    entity_key: str,
    *,
    also_entity_keys: list[str] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Force re-synthesize all beats for one or more characters."""
    from smartnarrator.audio.synth import synth_job

    keys = [entity_key, *(also_entity_keys or [])]
    cfg_path = kwargs.get("config_path")
    work = kwargs.get("work_dir")
    summary = synth_job(
        job_id,
        config_path=cfg_path,
        work_dir=work,
        entity_keys=keys,
        force=True,
    )
    return {"job_id": job_id, "entity_keys": keys, **summary}


def list_beats(job_id: str, **kwargs: Any) -> dict[str, Any]:
    cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    try:
        job = repos.get_job(conn, job_id)
        source = (root / job_id / "source.txt").read_text(encoding="utf-8")
        beats = conn.execute(
            """
            SELECT * FROM audio_beats
            WHERE job_id = ?
            ORDER BY start_offset, beat_order
            """,
            (job_id,),
        ).fetchall()
        items = [_beat_dict(conn, job_id, b, source=source) for b in beats]
        need = [b for b in items if not b["empty"]]
        ok = sum(1 for b in need if b["proof_ok"])
        with_audio = sum(1 for b in need if b["has_audio"])
        return {
            "job_id": job_id,
            "title": job["title"],
            "status": job["status"],
            "beat_count": len(items),
            "proof_needed": len(need),
            "proof_ok_count": ok,
            "with_audio": with_audio,
            "ready_to_build_audio": bool(need) and ok == len(need),
            "beats": items,
        }
    finally:
        conn.close()


def get_beat(job_id: str, beat_id: str, **kwargs: Any) -> dict[str, Any]:
    cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    try:
        beat = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ? AND job_id = ?",
            (beat_id, job_id),
        ).fetchone()
        if beat is None:
            raise ProofError(f"beat not found: {beat_id}")
        source = (root / job_id / "source.txt").read_text(encoding="utf-8")
        return _beat_dict(conn, job_id, beat, source=source)
    finally:
        conn.close()


def wav_path_for_beat(job_id: str, beat_id: str, **kwargs: Any) -> Path:
    data = get_beat(job_id, beat_id, **kwargs)
    path = data.get("wav_path")
    if not path:
        raise ProofError(f"no audio for beat {beat_id}")
    p = Path(path)
    if not p.is_file():
        raise ProofError(f"audio missing on disk: {path}")
    return p


def patch_beat(
    job_id: str,
    beat_id: str,
    *,
    speaker_entity_key: str | None = None,
    tts_ready_text: str | None = None,
    tenor_mood_tone: str | None = None,
    delivery_notes: dict[str, Any] | None = None,
    acting: dict[str, Any] | None = None,
    pause_after_ms: int | None = None,
    clear_proof_ok: bool = True,
    **kwargs: Any,
) -> dict[str, Any]:
    cfg, root, conn, logger = _open_job(job_id, **kwargs)
    try:
        beat = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ? AND job_id = ?",
            (beat_id, job_id),
        ).fetchone()
        if beat is None:
            raise ProofError(f"beat not found: {beat_id}")

        updates: list[str] = []
        params: list[Any] = []

        if speaker_entity_key is not None:
            char = conn.execute(
                """
                SELECT id, entity_key FROM characters
                WHERE job_id = ? AND entity_key = ? AND merged_into_id IS NULL
                """,
                (job_id, speaker_entity_key.casefold()),
            ).fetchone()
            if char is None:
                # try exact
                char = conn.execute(
                    """
                    SELECT id, entity_key FROM characters
                    WHERE job_id = ? AND lower(entity_key) = lower(?) AND merged_into_id IS NULL
                    """,
                    (job_id, speaker_entity_key),
                ).fetchone()
            if char is None:
                raise ProofError(f"unknown speaker entity_key: {speaker_entity_key}")
            updates += ["speaker_id = ?", "speaker_label = ?"]
            params += [char["id"], char["entity_key"]]

        if tts_ready_text is not None:
            # Spoken text never begins or ends on whitespace or a quotation mark, however
            # the editor (or a stale browser tab) sends it.
            updates.append("tts_ready_text = ?")
            params.append(trim_edges(tts_ready_text))
        if tenor_mood_tone is not None:
            updates.append("tenor_mood_tone = ?")
            params.append(tenor_mood_tone)
        if delivery_notes is not None:
            updates.append("delivery_notes = ?")
            params.append(json.dumps(delivery_notes, ensure_ascii=False))
        if acting is not None:
            clean = acting_mod.normalize_acting(acting)
            updates.append("acting_json = ?")
            params.append(json.dumps(clean, ensure_ascii=False) if clean else "")
        if pause_after_ms is not None:
            updates.append("pause_after_ms = ?")
            params.append(int(pause_after_ms))
        if clear_proof_ok:
            updates.append("proof_ok = 0")

        if updates:
            params.append(beat_id)
            conn.execute(
                f"UPDATE audio_beats SET {', '.join(updates)} WHERE id = ?",
                params,
            )
            logger.emit(
                entity_type="beat",
                entity_id=beat_id,
                to_status=beat["status"],
                detail={"event": "proof_patch", "fields": updates},
            )

        source = (root / job_id / "source.txt").read_text(encoding="utf-8")
        refreshed = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ?", (beat_id,)
        ).fetchone()
        return _beat_dict(conn, job_id, refreshed, source=source)
    finally:
        conn.close()


def resynth_beat(
    job_id: str,
    beat_id: str,
    *,
    prerendered: Path | None = None,
    proof_ok: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    Re-render one beat. With `prerendered` (an engine output already made for the beat's
    current direction, e.g. an accepted voice-coach take) that file is used instead of
    calling the engine, and `proof_ok` marks the beat approved.
    """
    cfg, root, conn, logger = _open_job(job_id, **kwargs)
    try:
        beat = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ? AND job_id = ?",
            (beat_id, job_id),
        ).fetchone()
        if beat is None:
            raise ProofError(f"beat not found: {beat_id}")

        rewind_beats_for_resynth(conn, logger, [beat_id])
        beat = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ?", (beat_id,)
        ).fetchone()

        engine = get_synthesizer(cfg.tts)
        engine_name = getattr(engine, "engine_name", cfg.tts.engine)
        if prerendered is not None:
            engine = _Prerendered(engine, Path(prerendered))
        result = synthesize_beat(
            conn,
            logger,
            job_id=job_id,
            job_dir=root / job_id,
            beat=beat,
            synthesizer=engine,
            sample_rate=cfg.tts.sample_rate,
            engine=engine_name,
        )
        if result.get("status") == "skipped":
            raise ProofError(result.get("reason") or "synth skipped")

        conn.execute(
            "UPDATE audio_beats SET proof_ok = ? WHERE id = ?", (1 if proof_ok else 0, beat_id)
        )
        source = (root / job_id / "source.txt").read_text(encoding="utf-8")
        refreshed = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ?", (beat_id,)
        ).fetchone()
        out = _beat_dict(conn, job_id, refreshed, source=source)
        out["synth"] = result
        return out
    finally:
        conn.close()


class _Prerendered:
    """Engine stand-in that hands back a file rendered earlier for the same request."""

    def __init__(self, engine: Any, path: Path) -> None:
        self.engine_name = getattr(engine, "engine_name", "")
        self.performer = getattr(engine, "performer", None)
        self._path = path

    def synthesize(self, request: Any, dest: Path) -> Any:
        import shutil
        import wave

        from smartnarrator.tts.base import SynthResult

        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self._path, dest)
        with wave.open(str(dest), "rb") as wf:
            rate = wf.getframerate()
            ms = int(round(wf.getnframes() * 1000 / max(rate, 1)))
        return SynthResult(wav_path=dest, duration_ms=ms, sample_rate=rate)


def mark_proof_ok(
    job_id: str,
    beat_id: str,
    *,
    ok: bool = True,
    **kwargs: Any,
) -> dict[str, Any]:
    cfg, root, conn, logger = _open_job(job_id, **kwargs)
    try:
        beat = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ? AND job_id = ?",
            (beat_id, job_id),
        ).fetchone()
        if beat is None:
            raise ProofError(f"beat not found: {beat_id}")
        conn.execute(
            "UPDATE audio_beats SET proof_ok = ? WHERE id = ?",
            (1 if ok else 0, beat_id),
        )
        logger.emit(
            entity_type="beat",
            entity_id=beat_id,
            to_status=beat["status"],
            detail={"event": "proof_ok", "ok": ok},
        )
        source = (root / job_id / "source.txt").read_text(encoding="utf-8")
        refreshed = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ?", (beat_id,)
        ).fetchone()
        return _beat_dict(conn, job_id, refreshed, source=source)
    finally:
        conn.close()


def complete_proof(job_id: str, **kwargs: Any) -> dict[str, Any]:
    cfg, root, conn, logger = _open_job(job_id, **kwargs)
    try:
        pending = conn.execute(
            """
            SELECT id FROM audio_beats
            WHERE job_id = ?
              AND proof_ok = 0
              AND trim(coalesce(tts_ready_text, raw_text, '')) != ''
            """,
            (job_id,),
        ).fetchall()
        if pending:
            raise ProofError(
                f"proof incomplete: {len(pending)} beat(s) still need OK"
            )
        conn.execute(
            """
            UPDATE pipeline_jobs
            SET status = 'proofed', updated_at = ?
            WHERE id = ?
            """,
            (utc_now(), job_id),
        )
        logger.emit(
            entity_type="job",
            entity_id=job_id,
            to_status="proofed",
            detail={"event": "proof_complete"},
        )
        return {"job_id": job_id, "status": "proofed"}
    finally:
        conn.close()


def ensure_awaiting_proof(job_id: str, **kwargs: Any) -> dict[str, Any]:
    """If all beats are synthesized/mastered, move job to awaiting_proof."""
    cfg, root, conn, logger = _open_job(job_id, **kwargs)
    try:
        rows = conn.execute(
            "SELECT status FROM audio_beats WHERE job_id = ?", (job_id,)
        ).fetchall()
        if not rows:
            raise ProofError("no beats")
        ready = {"SYNTHESIZED", "MASTERED"}
        if not all(r["status"] in ready for r in rows):
            return {
                "job_id": job_id,
                "status": repos.get_job(conn, job_id)["status"],
                "ready": False,
            }
        job = repos.get_job(conn, job_id)
        if job["status"] not in {"proofed", "awaiting_proof", "mastering", "completed"}:
            conn.execute(
                """
                UPDATE pipeline_jobs
                SET status = 'awaiting_proof', updated_at = ?
                WHERE id = ?
                """,
                (utc_now(), job_id),
            )
            logger.emit(
                entity_type="job",
                entity_id=job_id,
                to_status="awaiting_proof",
                detail={"event": "ready_for_proof"},
            )
        return {
            "job_id": job_id,
            "status": "awaiting_proof",
            "ready": True,
        }
    finally:
        conn.close()


def _resolve_character(
    conn: sqlite3.Connection, job_id: str, entity_key: str
) -> sqlite3.Row:
    char = conn.execute(
        """
        SELECT id, entity_key FROM characters
        WHERE job_id = ? AND lower(entity_key) = lower(?) AND merged_into_id IS NULL
        """,
        (job_id, entity_key),
    ).fetchone()
    if char is None:
        raise ProofError(f"unknown speaker entity_key: {entity_key}")
    return char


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


def _map_tts_cursor_to_raw(raw: str, tts: str, at: int) -> int:
    """Map a cursor index in TTS text onto raw_text for source offsets."""
    if at <= 0 or at >= len(tts):
        raise ProofError("split cursor must be inside the beat text")
    if not raw:
        raise ProofError("cannot split an empty beat")
    if len(raw) == len(tts):
        return at
    if len(raw) <= 1:
        raise ProofError("beat text too short to split")
    mapped = round(at * len(raw) / len(tts))
    return max(1, min(len(raw) - 1, mapped))


def _invalidate_structure_edit(
    conn: sqlite3.Connection,
    logger: EventLogger,
    job_id: str,
    beat_ids: list[str],
) -> None:
    rewind_beats_for_resynth(conn, logger, beat_ids)
    for bid in beat_ids:
        conn.execute(
            """
            UPDATE audio_beats
            SET proof_ok = 0, is_user_locked = 1, last_error = NULL
            WHERE id = ?
            """,
            (bid,),
        )
    conn.execute(
        """
        UPDATE pipeline_jobs
        SET status = 'awaiting_proof', updated_at = ?
        WHERE id = ? AND status IN ('proofed', 'mastering', 'completed', 'synthesizing')
        """,
        (utc_now(), job_id),
    )


def trim_beats(job_id: str, *, dry_run: bool = False, **kwargs: Any) -> dict[str, Any]:
    """Trim whitespace and quotation marks from the edges of every beat in a project."""
    from smartnarrator.pipeline.trim import trim_job_beats

    _cfg, root, conn, logger = _open_job(job_id, **kwargs)
    try:
        source = (root / job_id / "source.txt").read_text(encoding="utf-8")
        return trim_job_beats(conn, logger, job_id, source, dry_run=dry_run)
    finally:
        conn.close()


def split_long_beats(
    job_id: str,
    *,
    max_words: int | None = None,
    dry_run: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    """Split every beat longer than about ``max_words`` words into sentence-grouped beats."""
    from smartnarrator.pipeline.split_long import split_long_job_beats
    from smartnarrator.textutil import MAX_BEAT_WORDS

    _cfg, _root, conn, logger = _open_job(job_id, **kwargs)
    try:
        return split_long_job_beats(
            conn, logger, job_id, max_words=max_words or MAX_BEAT_WORDS, dry_run=dry_run
        )
    finally:
        conn.close()


def split_beat(
    job_id: str,
    beat_id: str,
    at: int,
    *,
    right_beat_type: str | None = None,
    right_speaker_entity_key: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    Split a beat at a character index in its TTS/ready text.

    Left keeps [start, mid); right gets [mid, end). Both need re-synth.
    """
    cfg, root, conn, logger = _open_job(job_id, **kwargs)
    try:
        beat = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ? AND job_id = ?",
            (beat_id, job_id),
        ).fetchone()
        if beat is None:
            raise ProofError(f"beat not found: {beat_id}")

        source = (root / job_id / "source.txt").read_text(encoding="utf-8")
        raw = beat["raw_text"] or ""
        tts = (
            beat["tts_ready_text"]
            if beat["tts_ready_text"] is not None
            else raw
        )
        raw_at = _map_tts_cursor_to_raw(raw, tts, int(at))
        mid = int(beat["start_offset"]) + raw_at
        if mid <= int(beat["start_offset"]) or mid >= int(beat["end_offset"]):
            raise ProofError("split point must fall inside the beat span")

        left_raw = source[int(beat["start_offset"]) : mid]
        right_raw = source[mid : int(beat["end_offset"])]
        if not left_raw.strip() or not right_raw.strip():
            # Allow whitespace-only sides only if the other side has content —
            # still refuse pure empty.
            if not left_raw or not right_raw:
                raise ProofError("split would create an empty beat")

        # Neither half may begin or end on whitespace or a quotation mark.
        left_start, left_end = trim_span(source, int(beat["start_offset"]), mid)
        right_start, right_end = trim_span(source, mid, int(beat["end_offset"]))
        left_raw = source[left_start:left_end]
        right_raw = source[right_start:right_end]

        tts_at = int(at)
        left_tts = trim_edges(tts[:tts_at]) or tts[:tts_at]
        right_tts = trim_edges(tts[tts_at:]) or tts[tts_at:]

        right_type = right_beat_type or beat["beat_type"]
        if right_type not in _BEAT_TYPES:
            raise ProofError(f"invalid beat_type: {right_type}")

        right_speaker_id = beat["speaker_id"]
        right_label = beat["speaker_label"]
        if right_speaker_entity_key:
            char = _resolve_character(conn, job_id, right_speaker_entity_key)
            right_speaker_id = char["id"]
            right_label = char["entity_key"]

        right_id = new_id()
        conn.execute(
            """
            UPDATE audio_beats SET
              start_offset = ?,
              end_offset = ?,
              raw_text = ?,
              tts_ready_text = ?,
              proof_ok = 0,
              is_user_locked = 1
            WHERE id = ?
            """,
            (left_start, left_end, left_raw, left_tts, beat_id),
        )
        conn.execute(
            """
            INSERT INTO audio_beats (
                id, job_id, chapter_id, chunk_id, beat_order, beat_type,
                speaker_id, speaker_label, start_offset, end_offset, raw_text,
                tts_ready_text, tenor_mood_tone, delivery_notes, acting_json, pause_after_ms,
                status, content_hash, proof_ok, is_user_locked
            ) VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?, 0,
                ?, NULL, 0, 1
            )
            """,
            (
                right_id,
                job_id,
                beat["chapter_id"],
                beat["chunk_id"],
                int(beat["beat_order"]) + 1,
                right_type,
                right_speaker_id,
                right_label,
                right_start,
                right_end,
                right_raw,
                right_tts,
                beat["tenor_mood_tone"] or "",
                beat["delivery_notes"] or "{}",
                beat["acting_json"] or "",
                BeatStatus.APPROVED,
            ),
        )
        _renumber_chunk_beats(conn, beat["chunk_id"])
        _invalidate_structure_edit(conn, logger, job_id, [beat_id, right_id])
        # A half with nothing speakable left (only quotes/punctuation/whitespace) is deleted.
        halves = [
            conn.execute("SELECT * FROM audio_beats WHERE id = ?", (i,)).fetchone()
            for i in (beat_id, right_id)
        ]
        removed = purge_nonspeech_beats(conn, logger, halves)
        logger.emit(
            entity_type="beat",
            entity_id=beat_id,
            to_status=BeatStatus.APPROVED,
            detail={
                "event": "proof_split",
                "at": int(at),
                "mid_offset": mid,
                "right_id": right_id,
            },
        )

        left = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ?", (beat_id,)
        ).fetchone()
        right = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ?", (right_id,)
        ).fetchone()
        return {
            "left": _beat_dict(conn, job_id, left, source=source) if left else None,
            "right": _beat_dict(conn, job_id, right, source=source) if right else None,
            "removed_ids": removed,
        }
    finally:
        conn.close()


def merge_beats(
    job_id: str,
    beat_id: str,
    *,
    with_beat_id: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    Merge a beat with the next manuscript beat (or an explicit neighbor).

    Spans must be contiguous in source (whitespace-only gaps allowed).
    """
    cfg, root, conn, logger = _open_job(job_id, **kwargs)
    try:
        left = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ? AND job_id = ?",
            (beat_id, job_id),
        ).fetchone()
        if left is None:
            raise ProofError(f"beat not found: {beat_id}")

        if with_beat_id:
            right = conn.execute(
                "SELECT * FROM audio_beats WHERE id = ? AND job_id = ?",
                (with_beat_id, job_id),
            ).fetchone()
            if right is None:
                raise ProofError(f"beat not found: {with_beat_id}")
        else:
            right = conn.execute(
                """
                SELECT * FROM audio_beats
                WHERE job_id = ?
                  AND (
                    start_offset > ?
                    OR (start_offset = ? AND beat_order > ?)
                  )
                ORDER BY start_offset, beat_order
                LIMIT 1
                """,
                (
                    job_id,
                    left["start_offset"],
                    left["start_offset"],
                    left["beat_order"],
                ),
            ).fetchone()
            if right is None:
                raise ProofError("no following beat to merge with")

        # Normalize order so left is earlier in the manuscript.
        if int(right["start_offset"]) < int(left["start_offset"]) or (
            int(right["start_offset"]) == int(left["start_offset"])
            and int(right["beat_order"]) < int(left["beat_order"])
        ):
            left, right = right, left

        if left["id"] == right["id"]:
            raise ProofError("cannot merge a beat with itself")
        if left["chunk_id"] != right["chunk_id"]:
            raise ProofError("can only merge beats in the same chunk")

        source = (root / job_id / "source.txt").read_text(encoding="utf-8")
        gap = source[int(left["end_offset"]) : int(right["start_offset"])]
        # Whitespace and quotation marks between beats are not content.
        if is_speakable_text(gap):
            raise ProofError(
                "beats are not contiguous in the manuscript "
                f"(gap {left['end_offset']}:{right['start_offset']})"
            )

        start, end = trim_span(source, int(left["start_offset"]), int(right["end_offset"]))
        merged_raw = source[start:end]
        left_tts = (
            left["tts_ready_text"]
            if left["tts_ready_text"] is not None
            else (left["raw_text"] or "")
        )
        right_tts = (
            right["tts_ready_text"]
            if right["tts_ready_text"] is not None
            else (right["raw_text"] or "")
        )
        whitespace_gap = "".join(ch for ch in gap if ch.isspace())
        joiner = whitespace_gap or (" " if gap else "")
        merged_tts = trim_edges(left_tts + joiner + right_tts) or (left_tts + joiner + right_tts)
        pause = max(int(left["pause_after_ms"] or 0), int(right["pause_after_ms"] or 0))

        keep_id, drop_id = left["id"], right["id"]
        conn.execute(
            """
            UPDATE audio_beats SET
              start_offset = ?,
              end_offset = ?,
              raw_text = ?,
              tts_ready_text = ?,
              pause_after_ms = ?,
              proof_ok = 0,
              is_user_locked = 1
            WHERE id = ?
            """,
            (start, end, merged_raw, merged_tts, pause, keep_id),
        )
        conn.execute("DELETE FROM audio_beats WHERE id = ?", (drop_id,))
        _renumber_chunk_beats(conn, left["chunk_id"])
        _invalidate_structure_edit(conn, logger, job_id, [keep_id])
        logger.emit(
            entity_type="beat",
            entity_id=keep_id,
            to_status=BeatStatus.APPROVED,
            detail={
                "event": "proof_merge",
                "merged_away": drop_id,
                "start_offset": start,
                "end_offset": end,
            },
        )

        refreshed = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ?", (keep_id,)
        ).fetchone()
        return {
            "beat": _beat_dict(conn, job_id, refreshed, source=source),
            "removed_id": drop_id,
        }
    finally:
        conn.close()


def work_root(
    *, config_path: Path | str | None = None, work_dir: Path | str | None = None
) -> Path:
    if work_dir is not None:
        return Path(work_dir)
    return Path(load_config(config_path).paths.work_dir)


def _last_activity(job_dir: Path) -> float:
    stamps = []
    for name in ("pipeline.db", "pipeline.db-wal", "events.jsonl"):
        path = job_dir / name
        if not path.is_file():
            continue
        st = path.stat()
        # Merely opening a WAL database (even read-only) creates an empty -wal file.
        if name.endswith("-wal") and st.st_size == 0:
            continue
        stamps.append(st.st_mtime)
    return max(stamps, default=0.0)


_UNANALYZED_CHUNK_STATUSES = (
    "PENDING",
    "PASS1_RUNNING",
    "PASS1_DONE",
    "PASS2_RUNNING",
    "FAILED",
)


def _project_stage(
    job_status: str,
    chunk_total: int,
    analyzed: int,
    failed_chunks: int,
    beat_total: int,
    synthesized: int,
    proof_ok: int,
) -> str:
    """Short human label for where a project is in the pipeline."""
    if job_status == "completed":
        return "Mastered"
    if chunk_total == 0:
        return "Ingested"
    if failed_chunks:
        return f"Analysis: {failed_chunks} chunk(s) failed"
    if analyzed < chunk_total:
        return f"Analyzing ({analyzed}/{chunk_total})" if analyzed else "Needs analysis"
    if beat_total == 0:
        return "Needs analysis"
    if synthesized < beat_total:
        return f"Synthesizing ({synthesized}/{beat_total})" if synthesized else "Ready to cast & synth"
    if proof_ok < beat_total:
        return f"Proofing ({proof_ok}/{beat_total})"
    return "Ready to master"


def _project_summary(job_dir: Path) -> dict[str, Any] | None:
    """Read-only summary of one `work/<job_id>/pipeline.db` (never migrates)."""
    db_path = job_dir / "pipeline.db"
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        return None
    conn.row_factory = sqlite3.Row
    try:
        job = conn.execute(
            "SELECT id, title, status, created_at, updated_at FROM pipeline_jobs "
            "WHERE id = ?",
            (job_dir.name,),
        ).fetchone()
        if job is None:
            return None
        chapters = conn.execute(
            "SELECT COUNT(*) AS n FROM chapters WHERE job_id = ?", (job["id"],)
        ).fetchone()["n"]
        chunk_rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM chunks WHERE job_id = ? GROUP BY status",
            (job["id"],),
        ).fetchall()
        beats = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN status IN ('SYNTHESIZED', 'MASTERED') THEN 1 ELSE 0 END)
                       AS synthesized,
                   SUM(CASE WHEN proof_ok = 1 THEN 1 ELSE 0 END) AS proof_ok
            FROM audio_beats WHERE job_id = ?
            """,
            (job["id"],),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    chunks = {r["status"]: int(r["n"]) for r in chunk_rows}
    activity = _last_activity(job_dir)
    chunk_total = sum(chunks.values())
    analyzed = chunk_total - sum(chunks.get(k, 0) for k in _UNANALYZED_CHUNK_STATUSES)
    beat_total = int(beats["total"] or 0)
    synthesized = int(beats["synthesized"] or 0)
    proof_ok = int(beats["proof_ok"] or 0)
    failed_chunks = chunks.get("FAILED", 0)
    runs = read_runs(job_dir / RUNS_FILE, 1)
    last_run = runs[0] if runs else None
    return {
        "job_id": job["id"],
        "title": job["title"],
        "status": job["status"],
        "stage": _project_stage(
            job["status"], chunk_total, analyzed, failed_chunks, beat_total, synthesized, proof_ok
        ),
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "last_activity": activity,
        "chapter_count": int(chapters or 0),
        "chunk_count": chunk_total,
        "chunks_analyzed": analyzed,
        "chunks_failed": failed_chunks,
        "beat_count": beat_total,
        "beats_synthesized": synthesized,
        "beats_proof_ok": proof_ok,
        "last_run": last_run,
        "archived": _archived_at(job_dir) is not None,
        "archived_at": _archived_at(job_dir),
        "needs_attention": bool(
            failed_chunks or (last_run and last_run.get("status") == "failed")
        ),
    }


ARCHIVE_MARKER = "archived.json"


def _archived_at(job_dir: Path) -> str | None:
    marker = job_dir / ARCHIVE_MARKER
    if not marker.is_file():
        return None
    try:
        return str(json.loads(marker.read_text(encoding="utf-8")).get("archived_at") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def list_projects(
    *,
    config_path: Path | str | None = None,
    work_dir: Path | str | None = None,
    include_archived: bool = True,
) -> list[dict[str, Any]]:
    """All jobs under `work/<job_id>/pipeline.db`, most recently active first."""
    root = work_root(config_path=config_path, work_dir=work_dir)
    if not root.is_dir():
        return []
    projects = []
    for job_dir in root.iterdir():
        if not job_dir.is_dir() or not (job_dir / "pipeline.db").is_file():
            continue
        summary = _project_summary(job_dir)
        if summary is None or (summary["archived"] and not include_archived):
            continue
        projects.append(summary)
    projects.sort(key=lambda p: (p["last_activity"], p["updated_at"] or ""), reverse=True)
    return projects


def default_project_id(
    *, config_path: Path | str | None = None, work_dir: Path | str | None = None
) -> str | None:
    """Most recently active project that is not archived."""
    projects = list_projects(
        config_path=config_path, work_dir=work_dir, include_archived=False
    )
    return projects[0]["job_id"] if projects else None


def project_dir(
    job_id: str, *, config_path: Path | str | None = None, work_dir: Path | str | None = None
) -> Path:
    """`work/<job_id>` for an existing project; rejects anything that is not a plain job id."""
    job_id = (job_id or "").strip()
    if not job_id or Path(job_id).name != job_id or job_id.startswith((".", "_")):
        raise ProofError(f"invalid project id: {job_id or '(empty)'}")
    path = work_root(config_path=config_path, work_dir=work_dir) / job_id
    if not (path / "pipeline.db").is_file():
        raise ProofError(f"unknown project: {job_id}")
    return path


def rename_project(job_id: str, title: str, **kwargs: Any) -> dict[str, Any]:
    project_dir(job_id, **kwargs)
    return update_job_title(job_id, title, **kwargs)


def set_project_archived(job_id: str, archived: bool, **kwargs: Any) -> dict[str, Any]:
    """Archiving only hides a project from the default list; nothing is moved or deleted."""
    path = project_dir(job_id, **kwargs)
    marker = path / ARCHIVE_MARKER
    if archived:
        if not marker.is_file():
            marker.write_text(
                json.dumps({"archived_at": utc_now()}) + "\n", encoding="utf-8"
            )
    elif marker.is_file():
        marker.unlink()
    return {"job_id": job_id, "archived": archived, "archived_at": _archived_at(path)}


def project_disk_usage(job_id: str, **kwargs: Any) -> dict[str, Any]:
    path = project_dir(job_id, **kwargs)
    total = files = 0
    for dirpath, _dirs, names in os.walk(path):
        for name in names:
            try:
                total += (Path(dirpath) / name).stat().st_size
                files += 1
            except OSError:
                pass
    return {"job_id": job_id, "path": str(path.resolve()), "bytes": total, "files": files}


def _force_remove(func: Any, path: str, _exc: Any) -> None:
    # Windows refuses to delete read-only files; clear the flag and retry once.
    os.chmod(path, stat.S_IWRITE)
    func(path)


def delete_project(job_id: str, confirm: str, **kwargs: Any) -> dict[str, Any]:
    """Permanently remove `work/<job_id>/`; `confirm` must repeat the job id."""
    path = project_dir(job_id, **kwargs)
    if (confirm or "").strip() != job_id:
        raise ProofError("deletion not confirmed")
    usage = project_disk_usage(job_id, **kwargs)
    handler = {"onexc": _force_remove} if sys.version_info >= (3, 12) else {"onerror": _force_remove}
    try:
        shutil.rmtree(path, **handler)
    except OSError as exc:
        raise ProofError(
            f"could not delete {path} ({exc}); close anything using its files and retry"
        ) from exc
    return {"job_id": job_id, "deleted": True, "bytes": usage["bytes"], "files": usage["files"]}


def update_job_title(job_id: str, title: str, **kwargs: Any) -> dict[str, Any]:
    title = (title or "").strip()
    if not title:
        raise ProofError("title must not be empty")
    _cfg, _root, conn, logger = _open_job(job_id, **kwargs)
    try:
        conn.execute(
            "UPDATE pipeline_jobs SET title = ?, updated_at = ? WHERE id = ?",
            (title, utc_now(), job_id),
        )
        logger.emit(
            entity_type="job",
            entity_id=job_id,
            to_status=repos.get_job(conn, job_id)["status"],
            detail={"event": "title_updated", "title": title},
        )
        return {"job_id": job_id, "title": title}
    finally:
        conn.close()


def _speakable_beats(conn: sqlite3.Connection, job_id: str, source: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT * FROM audio_beats
        WHERE job_id = ?
        ORDER BY start_offset, beat_order
        """,
        (job_id,),
    ).fetchall()
    return [
        _beat_dict(conn, job_id, b, source=source)
        for b in rows
        if is_speakable_text(
            b["tts_ready_text"] if b["tts_ready_text"] is not None else b["raw_text"]
        )
    ]


def inspection_status(job_id: str, **kwargs: Any) -> dict[str, Any]:
    _cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    try:
        source = (root / job_id / "source.txt").read_text(encoding="utf-8")
        beats = _speakable_beats(conn, job_id, source)
        ok = sum(1 for b in beats if b["proof_ok"])
        with_audio = sum(1 for b in beats if b["has_audio"])
        return {
            "job_id": job_id,
            "speakable": len(beats),
            "proof_ok": ok,
            "with_audio": with_audio,
            "ready_to_build_audio": bool(beats) and ok == len(beats),
        }
    finally:
        conn.close()


def get_acting_script(job_id: str, **kwargs: Any) -> dict[str, Any]:
    from smartnarrator.proof.script import build_acting_script, script_filename

    _cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    try:
        job = repos.get_job(conn, job_id)
        source = (root / job_id / "source.txt").read_text(encoding="utf-8")
        beats = _speakable_beats(conn, job_id, source)
        title = job["title"] or "Untitled"
        text = build_acting_script(title=title, beats=beats)
        return {
            "job_id": job_id,
            "title": title,
            "text": text,
            "filename": script_filename(title),
            "beat_count": len(beats),
        }
    finally:
        conn.close()


def build_audio(job_id: str, **kwargs: Any) -> dict[str, Any]:
    """Force re-synth all beats after inspection (all speakable beats Mark OK)."""
    from smartnarrator.audio.synth import synth_job

    status = inspection_status(job_id, **kwargs)
    if not status["ready_to_build_audio"]:
        pending = status["speakable"] - status["proof_ok"]
        raise ProofError(
            f"inspect beats first: {pending} speakable beat(s) still need Mark OK "
            f"({status['proof_ok']}/{status['speakable']})"
        )
    cfg_path = kwargs.get("config_path")
    work = kwargs.get("work_dir")
    summary = synth_job(
        job_id,
        config_path=cfg_path,
        work_dir=work,
        force=True,
    )
    return {"job_id": job_id, **status, **summary}


def build_audiobook(
    job_id: str,
    *,
    keep_chapter_wavs: bool | None = None,
    target_lufs: float | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    Assemble beat audio into a book MP3 (final product) after two-pass loudnorm.

    Chapter WAV masters are kept when `keep_chapter_wavs` is True (or enabled in
    `config.mastering.keep_chapter_wavs`).
    """
    from smartnarrator.audio.ffmpeg_util import FfmpegError, encode_mp3, find_ffmpeg, require_ffmpeg
    from smartnarrator.audio.master import master_job

    if not find_ffmpeg():
        raise ProofError(
            "ffmpeg is required to build the MP3 audiobook "
            "(install ffmpeg or set SMARTNARRATOR_FFMPEG)"
        )
    require_ffmpeg()

    cfg_path = kwargs.get("config_path")
    work = kwargs.get("work_dir")
    summary = master_job(
        job_id,
        config_path=cfg_path,
        work_dir=work,
        force=True,
        skip_proof=True,
        build_book=False,
        encode_mp3_output=False,
        keep_chapter_wavs=True,  # keep during master_job so we encode below
        target_lufs=target_lufs,
    )
    if summary.get("skipped") and not summary.get("mastered") and not summary.get("cache_hits"):
        reasons = [c.get("reason") for c in summary.get("chapters") or [] if c.get("reason")]
        raise ProofError(
            "mastering failed — "
            + (", ".join(str(r) for r in reasons[:5]) or "no chapters mastered")
        )

    cfg, root, conn, logger = _open_job(job_id, **kwargs)
    try:
        effective_keep = (
            cfg.mastering.keep_chapter_wavs
            if keep_chapter_wavs is None
            else bool(keep_chapter_wavs)
        )
        job = repos.get_job(conn, job_id)
        job_dir = root / job_id
        masters_dir = job_dir / "masters"
        chapter_wavs: list[Path] = []
        for ch in repos.list_chapters(conn, job_id):
            row = conn.execute(
                """
                SELECT wav_path FROM chapter_masters
                WHERE chapter_id = ? AND status = 'MASTERED'
                """,
                (ch["id"],),
            ).fetchone()
            if row and Path(row["wav_path"]).is_file():
                chapter_wavs.append(Path(row["wav_path"]))
        if not chapter_wavs:
            raise ProofError("no mastered chapter audio to encode as MP3")

        title = job["title"] or "Audiobook"
        mp3_path = masters_dir / "book.mp3"
        try:
            encode_mp3(chapter_wavs, mp3_path, title=title, album=title)
        except FfmpegError as exc:
            raise ProofError(str(exc)) from exc

        removed: list[str] = []
        for extra in masters_dir.glob("*.concat.wav"):
            try:
                extra.unlink(missing_ok=True)
            except OSError:
                pass
        if not effective_keep:
            for wav in chapter_wavs:
                try:
                    wav.unlink(missing_ok=True)
                    removed.append(str(wav))
                except OSError:
                    pass
            for ch in repos.list_chapters(conn, job_id):
                conn.execute(
                    """
                    UPDATE chapter_masters
                    SET wav_path = ?
                    WHERE chapter_id = ?
                    """,
                    (str(mp3_path.resolve()), ch["id"]),
                )

        logger.emit(
            entity_type="job",
            entity_id=job_id,
            to_status="completed",
            detail={
                "event": "build_audiobook_mp3",
                "mp3_path": str(mp3_path),
                "keep_chapter_wavs": effective_keep,
            },
        )
        conn.execute(
            "UPDATE pipeline_jobs SET status = 'completed', updated_at = ? WHERE id = ?",
            (utc_now(), job_id),
        )
        return {
            "job_id": job_id,
            "mp3_path": str(mp3_path.resolve()),
            "title": title,
            "chapters_encoded": len(chapter_wavs),
            "keep_chapter_wavs": effective_keep,
            "removed_wavs": len(removed),
            "master": summary,
            "status": "completed",
        }
    finally:
        conn.close()


def export_project(job_id: str, **kwargs: Any) -> Path:
    from smartnarrator.proof.package import export_project_zip

    cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    conn.close()
    out = root / job_id / "exports" / f"{job_id}.smartnarrator.zip"
    return export_project_zip(job_id, root, out)


def import_project(zip_path: Path | str, **kwargs: Any) -> dict[str, Any]:
    from smartnarrator.proof.package import import_project_zip

    cfg = load_config(kwargs.get("config_path"))
    root = Path(kwargs["work_dir"]) if kwargs.get("work_dir") else Path(cfg.paths.work_dir)
    root.mkdir(parents=True, exist_ok=True)
    return import_project_zip(Path(zip_path), root)


def export_voices(job_id: str, **kwargs: Any) -> Path:
    from smartnarrator.proof.package import export_voices_package

    _cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    conn.close()
    cast = list_cast(job_id, **kwargs)
    out = root / job_id / "exports" / f"{job_id}_voices.zip"
    return export_voices_package(job_id, root, cast, out)


def import_voices(job_id: str, zip_path: Path | str, **kwargs: Any) -> dict[str, Any]:
    import shutil

    from smartnarrator.proof.package import load_voices_package

    _cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    conn.close()
    data = load_voices_package(Path(zip_path))
    extract = Path(data.pop("_extract_dir"))
    try:
        applied: list[str] = []
        unmatched: list[str] = []
        dest_dir = root / job_id / "voices_import"
        dest_dir.mkdir(parents=True, exist_ok=True)
        for entry in data.get("characters") or []:
            key = entry.get("entity_key")
            if not key:
                continue
            try:
                ref = None
                bundled = entry.get("bundled_ref")
                if bundled:
                    candidate = extract / bundled
                    if candidate.is_file():
                        dest = dest_dir / candidate.name
                        shutil.copy2(candidate, dest)
                        ref = str(dest.resolve())
                if ref is None and entry.get("reference_audio_path"):
                    p = Path(entry["reference_audio_path"])
                    if p.is_file():
                        ref = str(p.resolve())

                imported_bank: dict[str, str] = {}
                bundled_bank = entry.get("bundled_bank")
                if isinstance(bundled_bank, dict):
                    for mood, rel_file in bundled_bank.items():
                        if not rel_file:
                            continue
                        candidate = extract / str(rel_file)
                        if candidate.is_file():
                            dest = dest_dir / candidate.name
                            shutil.copy2(candidate, dest)
                            imported_bank[str(mood)] = str(dest.resolve())
                raw_bank = entry.get("reference_bank")
                if isinstance(raw_bank, dict):
                    for mood, pstr in raw_bank.items():
                        if str(mood) in imported_bank or not pstr:
                            continue
                        p = Path(str(pstr))
                        if p.is_file():
                            imported_bank[str(mood)] = str(p.resolve())

                entry_params = dict(entry.get("engine_params") or {})
                entry_params.pop("reference_bank", None)

                set_character_voice(
                    job_id,
                    key,
                    reference_audio_path=ref,
                    reference_bank=imported_bank or None,
                    profile_name=entry.get("profile_name"),
                    speed=entry.get("speed"),
                    pitch=entry.get("pitch"),
                    emotion_baseline=entry.get("emotion_baseline"),
                    engine_params=entry_params,
                    **kwargs,
                )
                applied.append(key)
            except ProofError:
                unmatched.append(key)
        return {
            "job_id": job_id,
            "applied": applied,
            "unmatched": unmatched,
        }
    finally:
        shutil.rmtree(extract, ignore_errors=True)
