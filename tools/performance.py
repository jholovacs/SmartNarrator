"""
Performance pipeline for the IndexTTS server: acted audio -> character voice -> stress edits.

Runs inside vendor/index-tts's venv (torch, torchaudio, praat-parselmouth, soundfile). Imports
nothing from smartnarrator so the GPU stack stays isolated.

    perform(tts, source_wav, voice_wav, text, edits) -> wav bytes (22.05 kHz mono PCM16)

1. The source is a line acted by an instruction-following model (Qwen3-TTS) that does not have
   the character's voice. Its pitch register is moved to the character's, then IndexTTS's own
   speech-to-mel stage re-renders it in the character's timbre (zero-shot voice conversion).
2. The source's pitch contour is re-applied on top (conversion flattens intonation).
3. `edits` reshape loudness, pitch and length on exact words or syllables, located with a
   forced aligner (torchaudio MMS_FA), for stress the acting model did not deliver.
"""

from __future__ import annotations

import io
import os
import re
import threading
from typing import Any

import numpy as np

_ALIGN_LOCK = threading.Lock()
_ALIGNER: dict[str, Any] = {}
_TARGET_CACHE: dict[str, tuple[Any, Any, Any, float]] = {}

PITCH_FLOOR, PITCH_CEIL = 75, 600
EDGE_PAD_S = 0.03


# ── text helpers ─────────────────────────────────────────────────────────────


def norm_words(text: str) -> list[str]:
    """Lowercase letter-words with apostrophes dropped ("doesn't" -> "doesnt")."""
    text = (text or "").replace("\u2019", "'").replace("\u2018", "'").lower()
    return [w.replace("'", "") for w in re.findall(r"[a-z']+", text) if w.replace("'", "")]


# ── audio io ─────────────────────────────────────────────────────────────────


def _read_mono(data: bytes) -> tuple[np.ndarray, int]:
    import soundfile as sf

    wav, sr = sf.read(io.BytesIO(data), dtype="float32")
    if wav.ndim > 1:
        wav = wav.mean(axis=1)
    return wav, int(sr)


def _write_wav(wav: np.ndarray, sr: int) -> bytes:
    import soundfile as sf

    buf = io.BytesIO()
    sf.write(buf, wav, sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _pitch(snd: Any) -> Any:
    from parselmouth.praat import call

    return call(snd, "To Pitch", 0.01, PITCH_FLOOR, PITCH_CEIL)


def median_f0(wav: np.ndarray, sr: int) -> float | None:
    import parselmouth

    f0 = _pitch(parselmouth.Sound(wav.astype(np.float64), sampling_frequency=sr)).selected_array["frequency"]
    voiced = f0[f0 > 0]
    return float(np.median(voiced)) if voiced.size >= 5 else None


# ── pitch moves ──────────────────────────────────────────────────────────────


def shift_register(wav: np.ndarray, sr: int, target_median: float) -> np.ndarray:
    """Move the whole pitch register to `target_median` Hz, keeping the contour's shape."""
    import parselmouth
    from parselmouth.praat import call

    own = median_f0(wav, sr)
    if own is None or not target_median:
        return wav
    snd = parselmouth.Sound(wav.astype(np.float64), sampling_frequency=sr)
    manip = call(snd, "To Manipulation", 0.01, PITCH_FLOOR, PITCH_CEIL)
    tier = call(manip, "Extract pitch tier")
    call(tier, "Multiply frequencies", snd.xmin, snd.xmax, target_median / own)
    call([manip, tier], "Replace pitch tier")
    out = call(manip, "Get resynthesis (overlap-add)")
    return np.asarray(out.values[0], dtype=np.float32)


def impose_contour(converted: np.ndarray, source: np.ndarray, sr: int) -> np.ndarray:
    """Re-apply the source's intonation (relative pitch) on the converted voice."""
    import parselmouth
    from parselmouth.praat import call

    vc = parselmouth.Sound(converted.astype(np.float64), sampling_frequency=sr)
    src = parselmouth.Sound(source.astype(np.float64), sampling_frequency=sr)
    p_vc, p_src = _pitch(vc), _pitch(src)
    vc_f0, src_f0 = p_vc.selected_array["frequency"], p_src.selected_array["frequency"]
    if (vc_f0 > 0).sum() < 5 or (src_f0 > 0).sum() < 5:
        return converted
    shift = np.median(np.log(vc_f0[vc_f0 > 0])) - np.median(np.log(src_f0[src_f0 > 0]))
    scale = vc.duration / src.duration
    manip = call(vc, "To Manipulation", 0.01, PITCH_FLOOR, PITCH_CEIL)
    tier = call("Create PitchTier", "f0", 0, vc.duration)
    for t, f in zip(p_src.xs(), src_f0):
        if f > 0:
            call(tier, "Add point", float(t * scale), float(np.exp(np.log(f) + shift)))
    call([manip, tier], "Replace pitch tier")
    out = call(manip, "Get resynthesis (overlap-add)")
    return np.asarray(out.values[0], dtype=np.float32)


# ── voice conversion (IndexTTS 2.x speech-to-mel stage) ──────────────────────


def _load(tts: Any, wav: np.ndarray, sr: int, max_s: float) -> tuple[Any, Any]:
    import torch
    import torchaudio

    audio = torch.tensor(wav[: int(sr * max_s)], dtype=torch.float32).unsqueeze(0)
    return (
        torchaudio.transforms.Resample(sr, 22050)(audio),
        torchaudio.transforms.Resample(sr, 16000)(audio),
    )


def _w2v(tts: Any, a16: Any) -> Any:
    inp = tts.extract_features(a16, sampling_rate=16000, return_tensors="pt")
    return tts.get_emb(inp["input_features"].to(tts.device), inp["attention_mask"].to(tts.device))


def _prepare_voice(tts: Any, voice_wav: bytes) -> tuple[Any, Any, Any, float]:
    """(ref_mel, style, prompt_condition, median_f0) for the target voice; cached by content."""
    import hashlib

    import torch
    import torchaudio

    key = hashlib.sha256(voice_wav).hexdigest()
    if key in _TARGET_CACHE:
        return _TARGET_CACHE[key]
    wav, sr = _read_mono(voice_wav)
    a22, a16 = _load(tts, wav, sr, 15)
    with torch.no_grad():
        emb = _w2v(tts, a16)
        ref_mel = tts.mel_fn(a22.to(tts.device).float())
        lens = torch.LongTensor([ref_mel.size(2)]).to(tts.device)
        prompt = tts.s2mel.models["length_regulator"](emb, ylens=lens, n_quantizers=3, f0=None)[0]
        feat = torchaudio.compliance.kaldi.fbank(
            a16.to(tts.device), num_mel_bins=80, dither=0, sample_frequency=16000
        )
        style = tts.campplus_model((feat - feat.mean(dim=0, keepdim=True)).unsqueeze(0))
    prepared = (ref_mel, style, prompt, median_f0(wav, sr) or 0.0)
    if len(_TARGET_CACHE) > 24:
        _TARGET_CACHE.pop(next(iter(_TARGET_CACHE)))
    _TARGET_CACHE[key] = prepared
    return prepared


def convert_voice(
    tts: Any, source: np.ndarray, sr: int, voice: tuple[Any, Any, Any, float],
    *, steps: int = 25, cfg_rate: float = 0.7,
) -> np.ndarray:
    import torch

    ref_mel, style, prompt, _ = voice
    a22, a16 = _load(tts, source, sr, 25)
    with torch.no_grad():
        n_frames = tts.mel_fn(a22.to(tts.device).float()).size(2)
        emb = _w2v(tts, a16)
        feat = tts.semantic_codec.decode(tts.get_scode(emb))  # quantized: cleanest timbre lock
        cond = tts.s2mel.models["length_regulator"](
            feat, ylens=torch.LongTensor([n_frames]).to(tts.device), n_quantizers=3, f0=None
        )[0]
        cat = torch.cat([prompt, cond], dim=1)
        mel = tts.s2mel.models["cfm"].inference(
            cat, torch.LongTensor([cat.size(1)]).to(tts.device), ref_mel, style, None, steps,
            inference_cfg_rate=cfg_rate,
        )[:, :, ref_mel.size(-1):]
        out = tts.bigvgan(mel.float()).squeeze().float().cpu().numpy()
    return out.astype(np.float32)


# ── forced alignment + stress edits ──────────────────────────────────────────


def _aligner() -> tuple[Any, Any, Any]:
    with _ALIGN_LOCK:
        if not _ALIGNER:
            import torchaudio

            bundle = torchaudio.pipelines.MMS_FA
            _ALIGNER.update(
                bundle=bundle,
                model=bundle.get_model(with_star=False),
                dictionary=bundle.get_dict(star=None),
            )
        return _ALIGNER["bundle"], _ALIGNER["model"], _ALIGNER["dictionary"]


def align_chars(wav: np.ndarray, sr: int, text: str) -> tuple[list[tuple[float, float]], list[tuple[str, int, int]]]:
    """Per-letter (start_s, end_s) and per-word (word, first_letter, end_letter) for `text`."""
    import torch
    import torchaudio

    bundle, model, dictionary = _aligner()
    words = norm_words(text)
    if not words:
        raise ValueError("nothing to align")
    x = torch.tensor(wav, dtype=torch.float32).unsqueeze(0)
    if sr != bundle.sample_rate:
        x = torchaudio.functional.resample(x, sr, bundle.sample_rate)
    with torch.inference_mode():
        emission, _ = model(x)
    tokens = [dictionary[c] for w in words for c in w if c in dictionary]
    letters = [c for w in words for c in w if c in dictionary]
    aligned, scores = torchaudio.functional.forced_align(
        emission, torch.tensor([tokens], dtype=torch.int32), blank=0
    )
    spans = torchaudio.functional.merge_tokens(aligned[0], scores[0].exp())
    ratio = x.size(1) / emission.size(1) / bundle.sample_rate
    times = [(s.start * ratio, s.end * ratio) for s in spans]
    bounds, i = [], 0
    for w in words:
        n = sum(1 for c in w if c in dictionary)
        bounds.append((w, i, i + n))
        i += n
    if len(times) != len(letters):
        raise ValueError("alignment did not cover every letter")
    return times, bounds


def locate_span(
    times: list[tuple[float, float]], bounds: list[tuple[str, int, int]],
    span: str, occurrence: int = 0, part: str | None = None,
) -> tuple[float, float]:
    """Start/end seconds of a phrase, or of the leading letters `part` of its first word."""
    words = norm_words(span)
    names = [b[0] for b in bounds]
    hits = [i for i in range(len(names)) if names[i : i + len(words)] == words]
    if not hits:
        raise KeyError(span)
    i = hits[min(occurrence, len(hits) - 1)]
    first, last = bounds[i], bounds[i + len(words) - 1]
    a, b = first[1], last[2]
    if part:
        n = len(norm_words(part)[0]) if norm_words(part) else 0
        if n:
            b = min(first[1] + n, first[2])
            return times[a][0], times[b - 1][1]
    return times[a][0], times[b - 1][1]


def insert_pauses(
    wav: np.ndarray, sr: int, text: str, pauses: list[dict[str, Any]]
) -> tuple[np.ndarray, int, list[str]]:
    """
    Widen the silence after given words to at least `ms` (pauses [{after_word, ms}], word index
    into norm_words(text)). Silence goes in at the quietest 10 ms of the existing gap, with short
    fades so the cut cannot click. Returns (audio, pauses applied, warnings).
    """
    if not pauses:
        return wav, 0, []
    try:
        times, bounds = align_chars(wav, sr, text)
    except Exception as exc:  # noqa: BLE001 - keep the take, just without the pauses
        return wav, 0, [f"pauses skipped, could not align the line: {exc}"]
    hop = max(1, int(sr * 0.01))
    fade = max(1, int(sr * 0.008))
    cuts: list[tuple[int, int]] = []
    warnings: list[str] = []
    for p in pauses:
        k = int(p.get("after_word", -1))
        if not 0 <= k < len(bounds) - 1:
            warnings.append(f"pause after word {k} is outside the line")
            continue
        end = times[bounds[k][2] - 1][1]
        nxt = times[bounds[k + 1][1]][0]
        need = int(p.get("ms", 0)) / 1000 - max(0.0, nxt - end)
        if need <= 0:
            continue
        a, b = int(end * sr), max(int(end * sr) + 1, int(nxt * sr))
        if b - a > hop:
            frames = [(i, float(np.mean(wav[i : i + hop] ** 2))) for i in range(a, b - hop + 1, max(1, hop // 2))]
            at = min(frames, key=lambda f: f[1])[0] + hop // 2
        else:
            at = (a + b) // 2
        cuts.append((min(max(at, fade), len(wav) - fade), round(need * sr)))
    if not cuts:
        return wav, 0, warnings
    out = wav.copy()
    for at, n in sorted(cuts, reverse=True):
        out[at - fade : at] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
        out[at : at + fade] *= np.linspace(0.0, 1.0, fade, dtype=np.float32)
        out = np.concatenate([out[:at], np.zeros(n, dtype=np.float32), out[at:]])
    return out, len(cuts), warnings


def insert_pauses_wav(audio: bytes, text: str, pauses: list[dict[str, Any]]) -> tuple[bytes, int, list[str]]:
    """`insert_pauses` on WAV bytes (the /tts route); returns the input untouched when none apply."""
    wav, sr = _read_mono(audio)
    out, applied, warnings = insert_pauses(wav, sr, text, pauses)
    return (_write_wav(out, sr) if applied else audio), applied, warnings


def _envelope(t: np.ndarray, t0: float, t1: float, v0: float, v1: float, hold: bool) -> np.ndarray:
    """0 outside, ramps in over EDGE_PAD_S, v0->v1 across the span, then holds (drain) or fades out."""
    pad = EDGE_PAD_S
    out = np.zeros_like(t)
    ramp_in = (t >= t0 - pad) & (t < t0)
    out[ramp_in] = v0 * (t[ramp_in] - (t0 - pad)) / pad
    inside = (t >= t0) & (t <= t1)
    out[inside] = v0 + (v1 - v0) * (t[inside] - t0) / max(t1 - t0, 1e-3)
    after = t > t1
    out[after] = v1 if hold else v1 * np.clip(1 - (t[after] - t1) / pad, 0, 1)
    return out


def apply_edits(wav: np.ndarray, sr: int, text: str, edits: list[dict[str, Any]]) -> tuple[np.ndarray, list[str]]:
    """Reshape stress on aligned words/syllables. Returns (audio, warnings)."""
    import parselmouth
    from parselmouth.praat import call

    if not edits:
        return wav, []
    warnings: list[str] = []
    times, bounds = align_chars(wav, sr, text)
    plan: list[tuple[float, float, dict[str, Any]]] = []
    for e in edits:
        try:
            t0, t1 = locate_span(times, bounds, e["span"], int(e.get("occurrence", 0)), e.get("part"))
        except (KeyError, IndexError):
            warnings.append(f"stress target not found: {e.get('span')!r}")
            continue
        plan.append((t0, t1, e))
    if not plan:
        return wav, warnings

    t = np.arange(len(wav)) / sr
    gain = np.zeros_like(t)
    for t0, t1, e in plan:
        if "gain_db" in e:
            g0, g1 = e["gain_db"]
            gain += _envelope(t, t0, t1, g0, g1, bool(e.get("hold")))
    shaped = wav * (10 ** (gain / 20)).astype(np.float32)

    snd = parselmouth.Sound(shaped.astype(np.float64), sampling_frequency=sr)
    manip = call(snd, "To Manipulation", 0.01, PITCH_FLOOR, PITCH_CEIL)
    ptier = call(manip, "Extract pitch tier")
    new_tier = call("Create PitchTier", "p", snd.xmin, snd.xmax)
    for k in range(1, int(call(ptier, "Get number of points")) + 1):
        pt = call(ptier, "Get time from index", k)
        f = call(ptier, "Get value at index", k)
        semis = 0.0
        for t0, t1, e in plan:
            if "semitones" in e:
                s0, s1 = e["semitones"]
                semis += float(_envelope(np.array([pt]), t0, t1, s0, s1, bool(e.get("hold")))[0])
        call(new_tier, "Add point", pt, f * 2 ** (semis / 12))
    call([manip, new_tier], "Replace pitch tier")
    dur = call("Create DurationTier", "d", snd.xmin, snd.xmax)
    call(dur, "Add point", snd.xmin, 1.0)
    for t0, t1, e in plan:
        s = e.get("stretch")
        if s and abs(float(s) - 1.0) > 1e-3:
            call(dur, "Add point", max(t0 - 0.02, snd.xmin), 1.0)
            call(dur, "Add point", t0, float(s))
            call(dur, "Add point", t1, float(s))
            call(dur, "Add point", min(t1 + 0.02, snd.xmax), 1.0)
    call([manip, dur], "Replace duration tier")
    out = call(manip, "Get resynthesis (overlap-add)")
    return np.asarray(out.values[0], dtype=np.float32), warnings


# ── listening to the operator (speech to text, reading analysis) ─────────────

WHISPER_MODEL = os.environ.get("SMARTNARRATOR_WHISPER_MODEL") or "openai/whisper-large-v3-turbo"
_WHISPER: dict[str, Any] = {}


def transcribe(audio: bytes) -> str:
    """Speech to text (English) for spoken instructions to the director."""
    import torch
    import torchaudio

    with _ALIGN_LOCK:
        if not _WHISPER:
            from transformers import pipeline

            device = os.environ.get("INDEXTTS_DEVICE", "auto")
            if device == "auto":
                device = "cuda:0" if torch.cuda.is_available() else ("mps" if torch.backends.mps.is_available() else "cpu")
            _WHISPER["pipe"] = pipeline(
                "automatic-speech-recognition",
                model=WHISPER_MODEL,
                # float16 on mps garbles short clips ("How do we test it?" -> "test!"); fine on CUDA.
                torch_dtype=torch.float16 if device.startswith("cuda") else torch.float32,
                device=device,
            )
    wav, sr = _read_mono(audio)
    if sr != 16000:
        wav = torchaudio.functional.resample(torch.tensor(wav).unsqueeze(0), sr, 16000)[0].numpy()
    out = _WHISPER["pipe"](
        {"raw": wav.astype(np.float32), "sampling_rate": 16000},
        generate_kwargs={"language": "english", "task": "transcribe"},
        return_timestamps=len(wav) > 16000 * 30,
    )
    return str(out.get("text") or "").strip()


def _semitones(f: np.ndarray, ref: float) -> np.ndarray:
    return 12 * np.log2(np.maximum(f, 1e-3) / ref)


def analyze_reading(audio: bytes, text: str) -> dict[str, Any]:
    """
    How a line was read: per word timing, pitch (semitones vs. the speaker's median), loudness
    (dB vs. the line's median word), where in the word the peak falls, pauses, and the ending.
    """
    import parselmouth

    wav, sr = _read_mono(audio)
    wav = _trim(wav, sr)
    peak = float(np.abs(wav).max()) or 1.0
    wav = wav / peak * 0.9
    times, bounds = align_chars(wav, sr, text)
    snd = parselmouth.Sound(wav.astype(np.float64), sampling_frequency=sr)
    pitch = _pitch(snd)
    f0 = pitch.selected_array["frequency"]
    ft = np.asarray(pitch.xs())
    voiced = f0[f0 > 0]
    if voiced.size < 5:
        raise ValueError("no voiced speech found in the recording")
    median = float(np.median(voiced))
    hop = int(sr * 0.01)
    rms_t = np.arange(0, max(1, len(wav) - hop), hop) / sr
    rms = np.array([np.sqrt(np.mean(wav[i : i + hop] ** 2) + 1e-10) for i in range(0, max(1, len(wav) - hop), hop)])
    db = 20 * np.log10(rms)

    words: list[dict[str, Any]] = []
    for w, a, b in bounds:
        t0, t1 = times[a][0], times[b - 1][1]
        m = (ft >= t0) & (ft <= t1) & (f0 > 0)
        st = _semitones(f0[m], median) if m.any() else np.array([])
        e = db[(rms_t >= t0) & (rms_t <= t1)]
        peak_at = None
        if e.size:
            peak_at = round(float(np.argmax(e)) / max(1, e.size - 1), 2)
        words.append(
            {
                "word": w,
                "start": round(t0, 3),
                "end": round(t1, 3),
                "dur_ms": int((t1 - t0) * 1000),
                "pitch_st": round(float(np.mean(st)), 1) if st.size else None,
                "pitch_peak_st": round(float(np.max(st)), 1) if st.size else None,
                "energy_db": round(float(np.max(e)), 1) if e.size else None,
                "peak_at": peak_at,
            }
        )
    energies = [w["energy_db"] for w in words if w["energy_db"] is not None]
    ref_db = float(np.median(energies)) if energies else 0.0
    letters = [len(w[0]) for w in bounds]
    ms_per_letter = np.median([w["dur_ms"] / max(1, n) for w, n in zip(words, letters)]) or 1.0
    for i, w in enumerate(words):
        if w["energy_db"] is not None:
            w["energy_db"] = round(w["energy_db"] - ref_db, 1)
        w["length"] = round(w["dur_ms"] / (letters[i] * ms_per_letter), 2)
        nxt = words[i + 1]["start"] if i + 1 < len(words) else None
        w["pause_after_ms"] = int(max(0.0, (nxt - w["end"])) * 1000) if nxt is not None else 0

    tail = (ft >= words[-1]["start"]) & (f0 > 0)
    tail_st = _semitones(f0[tail], median)
    ending = {
        "final_st": round(float(np.mean(tail_st[-5:])), 1) if tail_st.size else None,
        "slope_st": round(float(tail_st[-1] - tail_st[0]), 1) if tail_st.size >= 2 else None,
    }
    all_st = _semitones(voiced, median)
    spoken = words[-1]["end"] - words[0]["start"]
    return {
        "words": words,
        "median_f0": round(median, 1),
        "range_st": round(float(np.percentile(all_st, 90) - np.percentile(all_st, 10)), 1),
        "rate_wps": round(len(words) / max(spoken, 0.1), 2),
        "ending": ending,
        "duration_s": round(len(wav) / sr, 2),
    }


# ── entry point ──────────────────────────────────────────────────────────────


def _trim(wav: np.ndarray, sr: int, floor_db: float = -40.0, pad_s: float = 0.08) -> np.ndarray:
    """Cut leading / trailing silence (a recorded read starts and ends with room noise)."""
    hop = int(sr * 0.01)
    if len(wav) < hop * 4:
        return wav
    frames = len(wav) // hop
    db = np.array([20 * np.log10(np.sqrt(np.mean(wav[i * hop : (i + 1) * hop] ** 2)) + 1e-10) for i in range(frames)])
    loud = np.nonzero(db > db.max() + floor_db)[0]
    if loud.size == 0:
        return wav
    a = max(0, loud[0] * hop - int(pad_s * sr))
    b = min(len(wav), (loud[-1] + 1) * hop + int(pad_s * sr))
    return wav[a:b]


def perform(
    tts: Any,
    source_wav: bytes,
    voice_wav: bytes,
    text: str,
    edits: list[dict[str, Any]] | None = None,
    pauses: list[dict[str, Any]] | None = None,
) -> tuple[bytes, list[str]]:
    """Acted source audio -> character voice with the source's intonation -> stress edits."""
    warnings: list[str] = []
    source, src_sr = _read_mono(source_wav)
    source = _trim(source, src_sr)
    voice = _prepare_voice(tts, voice_wav)
    target_median = voice[3]
    prepared = shift_register(source, src_sr, target_median) if target_median else source
    converted = convert_voice(tts, prepared, src_sr, voice)
    out_sr = 22050
    try:
        converted = _impose_with_rates(converted, out_sr, source, src_sr)
    except Exception as exc:  # noqa: BLE001 - keep the converted read rather than failing the line
        warnings.append(f"pitch contour transfer skipped: {exc}")
    try:
        converted, more = apply_edits(converted, out_sr, text, edits or [])
        warnings.extend(more)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"stress edits skipped: {exc}")
    converted, _, more = insert_pauses(converted, out_sr, text, pauses or [])
    warnings.extend(more)
    peak = float(np.abs(converted).max()) or 1.0
    return _write_wav(converted / peak * 0.9, out_sr), warnings


def _impose_with_rates(converted: np.ndarray, conv_sr: int, source: np.ndarray, src_sr: int) -> np.ndarray:
    """`impose_contour` needs both signals' own sampling rates; resample the source to match."""
    import torch
    import torchaudio

    if src_sr != conv_sr:
        source = torchaudio.functional.resample(torch.tensor(source).unsqueeze(0), src_sr, conv_sr)[0].numpy()
    return impose_contour(converted, source, conv_sr)
