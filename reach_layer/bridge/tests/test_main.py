"""Bridge startup must survive a broken telemetry setup."""

from __future__ import annotations

import logging
import sys

from fastapi import FastAPI

import main


def test_telemetry_failure_is_logged_and_does_not_stop_startup(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "dpg_telemetry", None)
    with caplog.at_level(logging.WARNING):
        main._init_telemetry({})
    assert any(r.getMessage() == "bridge.telemetry_disabled" for r in caplog.records)


def test_app_instrumentation_failure_is_logged_and_does_not_stop_startup(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "opentelemetry.instrumentation.fastapi", None)
    with caplog.at_level(logging.WARNING):
        main._instrument_app(FastAPI())
    assert any(r.getMessage() == "bridge.telemetry_disabled" for r in caplog.records)


def test_app_is_traced_when_telemetry_is_available():
    app = FastAPI()
    main._instrument_app(app)
    assert getattr(app, "_is_instrumented_by_opentelemetry", False) is True


def test_telemetry_setup_starts_the_exporters_and_outgoing_tracing(monkeypatch):
    calls = []
    monkeypatch.setattr("dpg_telemetry.init_otel", lambda name, cfg: calls.append(("init", name)))
    monkeypatch.setattr("opentelemetry.instrumentation.httpx.HTTPXClientInstrumentor.instrument",
                        lambda self, **kw: calls.append(("httpx",)))
    main._init_telemetry({})
    assert calls == [("init", "reach_layer.bridge"), ("httpx",)]


def _run_main(monkeypatch, bridge_cfg):
    """Run main() with I/O stubbed; return the config dict handed to create_app."""
    captured = {}
    monkeypatch.setattr(main, "_load_config",
                        lambda: {"reach_layer": {"channels": {"bridge": bridge_cfg}}})
    monkeypatch.setattr(main, "_init_telemetry", lambda cfg: None)
    monkeypatch.setattr(main, "_instrument_app", lambda app: None)
    monkeypatch.setattr(main.uvicorn, "run", lambda app, **kw: None)
    real_create_app = main.create_app

    def _capture(config):
        captured["config"] = config
        return real_create_app(config)

    monkeypatch.setattr(main, "create_app", _capture)
    main.main()
    return captured["config"]


def test_main_passes_user_context_caps_to_the_app(monkeypatch):
    """A non-default cap from the bridge config reaches the request path."""
    from unittest.mock import AsyncMock, patch

    from fastapi.testclient import TestClient

    config = _run_main(monkeypatch, {"user_context": {"max_keys": 1}})
    assert config["user_context"] == {"max_keys": 1}

    client = TestClient(main.create_app(config))
    body = {"model": "m", "stream": False,
            "messages": [{"role": "user", "content": "hi"}],
            "metadata": {"caller_phone": "919900555001", "call_id": "main-caps-1",
                         "user_context": {"a": "1", "b": "2", "c": "3"}}}
    with patch("src.server.AgentCoreClient.process_turn", new_callable=AsyncMock) as m:
        m.return_value = {"response_text": "ok", "model_used": "", "error_type": None}
        client.post("/v1/chat/completions", json=body)
    sent = m.call_args.args[0]
    assert sent["metadata"] == {"user_context": {"a": "1"}}


def test_main_defaults_user_context_caps_when_absent(monkeypatch):
    assert _run_main(monkeypatch, {})["user_context"] == {}
