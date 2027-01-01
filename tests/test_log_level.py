"""LOG_LEVEL filters Python logs on the FastAPI server and the Mojo bridge."""

from __future__ import annotations

import logging

import pytest
import structlog
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.log_setup import configure_logging, resolve_log_level, uvicorn_log_level
from opengateway.main import app, cli
from opengateway.mojo_bridge import handle_chat, handle_chat_stream


@pytest.fixture(autouse=True)
def _dev_root_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests boot the app with a throwaway root key."""
    monkeypatch.setenv("OG_ALLOW_INSECURE_DEV_DEFAULTS", "1")


def _apply(monkeypatch: pytest.MonkeyPatch, level: str) -> None:
    monkeypatch.setenv("LOG_LEVEL", level)
    get_settings.cache_clear()
    configure_logging()


def _combined(capsys: pytest.CaptureFixture[str]) -> str:
    captured = capsys.readouterr()
    return captured.out + captured.err


def test_info_hides_debug_and_keeps_info(monkeypatch, capsys) -> None:
    _apply(monkeypatch, "INFO")
    structlog.get_logger("opengateway.providers.openai").debug("hidden-debug-marker")
    structlog.get_logger("opengateway.providers.openai").info("visible-info-marker")
    bridge = logging.getLogger("opengateway.mojo_bridge.routing")
    bridge.debug("hidden-bridge-debug")
    bridge.info("visible-bridge-info")

    text = _combined(capsys)
    assert "hidden-debug-marker" not in text
    assert "hidden-bridge-debug" not in text
    assert "visible-info-marker" in text
    assert "visible-bridge-info" in text


def test_debug_emits_debug(monkeypatch, capsys) -> None:
    _apply(monkeypatch, "debug")
    structlog.get_logger("opengateway.main").debug("visible-debug-marker")
    logging.getLogger("opengateway.mojo_bridge.chat").debug("visible-bridge-debug")

    text = _combined(capsys)
    assert "visible-debug-marker" in text
    assert "visible-bridge-debug" in text


def test_warning_hides_info(monkeypatch, capsys) -> None:
    _apply(monkeypatch, "WARNING")
    structlog.get_logger("opengateway.main").info("hidden-info-marker")
    structlog.get_logger("opengateway.main").warning("visible-warning-marker")
    logging.getLogger("opengateway.mojo_bridge.chat").info("hidden-bridge-info")
    logging.getLogger("opengateway.mojo_bridge.chat").warning("visible-bridge-warning")

    text = _combined(capsys)
    assert "hidden-info-marker" not in text
    assert "hidden-bridge-info" not in text
    assert "visible-warning-marker" in text
    assert "visible-bridge-warning" in text


def test_unknown_level_falls_back_to_info(monkeypatch, capsys) -> None:
    _apply(monkeypatch, "loud")
    structlog.get_logger("opengateway.main").debug("hidden-unknown-debug")
    structlog.get_logger("opengateway.main").info("visible-unknown-info")

    text = _combined(capsys)
    assert "unrecognised LOG_LEVEL 'loud'" in text
    assert "hidden-unknown-debug" not in text
    assert "visible-unknown-info" in text
    canonical, level, recognised = resolve_log_level("loud")
    assert (canonical, level, recognised) == ("INFO", logging.INFO, False)


def test_unknown_level_warns_once(monkeypatch, capsys) -> None:
    _apply(monkeypatch, "loud")
    capsys.readouterr()
    configure_logging()
    text = _combined(capsys)
    assert "unrecognised LOG_LEVEL" not in text


def test_fastapi_startup_applies_log_level(monkeypatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    get_settings.cache_clear()
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert logging.getLogger("opengateway").level == logging.ERROR


def test_bridge_chat_applies_log_level(monkeypatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    get_settings.cache_clear()
    envelope = handle_chat({}, None, "opengateway.providers.openai")
    assert envelope["status"] == 401
    assert logging.getLogger("opengateway").level == logging.ERROR

    stream_envelope = handle_chat_stream(
        {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        None,
        "opengateway.providers.openai",
    )
    assert stream_envelope["status"] == 401
    assert logging.getLogger("opengateway").level == logging.ERROR


def test_cli_passes_log_level_to_uvicorn(monkeypatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    get_settings.cache_clear()
    seen: dict[str, object] = {}

    def fake_run(*_args: object, **kwargs: object) -> None:
        seen.update(kwargs)

    import uvicorn

    monkeypatch.setattr(uvicorn, "run", fake_run)
    cli()
    assert seen["log_level"] == "error"
    assert uvicorn_log_level("WARNING") == "warning"
    assert uvicorn_log_level("loud") == "info"
