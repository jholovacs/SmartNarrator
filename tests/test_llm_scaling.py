"""Per-role LLM servers and multi-endpoint horizontal pooling."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from smartnarrator.analysis.pass2 import director_client
from smartnarrator.config import (
    AppConfig,
    CastingConfig,
    LlmConfig,
    LlmRoleConfig,
    NormalizeConfig,
    PipelineConfig,
    load_config,
)
from smartnarrator.llm.client import HttpLlmClient
from smartnarrator.proof.service import engine_placement


class _MockOpenAIServer:
    """Tiny OpenAI `/v1/chat/completions` test server with optional latency / status."""

    def __init__(self, *, status: int = 200, delay_s: float = 0.0, tag: str = "ok") -> None:
        self.status = status
        self.delay_s = delay_s
        self.tag = tag
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                auth = self.headers.get("Authorization")
                with parent._lock:
                    parent.requests.append({"path": self.path, "body": body, "auth": auth})
                if parent.delay_s:
                    time.sleep(parent.delay_s)
                if parent.status >= 400:
                    payload = json.dumps({"error": {"message": f"boom-{parent.tag}"}}).encode()
                else:
                    payload = json.dumps(
                        {
                            "choices": [
                                {"message": {"content": json.dumps({"server": parent.tag})}}
                            ]
                        }
                    ).encode()
                self.send_response(parent.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_a) -> None:
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._httpd.server_address
        self.base_url = f"http://{host}:{port}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def test_role_resolution_inherits_and_overrides_cleanly(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "llm:\n"
        '  base_url: "http://box-a:11434/v1"\n'
        '  base_urls:\n'
        '    - "http://box-a:11434/v1"\n'
        '    - "http://box-a2:11434/v1"\n'
        '  api_key: "sk-main"\n'
        '  model_name: "qwen3:14b"\n'
        "  num_ctx: 16384\n"
        "director:\n"
        '  base_url: "http://box-b:11434/v1/"\n'
        '  api_key: ""\n'
        '  model_name: "ablit:32b"\n'
        "casting:\n"
        '  base_url: "http://box-c:11434/v1"\n'
        '  model_name: "writer:70b"\n'
        "  temperature: 0.3\n"
        "normalize:\n"
        '  llm_base_url: "http://box-d:11434/v1"\n'
        '  llm_model_name: "fast:8b"\n'
        "proof:\n"
        '  base_url: "http://box-e:11434/v1"\n',
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)

    assert cfg.llm_for("default").endpoints == (
        "http://box-a:11434/v1",
        "http://box-a2:11434/v1",
    )
    # Director overrides base_url: does NOT inherit box-a's base_urls pool; api_key="" clears sk-main.
    dcfg = cfg.llm_for("director")
    assert dcfg.endpoints == ("http://box-b:11434/v1",)
    assert dcfg.model_name == "ablit:32b"
    assert dcfg.api_key == ""
    assert dcfg.num_ctx == 16384  # inherited

    # Casting inherits sk-main when api_key is null, keeps its own server + model.
    ccfg = cfg.llm_for("casting")
    assert ccfg.endpoints == ("http://box-c:11434/v1",)
    assert ccfg.model_name == "writer:70b"
    assert ccfg.api_key == "sk-main"

    # Normalize & proof resolve their dedicated servers while inheriting defaults.
    ncfg = cfg.llm_for("normalize")
    assert (ncfg.endpoints, ncfg.model_name) == (("http://box-d:11434/v1",), "fast:8b")
    pcfg = cfg.llm_for("proof")
    assert (pcfg.endpoints, pcfg.model_name) == (("http://box-e:11434/v1",), "qwen3:14b")

    # Snapshots never leak API keys.
    snap = json.dumps(cfg.to_snapshot())
    assert "sk-main" not in snap

    # Engine placement exposes role endpoints without secrets.
    placement = engine_placement(cfg)
    assert placement["llm"]["director"] == {
        "model": "ablit:32b",
        "endpoints": ["http://box-b:11434/v1"],
        "remote": True,
    }

    with pytest.raises(ValueError, match="unknown LLM role"):
        cfg.llm_for("bogus")


def test_director_client_uses_dedicated_server_when_configured() -> None:
    srv_main = _MockOpenAIServer(tag="main")
    srv_dir = _MockOpenAIServer(tag="director")
    try:
        cfg = AppConfig(
            llm=LlmConfig(base_url=srv_main.base_url, model_name="base:14b"),
            director=LlmRoleConfig(base_url=srv_dir.base_url, api_key="sk-d"),
            pipeline=PipelineConfig(director_model="dir:32b"),
        )
        base_client = HttpLlmClient(cfg.llm)
        d_client = director_client(base_client, cfg)
        resp = d_client.chat(messages=[{"role": "user", "content": "hi"}])
        assert json.loads(resp.content) == {"server": "director"}
        assert len(srv_main.requests) == 0
        assert len(srv_dir.requests) == 1
        assert srv_dir.requests[0]["body"]["model"] == "dir:32b"
        assert srv_dir.requests[0]["auth"] == "Bearer sk-d"
    finally:
        srv_main.close()
        srv_dir.close()


def test_endpoint_pool_spreads_concurrent_calls_and_fails_over() -> None:
    srv_a = _MockOpenAIServer(delay_s=0.08, tag="a")
    srv_b = _MockOpenAIServer(delay_s=0.08, tag="b")
    try:
        cfg = LlmConfig(base_url=f"{srv_a.base_url}, {srv_b.base_url}", model_name="qwen3:14b")
        client = HttpLlmClient(cfg)
        with ThreadPoolExecutor(max_workers=4) as pool:
            tags = [
                json.loads(r.content)["server"]
                for r in pool.map(
                    lambda i: client.chat(messages=[{"role": "user", "content": str(i)}]),
                    range(4),
                )
            ]
        # Both servers participated in parallel.
        assert tags.count("a") == 2
        assert tags.count("b") == 2
    finally:
        srv_a.close()
        srv_b.close()

    # Failover: first server returns 503 (or is unreachable), second succeeds.
    srv_503 = _MockOpenAIServer(status=503, tag="down")
    srv_ok = _MockOpenAIServer(tag="healthy")
    try:
        pool_cfg = LlmConfig(
            base_urls=("http://127.0.0.1:1/v1", srv_503.base_url, srv_ok.base_url),
            model_name="qwen3:14b",
            timeout_s=2.0,
        )
        resp = HttpLlmClient(pool_cfg).chat(messages=[{"role": "user", "content": "ping"}])
        assert json.loads(resp.content) == {"server": "healthy"}
        assert len(srv_503.requests) == 1
        assert len(srv_ok.requests) == 1
    finally:
        srv_503.close()
        srv_ok.close()


def test_ollama_endpoint_disables_reasoning(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    import smartnarrator.llm.client as client_mod

    client_mod._OLLAMA_CACHE.clear()
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.14"})
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    real = httpx.Client
    monkeypatch.setattr(
        client_mod.httpx,
        "Client",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    HttpLlmClient(LlmConfig(base_url="http://mac.test/v1", model_name="qwen3:14b")).chat(
        messages=[{"role": "user", "content": "hi"}]
    )
    assert sent[0]["think"] is False
    assert sent[0]["reasoning_effort"] == "none"
    client_mod._OLLAMA_CACHE.clear()
