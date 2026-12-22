"""Pure-Python mono PCM WAV helpers (48 kHz / 24-bit friendly)."""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path


def read_wav_pcm(path: Path) -> tuple[bytes, int, int, int]:
    """Return (frames_bytes, nchannels, sampwidth, framerate)."""
    with wave.open(str(path), "rb") as wf:
        return wf.readframes(wf.getnframes()), wf.getnchannels(), wf.getsampwidth(), wf.getframerate()


def write_wav_pcm(
    dest: Path,
    frames: bytes,
    *,
    nchannels: int = 1,
    sampwidth: int = 3,
    framerate: int = 48000,
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(dest), "wb") as wf:
        wf.setnchannels(nchannels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(framerate)
        wf.writeframes(frames)


def silence_frames(duration_ms: int, *, sampwidth: int, framerate: int) -> bytes:
    n = max(0, int(framerate * duration_ms / 1000))
    return b"\x00" * (sampwidth * n)


def is_digital_silence(path: Path) -> bool:
    """Return True if all PCM sample bytes in `path` are zero."""
    frames, _, _, _ = read_wav_pcm(path)
    return not frames or frames == b"\x00" * len(frames)


def _convert_sampwidth(frames: bytes, src_width: int, dst_width: int) -> bytes:
    if src_width == dst_width or not frames:
        return frames
    if src_width == 3 and dst_width == 2:
        # Take upper 16 bits of 24-bit little-endian signed PCM.
        out = bytearray((len(frames) // 3) * 2)
        j = 0
        for i in range(0, len(frames) - 2, 3):
            out[j] = frames[i + 1]
            out[j + 1] = frames[i + 2]
            j += 2
        return bytes(out)
    if src_width == 2 and dst_width == 3:
        # Left-shift 16-bit little-endian signed PCM to 24-bit.
        out = bytearray((len(frames) // 2) * 3)
        j = 0
        for i in range(0, len(frames) - 1, 2):
            out[j] = 0
            out[j + 1] = frames[i]
            out[j + 2] = frames[i + 1]
            j += 3
        return bytes(out)
    raise ValueError(f"unsupported sampwidth conversion {src_width} -> {dst_width}")


def concat_wavs(
    paths: list[Path],
    dest: Path,
    *,
    gap_ms_after: list[int] | None = None,
) -> dict[str, int]:
    """
    Concatenate mono WAVs with optional silence after each file (except trailing).

    All inputs must share channels and sample rate (16-bit and 24-bit PCM are
    bridged automatically if mixed).
    gap_ms_after[i] is silence inserted after paths[i] (before the next file).
    """
    if not paths:
        raise ValueError("no wav paths to concatenate")
    gap_ms_after = gap_ms_after or [0] * len(paths)
    if len(gap_ms_after) != len(paths):
        raise ValueError("gap_ms_after length must match paths")

    first = read_wav_pcm(paths[0])
    _, nch, width, rate = first
    chunks: list[bytes] = [first[0]]
    for i, path in enumerate(paths[1:], start=1):
        gap = gap_ms_after[i - 1]
        if gap > 0:
            chunks.append(silence_frames(gap, sampwidth=width, framerate=rate))
        frames, ch, sw, fr = read_wav_pcm(path)
        if (ch, fr) != (nch, rate):
            raise ValueError(
                f"wav format mismatch in {path}: {(ch, sw, fr)} != {(nch, width, rate)}"
            )
        if sw != width:
            frames = _convert_sampwidth(frames, sw, width)
        chunks.append(frames)
    # trailing gap after last beat (pause_after on final beat)
    if gap_ms_after[-1] > 0:
        chunks.append(silence_frames(gap_ms_after[-1], sampwidth=width, framerate=rate))

    blob = b"".join(chunks)
    write_wav_pcm(dest, blob, nchannels=nch, sampwidth=width, framerate=rate)
    n_frames = len(blob) // (nch * width) if width else 0
    return {
        "nchannels": nch,
        "sampwidth": width,
        "framerate": rate,
        "frames": n_frames,
        "duration_ms": int(round(1000 * n_frames / rate)) if rate else 0,
    }


def write_tone_wav(
    dest: Path,
    *,
    duration_ms: int = 1000,
    freq_hz: float = 440.0,
    sample_rate: int = 48000,
    amplitude: float = 0.1,
    sampwidth: int = 3,
) -> None:
    """Write a mono sine tone (for loudnorm fixture tests)."""
    n = max(1, int(sample_rate * duration_ms / 1000))
    frames = bytearray()
    peak = (1 << (8 * sampwidth - 1)) - 1
    for i in range(n):
        sample = amplitude * math.sin(2 * math.pi * freq_hz * i / sample_rate)
        ival = int(max(-1.0, min(1.0, sample)) * peak)
        if sampwidth == 2:
            frames.extend(struct.pack("<h", ival))
        elif sampwidth == 3:
            # 24-bit little-endian signed
            ival &= 0xFFFFFF
            frames.extend(bytes((ival & 0xFF, (ival >> 8) & 0xFF, (ival >> 16) & 0xFF)))
        else:
            raise ValueError(f"unsupported sampwidth {sampwidth}")
    write_wav_pcm(dest, bytes(frames), nchannels=1, sampwidth=sampwidth, framerate=sample_rate)
