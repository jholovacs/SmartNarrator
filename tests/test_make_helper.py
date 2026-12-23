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


def test_set_value_adds_missing_voicedesign_section() -> None:
    text = helper.set_value("tts:\n  engine: indextts2\n", "voicedesign", "endpoint", "http://m:9881")
    assert yaml.safe_load(text)["voicedesign"]["endpoint"] == "http://m:9881"
