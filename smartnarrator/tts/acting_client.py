"""Perform a line: Qwen3-TTS acts it, the IndexTTS server converts it to the character's voice."""

from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from smartnarrator import acting as acting_mod


class ActingError(RuntimeError):
    """Raised when a performance cannot be produced."""


def slot_voice_prompt(reference_audio_path: str | Path | None) -> str:
    """The VoiceDesign description saved next to a character's reference clip (casting.json)."""
    if not reference_audio_path:
        return ""
    path = Path(reference_audio_path).parent / "casting.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    spec = doc.get("spec") if isinstance(doc, dict) else None
    prompt = (spec or {}).get("voice_design_prompt") if isinstance(spec, dict) else ""
    return str(prompt or "").strip()


class ActingPerformer:
    """
    Two HTTP hops, both on the TTS machine:

    1. ``POST {qwen_endpoint}/design``: Qwen3-TTS acts `text` following the delivery note.
    2. ``POST {tts_endpoint}/perform``: IndexTTS converts that read into the character's voice,
       keeps its intonation, and applies the stress marks to the exact words.
    """

    def __init__(
        self,
        *,
        qwen_endpoint: str,
        tts_endpoint: str,
        timeout_s: float = 600.0,
        restart_wait_s: float = 240.0,
        retry_interval_s: float = 10.0,
    ) -> None:
        self.qwen_endpoint = qwen_endpoint.rstrip("/")
        self.tts_endpoint = tts_endpoint.rstrip("/")
        self.timeout_s = timeout_s
        self.restart_wait_s = restart_wait_s
        self.retry_interval_s = retry_interval_s

    def perform(
        self,
        *,
        text: str,
        acting: dict[str, Any],
        voice_design_prompt: str,
        voice_reference: Path,
        dest: Path,
        pauses: list[dict[str, int]] | None = None,
    ) -> list[str]:
        """Write the finished line to `dest`; returns warnings (for example a mark not found)."""
        source_path = acting.get("source_path")
        if source_path:
            # The operator's own reading is the performance: convert it, no Qwen, no stress edits.
            return self._convert(Path(source_path).read_bytes(), text, [], voice_reference, dest, pauses)
        if not voice_design_prompt:
            raise ActingError(
                "no voice description for this character: cast the voice (a casting.json with a "
                "voice_design_prompt must sit next to its reference clip)"
            )
        spoken = acting_mod.qwen_text(text, acting)
        seed = acting_mod.seed_for(text, acting)
        design = self._post(
            f"{self.qwen_endpoint}/design",
            {
                "jobs": [
                    {
                        "instruct": acting_mod.instruct(voice_design_prompt, acting.get("note", "")),
                        "text": spoken,
                        "seed": seed,
                        "language": "English",
                    }
                ]
            },
            what="Qwen3-TTS (acting)",
        )
        results = design.get("results") or []
        first = results[0] if results else {}
        if not isinstance(first, dict) or not first.get("ok") or not first.get("audio_b64"):
            raise ActingError(f"Qwen3-TTS produced no audio: {first.get('error') if isinstance(first, dict) else first}")

        return self._convert(
            base64.b64decode(first["audio_b64"]),
            text,
            acting_mod.server_edits(text, acting),
            voice_reference,
            dest,
            pauses,
        )

    def transcribe(self, audio: bytes) -> str:
        """Speech to text on the TTS machine (Whisper)."""
        data = self._post(
            f"{self.tts_endpoint}/transcribe",
            {"audio_b64": base64.b64encode(audio).decode("ascii")},
            what="IndexTTS /transcribe",
        )
        return str(data.get("text") or "").strip()

    def analyze(self, audio: bytes, text: str) -> dict[str, Any]:
        """Per-word pitch / loudness / timing of a recorded read of `text`."""
        data = self._post(
            f"{self.tts_endpoint}/analyze",
            {"audio_b64": base64.b64encode(audio).decode("ascii"), "text": text},
            what="IndexTTS /analyze",
        )
        return dict(data.get("analysis") or {})

    def _convert(
        self,
        source: bytes,
        text: str,
        edits: list[dict[str, Any]],
        voice_reference: Path,
        dest: Path,
        pauses: list[dict[str, int]] | None = None,
    ) -> list[str]:
        data = self._post(
            f"{self.tts_endpoint}/perform",
            {
                "source_audio_b64": base64.b64encode(source).decode("ascii"),
                "spk_audio_b64": base64.b64encode(Path(voice_reference).read_bytes()).decode("ascii"),
                "text": text,
                "edits": edits,
                **({"pauses": pauses} if pauses else {}),
            },
            what="IndexTTS /perform",
        )
        if not data.get("audio_b64"):
            raise ActingError("IndexTTS /perform returned no audio")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(base64.b64decode(data["audio_b64"]))
        return [str(w) for w in data.get("warnings") or []]

    def _post(self, url: str, body: dict[str, Any], *, what: str) -> dict[str, Any]:
        """POST JSON; wait out a server restart (502/503/504 or dropped connection)."""
        deadline = time.monotonic() + self.restart_wait_s
        attempt = 0
        while True:
            attempt += 1
            try:
                with httpx.Client(timeout=self.timeout_s) as client:
                    resp = client.post(url, json=body)
            except httpx.TransportError as exc:
                problem = f"{what} unreachable: {exc}"
            except httpx.HTTPError as exc:
                raise ActingError(f"{what} HTTP error: {exc}") from exc
            else:
                if resp.status_code not in (502, 503, 504):
                    if resp.status_code == 404 and url.endswith(("/perform", "/transcribe", "/analyze")):
                        raise ActingError(
                            f"the IndexTTS server has no /{url.rsplit('/', 1)[-1]} endpoint; it runs an "
                            "older tools/indextts2_server.py. Update the repo on the server machine and "
                            "restart it (make serve-engines)"
                        )
                    try:
                        data = resp.json()
                    except ValueError:
                        data = {}
                    if resp.status_code != 200 or not data.get("ok", True):
                        raise ActingError(
                            f"{what} failed (HTTP {resp.status_code}): "
                            f"{data.get('error') or resp.text[:300]}"
                        )
                    return data
                problem = f"{what} HTTP {resp.status_code}"
            if time.monotonic() >= deadline:
                if "unreachable" in problem:
                    problem += (
                        f" — is the server running? On one machine start both engines with "
                        f"`make serve-engines`; otherwise check the endpoint in config.yaml ({url})"
                    )
                raise ActingError(problem)
            print(
                f"[smartnarrator] {problem} — waiting for the server to come back (attempt {attempt})…",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(self.retry_interval_s)
