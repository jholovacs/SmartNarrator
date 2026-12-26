"""IndexTTS-2 / 2.5 synthesizer adapter (HTTP client + optional in-process)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from smartnarrator.tts.base import SynthRequest, SynthResult
from smartnarrator.tts.emotion import build_emotion_controls, resolve_reference_clip
from smartnarrator.tts.pauses import rebase_pauses
from smartnarrator.tts.stub import read_wav_duration_ms
from smartnarrator.tts.transfer import decode_to_file, encode_file, use_upload


class IndexTTS2Error(RuntimeError):
    """Raised when IndexTTS synthesis fails."""


InferFn = Callable[..., Any]

_SENTENCE_END = re.compile(r"(?<=[.!?\u2026])[\"'\u201d\u2019)\]]*\s+")
_CLAUSE_END = re.compile(r"(?<=[,;:\u2014])\s+")


def split_for_tts(text: str, max_chars: int) -> list[str]:
    """
    Split text into pieces of at most ``max_chars`` on sentence boundaries.

    A sentence longer than the limit is split at clause punctuation, then at spaces. Returns
    ``[text]`` unchanged when it is short enough or chunking is disabled (``max_chars <= 0``).
    """
    text = (text or "").strip()
    if max_chars <= 0 or len(text) <= max_chars:
        return [text] if text else []

    def pieces(chunk: str) -> list[str]:
        if len(chunk) <= max_chars:
            return [chunk]
        for splitter in (_CLAUSE_END, re.compile(r"\s+")):
            parts = [p for p in splitter.split(chunk) if p]
            if len(parts) > 1:
                out: list[str] = []
                cur = ""
                for p in parts:
                    sep = " " if cur else ""
                    if cur and len(cur) + len(sep) + len(p) > max_chars:
                        out.append(cur)
                        cur = p
                    else:
                        cur = f"{cur}{sep}{p}"
                if cur:
                    out.append(cur)
                if all(len(o) <= max_chars for o in out) or splitter.pattern == r"\s+":
                    return out
        return [chunk]

    out: list[str] = []
    cur = ""
    for sentence in (s for s in _SENTENCE_END.split(text) if s.strip()):
        for piece in pieces(sentence.strip()):
            if cur and len(cur) + 1 + len(piece) > max_chars:
                out.append(cur)
                cur = piece
            else:
                cur = f"{cur} {piece}" if cur else piece
    if cur:
        out.append(cur)
    return out


def _trim_pcm16_edges(raw: bytes, framerate: int, nchannels: int, *, thresh: int = 180) -> bytes:
    """Trim leading/trailing silence on 16-bit PCM chunks when speech is present."""
    import numpy as np

    step = 2 * nchannels
    if len(raw) < step * 4:
        return raw
    samples = np.frombuffer(raw, dtype=np.int16)
    if nchannels > 1:
        mono = np.abs(samples.reshape(-1, nchannels)).max(axis=1)
    else:
        mono = np.abs(samples)
    active = np.flatnonzero(mono > thresh)
    if active.size == 0:
        return raw  # keep pure-silence test stubs intact
    pad = int(framerate * 0.025)
    lo = max(0, int(active[0]) - pad)
    hi = min(len(mono), int(active[-1]) + 1 + pad)
    return raw[lo * step : hi * step]


def join_wavs(parts: list[Path], dest: Path, *, gap_ms: int = 140) -> None:
    """Concatenate WAV files (same format) into ``dest`` with ``gap_ms`` of silence between."""
    import wave

    params = None
    frames: list[bytes] = []
    for part in parts:
        with wave.open(str(part), "rb") as wf:
            if params is None:
                params = wf.getparams()
            elif (wf.getframerate(), wf.getsampwidth(), wf.getnchannels()) != (
                params.framerate,
                params.sampwidth,
                params.nchannels,
            ):
                raise IndexTTS2Error("TTS chunks came back in different audio formats")
            raw = wf.readframes(wf.getnframes())
            if params.sampwidth == 2 and len(parts) > 1:
                raw = _trim_pcm16_edges(raw, params.framerate, params.nchannels)
            frames.append(raw)
    if params is None:
        raise IndexTTS2Error("no audio chunks to join")
    gap = b"\x00" * (int(params.framerate * gap_ms / 1000) * params.sampwidth * params.nchannels)
    with wave.open(str(dest), "wb") as out:
        out.setparams(params)
        for i, chunk in enumerate(frames):
            if i:
                out.writeframes(gap)
            out.writeframes(chunk)


def _warn_pauses(payload: dict[str, Any], data: dict[str, Any]) -> None:
    if not payload.get("pauses"):
        return
    if "pauses_applied" not in data:
        print(
            "[smartnarrator] the IndexTTS server ignored the pause marks; it runs an older "
            "tools/indextts2_server.py. Update it and restart (make serve-engines)",
            file=sys.stderr,
            flush=True,
        )
    for w in data.get("warnings") or []:
        print(f"[smartnarrator] pauses: {w}", file=sys.stderr, flush=True)


class IndexTTS2Synthesizer:
    """
    Real-voice synthesizer via IndexTTS-2 or IndexTTS-2.5.

    Modes:
    - HTTP (preferred): POST to an IndexTTS server (`endpoint`). With `transfer`
      upload (the default for non-localhost endpoints) the reference clips and the
      result travel as WAV bytes, so the server can be another machine.
    - Local: import `indextts.infer_v2` / `infer_v2_5` when `model_dir` is set
      and the package is importable in this process (usually a separate venv).
    """

    engine_name = "indextts2"

    def __init__(
        self,
        *,
        endpoint: str | None = None,
        model_dir: str | Path | None = None,
        cfg_path: str | Path | None = None,
        sample_rate: int = 48000,
        use_fp16: bool = True,
        use_bf16: bool = True,
        version: str = "2.5",
        timeout_s: float = 300.0,
        infer_fn: InferFn | None = None,
        resample_output: bool = True,
        transfer: str = "auto",
        restart_wait_s: float = 240.0,
        retry_interval_s: float = 10.0,
        max_chunk_chars: int = 260,
        chunk_gap_ms: int = 140,
        performer: Any | None = None,
    ) -> None:
        self.performer = performer  # smartnarrator.tts.acting_client.ActingPerformer
        self.max_chunk_chars = max_chunk_chars
        self.chunk_gap_ms = chunk_gap_ms
        self.endpoint = (endpoint or "").rstrip("/") or None
        self.restart_wait_s = restart_wait_s
        self.retry_interval_s = retry_interval_s
        self.model_dir = Path(model_dir) if model_dir else None
        self.cfg_path = Path(cfg_path) if cfg_path else None
        self.sample_rate = sample_rate
        self.use_fp16 = use_fp16
        self.use_bf16 = use_bf16
        self.version = version
        self.timeout_s = timeout_s
        self._infer_fn = infer_fn
        self.resample_output = resample_output
        self.transfer = transfer
        self._local_tts: Any | None = None

    def synthesize(self, request: SynthRequest, dest: Path) -> SynthResult:
        from smartnarrator.acting import has_direction

        if self.performer is not None and has_direction(request.acting):
            return self._perform(request, dest)
        bank = request.voice.reference_bank
        if bank is None and isinstance(request.voice.engine_params, dict):
            raw_bank = request.voice.engine_params.get("reference_bank")
            if isinstance(raw_bank, dict):
                bank = raw_bank

        resolved = resolve_reference_clip(
            reference_audio_path=request.voice.reference_audio_path,
            reference_bank=bank,
            tenor_mood_tone=request.tenor_mood_tone,
            delivery_notes=request.delivery_notes,
            is_narrator=request.voice.is_narrator,
            emotion_baseline=request.voice.emotion_baseline,
        )
        if resolved.path is None:
            if not request.voice.reference_audio_path and not bank:
                raise IndexTTS2Error(
                    f"voice profile {request.voice.name!r} has no reference_audio_path"
                )
            raise IndexTTS2Error(
                f"reference audio not found: {request.voice.reference_audio_path or bank}"
            )
        ref_path = resolved.path

        emo = build_emotion_controls(
            tenor_mood_tone=request.tenor_mood_tone,
            delivery_notes=request.delivery_notes,
            emotion_baseline=request.voice.emotion_baseline,
            engine_params=request.voice.engine_params,
            is_narrator=request.voice.is_narrator,
            matched_mood_clip=resolved.matched_mood_clip,
        )
        # Map SmartNarrator speed (>1 faster) to IndexTTS duration_factor (>1 slower).
        speed = request.voice.speed or 1.0
        if speed > 0 and "duration_factor" not in emo:
            emo["duration_factor"] = max(0.5, min(2.0, 1.0 / speed))

        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".indextts.partial.wav")
        if tmp.exists():
            tmp.unlink()

        payload = {
            "text": request.text,
            "spk_audio_prompt": str(ref_path.resolve()),
            "output_path": str(tmp.resolve()),
            **emo,
        }

        run = self._synthesize_http if self.endpoint else self._synthesize_local
        pieces = split_for_tts(request.text, self.max_chunk_chars)
        if len(pieces) <= 1:
            run({**payload, "pauses": list(request.pauses)} if request.pauses else payload)
        else:
            parts: list[Path] = []
            piece_pauses = rebase_pauses(list(request.pauses), pieces)
            try:
                for i, piece in enumerate(pieces):
                    part = tmp.with_name(f"{tmp.stem}.part{i}.wav")
                    parts.append(part)
                    body = {**payload, "text": piece, "output_path": str(part.resolve())}
                    if piece_pauses[i]:
                        body["pauses"] = piece_pauses[i]
                    run(body)
                join_wavs(parts, tmp, gap_ms=self.chunk_gap_ms)
            finally:
                for part in parts:
                    part.unlink(missing_ok=True)

        if not tmp.is_file() or tmp.stat().st_size < 64:
            raise IndexTTS2Error("IndexTTS produced no audio")

        return self._finish(tmp, dest)

    def _perform(self, request: SynthRequest, dest: Path) -> SynthResult:
        """Acted path: Qwen3-TTS performs the line, the server converts it to this voice."""
        ref = request.voice.reference_audio_path
        if not ref or not Path(ref).is_file():
            raise IndexTTS2Error(f"reference audio not found: {ref}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".indextts.partial.wav")
        tmp.unlink(missing_ok=True)
        warnings = self.performer.perform(
            text=request.text,
            acting=request.acting or {},
            voice_design_prompt=request.voice.voice_design_prompt or "",
            voice_reference=Path(ref),
            dest=tmp,
            pauses=list(request.pauses),
        )
        for w in warnings:
            print(f"[smartnarrator] acting: {w}", file=sys.stderr, flush=True)
        return self._finish(tmp, dest)

    def _finish(self, tmp: Path, dest: Path) -> SynthResult:
        final = self._maybe_resample(tmp, dest) if self.resample_output else tmp
        if final != dest and final.exists():
            if dest.exists():
                dest.unlink()
            final.replace(dest)
        elif tmp.exists() and tmp.resolve() != dest.resolve():
            if dest.exists():
                dest.unlink()
            tmp.replace(dest)

        import wave

        with wave.open(str(dest), "rb") as wf:
            actual_rate = wf.getframerate() or self.sample_rate
            duration_ms = int(round(1000 * wf.getnframes() / actual_rate))
        return SynthResult(
            wav_path=dest,
            duration_ms=duration_ms,
            sample_rate=actual_rate,
        )

    def _upload_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Swap local paths for WAV bytes; the server returns the result inline."""
        body = {k: v for k, v in payload.items() if k not in ("spk_audio_prompt", "output_path")}
        spk = Path(payload["spk_audio_prompt"])
        body["spk_audio_b64"] = encode_file(spk)
        body["spk_audio_name"] = spk.name
        emo = payload.get("emo_audio_prompt")
        if emo:
            body.pop("emo_audio_prompt", None)
            body["emo_audio_b64"] = encode_file(emo)
        body["return_audio"] = True
        return body

    def _synthesize_http(self, payload: dict[str, Any]) -> None:
        assert self.endpoint is not None
        url = f"{self.endpoint}/tts"
        upload = use_upload(self.endpoint, self.transfer)
        body = self._upload_payload(payload) if upload else payload
        # A remote server can crash and be restarted by its supervisor (or still be loading
        # the model); wait for it to come back rather than failing a long synth run.
        deadline = time.monotonic() + self.restart_wait_s
        attempt = 0
        dropped = 0
        while True:
            attempt += 1
            try:
                with httpx.Client(timeout=self.timeout_s) as client:
                    resp = client.post(url, json=body)
            except httpx.TransportError as exc:
                problem = f"IndexTTS HTTP error: {exc}"
                if isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError)):
                    # The server hung up on *this* request. Once is plausible (a restart);
                    # repeatedly means this text is what crashes it, so stop re-sending it.
                    dropped += 1
                    if dropped >= 3:
                        raise IndexTTS2Error(
                            f"{problem} (the server dropped the connection {dropped} times on the "
                            f"same {len(str(body.get('text', '')))}-character request; it is "
                            "probably crashing on it — check the server's memory/log)"
                        ) from exc
            except httpx.HTTPError as exc:
                raise IndexTTS2Error(f"IndexTTS HTTP error: {exc}") from exc
            else:
                if resp.status_code not in (502, 503, 504):
                    break
                problem = f"IndexTTS HTTP {resp.status_code}: {resp.text[:200]}"
            if time.monotonic() >= deadline:
                raise IndexTTS2Error(problem)
            print(
                f"[smartnarrator] {problem} — waiting for the TTS server to come back "
                f"(attempt {attempt})…",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(self.retry_interval_s)
        if resp.status_code != 200:
            raise IndexTTS2Error(
                f"IndexTTS HTTP {resp.status_code}: {resp.text[:800]}"
            )
        try:
            data = resp.json()
        except json.JSONDecodeError as exc:
            raise IndexTTS2Error(f"IndexTTS bad JSON: {resp.text[:400]}") from exc
        if not data.get("ok", True):
            raise IndexTTS2Error(data.get("error") or "IndexTTS returned ok=false")
        _warn_pauses(payload, data)
        if upload:
            audio = data.get("audio_b64")
            if not audio:
                raise IndexTTS2Error(
                    "IndexTTS server returned no audio_b64; update it "
                    "(git pull on the server machine) or set tts.transfer: path"
                )
            decode_to_file(audio, payload["output_path"])
            return
        out = data.get("output_path")
        expected = payload["output_path"]
        if out and Path(out).resolve() != Path(expected).resolve():
            # Server wrote elsewhere — copy into expected path.
            shutil.copy2(out, expected)

    def _synthesize_local(self, payload: dict[str, Any]) -> None:
        tts = self._ensure_local()
        kwargs = {
            "spk_audio_prompt": payload["spk_audio_prompt"],
            "text": payload["text"],
            "output_path": payload["output_path"],
            "verbose": False,
        }
        for key in (
            "emo_audio_prompt",
            "emo_alpha",
            "emo_vector",
            "use_emo_text",
            "emo_text",
            "duration_factor",
            "lang",
            "use_random",
        ):
            if key in payload:
                kwargs[key] = payload[key]
        tts.infer(**kwargs)
        if payload.get("pauses"):
            print(
                "[smartnarrator] pause marks need the IndexTTS HTTP server (tts.endpoint); "
                "in-process synthesis ignores them",
                file=sys.stderr,
                flush=True,
            )

    def _ensure_local(self) -> Any:
        if self._infer_fn is not None:
            return _InferProxy(self._infer_fn)
        if self._local_tts is not None:
            return self._local_tts
        if self.model_dir is None:
            raise IndexTTS2Error(
                "tts.engine=indextts2 requires tts.endpoint (HTTP server) "
                "or tts.model_dir (in-process IndexTTS checkout)"
            )
        model_dir = self.model_dir
        cfg = self.cfg_path or (model_dir / "config.yaml")
        if not cfg.is_file():
            raise IndexTTS2Error(f"IndexTTS config not found: {cfg}")

        # Prefer 2.5, fall back to 2.
        try:
            from indextts.infer_v2_5 import IndexTTS2 as TTS25  # type: ignore

            self._local_tts = TTS25(
                cfg_path=str(cfg),
                model_dir=str(model_dir),
                use_bf16=self.use_bf16,
            )
            return self._local_tts
        except ImportError:
            pass
        try:
            from indextts.infer_v2 import IndexTTS2 as TTS2  # type: ignore

            self._local_tts = TTS2(
                cfg_path=str(cfg),
                model_dir=str(model_dir),
                use_fp16=self.use_fp16,
                use_cuda_kernel=False,
                use_deepspeed=False,
            )
            return self._local_tts
        except ImportError as exc:
            raise IndexTTS2Error(
                "indextts package not importable in this environment; "
                "run the companion HTTP server from the index-tts checkout "
                "and set tts.endpoint"
            ) from exc

    def _maybe_resample(self, src: Path, dest: Path) -> Path:
        """Resample to configured sample_rate when ffmpeg is available."""
        import wave

        with wave.open(str(src), "rb") as wf:
            rate = wf.getframerate()
        if rate == self.sample_rate:
            return src

        from smartnarrator.audio.ffmpeg_util import find_ffmpeg

        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            # Keep native rate; mastering may need matching rates later.
            print(
                f"[smartnarrator] IndexTTS output {rate} Hz "
                f"(target {self.sample_rate}); ffmpeg missing — keeping native rate",
                file=sys.stderr,
                flush=True,
            )
            return src

        out = dest.with_suffix(".resampled.partial.wav")
        if out.exists():
            out.unlink()
        proc = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-y",
                "-i",
                str(src),
                "-ar",
                str(self.sample_rate),
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(out),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not out.is_file():
            print(
                f"[smartnarrator] resample failed; keeping {rate} Hz: "
                f"{(proc.stderr or '')[-200:]}",
                file=sys.stderr,
                flush=True,
            )
            return src
        src.unlink(missing_ok=True)
        return out


class _InferProxy:
    def __init__(self, fn: InferFn) -> None:
        self._fn = fn

    def infer(self, **kwargs: Any) -> Any:
        return self._fn(**kwargs)
