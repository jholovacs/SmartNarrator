"""Reference-clip preparation: compact dramatic pauses and derive whisper clips."""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np


def _read_mono_float(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        n = wf.getnframes()
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        raw = wf.readframes(n)
    if sw == 2:
        x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sw == 3:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        signed = (
            b[:, 0].astype(np.int32)
            | (b[:, 1].astype(np.int32) << 8)
            | (b[:, 2].astype(np.int8).astype(np.int32) << 16)
        )
        x = signed.astype(np.float32) / 8388608.0
    elif sw == 4:
        x = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    elif sw == 1:
        x = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"unsupported WAV sample width: {sw}")
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return x, sr


def _write_mono_pcm16(path: Path, x: np.ndarray, sr: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".partial")
    pcm = (np.clip(x, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
    with wave.open(str(tmp), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    tmp.replace(path)


def compact_samples_silences(
    x: np.ndarray,
    sr: int,
    *,
    max_silence_ms: int = 150,
    threshold_db: float = -42.0,
    fade_ms: int = 15,
) -> tuple[np.ndarray, int]:
    """
    Shorten long internal pauses in a reference waveform to ``max_silence_ms``.

    VoiceDesign sample lines often contain em-dashes or theatrical pauses of
    600–800 ms. IndexTTS conditions its autoregressive prosody on the entire
    reference prompt, so leaving long pauses in ``neutral.wav`` causes the model
    to insert unnatural mid-sentence pauses during synthesis.
    """
    hop = max(1, int(sr * 0.01))
    fl = max(hop, int(sr * 0.02))
    if len(x) < fl * 4:
        return x, 0

    n_frames = (len(x) - fl) // hop + 1
    rms_db = np.empty(n_frames, dtype=np.float32)
    for idx in range(n_frames):
        seg = x[idx * hop : idx * hop + fl]
        rms_db[idx] = 20.0 * np.log10(float(np.sqrt(np.mean(seg * seg))) + 1e-7)

    silent = rms_db < threshold_db
    max_frames = max(2, max_silence_ms // 10)
    fade = max(1, int(sr * fade_ms / 1000))

    # Collect internal silence spans [s, e) that exceed max_frames, ignoring lead/tail.
    cuts: list[tuple[int, int]] = []
    start: int | None = None
    for idx, is_sil in enumerate(silent):
        if is_sil and start is None:
            start = idx
        elif not is_sil and start is not None:
            if start > 2 and idx - start > max_frames:
                keep_half = max_frames // 2
                cs = (start + keep_half) * hop
                ce = (idx - (max_frames - keep_half)) * hop
                if ce - cs > fade * 2:
                    cuts.append((cs, ce))
            start = None

    if not cuts:
        return x, 0

    pieces: list[np.ndarray] = []
    cursor = 0
    alpha = 0.5 * (1.0 - np.cos(np.pi * np.arange(fade, dtype=np.float32) / fade))
    for cs, ce in cuts:
        if cs <= cursor:
            continue
        left = x[cursor : cs + fade]
        if len(left) >= fade and ce + fade <= len(x):
            xfade = left[-fade:] * (1.0 - alpha) + x[ce : ce + fade] * alpha
            pieces.append(left[:-fade])
            pieces.append(xfade)
            cursor = ce + fade
        else:
            pieces.append(x[cursor:cs])
            cursor = ce
    pieces.append(x[cursor:])
    return np.concatenate(pieces), len(cuts)


def compact_reference_silences(
    src: Path,
    dest: Path | None = None,
    *,
    max_silence_ms: int = 150,
    threshold_db: float = -42.0,
) -> int:
    """Compact internal pauses in ``src`` WAV and write ``dest`` (or in-place). Returns cut count."""
    out = dest or src
    x, sr = _read_mono_float(src)
    compacted, n_cuts = compact_samples_silences(
        x, sr, max_silence_ms=max_silence_ms, threshold_db=threshold_db
    )
    if n_cuts > 0 or out.resolve() != src.resolve():
        _write_mono_pcm16(out, compacted, sr)
    return n_cuts


def whisperize_samples(x: np.ndarray, sr: int, *, seed: int = 0) -> np.ndarray:
    """
    Convert voiced speech into a true unvoiced whisper preserving vocal-tract formants.

    Uses cepstral liftering (< ~1.6 ms quefrency) to extract the smooth formant
    envelope without glottal pitch harmonics, excites it with broadband noise,
    and applies light pre-emphasis so IndexTTS clones a genuine whisper in the
    same character's voice.
    """
    if len(x) == 0:
        return x
    rng = np.random.default_rng(seed)
    n = int(sr * 0.032)
    n += n % 2
    n = max(64, n)
    hop = max(16, n // 4)
    win = np.hanning(n).astype(np.float32)
    nfft = 1 << (n - 1).bit_length()
    lifter = max(4, int(sr / 1000.0 * 1.6))

    pad = np.concatenate([np.zeros(n, dtype=np.float32), x, np.zeros(n, dtype=np.float32)])
    y = np.zeros_like(pad)
    norm = np.zeros_like(pad)
    for idx in range(0, len(pad) - n, hop):
        frame = pad[idx : idx + n] * win
        spec = np.fft.rfft(frame, nfft)
        cep = np.fft.irfft(np.log(np.abs(spec) + 1e-7))
        cep[lifter : len(cep) - lifter] = 0.0
        env = np.exp(np.fft.rfft(cep).real)
        noise = np.fft.rfft(rng.standard_normal(nfft).astype(np.float32)) / np.sqrt(nfft)
        seg = np.fft.irfft(env * noise)[:n] * win
        y[idx : idx + n] += seg
        norm[idx : idx + n] += win * win

    out = (y / np.maximum(norm, 1e-3))[n : n + len(x)]
    if len(out) > 1:
        out = np.concatenate([out[:1], out[1:] - 0.55 * out[:-1]])
    in_rms = float(np.sqrt(np.mean(x * x)))
    out_rms = float(np.sqrt(np.mean(out * out))) + 1e-9
    out = out * (in_rms / out_rms) * 0.65
    peak = float(np.max(np.abs(out)))
    if peak > 0.95:
        out = out * (0.95 / peak)
    return out.astype(np.float32)


def synthesize_whisper_reference(src: Path, dest: Path, *, seed: int = 0) -> Path:
    """Build a whispered reference WAV ``dest`` from ``src`` (compacting long pauses first)."""
    x, sr = _read_mono_float(src)
    x, _ = compact_samples_silences(x, sr)
    w = whisperize_samples(x, sr, seed=seed)
    _write_mono_pcm16(dest, w, sr)
    return dest


def prepare_slot_reference_clips(
    src_take: Path,
    slot_dir: Path,
    *,
    overwrite_whisper: bool = True,
    min_whisper_duration_s: float = 1.0,
) -> dict[str, str]:
    """
    Write ``<slot_dir>/neutral.wav`` (pause-compacted when needed) and
    ``<slot_dir>/whisper.wav`` from ``src_take``. Leaves ``src_take`` untouched.
    """
    import shutil

    slot_dir.mkdir(parents=True, exist_ok=True)
    neutral = slot_dir / "neutral.wav"
    whisper = slot_dir / "whisper.wav"
    x, sr = _read_mono_float(src_take)
    compacted, n_cuts = compact_samples_silences(x, sr)
    if n_cuts > 0:
        _write_mono_pcm16(neutral, compacted, sr)
    elif src_take.resolve() != neutral.resolve():
        tmp = neutral.with_suffix(".wav.partial")
        shutil.copyfile(src_take, tmp)
        tmp.replace(neutral)
    out = {"neutral": str(neutral.resolve()).replace("\\", "/")}
    dur = len(compacted) / max(1, sr)
    if dur >= min_whisper_duration_s and (overwrite_whisper or not whisper.is_file()):
        w = whisperize_samples(compacted, sr, seed=0)
        _write_mono_pcm16(whisper, w, sr)
        out["whisper"] = str(whisper.resolve()).replace("\\", "/")
    return out


def ensure_whisper_clip_for_ref(
    ref_path: Path,
    *,
    min_duration_s: float = 1.0,
) -> Path | None:
    """
    Lazily derive ``whisper.wav`` next to a slot's ``neutral.wav`` / ``calm.wav``
    when missing. Skips short unit-test stub WAVs (< ``min_duration_s``).
    """
    try:
        resolved = ref_path.resolve()
    except OSError:
        return None
    if not resolved.is_file():
        return None
    if resolved.stem.casefold() not in {"neutral", "calm"}:
        return None
    whisper = resolved.with_name("whisper.wav")
    if whisper.is_file():
        return whisper
    try:
        with wave.open(str(resolved), "rb") as wf:
            sr = wf.getframerate() or 1
            dur = wf.getnframes() / sr
    except Exception:  # noqa: BLE001
        return None
    if dur < min_duration_s:
        return None
    try:
        return synthesize_whisper_reference(resolved, whisper)
    except Exception:  # noqa: BLE001
        return None
