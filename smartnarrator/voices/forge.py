"""
Seed reference clip forge: render VoiceDesign takes for cast slots.

`qwen-tts` (Qwen3-TTS VoiceDesign) lives in its own venv under
`vendor/qwen-tts/` and runs as a subprocess (`tools/qwen_voicedesign_worker.py`),
the same isolation pattern as the vendored IndexTTS server. Raw takes are
normalized with our ffmpeg helper (24 kHz mono, -23 LUFS, gentle silence trim)
into `voices/<slot_slug>/candidates/take_<i>.wav`.

`take_1` is promoted to `voices/<slot_slug>/neutral.wav` only when the slot has
no clip at all; an existing `neutral.wav` or assigned clip is never overwritten.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, Sequence

from smartnarrator.audio.ffmpeg_util import normalize_beat_wav
from smartnarrator.log import utc_now
from smartnarrator.paths import REPO_ROOT

QWEN_VOICEDESIGN_MODEL = "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"
VENDOR_QWEN_TTS = REPO_ROOT / "vendor" / "qwen-tts"
WORKER_SCRIPT = REPO_ROOT / "tools" / "qwen_voicedesign_worker.py"

SEED_SAMPLE_RATE = 24000
DEFAULT_TAKES = 3
CANDIDATES_DIRNAME = "candidates"
NEUTRAL_CLIP = "neutral.wav"
# Reference clips outside this window clone poorly (too little / too much prosody).
TAKE_MIN_MS = 6000
TAKE_MAX_MS = 20000


class ForgeError(RuntimeError):
    """Seed clip generation failure."""


@dataclass(frozen=True)
class DesignRequest:
    """One VoiceDesign render handed to the isolated worker."""

    slot_slug: str
    take: int
    instruct: str
    text: str
    seed: int
    out_path: Path
    language: str = "English"

    def to_json(self) -> dict[str, Any]:
        return {
            "slot_slug": self.slot_slug,
            "take": self.take,
            "instruct": self.instruct,
            "text": self.text,
            "seed": self.seed,
            # The worker runs with cwd=vendor/qwen-tts, so relative paths would land there.
            "out_path": str(self.out_path.resolve()),
            "language": self.language,
        }


@dataclass
class DesignResult:
    out_path: Path
    ok: bool
    sample_rate: int | None = None
    error: str | None = None


class VoiceDesignRunner(Protocol):
    def generate(self, requests: Sequence[DesignRequest]) -> list[DesignResult]: ...


def is_qwen_tts_installed(project_dir: Path = VENDOR_QWEN_TTS) -> bool:
    return (project_dir / "pyproject.toml").is_file() and (project_dir / ".venv").is_dir()


class SubprocessVoiceDesignRunner:
    """Run all requests in one worker process so the model loads once."""

    def __init__(
        self,
        *,
        project_dir: Path = VENDOR_QWEN_TTS,
        model: str = QWEN_VOICEDESIGN_MODEL,
        device: str = "auto",
        worker_script: Path = WORKER_SCRIPT,
        timeout_s: float | None = None,
    ) -> None:
        self.project_dir = Path(project_dir)
        self.model = model
        self.device = device
        self.worker_script = Path(worker_script)
        self.timeout_s = timeout_s

    def generate(self, requests: Sequence[DesignRequest]) -> list[DesignResult]:
        if not requests:
            return []
        if not is_qwen_tts_installed(self.project_dir):
            raise ForgeError(
                f"qwen-tts venv not found at {self.project_dir}. "
                "Run: uv run smartnarrator qwen-tts-setup"
            )
        uv = shutil.which("uv")
        if not uv:
            raise ForgeError("uv not found on PATH")
        with tempfile.TemporaryDirectory(prefix="sn_voicedesign_") as tmp:
            jobs_path = Path(tmp) / "jobs.json"
            results_path = Path(tmp) / "results.json"
            jobs_path.write_text(
                json.dumps([r.to_json() for r in requests], ensure_ascii=False),
                encoding="utf-8",
            )
            cmd = [
                uv,
                "run",
                "python",
                str(self.worker_script.resolve()),
                "--jobs",
                str(jobs_path),
                "--results",
                str(results_path),
                "--model",
                self.model,
                "--device",
                self.device,
            ]
            print(
                f"[smartnarrator] VoiceDesign: {len(requests)} take(s) via {self.project_dir}",
                file=sys.stderr,
                flush=True,
            )
            env = os.environ.copy()
            env.pop("VIRTUAL_ENV", None)
            proc = subprocess.run(
                cmd,
                cwd=str(self.project_dir.resolve()),
                env=env,
                timeout=self.timeout_s,
                check=False,
            )
            if not results_path.is_file():
                raise ForgeError(f"VoiceDesign worker failed (exit {proc.returncode})")
            raw = json.loads(results_path.read_text(encoding="utf-8"))
        by_path = {str(Path(r["out_path"])): r for r in raw if isinstance(r, dict)}
        out: list[DesignResult] = []
        for req in requests:
            r = by_path.get(str(req.out_path.resolve()))
            if r is None:
                out.append(DesignResult(req.out_path, False, error="no result from worker"))
                continue
            out.append(
                DesignResult(
                    out_path=req.out_path,
                    ok=bool(r.get("ok")),
                    sample_rate=r.get("sample_rate"),
                    error=r.get("error"),
                )
            )
        return out


class HttpVoiceDesignRunner:
    """Render takes on a `voicedesign-serve` server (e.g. another machine); WAVs come back inline."""

    batch_size = 3

    def __init__(self, endpoint: str, *, timeout_s: float | None = 1800.0) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.timeout_s = timeout_s

    def generate(self, requests: Sequence[DesignRequest]) -> list[DesignResult]:
        import base64

        import httpx

        out: list[DesignResult] = []
        print(
            f"[smartnarrator] VoiceDesign: {len(requests)} take(s) via {self.endpoint}",
            file=sys.stderr,
            flush=True,
        )
        for i in range(0, len(requests), self.batch_size):
            batch = list(requests[i : i + self.batch_size])
            jobs = [
                {k: v for k, v in r.to_json().items() if k != "out_path"} for r in batch
            ]
            try:
                with httpx.Client(timeout=self.timeout_s) as client:
                    resp = client.post(f"{self.endpoint}/design", json={"jobs": jobs})
            except httpx.HTTPError as exc:
                raise ForgeError(f"VoiceDesign server unreachable at {self.endpoint}: {exc}") from exc
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if resp.status_code != 200 or not data.get("ok"):
                raise ForgeError(
                    f"VoiceDesign server error (HTTP {resp.status_code}): "
                    f"{data.get('error') or resp.text[:300]}"
                )
            results = data.get("results") or []
            for req, res in zip(batch, results + [None] * (len(batch) - len(results))):
                if not isinstance(res, dict):
                    out.append(DesignResult(req.out_path, False, error="no result from server"))
                    continue
                if not res.get("ok") or not res.get("audio_b64"):
                    out.append(DesignResult(req.out_path, False, error=res.get("error") or "no audio"))
                    continue
                req.out_path.parent.mkdir(parents=True, exist_ok=True)
                req.out_path.write_bytes(base64.b64decode(res["audio_b64"]))
                out.append(DesignResult(req.out_path, True, sample_rate=res.get("sample_rate")))
            print(
                f"[smartnarrator] voicedesign — take {len(out)}/{len(requests)} ({batch[-1].slot_slug})",
                file=sys.stderr,
                flush=True,
            )
        return out


def runner_for_config(cfg: Any) -> VoiceDesignRunner:
    """Remote server when `voicedesign.endpoint` is set, else the local vendor/qwen-tts worker."""
    vd = getattr(cfg, "voicedesign", None)
    if vd is not None and vd.endpoint:
        return HttpVoiceDesignRunner(vd.endpoint, timeout_s=vd.timeout_s)
    return SubprocessVoiceDesignRunner(
        device=vd.device if vd is not None else "auto",
        timeout_s=vd.timeout_s if vd is not None else None,
    )


@dataclass
class ForgePlan:
    """Takes to render for one slot (built before the shared worker call)."""

    slot_slug: str
    slot_dir: Path
    instruct: str
    text: str
    requests: list[DesignRequest] = field(default_factory=list)


def norm_clip_path(p: str | Path) -> str:
    try:
        return str(Path(p).resolve()).replace("\\", "/").casefold()
    except OSError:
        return str(p).replace("\\", "/").casefold()


def free_take_paths(
    candidates_dir: Path, count: int, *, protected: set[str] | frozenset[str] = frozenset()
) -> list[Path]:
    """`take_<i>.wav` paths, skipping any index currently assigned as a voice clip."""
    out: list[Path] = []
    i = 1
    while len(out) < count:
        p = candidates_dir / f"take_{i}.wav"
        if norm_clip_path(p) not in protected:
            out.append(p)
        i += 1
    return out


def pick_seeds(count: int, *, base_seed: int | None = None) -> list[int]:
    base = base_seed if base_seed is not None else secrets.randbelow(2**31 - 10_000)
    return [int(base) + i * 7919 for i in range(count)]


def plan_slot_takes(
    *,
    slot_slug: str,
    slot_dir: Path,
    instruct: str,
    text: str,
    takes: int = DEFAULT_TAKES,
    seeds: Sequence[int] | None = None,
    language: str = "English",
    protected_paths: set[str] | frozenset[str] = frozenset(),
) -> ForgePlan:
    if takes < 1:
        raise ForgeError("takes must be >= 1")
    if not instruct.strip() or not text.strip():
        raise ForgeError(f"{slot_slug}: voice_design_prompt and sample_line are required")
    seed_list = list(seeds) if seeds is not None else pick_seeds(takes)
    if len(seed_list) < takes:
        raise ForgeError(f"{slot_slug}: need {takes} seeds, got {len(seed_list)}")
    cand_dir = slot_dir / CANDIDATES_DIRNAME
    raw_dir = cand_dir / "_raw"
    plan = ForgePlan(slot_slug=slot_slug, slot_dir=slot_dir, instruct=instruct, text=text)
    for i, final in enumerate(free_take_paths(cand_dir, takes, protected=protected_paths)):
        plan.requests.append(
            DesignRequest(
                slot_slug=slot_slug,
                take=i + 1,
                instruct=instruct,
                text=text,
                seed=int(seed_list[i]),
                out_path=raw_dir / final.name,
                language=language,
            )
        )
    return plan


def finalize_slot_takes(
    plan: ForgePlan,
    results: Sequence[DesignResult],
    *,
    target_lufs: float = -23.0,
    true_peak_dbfs: float = -3.0,
    lra: float = 11.0,
    silence_threshold_db: float = -55.0,
    sample_rate: int = SEED_SAMPLE_RATE,
    ffmpeg_path: str | None = None,
) -> list[dict[str, Any]]:
    """Normalize raw worker output into `candidates/take_<i>.wav`."""
    by_raw = {str(r.out_path): r for r in results}
    cand_dir = plan.slot_dir / CANDIDATES_DIRNAME
    takes: list[dict[str, Any]] = []
    for req in plan.requests:
        res = by_raw.get(str(req.out_path))
        final = cand_dir / req.out_path.name
        entry: dict[str, Any] = {
            "take": req.take,
            "seed": req.seed,
            "path": str(final.resolve()).replace("\\", "/"),
        }
        if res is None or not res.ok or not req.out_path.is_file():
            entry["ok"] = False
            entry["error"] = (res.error if res else None) or "worker produced no audio"
            takes.append(entry)
            continue
        try:
            duration_ms, rate = normalize_beat_wav(
                req.out_path,
                final,
                sample_rate=sample_rate,
                target_lufs=target_lufs,
                true_peak_dbfs=true_peak_dbfs,
                lra=lra,
                trim_silence=True,
                silence_threshold_db=silence_threshold_db,
                ffmpeg_path=ffmpeg_path,
            )
        except Exception as exc:  # noqa: BLE001 — record per-take failure
            entry["ok"] = False
            entry["error"] = f"normalize failed: {exc}"
            takes.append(entry)
            continue
        try:
            from smartnarrator.audio.refprep import compact_reference_silences
            from smartnarrator.tts.stub import read_wav_duration_ms

            if compact_reference_silences(final) > 0:
                duration_ms = read_wav_duration_ms(final)
        except Exception:  # noqa: BLE001
            pass
        entry.update({"ok": True, "duration_ms": duration_ms, "sample_rate": rate})
        if duration_ms < TAKE_MIN_MS or duration_ms > TAKE_MAX_MS:
            entry["warning"] = (
                f"take is {duration_ms / 1000:.1f}s; aim for 10-15s "
                "(edit sample_line in casting.json and regenerate)"
            )
        takes.append(entry)
        try:
            req.out_path.unlink()
        except OSError:
            pass
    raw_dir = cand_dir / "_raw"
    try:
        if raw_dir.is_dir() and not any(raw_dir.iterdir()):
            raw_dir.rmdir()
    except OSError:
        pass
    return takes


def promote_first_take(
    *,
    slot_dir: Path,
    takes: Sequence[dict[str, Any]],
    has_assigned_clip: bool,
    locked: bool = False,
) -> dict[str, Any]:
    """
    Copy the first successful take to `<slot_dir>/neutral.wav` when the slot has
    no clip yet. Never overwrites an existing neutral clip or an assigned voice.
    """
    neutral = slot_dir / NEUTRAL_CLIP
    if locked:
        return {"promoted": False, "reason": "slot is locked"}
    if neutral.exists():
        return {
            "promoted": False,
            "reason": "neutral.wav already exists",
            "path": str(neutral.resolve()).replace("\\", "/"),
        }
    if has_assigned_clip:
        return {"promoted": False, "reason": "slot already has an assigned clip"}
    first = next((t for t in takes if t.get("ok")), None)
    if first is None:
        return {"promoted": False, "reason": "no successful take"}
    src = Path(first["path"])
    from smartnarrator.audio.refprep import prepare_slot_reference_clips

    clips = prepare_slot_reference_clips(src, slot_dir, overwrite_whisper=False)
    return {
        "promoted": True,
        "take": first["take"],
        "path": clips["neutral"],
        "whisper_path": clips.get("whisper"),
    }


def forge_record(
    plan: ForgePlan,
    takes: Sequence[dict[str, Any]],
    promotion: dict[str, Any],
    *,
    model: str = QWEN_VOICEDESIGN_MODEL,
) -> dict[str, Any]:
    """Block stored under `casting.json["forge"]`."""
    return {
        "generated_at": utc_now(),
        "model": model,
        "voice_design_prompt": plan.instruct,
        "sample_line": plan.text,
        "seeds": [r.seed for r in plan.requests],
        "takes": list(takes),
        "promotion": promotion,
    }
