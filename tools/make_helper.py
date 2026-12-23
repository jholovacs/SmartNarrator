#!/usr/bin/env python3
"""Stdlib-only helper behind the Makefile (runs before the project venv exists).

  check   verify python / uv / ffmpeg, the LLM endpoint, and any TTS servers
  config  create config.yaml from config.example.yaml (or update it with --force)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config.yaml"
EXAMPLE = ROOT / "config.example.yaml"
DEFAULT_BASE_URL = "http://localhost:11434/v1"
DEFAULT_CASTING_MODEL = "qwen3:14b"
MIN_PYTHON = (3, 11)
TRANSFER_MODES = ("auto", "path", "upload")
LOCAL_WORDS = {"local", "none", "null", "off"}


# ------------------------------------------------------------------ yaml (line-based)
# Only top-level `section:` blocks with two-space-indented scalar keys are touched,
# so comments and the rest of the user's file survive edits verbatim.

_SECTION_RE = re.compile(r"^([A-Za-z_][\w-]*):\s*(#.*)?$")


def _section_bounds(lines: list[str], section: str) -> tuple[int, int] | None:
    start = None
    for i, line in enumerate(lines):
        m = _SECTION_RE.match(line.rstrip("\r\n"))
        if m:
            if start is not None:
                return start, i
            if m.group(1) == section:
                start = i
    return (start, len(lines)) if start is not None else None


def _key_re(key: str) -> re.Pattern[str]:
    return re.compile(rf"^(  {re.escape(key)}:[ \t]*)(\"[^\"]*\"|'[^']*'|[^#\r\n]*?)([ \t]*#.*)?(\r?\n)?$")


def get_value(text: str, section: str, key: str) -> str | None:
    lines = text.splitlines(keepends=True)
    bounds = _section_bounds(lines, section)
    if not bounds:
        return None
    pat = _key_re(key)
    for line in lines[bounds[0] + 1 : bounds[1]]:
        m = pat.match(line)
        if m:
            raw = m.group(2).strip()
            if raw in ("", "null", "~"):
                return None
            if raw[:1] in "\"'" and raw[-1:] == raw[:1]:
                return raw[1:-1]
            return raw
    return None


def _yaml_scalar(value: str | None) -> str:
    return "null" if value is None else json.dumps(value)


def set_value(text: str, section: str, key: str, value: str | None) -> str:
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in text else "\n"
    rendered = _yaml_scalar(value)
    bounds = _section_bounds(lines, section)
    if not bounds:
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += newline
        lines += [newline, f"{section}:{newline}", f"  {key}: {rendered}{newline}"]
        return "".join(lines)
    pat = _key_re(key)
    for i in range(bounds[0] + 1, bounds[1]):
        m = pat.match(lines[i])
        if m:
            lines[i] = f"{m.group(1)}{rendered}{m.group(3) or ''}{m.group(4) or ''}"
            return "".join(lines)
    lines.insert(bounds[0] + 1, f"  {key}: {rendered}{newline}")
    return "".join(lines)


# ------------------------------------------------------------------ config


def _clean(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


def plan_config(text: str, args: argparse.Namespace) -> dict[tuple[str, str], str | None]:
    """Values to write; blank variables keep what the file already has."""
    llm_model = _clean(args.llm_model)
    plan: dict[tuple[str, str], str | None] = {}
    base_url = _clean(args.llm_base_url)
    if base_url:
        plan[("llm", "base_url")] = base_url.rstrip("/")
    if args.llm_api_key is not None and args.llm_api_key.strip():
        plan[("llm", "api_key")] = args.llm_api_key.strip()
    if llm_model:
        plan[("llm", "model_name")] = llm_model
    director = _clean(args.director_model)
    if director:
        # null = follow llm.model_name, which is the documented default.
        plan[("pipeline", "director_model")] = None if director == llm_model else director
    casting = _clean(args.casting_model) or llm_model
    if casting:
        plan[("casting", "model_name")] = casting
    elif get_value(text, "casting", "model_name") is None:
        plan[("casting", "model_name")] = DEFAULT_CASTING_MODEL
    tts = _clean(getattr(args, "tts_endpoint", ""))
    if tts:
        plan[("tts", "endpoint")] = tts.rstrip("/")
    transfer = _clean(getattr(args, "tts_transfer", ""))
    if transfer:
        if transfer not in TRANSFER_MODES:
            raise SystemExit(f"TTS_TRANSFER must be one of {', '.join(TRANSFER_MODES)}")
        plan[("tts", "transfer")] = transfer
    vd = _clean(getattr(args, "voicedesign_endpoint", ""))
    if vd:
        # "local" = run VoiceDesign on this machine (vendor/qwen-tts).
        plan[("voicedesign", "endpoint")] = None if vd.casefold() in LOCAL_WORDS else vd.rstrip("/")
    return plan


def cmd_config(args: argparse.Namespace) -> int:
    if CONFIG.exists() and not args.force:
        print(f"config.yaml exists - left unchanged ({CONFIG}).")
        print("  To apply LLM settings to it:  make config FORCE_CONFIG=1 LLM_MODEL=...")
        _print_summary(CONFIG.read_text(encoding="utf-8"))
        return 0
    created = not CONFIG.exists()
    if created:
        if not EXAMPLE.is_file():
            print(f"error: {EXAMPLE} not found", file=sys.stderr)
            return 1
        text = EXAMPLE.read_text(encoding="utf-8")
        if not _clean(args.llm_base_url):
            args.llm_base_url = DEFAULT_BASE_URL
    else:
        text = CONFIG.read_text(encoding="utf-8")
    plan = plan_config(text, args)
    new_text = text
    for (section, key), value in plan.items():
        new_text = set_value(new_text, section, key, value)
    if created:
        CONFIG.write_text(new_text, encoding="utf-8")
        print(f"Created {CONFIG} from config.example.yaml")
    elif new_text != text:
        backup = CONFIG.with_suffix(".yaml.bak")
        shutil.copyfile(CONFIG, backup)
        CONFIG.write_text(new_text, encoding="utf-8")
        print(f"Updated {CONFIG} (previous copy: {backup.name})")
    else:
        print("config.yaml already matches - nothing to change.")
    _print_summary(new_text)
    if created and not _clean(args.llm_model):
        print("  Set the model your server actually has:  make config FORCE_CONFIG=1 LLM_MODEL=qwen3:14b")
    return 0


def _print_summary(text: str) -> None:
    llm_model = get_value(text, "llm", "model_name")
    director = get_value(text, "pipeline", "director_model")
    print(f"  llm.base_url             = {get_value(text, 'llm', 'base_url')}")
    print(f"  llm.api_key              = {'(set)' if get_value(text, 'llm', 'api_key') else '(none)'}")
    print(f"  llm.model_name           = {llm_model}")
    print(f"  pipeline.director_model  = {director or f'(llm.model_name: {llm_model})'}")
    print(f"  casting.model_name       = {get_value(text, 'casting', 'model_name')}")
    print(f"  tts.endpoint             = {get_value(text, 'tts', 'endpoint')}")
    print(f"  tts.transfer             = {get_value(text, 'tts', 'transfer') or 'auto'}")
    print(f"  voicedesign.endpoint     = {get_value(text, 'voicedesign', 'endpoint') or '(local vendor/qwen-tts)'}")


# ------------------------------------------------------------------ check


def _find_ffmpeg() -> str | None:
    sys.path.insert(0, str(ROOT))
    try:
        from smartnarrator.audio.ffmpeg_util import find_ffmpeg  # same lookup as the app

        return find_ffmpeg()
    except Exception:
        return os.environ.get("SMARTNARRATOR_FFMPEG") or shutil.which("ffmpeg")
    finally:
        sys.path.pop(0)


def _version(cmd: list[str]) -> str:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (out.stdout or out.stderr).strip().splitlines()[0] if out.returncode == 0 else ""


def _venv_python() -> Path:
    if os.name == "nt":
        return ROOT / ".venv" / "Scripts" / "python.exe"
    return ROOT / ".venv" / "bin" / "python"


def _probe_llm(base_url: str, api_key: str | None) -> tuple[bool, str, list[str]]:
    req = urllib.request.Request(base_url.rstrip("/") + "/models")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code} from {req.full_url}", []
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        return False, f"cannot reach {req.full_url} ({reason})", []
    models = [str(m.get("id")) for m in body.get("data", []) if isinstance(m, dict)]
    return True, f"{len(models)} model(s) at {req.full_url}", models


def _probe_health(endpoint: str) -> tuple[bool, str]:
    """GET <endpoint>/health of an IndexTTS or VoiceDesign server."""
    url = endpoint.rstrip("/") + "/health"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, f"cannot reach {url} ({getattr(exc, 'reason', exc)})"
    state = "ready" if body.get("ready") else f"loading{': ' + body['error'] if body.get('error') else ''}"
    device = f" on {body['device']}" if body.get("device") else ""
    return bool(body.get("ready")), f"{body.get('engine', 'server')} {state}{device} at {endpoint}"


def cmd_check(args: argparse.Namespace) -> int:
    failures = 0

    def report(ok: bool | None, name: str, detail: str) -> None:
        nonlocal failures
        tag = {True: " ok ", False: "FAIL", None: "warn"}[ok]
        print(f"[{tag}] {name:<15} {detail}")
        if ok is False:
            failures += 1

    venv_py = _venv_python()
    if venv_py.is_file():
        ver = _version([str(venv_py), "--version"])
        m = re.search(r"(\d+)\.(\d+)", ver)
        ok = bool(m) and (int(m.group(1)), int(m.group(2))) >= MIN_PYTHON
        report(ok, "python", f"{ver} (.venv)" if ok else f"{ver or 'unknown'} in .venv; need 3.11+")
    else:
        found = _version(["uv", "python", "find", ">=3.11"])
        report(
            None if not found else True,
            "python",
            found or "no 3.11+ interpreter yet - `uv sync` (make setup) will download one",
        )

    uv = _version(["uv", "--version"])
    report(bool(uv), "uv", uv or "not found - https://docs.astral.sh/uv/getting-started/installation/")

    ffmpeg = _find_ffmpeg()
    if ffmpeg:
        report(True, "ffmpeg", f"{_version([ffmpeg, '-version'])[:60]}  [{ffmpeg}]")
    else:
        report(False, "ffmpeg", "not found on PATH (or set SMARTNARRATOR_FFMPEG=/path/to/ffmpeg)")

    text = CONFIG.read_text(encoding="utf-8") if CONFIG.is_file() else ""
    base_url = _clean(args.llm_base_url) or get_value(text, "llm", "base_url") or DEFAULT_BASE_URL
    api_key = _clean(args.llm_api_key) or get_value(text, "llm", "api_key")
    ok, detail, models = _probe_llm(base_url, api_key)
    report(ok, "llm", detail)
    if ok:
        wanted = {
            "llm.model_name": _clean(args.llm_model) or get_value(text, "llm", "model_name"),
            "director_model": _clean(args.director_model) or get_value(text, "pipeline", "director_model"),
            "casting.model": _clean(args.casting_model) or get_value(text, "casting", "model_name"),
        }
        for label, model in wanted.items():
            if model:
                hit = model in models or f"{model}:latest" in models
                report(hit or None, label, model if hit else f"{model} is not listed by the server")

    tts_ep = _clean(getattr(args, "tts_endpoint", "")) or get_value(text, "tts", "endpoint")
    if tts_ep and (get_value(text, "tts", "engine") or "stub") != "stub":
        ok, detail = _probe_health(tts_ep)
        report(ok or None, "tts server", detail if ok else f"{detail} (start it: make serve-tts)")
    vd_raw = _clean(getattr(args, "voicedesign_endpoint", ""))
    vd_ep = None if (vd_raw or "").casefold() in LOCAL_WORDS else vd_raw
    vd_ep = vd_ep or (None if vd_raw else get_value(text, "voicedesign", "endpoint"))
    if vd_ep:
        ok, detail = _probe_health(vd_ep)
        report(ok or None, "voicedesign", detail if ok else f"{detail} (start it: make serve-voicedesign)")

    if not CONFIG.is_file():
        report(None, "config", "config.yaml missing - `make setup` creates it")
    print("All required checks passed." if not failures else f"{failures} required check(s) failed.")
    return 1 if failures else 0


# ------------------------------------------------------------------ main


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("check", "config"):
        p = sub.add_parser(name)
        p.add_argument("--llm-base-url", default="")
        p.add_argument("--llm-api-key", default=None)
        p.add_argument("--llm-model", default="")
        p.add_argument("--director-model", default="")
        p.add_argument("--casting-model", default="")
        p.add_argument("--tts-endpoint", default="")
        p.add_argument("--tts-transfer", default="")
        p.add_argument("--voicedesign-endpoint", default="")
        if name == "config":
            p.add_argument("--force", action="store_true", help="edit an existing config.yaml")
    args = parser.parse_args(argv)
    return cmd_check(args) if args.cmd == "check" else cmd_config(args)


if __name__ == "__main__":
    raise SystemExit(main())
