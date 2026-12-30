from __future__ import annotations

import pytest

from opengateway import migrate


def test_required_columns_include_cost_cap() -> None:
    assert "key_hash" in migrate.REQUIRED_VIRTUAL_KEY_COLUMNS
    assert "max_cost_usd" in migrate.REQUIRED_VIRTUAL_KEY_COLUMNS


def test_main_requires_database_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert migrate.main(["check"]) == 2
    assert "DATABASE_URL is required" in capsys.readouterr().err


def test_main_check_reports_missing_columns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://example/db")
    monkeypatch.setattr(migrate, "check", lambda _url: ["virtual_keys.max_cost_usd is missing"])
    assert migrate.main(["check"]) == 1
    assert "max_cost_usd is missing" in capsys.readouterr().err


def test_main_check_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://example/db")
    monkeypatch.setattr(migrate, "check", lambda _url: [])
    assert migrate.main(["check"]) == 0
    assert "schema check passed" in capsys.readouterr().out
