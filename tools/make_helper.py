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
LOCAL_TTS_ENDPOINT = "http://127.0.0.1:9880"
LOCAL_VOICEDESIGN_ENDPOINT = "http://127.0.0.1:9881"
TTS_ENGINES = ("stub", "indextts2")
ACTING_ROUTES = ("/perform", "/transcribe", "/analyze")
TRUE_WORDS = {"1", "yes", "true", "on"}
FALSE_WORDS = {"0", "no", "false", "off"}
INHERIT_WORDS = {"default", "inherit", "none", "null"}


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


def _yaml_scalar(value: str | bool | None) -> str:
    return "null" if value is None else json.dumps(value)


def set_value(text: str, section: str, key: str, value: str | bool | None) -> str:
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


def _clean_urls(value: str | None) -> str | None:
    parts = [u.strip().rstrip("/") for u in (value or "").split(",") if u.strip()]
    return ",".join(parts) or None


def get_list(text: str, section: str, key: str) -> list[str]:
    """Read a two-space-indented YAML sequence (`  key:\n    - item`)."""
    lines = text.splitlines()
    bounds = _section_bounds([ln + "\n" for ln in lines], section)
    if not bounds:
        return []
    head_re = re.compile(rf"^  {re.escape(key)}:[ \t]*(#.*)?$")
    item_re = re.compile(r"^    -[ \t]+(\"[^\"]*\"|'[^']*'|[^#\r\n]+?)([ \t]*#.*)?$")
    items: list[str] = []
    in_list = False
    for line in lines[bounds[0] + 1 : bounds[1]]:
        if not in_list:
            if head_re.match(line):
                in_list = True
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = item_re.match(line)
        if not m:
            break
        raw = m.group(1).strip()
        if raw[:1] in "\"'" and raw[-1:] == raw[:1]:
            raw = raw[1:-1]
        if raw:
            items.append(raw)
    return items


def _split_endpoints(base_url: str | None, base_urls: list[str] | None = None) -> list[str]:
    src = base_urls if base_urls else (str(base_url or "").split(","))
    out: list[str] = []
    for item in src:
        u = item.strip().rstrip("/")
        if u and u not in out:
            out.append(u)
    return out


def plan_config(text: str, args: argparse.Namespace) -> dict[tuple[str, str], str | bool | None]:
    """Values to write; blank variables keep what the file already has."""
    llm_model = _clean(args.llm_model)
    plan: dict[tuple[str, str], str | bool | None] = {}
    base_url = _clean_urls(args.llm_base_url)
    if base_url:
        plan[("llm", "base_url")] = base_url
    if args.llm_api_key is not None and args.llm_api_key.strip():
        plan[("llm", "api_key")] = args.llm_api_key.strip()
    if llm_model:
        plan[("llm", "model_name")] = llm_model
    director = _clean(args.director_model)
    if director:
        # null = follow llm.model_name, which is the documented default.
        plan[("pipeline", "director_model")] = None if director == llm_model else director
    dir_url = _clean(getattr(args, "director_base_url", ""))
    if dir_url:
        plan[("director", "base_url")] = (
            None if dir_url.casefold() in INHERIT_WORDS else _clean_urls(dir_url)
        )
    dir_key = getattr(args, "director_api_key", None)
    if dir_key is not None and dir_key.strip():
        plan[("director", "api_key")] = (
            None if dir_key.strip().casefold() in INHERIT_WORDS else dir_key.strip()
        )
    casting = _clean(args.casting_model) or llm_model
    if casting:
        plan[("casting", "model_name")] = casting
    elif get_value(text, "casting", "model_name") is None:
        plan[("casting", "model_name")] = DEFAULT_CASTING_MODEL
    cast_url = _clean(getattr(args, "casting_base_url", ""))
    if cast_url:
        plan[("casting", "base_url")] = (
            None if cast_url.casefold() in INHERIT_WORDS else _clean_urls(cast_url)
        )
    cast_key = getattr(args, "casting_api_key", None)
    if cast_key is not None and cast_key.strip():
        plan[("casting", "api_key")] = (
            None if cast_key.strip().casefold() in INHERIT_WORDS else cast_key.strip()
        )
    tts = _clean(getattr(args, "tts_endpoint", ""))
    if tts:
        # "local" = the IndexTTS server on this machine (make serve-engines / serve-tts).
        plan[("tts", "endpoint")] = LOCAL_TTS_ENDPOINT if tts.casefold() in LOCAL_WORDS else tts.rstrip("/")
    engine = _clean(getattr(args, "tts_engine", ""))
    if engine:
        if engine not in TTS_ENGINES:
            raise SystemExit(f"TTS_ENGINE must be one of {', '.join(TTS_ENGINES)}")
        plan[("tts", "engine")] = engine
    acting = (_clean(getattr(args, "acting", "")) or "").casefold()
    if acting:
        if acting not in TRUE_WORDS | FALSE_WORDS:
            raise SystemExit("ACTING must be 1 or 0")
        plan[("tts", "acting")] = acting in TRUE_WORDS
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
    llm_url = get_value(text, "llm", "base_url")
    llm_urls = get_list(text, "llm", "base_urls")
    llm_model = get_value(text, "llm", "model_name")
    director = get_value(text, "director", "model_name") or get_value(text, "pipeline", "director_model")
    dir_url = get_value(text, "director", "base_url")
    dir_urls = get_list(text, "director", "base_urls")
    cast_url = get_value(text, "casting", "base_url")
    cast_urls = get_list(text, "casting", "base_urls")
    print(f"  llm.base_url             = {', '.join(llm_urls) if llm_urls else llm_url}")
    print(f"  llm.api_key              = {'(set)' if get_value(text, 'llm', 'api_key') else '(none)'}")
    print(f"  llm.model_name           = {llm_model}")
    print(f"  director.base_url        = {', '.join(dir_urls) if dir_urls else (dir_url or '(llm.base_url)')}")
    print(f"  pipeline.director_model  = {director or f'(llm.model_name: {llm_model})'}")
    print(f"  casting.base_url         = {', '.join(cast_urls) if cast_urls else (cast_url or '(llm.base_url)')}")
    print(f"  casting.model_name       = {get_value(text, 'casting', 'model_name')}")
    print(f"  tts.endpoint             = {get_value(text, 'tts', 'endpoint')}")
    print(f"  tts.transfer             = {get_value(text, 'tts', 'transfer') or 'auto'}")
    print(f"  voicedesign.endpoint     = {get_value(text, 'voicedesign', 'endpoint') or '(local vendor/qwen-tts)'}")
    print(f"  tts.engine               = {get_value(text, 'tts', 'engine') or 'stub'}")
    print(f"  tts.acting               = {get_value(text, 'tts', 'acting') or 'false'}")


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


def _health(endpoint: str) -> dict | None:
    try:
        with urllib.request.urlopen(endpoint.rstrip("/") + "/health", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _probe_health(endpoint: str) -> tuple[bool, str]:
    """GET <endpoint>/health of an IndexTTS or VoiceDesign server."""
    url = endpoint.rstrip("/") + "/health"
    body = _health(endpoint)
    if body is None:
        return False, f"cannot reach {url}"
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
    base_raw = _clean(args.llm_base_url)
    base_eps = _split_endpoints(
        base_raw or get_value(text, "llm", "base_url") or DEFAULT_BASE_URL,
        None if base_raw else get_list(text, "llm", "base_urls"),
    )
    api_key = _clean(args.llm_api_key) or get_value(text, "llm", "api_key")
    llm_model = _clean(args.llm_model) or get_value(text, "llm", "model_name")

    probe_cache: dict[tuple[str, str], tuple[bool, str, list[str]]] = {}

    def probe_cached(url: str, key: str | None) -> tuple[bool, str, list[str]]:
        ck = (url, key or "")
        if ck not in probe_cache:
            probe_cache[ck] = _probe_llm(url, key)
        return probe_cache[ck]

    def resolve_role_eps(arg_val: str | None, section: str, url_key: str = "base_url", list_key: str = "base_urls") -> list[str]:
        cleaned = _clean(arg_val)
        if cleaned:
            return base_eps if cleaned.casefold() in INHERIT_WORDS else _split_endpoints(cleaned)
        lst = get_list(text, section, list_key)
        val = get_value(text, section, url_key)
        return _split_endpoints(val, lst) if (lst or val) else base_eps

    def resolve_role_key(arg_val: str | None, section: str, key_name: str = "api_key") -> str | None:
        cleaned = _clean(arg_val)
        if cleaned:
            return api_key if cleaned.casefold() in INHERIT_WORDS else cleaned
        val = get_value(text, section, key_name)
        return val if val is not None else api_key

    # Primary LLM server(s) are required.
    for i, ep in enumerate(base_eps):
        ok, detail, _models = probe_cached(ep, api_key)
        report(ok, "llm" if i == 0 else f"llm[{i}]", detail)

    dir_eps = resolve_role_eps(getattr(args, "director_base_url", ""), "director")
    dir_key = resolve_role_key(getattr(args, "director_api_key", None), "director")
    dir_model = (
        _clean(args.director_model)
        or get_value(text, "director", "model_name")
        or get_value(text, "pipeline", "director_model")
    )
    cast_eps = resolve_role_eps(getattr(args, "casting_base_url", ""), "casting")
    cast_key = resolve_role_key(getattr(args, "casting_api_key", None), "casting")
    cast_model = _clean(args.casting_model) or get_value(text, "casting", "model_name")
    norm_eps = resolve_role_eps(None, "normalize", "llm_base_url", "llm_base_urls")
    norm_key = resolve_role_key(None, "normalize", "llm_api_key")
    norm_model = get_value(text, "normalize", "llm_model_name")
    proof_eps = resolve_role_eps(None, "proof")
    proof_key = resolve_role_key(None, "proof")
    proof_model = get_value(text, "proof", "model_name")

    role_checks = [
        ("llm.model_name", "llm", base_eps, api_key, llm_model, False),
        ("director_model", "director llm", dir_eps, dir_key, dir_model or (llm_model if dir_eps != base_eps else None), dir_eps != base_eps),
        ("casting.model", "casting llm", cast_eps, cast_key, cast_model, cast_eps != base_eps),
        ("normalize.model", "normalize llm", norm_eps, norm_key, norm_model or (llm_model if norm_eps != base_eps else None), norm_eps != base_eps),
        ("proof.model", "proof llm", proof_eps, proof_key, proof_model or (llm_model if proof_eps != base_eps else None), proof_eps != base_eps),
    ]
    for model_label, srv_label, eps, rkey, model, probe_srv in role_checks:
        if probe_srv:
            for i, ep in enumerate(eps):
                ok, detail, _ = probe_cached(ep, rkey)
                report(ok, srv_label if i == 0 else f"{srv_label}[{i}]", detail)
        if not model:
            continue
        missing: list[str] = []
        any_ok = False
        for ep in eps:
            ok, _detail, models = probe_cached(ep, rkey)
            if ok:
                any_ok = True
                if model not in models and f"{model}:latest" not in models:
                    missing.append(ep)
        if any_ok:
            hit = not missing
            report(
                hit or None,
                model_label,
                model if hit else f"{model} is not listed by {', '.join(missing)}",
            )

    tts_ep = _clean(getattr(args, "tts_endpoint", "")) or get_value(text, "tts", "endpoint")
    if tts_ep and tts_ep.casefold() in LOCAL_WORDS:
        tts_ep = LOCAL_TTS_ENDPOINT
    engine = _clean(getattr(args, "tts_engine", "")) or get_value(text, "tts", "engine") or "stub"
    if engine == "stub":
        report(True, "tts", "stub engine: beats render as silence (TTS_ENGINE=indextts2 for real voices)")
    elif tts_ep:
        ok, detail = _probe_health(tts_ep)
        report(ok or None, "tts server", detail if ok else f"{detail} (start it: make serve-engines)")
    acting_raw = (_clean(getattr(args, "acting", "")) or get_value(text, "tts", "acting") or "false").casefold()
    if engine != "stub" and acting_raw in TRUE_WORDS:
        body = _health(tts_ep) if tts_ep else None
        if body is not None:
            routes = body.get("routes")
            missing = [r for r in ACTING_ROUTES if routes is not None and r not in routes]
            if routes is None or missing:
                report(
                    None,
                    "acting routes",
                    f"the IndexTTS server at {tts_ep} is older than this repo "
                    f"({'no ' + ', '.join(missing) if missing else 'no route list'}); update it and restart",
                )
            else:
                report(True, "acting routes", "IndexTTS has /perform, /transcribe and /analyze")
        act_ep = (
            get_value(text, "tts", "acting_endpoint")
            or get_value(text, "voicedesign", "endpoint")
            or LOCAL_VOICEDESIGN_ENDPOINT
        )
        ok, detail = _probe_health(act_ep)
        report(ok or None, "acting server", detail if ok else f"{detail} (Qwen3-TTS for acting; start it: make serve-engines)")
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
        p.add_argument("--director-base-url", default="")
        p.add_argument("--director-api-key", default=None)
        p.add_argument("--casting-model", default="")
        p.add_argument("--casting-base-url", default="")
        p.add_argument("--casting-api-key", default=None)
        p.add_argument("--tts-endpoint", default="")
        p.add_argument("--tts-transfer", default="")
        p.add_argument("--voicedesign-endpoint", default="")
        p.add_argument("--tts-engine", default="")
        p.add_argument("--acting", default="")
        if name == "config":
            p.add_argument("--force", action="store_true", help="edit an existing config.yaml")
    args = parser.parse_args(argv)
    return cmd_check(args) if args.cmd == "check" else cmd_config(args)


if __name__ == "__main__":
    raise SystemExit(main())
