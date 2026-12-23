"""
Voice commands for the acting coach.

Two modes, both starting from a recording the operator makes in Proof Studio:

* Talk to the director: the recording is an instruction ("angrier, and hit 'me' harder").
  Whisper transcribes it and the coach revises the beat's current direction to match.
* Simulation: the recording is the line itself, read the way it should sound. Its pitch,
  loudness, timing and pauses are measured, the coach writes direction that reproduces that
  reading, and two takes are rendered in the character's voice: "acted" (Qwen3-TTS performing
  the derived direction) and "yours" (the recording itself converted to the character's voice).
  Accepting a take makes it the beat's render, approved, and stores the direction that goes
  with it (for "yours", the recording is kept and named by `acting.source`).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import wave
from pathlib import Path
from typing import Any

from smartnarrator import acting as acting_mod
from smartnarrator.audio.synth import render_beat_take
from smartnarrator.proof import acting_director
from smartnarrator.proof.service import ProofError, _open_job, patch_beat, resynth_beat
from smartnarrator.tts.factory import get_synthesizer

TAKES_DIR = "takes"
TAKE_NAMES = ("acted", "yours")
MAX_RECORDING_S = 30.0
PAUSE_CUE_MS = 250


def _decode_wav(audio_b64: str) -> bytes:
    try:
        audio = base64.b64decode(audio_b64 or "", validate=True)
    except ValueError as exc:
        raise ProofError("recording is not valid base64") from exc
    try:
        with wave.open(io.BytesIO(audio), "rb") as wf:
            seconds = wf.getnframes() / max(wf.getframerate(), 1)
    except (wave.Error, EOFError) as exc:
        raise ProofError("recording must be a PCM WAV file") from exc
    if seconds < 0.3:
        raise ProofError("recording is empty")
    if seconds > MAX_RECORDING_S:
        raise ProofError(f"recording is longer than {MAX_RECORDING_S:.0f} s")
    return audio


def _performer(cfg: Any) -> tuple[Any, Any]:
    engine = get_synthesizer(cfg.tts)
    performer = getattr(engine, "performer", None)
    if performer is None:
        raise ProofError("voice coaching needs acting on (tts.acting: true) with the IndexTTS engine")
    return engine, performer


def _takes_dir(job_dir: Path, beat_id: str) -> Path:
    return job_dir / TAKES_DIR / beat_id


def reading_cues(analysis: dict[str, Any]) -> dict[str, Any]:
    """Turn /analyze measurements into the compact facts the coach writes direction from."""
    words = analysis.get("words") or []
    cues: list[str] = []
    compact: list[dict[str, Any]] = []
    for i, w in enumerate(words):
        word = str(w.get("word") or "")
        loud = w.get("energy_db")
        mean = w.get("pitch_st")
        top = w.get("pitch_peak_st")
        length = w.get("length")
        peak_at = w.get("peak_at")
        pause = int(w.get("pause_after_ms") or 0)
        if len(word) < 3:
            length = None  # timing of very short words is mostly alignment noise
        if pause < PAUSE_CUE_MS:
            pause = 0  # gaps this short are ordinary articulation, not a pause the actor should play
        compact.append(
            {"word": word, "pitch": mean, "loud": loud, "length": length, "pause_after_ms": pause, "peak": peak_at}
        )
        parts: list[str] = []
        if loud is not None:
            if loud >= 6:
                parts.append("much louder")
            elif loud >= 3:
                parts.append("louder")
            elif loud <= -8:
                parts.append("very quiet")
            elif loud <= -5:
                parts.append("quieter")
        if top is not None and top >= 5:
            parts.append("pitch peaks high")
        elif top is not None and top >= 3:
            parts.append("pitch lifts")
        if mean is not None and mean <= -4:
            parts.append("pitched low")
        if length is not None and length >= 1.4:
            parts.append("drawn out")
        elif length is not None and length <= 0.65 and len(word) >= 4:
            parts.append("clipped")
        stressed = (loud or 0) >= 3 or (top or 0) >= 3
        if stressed and peak_at is not None and peak_at <= 0.3 and len(word) >= 6:
            parts.append("hit on the first syllable")
        if parts:
            cues.append(f"'{word}': {', '.join(parts)}")
        if pause and i + 1 < len(words):
            cues.append(f"pause {pause} ms after '{word}'")

    tail = [w.get("energy_db") for w in words[-2:] if w.get("energy_db") is not None]
    if len(words) >= 4 and tail and max(tail) <= -6:
        cues.append(f"the last words fade ({max(tail):.0f} dB)")
    slope = (analysis.get("ending") or {}).get("slope_st")
    if slope is not None:
        if slope <= -4:
            cues.append(f"ending falls {abs(slope):.0f} semitones")
        elif slope >= 3:
            cues.append(f"ending rises {slope:.0f} semitones")
        else:
            cues.append("ending stays level")
    rate = analysis.get("rate_wps")
    if rate is not None and rate < 2.2:
        cues.append(f"slow, deliberate pace ({rate} words/s)")
    elif rate is not None and rate > 3.6:
        cues.append(f"quick pace ({rate} words/s)")
    spread = analysis.get("range_st")
    if spread is not None and spread < 4:
        cues.append("flat, narrow pitch range")
    elif spread is not None and spread > 10:
        cues.append("wide, animated pitch range")
    return {
        "cues": cues,
        "words": compact,
        "pace": rate,
        "range": spread,
        "ending": {"slope": slope},
    }


def talk_to_director(job_id: str, beat_id: str, audio_b64: str, **kwargs: Any) -> dict[str, Any]:
    """Mode 1: a spoken instruction about the beat -> revised direction (not saved)."""
    audio = _decode_wav(audio_b64)
    cfg, _root, conn, _logger = _open_job(job_id, **kwargs)
    conn.close()
    _engine, performer = _performer(cfg)
    transcript = performer.transcribe(audio)
    if not transcript:
        raise ProofError("no speech heard in the recording")
    result = acting_director.direct_beat(job_id, beat_id, transcript, revise=True, **kwargs)
    return {**result, "transcript": transcript}


def simulate(job_id: str, beat_id: str, audio_b64: str, **kwargs: Any) -> dict[str, Any]:
    """Mode 2: the operator's own read of the line -> derived direction plus two candidate takes."""
    audio = _decode_wav(audio_b64)
    cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    job_dir = root / job_id
    try:
        beat = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ? AND job_id = ?", (beat_id, job_id)
        ).fetchone()
        if beat is None:
            raise ProofError(f"beat not found: {beat_id}")
        text = acting_director._speak_text(beat)
        if len(text) > acting_mod.MAX_ACTED_CHARS:
            raise ProofError("this line is too long to act")
        engine, performer = _performer(cfg)

        sha = hashlib.sha256(audio).hexdigest()
        rec = acting_mod.recording_path(job_dir, sha)
        rec.parent.mkdir(parents=True, exist_ok=True)
        if not rec.is_file():
            rec.write_bytes(audio)

        try:
            analysis = performer.analyze(audio, text)
        except Exception as exc:  # noqa: BLE001
            raise ProofError(f"could not analyze the recording: {exc}") from exc
        cues = reading_cues(analysis)
        coach = acting_director.direct_beat(job_id, beat_id, imitation=cues, **kwargs)
        current = coach["current"]
        take = int(current.get("take") or 0)
        acted = {**coach["proposal"], **({"take": take} if take else {})}
        yours = {**coach["proposal"], "source": sha}

        out_dir = _takes_dir(job_dir, beat_id)
        engine_name = getattr(engine, "engine_name", cfg.tts.engine)
        takes: dict[str, Any] = {}
        for name, acting in (("acted", acted), ("yours", yours)):
            try:
                rendered = render_beat_take(
                    conn,
                    job_id=job_id,
                    job_dir=job_dir,
                    beat=beat,
                    acting=acting,
                    synthesizer=engine,
                    dest=out_dir / f"{name}.wav",
                    sample_rate=cfg.tts.sample_rate,
                    engine=engine_name,
                    mastering=cfg.mastering,
                )
            except Exception as exc:  # noqa: BLE001
                takes[name] = {"error": str(exc)[:300]}
                continue
            takes[name] = {"acting": acting, "duration_ms": rendered["duration_ms"]}
        if not any("acting" in t for t in takes.values()):
            raise ProofError("; ".join(f"{n}: {t['error']}" for n, t in takes.items()))
        meta = {"text": text, "recording": sha, "takes": takes, "cues": cues["cues"]}
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "takes.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return {
            "beat_id": beat_id,
            "text": text,
            "reading": coach["reading"],
            "proposal": coach["proposal"],
            "dropped_marks": coach["dropped_marks"],
            "cues": cues["cues"],
            "recording": sha,
            "takes": takes,
        }
    finally:
        conn.close()


def take_wav(job_id: str, beat_id: str, name: str, **kwargs: Any) -> Path:
    if name not in TAKE_NAMES and name != "recording":
        raise ProofError(f"unknown take: {name}")
    _cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    conn.close()
    out_dir = _takes_dir(root / job_id, beat_id)
    if name == "recording":
        meta = _read_meta(out_dir)
        path = acting_mod.recording_path(root / job_id, meta["recording"])
    else:
        path = out_dir / f"{name}.wav"
    if not path.is_file():
        raise ProofError(f"no {name} take for this beat")
    return path


def _read_meta(out_dir: Path) -> dict[str, Any]:
    try:
        return json.loads((out_dir / "takes.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProofError("no simulated takes for this beat; record one first") from exc


def accept_take(job_id: str, beat_id: str, name: str, **kwargs: Any) -> dict[str, Any]:
    """Make a candidate take the beat's approved render, with the direction that produced it."""
    if name not in TAKE_NAMES:
        raise ProofError(f"unknown take: {name}")
    _cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    conn.close()
    out_dir = _takes_dir(root / job_id, beat_id)
    meta = _read_meta(out_dir)
    take = (meta.get("takes") or {}).get(name) or {}
    raw = out_dir / f"{name}.raw.wav"
    if "acting" not in take or not raw.is_file():
        raise ProofError(f"the {name} take was not rendered")
    acting = {**take["acting"], "coached": True}
    patch_beat(job_id, beat_id, acting=acting, clear_proof_ok=False, **kwargs)
    return resynth_beat(job_id, beat_id, prerendered=raw, proof_ok=True, **kwargs)
