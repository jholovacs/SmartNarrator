"""ffmpeg discovery, per-beat normalization, two-pass loudnorm, and M4B/MP3 helpers."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

DEFAULT_TARGET_LUFS: float = -23.0
DEFAULT_TRUE_PEAK_DBFS: float = -3.0
DEFAULT_LRA: float = 11.0
DEFAULT_SILENCE_THRESHOLD_DB: float = -55.0


class FfmpegError(RuntimeError):
    """Raised when ffmpeg is missing or a command fails."""


@dataclass(frozen=True)
class LoudnormMeasurement:
    integrated_lufs: float
    true_peak_db: float
    loudness_range: float
    threshold: float


class LoudnormBackend(Protocol):
    def measure_and_normalize(
        self,
        src: Path,
        dest: Path,
        *,
        target_lufs: float,
        true_peak_dbfs: float,
    ) -> LoudnormMeasurement:
        ...


def find_ffmpeg() -> str | None:
    env = os.environ.get("SMARTNARRATOR_FFMPEG") or os.environ.get("FFMPEG")
    if env and Path(env).is_file():
        return env
    which = shutil.which("ffmpeg")
    if which:
        return which
    # Common Windows install locations
    local = Path(os.path.expandvars(r"%LOCALAPPDATA%"))
    candidates = [
        Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
        Path(r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"),
        local / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    # winget Gyan.FFmpeg (and similar) unpack under WinGet/Packages/.../bin/ffmpeg.exe
    packages = local / "Microsoft" / "WinGet" / "Packages"
    if packages.is_dir():
        matches = sorted(packages.glob("**/bin/ffmpeg.exe"), reverse=True)
        for c in matches:
            if c.is_file():
                return str(c)
    return None


def require_ffmpeg() -> str:
    path = find_ffmpeg()
    if not path:
        raise FfmpegError(
            "ffmpeg not found on PATH; install ffmpeg or set SMARTNARRATOR_FFMPEG"
        )
    return path


def build_silence_trim_filter(
    *,
    threshold_db: float = DEFAULT_SILENCE_THRESHOLD_DB,
    pad_start_s: float = 0.04,
    pad_end_s: float = 0.06,
) -> str:
    """
    Build a gentle leading/trailing silence trim filter.

    Uses peak detection at a conservative threshold (-55 dB by default) and keeps
    40 ms pre-roll + 60 ms tail pad so whispers and soft consonants are preserved.
    """
    return (
        f"silenceremove=start_periods=1:start_duration=0:"
        f"start_threshold={threshold_db}dB:start_silence={pad_start_s}:detection=peak,"
        f"areverse,"
        f"silenceremove=start_periods=1:start_duration=0:"
        f"start_threshold={threshold_db}dB:start_silence={pad_end_s}:detection=peak,"
        f"areverse"
    )


def build_beat_norm_command(
    ffmpeg_path: str,
    src: Path,
    dest: Path,
    *,
    sample_rate: int = 48000,
    target_lufs: float = DEFAULT_TARGET_LUFS,
    true_peak_dbfs: float = DEFAULT_TRUE_PEAK_DBFS,
    lra: float = DEFAULT_LRA,
    trim_silence: bool = True,
    silence_threshold_db: float = DEFAULT_SILENCE_THRESHOLD_DB,
    normalize_loudness: bool = True,
) -> list[str]:
    """Construct the per-beat ffmpeg silence-trim + loudnorm + resample command."""
    filters: list[str] = []
    if trim_silence:
        filters.append(build_silence_trim_filter(threshold_db=silence_threshold_db))
    if normalize_loudness:
        filters.append(
            f"loudnorm=I={target_lufs}:TP={true_peak_dbfs}:LRA={lra}"
        )
    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-nostats",
        "-y",
        "-i",
        str(src),
    ]
    if filters:
        cmd.extend(["-af", ",".join(filters)])
    cmd.extend(
        [
            "-ar",
            str(sample_rate),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(dest),
        ]
    )
    return cmd


def build_loudnorm_measure_command(
    ffmpeg_path: str,
    src: Path,
    *,
    target_lufs: float = DEFAULT_TARGET_LUFS,
    true_peak_dbfs: float = DEFAULT_TRUE_PEAK_DBFS,
    lra: float = DEFAULT_LRA,
) -> list[str]:
    """Construct pass-1 ffmpeg loudnorm JSON measurement command."""
    af_measure = (
        f"loudnorm=I={target_lufs}:TP={true_peak_dbfs}:LRA={lra}:print_format=json"
    )
    return [
        ffmpeg_path,
        "-hide_banner",
        "-nostats",
        "-i",
        str(src),
        "-af",
        af_measure,
        "-f",
        "null",
        "-",
    ]


def build_loudnorm_apply_command(
    ffmpeg_path: str,
    src: Path,
    dest: Path,
    *,
    target_lufs: float = DEFAULT_TARGET_LUFS,
    true_peak_dbfs: float = DEFAULT_TRUE_PEAK_DBFS,
    lra: float = DEFAULT_LRA,
    measured_I: float,
    measured_TP: float,
    measured_LRA: float,
    measured_thresh: float,
    offset: float,
    sample_rate: int | None = None,
) -> list[str]:
    """Construct pass-2 ffmpeg loudnorm linear/dynamic normalization command."""
    af_apply = (
        f"loudnorm=I={target_lufs}:TP={true_peak_dbfs}:LRA={lra}:"
        f"measured_I={measured_I}:measured_TP={measured_TP}:"
        f"measured_LRA={measured_LRA}:measured_thresh={measured_thresh}:"
        f"offset={offset}:linear=true:print_format=summary"
    )
    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-nostats",
        "-y",
        "-i",
        str(src),
        "-af",
        af_apply,
    ]
    if sample_rate is not None:
        cmd.extend(["-ar", str(sample_rate)])
    cmd.extend(
        [
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(dest),
        ]
    )
    return cmd


def normalize_beat_wav(
    src: Path,
    dest: Path | None = None,
    *,
    sample_rate: int = 48000,
    target_lufs: float = DEFAULT_TARGET_LUFS,
    true_peak_dbfs: float = DEFAULT_TRUE_PEAK_DBFS,
    lra: float = DEFAULT_LRA,
    trim_silence: bool = True,
    silence_threshold_db: float = DEFAULT_SILENCE_THRESHOLD_DB,
    normalize_loudness: bool = True,
    ffmpeg_path: str | None = None,
) -> tuple[int, int]:
    """
    Normalize a synthesized beat WAV (gentle silence trim + loudnorm + resample).

    Returns `(duration_ms, sample_rate)`. If `dest` is omitted, updates `src`
    atomically in place.
    """
    ffmpeg = ffmpeg_path or require_ffmpeg()
    target = dest or src
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".norm.partial.wav")
    if tmp.exists():
        tmp.unlink()

    cmd = build_beat_norm_command(
        ffmpeg,
        src,
        tmp,
        sample_rate=sample_rate,
        target_lufs=target_lufs,
        true_peak_dbfs=true_peak_dbfs,
        lra=lra,
        trim_silence=trim_silence,
        silence_threshold_db=silence_threshold_db,
        normalize_loudness=normalize_loudness,
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not tmp.is_file():
        raise FfmpegError(
            f"ffmpeg beat normalize failed ({proc.returncode}): {(proc.stderr or '')[-600:]}"
        )

    with wave.open(str(tmp), "rb") as wf:
        frames = wf.getnframes()
        actual_rate = wf.getframerate() or sample_rate

    if frames == 0:
        # Pure-silence input was fully stripped by silenceremove; fall back to
        # clean resample-only so silent beats keep valid PCM frames.
        if tmp.exists():
            tmp.unlink()
        fallback_cmd = build_beat_norm_command(
            ffmpeg,
            src,
            tmp,
            sample_rate=sample_rate,
            trim_silence=False,
            normalize_loudness=False,
        )
        fb = subprocess.run(fallback_cmd, capture_output=True, text=True, check=False)
        if fb.returncode != 0 or not tmp.is_file():
            raise FfmpegError(
                f"ffmpeg silent beat resample failed ({fb.returncode}): {(fb.stderr or '')[-600:]}"
            )
        with wave.open(str(tmp), "rb") as wf:
            frames = wf.getnframes()
            actual_rate = wf.getframerate() or sample_rate

    if target.exists():
        target.unlink()
    tmp.replace(target)
    duration_ms = int(round(1000 * frames / actual_rate)) if actual_rate else 0
    return duration_ms, actual_rate


_JSON_BLOCK = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.DOTALL)


def _parse_loudnorm_json(stderr: str) -> dict:
    # ffmpeg prints loudnorm JSON on stderr; may be interleaved with other lines.
    matches = list(_JSON_BLOCK.finditer(stderr))
    if not matches:
        # Broader: last {...} block
        start = stderr.rfind("{")
        end = stderr.rfind("}")
        if start >= 0 and end > start:
            blob = stderr[start : end + 1]
        else:
            raise FfmpegError(f"could not parse loudnorm JSON from ffmpeg:\n{stderr[-800:]}")
    else:
        blob = matches[-1].group(0)
    try:
        return json.loads(blob)
    except json.JSONDecodeError as exc:
        raise FfmpegError(f"invalid loudnorm JSON: {exc}: {blob[:400]}") from exc


def _probe_wav_rate(path: Path) -> int | None:
    try:
        with wave.open(str(path), "rb") as wf:
            return wf.getframerate() or None
    except Exception:
        return None


class FfmpegLoudnorm:
    """Two-pass ffmpeg loudnorm (I / TP / LRA)."""

    def __init__(
        self,
        ffmpeg_path: str | None = None,
        *,
        lra: float = DEFAULT_LRA,
        sample_rate: int | None = None,
    ) -> None:
        self.ffmpeg = ffmpeg_path or require_ffmpeg()
        self.lra = lra
        self.sample_rate = sample_rate

    def measure_and_normalize(
        self,
        src: Path,
        dest: Path,
        *,
        target_lufs: float = DEFAULT_TARGET_LUFS,
        true_peak_dbfs: float = DEFAULT_TRUE_PEAK_DBFS,
    ) -> LoudnormMeasurement:
        dest.parent.mkdir(parents=True, exist_ok=True)
        effective_sr = self.sample_rate or _probe_wav_rate(src) or 48000

        measure_cmd = build_loudnorm_measure_command(
            self.ffmpeg,
            src,
            target_lufs=target_lufs,
            true_peak_dbfs=true_peak_dbfs,
            lra=self.lra,
        )
        measure = subprocess.run(
            measure_cmd,
            capture_output=True,
            text=True,
            check=False,
        )
        stderr = (measure.stderr or "") + (measure.stdout or "")
        if measure.returncode != 0 and "input_i" not in stderr:
            raise FfmpegError(
                f"ffmpeg loudnorm measure failed ({measure.returncode}): {stderr[-600:]}"
            )
        meta = _parse_loudnorm_json(stderr)

        def _f(key: str, default: str = "0") -> float:
            try:
                return float(meta.get(key, default))
            except (TypeError, ValueError):
                return float(default)

        measured_I = _f("input_i")
        measured_TP = _f("input_tp")
        measured_LRA = _f("input_lra")
        measured_thresh = _f("input_thresh")
        offset = _f("target_offset", "0")

        tmp = dest.with_suffix(".loudnorm.partial.wav")
        if tmp.exists():
            tmp.unlink()

        if not math.isfinite(measured_I):
            # Pure digital silence (-inf LUFS): resample cleanly without applying
            # infinite gain.
            silent_cmd = build_beat_norm_command(
                self.ffmpeg,
                src,
                tmp,
                sample_rate=effective_sr,
                trim_silence=False,
                normalize_loudness=False,
            )
            apply = subprocess.run(
                silent_cmd, capture_output=True, text=True, check=False
            )
            if apply.returncode != 0 or not tmp.is_file():
                raise FfmpegError(
                    f"ffmpeg silent master copy failed ({apply.returncode}): "
                    f"{(apply.stderr or '')[-600:]}"
                )
            if dest.exists():
                dest.unlink()
            tmp.replace(dest)
            return LoudnormMeasurement(
                integrated_lufs=float(target_lufs),
                true_peak_db=float(true_peak_dbfs),
                loudness_range=0.0,
                threshold=-70.0,
            )

        apply_cmd = build_loudnorm_apply_command(
            self.ffmpeg,
            src,
            tmp,
            target_lufs=target_lufs,
            true_peak_dbfs=true_peak_dbfs,
            lra=self.lra,
            measured_I=measured_I,
            measured_TP=measured_TP,
            measured_LRA=measured_LRA,
            measured_thresh=measured_thresh,
            offset=offset,
            sample_rate=effective_sr,
        )
        apply = subprocess.run(
            apply_cmd,
            capture_output=True,
            text=True,
            check=False,
        )
        if apply.returncode != 0 or not tmp.is_file():
            raise FfmpegError(
                f"ffmpeg loudnorm apply failed ({apply.returncode}): "
                f"{(apply.stderr or '')[-600:]}"
            )
        if dest.exists():
            dest.unlink()
        tmp.replace(dest)

        # Second measure on output for reported values.
        verify_cmd = build_loudnorm_measure_command(
            self.ffmpeg,
            dest,
            target_lufs=target_lufs,
            true_peak_dbfs=true_peak_dbfs,
            lra=self.lra,
        )
        verify = subprocess.run(
            verify_cmd,
            capture_output=True,
            text=True,
            check=False,
        )
        vstderr = (verify.stderr or "") + (verify.stdout or "")
        try:
            vmeta = _parse_loudnorm_json(vstderr)
            out_i = float(vmeta.get("input_i", measured_I))
            out_tp = float(vmeta.get("input_tp", measured_TP))
            out_lra = float(vmeta.get("input_lra", measured_LRA))
            out_th = float(vmeta.get("input_thresh", measured_thresh))
        except (FfmpegError, ValueError, TypeError):
            out_i, out_tp, out_lra, out_th = (
                measured_I,
                measured_TP,
                measured_LRA,
                measured_thresh,
            )

        return LoudnormMeasurement(
            integrated_lufs=out_i,
            true_peak_db=out_tp,
            loudness_range=out_lra,
            threshold=out_th,
        )


class PassthroughLoudnorm:
    """
    Test/dev backend: copy concat WAV to dest and report target loudness.

    Does not alter samples; use only when ffmpeg is unavailable or in unit tests.
    """

    def measure_and_normalize(
        self,
        src: Path,
        dest: Path,
        *,
        target_lufs: float = DEFAULT_TARGET_LUFS,
        true_peak_dbfs: float = DEFAULT_TRUE_PEAK_DBFS,
    ) -> LoudnormMeasurement:
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = src.read_bytes()
        tmp = dest.with_suffix(".partial.wav")
        tmp.write_bytes(data)
        if dest.exists():
            dest.unlink()
        tmp.replace(dest)
        return LoudnormMeasurement(
            integrated_lufs=float(target_lufs),
            true_peak_db=float(true_peak_dbfs),
            loudness_range=DEFAULT_LRA,
            threshold=float(target_lufs) - 10.0,
        )


def build_m4b(
    chapter_wavs: list[tuple[str, Path]],
    dest: Path,
    *,
    title: str,
    ffmpeg_path: str | None = None,
) -> Path:
    """
    Build an M4B (AAC in MP4) with chapter markers from ordered (title, wav) pairs.
    """
    if not chapter_wavs:
        raise FfmpegError("no chapters for M4B")
    ffmpeg = ffmpeg_path or require_ffmpeg()
    dest.parent.mkdir(parents=True, exist_ok=True)
    work = dest.parent / "_m4b_build"
    work.mkdir(parents=True, exist_ok=True)
    list_file = work / "concat.txt"
    meta_file = work / "chapters.txt"

    # Concat demuxer list
    lines = []
    for _, wav in chapter_wavs:
        # Escape single quotes for concat demuxer
        p = str(wav.resolve()).replace("'", r"'\''")
        lines.append(f"file '{p}'")
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # ffmetadata chapters — need durations. Probe via wave module.
    meta_lines = [";FFMETADATA1", f"title={title}"]
    cursor_ms = 0
    for ch_title, wav in chapter_wavs:
        with wave.open(str(wav), "rb") as wf:
            dur_ms = int(round(1000 * wf.getnframes() / (wf.getframerate() or 1)))
        start = cursor_ms
        end = cursor_ms + max(dur_ms, 1)
        meta_lines.extend(
            [
                "",
                "[CHAPTER]",
                "TIMEBASE=1/1000",
                f"START={start}",
                f"END={end}",
                f"title={ch_title}",
            ]
        )
        cursor_ms = end
    meta_file.write_text("\n".join(meta_lines) + "\n", encoding="utf-8")

    concat_wav = work / "book_concat.wav"
    concat = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-c",
            "copy",
            str(concat_wav),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if concat.returncode != 0 or not concat_wav.is_file():
        # Fallback: pure-python concat then encode
        from smartnarrator.audio.wavutil import concat_wavs

        concat_wavs([w for _, w in chapter_wavs], concat_wav)

    tmp = dest.with_suffix(".partial.m4b")
    enc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-y",
            "-i",
            str(concat_wav),
            "-i",
            str(meta_file),
            "-map_metadata",
            "1",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            str(tmp),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if enc.returncode != 0 or not tmp.is_file():
        raise FfmpegError(
            f"ffmpeg M4B encode failed ({enc.returncode}): {(enc.stderr or '')[-600:]}"
        )
    if dest.exists():
        dest.unlink()
    tmp.replace(dest)
    return dest


def encode_mp3(
    wav_sources: list[Path],
    dest: Path,
    *,
    title: str = "",
    album: str = "",
    track: int | None = None,
    ffmpeg_path: str | None = None,
) -> Path:
    """
    Encode one or more WAV files into a single MP3 (libmp3lame VBR).

    Multiple sources are concatenated (ffmpeg concat demuxer, with wavutil fallback).
    """
    if not wav_sources:
        raise FfmpegError("no WAV sources for MP3 encode")
    ffmpeg = ffmpeg_path or require_ffmpeg()
    dest.parent.mkdir(parents=True, exist_ok=True)
    work = dest.parent / "_mp3_build"
    work.mkdir(parents=True, exist_ok=True)

    if len(wav_sources) == 1:
        concat_wav = wav_sources[0]
    else:
        list_file = work / "concat.txt"
        lines = []
        for wav in wav_sources:
            p = str(wav.resolve()).replace("'", r"'\''")
            lines.append(f"file '{p}'")
        list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        concat_wav = work / "book_concat.wav"
        concat = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_file),
                "-c",
                "copy",
                str(concat_wav),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if concat.returncode != 0 or not concat_wav.is_file():
            from smartnarrator.audio.wavutil import concat_wavs

            concat_wavs(wav_sources, concat_wav)

    tmp = dest.with_suffix(".partial.mp3")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-y",
        "-i",
        str(concat_wav),
        "-codec:a",
        "libmp3lame",
        "-q:a",
        "2",
    ]
    if title:
        cmd.extend(["-metadata", f"title={title}"])
    if album:
        cmd.extend(["-metadata", f"album={album}"])
    if track is not None:
        cmd.extend(["-metadata", f"track={track}"])
    cmd.append(str(tmp))
    enc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if enc.returncode != 0 or not tmp.is_file():
        raise FfmpegError(
            f"ffmpeg MP3 encode failed ({enc.returncode}): {(enc.stderr or '')[-600:]}"
        )
    if dest.exists():
        dest.unlink()
    tmp.replace(dest)
    return dest


def default_loudnorm_backend(
    *,
    lra: float = DEFAULT_LRA,
    sample_rate: int | None = None,
) -> LoudnormBackend:
    path = find_ffmpeg()
    if path:
        return FfmpegLoudnorm(path, lra=lra, sample_rate=sample_rate)
    return PassthroughLoudnorm()
