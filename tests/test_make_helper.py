"""tools/make_helper.py: config.yaml creation/update used by `make setup`."""

from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("make_helper", ROOT / "tools" / "make_helper.py")
helper = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(helper)


def _args(**kw) -> argparse.Namespace:
    base = dict(
        llm_base_url="",
        llm_api_key=None,
        llm_model="",
        director_model="",
        casting_model="",
        force=False,
    )
    base.update(kw)
    return argparse.Namespace(**base)


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    example = tmp_path / "config.example.yaml"
    example.write_text((ROOT / "config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(helper, "CONFIG", tmp_path / "config.yaml")
    monkeypatch.setattr(helper, "EXAMPLE", example)
    return tmp_path


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_config_created_from_example_with_overrides(sandbox: Path) -> None:
    rc = helper.cmd_config(
        _args(llm_base_url="http://gpu:11434/v1/", llm_model="qwen3:14b", director_model="dark:14b")
    )
    assert rc == 0
    cfg = _load(sandbox / "config.yaml")
    assert cfg["llm"]["base_url"] == "http://gpu:11434/v1"
    assert cfg["llm"]["model_name"] == "qwen3:14b"
    assert cfg["llm"]["api_key"] == ""
    assert cfg["pipeline"]["director_model"] == "dark:14b"
    assert cfg["casting"]["model_name"] == "qwen3:14b"  # CASTING_MODEL defaults to LLM_MODEL
    # Everything else is the example verbatim (comments included).
    assert "# Must match a model installed" in (sandbox / "config.yaml").read_text(encoding="utf-8")


def test_existing_config_untouched_without_force(sandbox: Path) -> None:
    original = "llm:\n  base_url: \"http://keep/v1\"\n  model_name: mine  # comment\n"
    (sandbox / "config.yaml").write_text(original, encoding="utf-8")
    helper.cmd_config(_args(llm_model="other", llm_base_url="http://x/v1"))
    assert (sandbox / "config.yaml").read_text(encoding="utf-8") == original
    assert not (sandbox / "config.yaml.bak").exists()


def test_force_updates_only_given_keys_and_keeps_backup(sandbox: Path) -> None:
    helper.cmd_config(_args(llm_model="qwen3:14b", director_model="dark:14b", casting_model="cast:8b"))
    before = (sandbox / "config.yaml").read_text(encoding="utf-8")
    helper.cmd_config(_args(force=True, llm_model="llama3:70b", llm_api_key="sk-test"))
    cfg = _load(sandbox / "config.yaml")
    assert cfg["llm"]["model_name"] == "llama3:70b"
    assert cfg["llm"]["api_key"] == "sk-test"
    assert cfg["pipeline"]["director_model"] == "dark:14b"  # blank DIRECTOR_MODEL keeps it
    assert cfg["casting"]["model_name"] == "llama3:70b"
    assert (sandbox / "config.yaml.bak").read_text(encoding="utf-8") == before
    assert cfg["mastering"]["true_peak_dbfs"] == -3.0


def test_director_equal_to_llm_model_means_null() -> None:
    plan = helper.plan_config("", _args(llm_model="m", director_model="m"))
    assert plan[("pipeline", "director_model")] is None


def test_set_value_is_section_aware() -> None:
    text = "llm:\n  model_name: a\ncasting:\n  model_name: b\n"
    out = helper.set_value(text, "casting", "model_name", "c")
    assert yaml.safe_load(out) == {"llm": {"model_name": "a"}, "casting": {"model_name": "c"}}
    out = helper.set_value(out, "pipeline", "director_model", None)
    assert yaml.safe_load(out)["pipeline"] == {"director_model": None}
    assert helper.get_value(out, "casting", "model_name") == "c"


def test_plan_config_tts_endpoints() -> None:
    plan = helper.plan_config(
        "",
        _args(
            tts_endpoint="http://mac-studio.local:9880/",
            tts_transfer="upload",
            voicedesign_endpoint="http://mac-studio.local:9881",
        ),
    )
    assert plan[("tts", "endpoint")] == "http://mac-studio.local:9880"
    assert plan[("tts", "transfer")] == "upload"
    assert plan[("voicedesign", "endpoint")] == "http://mac-studio.local:9881"
    assert helper.plan_config("", _args(voicedesign_endpoint="local"))[("voicedesign", "endpoint")] is None
    assert ("tts", "endpoint") not in helper.plan_config("", _args())
    with pytest.raises(SystemExit):
        helper.plan_config("", _args(tts_transfer="ftp"))


def test_one_machine_config_local_engines_and_acting(sandbox: Path) -> None:
    helper.cmd_config(_args(tts_engine="indextts2", tts_endpoint="local", voicedesign_endpoint="local", acting="1"))
    cfg = _load(sandbox / "config.yaml")
    assert cfg["tts"]["engine"] == "indextts2"
    assert cfg["tts"]["endpoint"] == "http://127.0.0.1:9880"
    assert cfg["tts"]["acting"] is True  # a real YAML boolean, not the string "1"
    assert cfg["voicedesign"]["endpoint"] is None
    helper.cmd_config(_args(force=True, acting="off", tts_engine="stub"))
    cfg = _load(sandbox / "config.yaml")
    assert cfg["tts"]["acting"] is False and cfg["tts"]["engine"] == "stub"
    with pytest.raises(SystemExit):
        helper.plan_config("", _args(acting="maybe"))
    with pytest.raises(SystemExit):
        helper.plan_config("", _args(tts_engine="fish"))


def test_acting_falls_back_to_a_voicedesign_server_on_this_machine(tmp_path: Path) -> None:
    from smartnarrator.config import LOCAL_VOICEDESIGN_ENDPOINT, load_config

    path = tmp_path / "config.yaml"
    path.write_text("tts:\n  acting: true\n  acting_endpoint: null\nvoicedesign:\n  endpoint: null\n", encoding="utf-8")
    assert load_config(path).tts.acting_endpoint == LOCAL_VOICEDESIGN_ENDPOINT
    path.write_text("tts:\n  acting_endpoint: null\nvoicedesign:\n  endpoint: http://mac:9881\n", encoding="utf-8")
    assert load_config(path).tts.acting_endpoint == "http://mac:9881"


def test_set_value_adds_missing_voicedesign_section() -> None:
    text = helper.set_value("tts:\n  engine: indextts2\n", "voicedesign", "endpoint", "http://m:9881")
    assert yaml.safe_load(text)["voicedesign"]["endpoint"] == "http://m:9881"


def test_plan_config_role_llm_endpoints_and_pools() -> None:
    plan = helper.plan_config(
        "",
        _args(
            llm_base_url="http://a:11434/v1/, http://b:11434/v1/",
            director_base_url="http://dir-box:11434/v1/",
            director_api_key="sk-dir",
            casting_base_url="http://cast-box:11434/v1/",
            casting_api_key="sk-cast",
        ),
    )
    assert plan[("llm", "base_url")] == "http://a:11434/v1,http://b:11434/v1"
    assert plan[("director", "base_url")] == "http://dir-box:11434/v1"
    assert plan[("director", "api_key")] == "sk-dir"
    assert plan[("casting", "base_url")] == "http://cast-box:11434/v1"
    assert plan[("casting", "api_key")] == "sk-cast"
    reset = helper.plan_config("", _args(director_base_url="default", casting_base_url="inherit"))
    assert reset[("director", "base_url")] is None
    assert reset[("casting", "base_url")] is None


def test_check_probes_distinct_role_servers_for_their_own_models(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (sandbox / "config.yaml").write_text(
        "llm:\n"
        '  base_url: "http://srv-main:11434/v1"\n'
        '  model_name: "qwen3:14b"\n'
        "director:\n"
        '  base_url: "http://srv-dir:11434/v1"\n'
        '  model_name: "ablit:32b"\n'
        "casting:\n"
        '  base_url: "http://srv-cast:11434/v1"\n'
        '  model_name: "caster:70b"\n'
        "tts:\n"
        "  engine: stub\n",
        encoding="utf-8",
    )
    catalog = {
        "http://srv-main:11434/v1": ["qwen3:14b"],
        "http://srv-dir:11434/v1": ["ablit:32b"],
        "http://srv-cast:11434/v1": ["caster:70b"],
    }
    probed: list[str] = []

    def fake_probe(url: str, key: str | None) -> tuple[bool, str, list[str]]:
        probed.append(url)
        models = catalog.get(url, [])
        return bool(models), f"{len(models)} model(s) at {url}/models", models

    monkeypatch.setattr(helper, "_probe_llm", fake_probe)
    monkeypatch.setattr(helper, "_find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(helper, "_version", lambda cmd: "Python 3.11.9" if "--version" in cmd else "ok")
    rc = helper.cmd_check(_args())
    out = capsys.readouterr().out
    assert rc == 0
    assert probed == [
        "http://srv-main:11434/v1",
        "http://srv-dir:11434/v1",
        "http://srv-cast:11434/v1",
    ]
    assert "[warn]" not in out
    assert "[FAIL]" not in out
