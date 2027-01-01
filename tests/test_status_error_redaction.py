"""Status payloads reach callers, so they name the failure without its message."""

from pathlib import Path

import pytest

from opengateway import budgets


def test_ledger_status_reports_only_the_error_class(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spool = tmp_path / "spool.jsonl"
    spool.write_text("{}\n")

    def broken() -> None:
        raise RuntimeError("postgresql://user:hunter2@db.internal/og")

    monkeypatch.setattr(budgets, "_spool_path", lambda: spool)
    monkeypatch.setattr(budgets, "get_store", broken)
    monkeypatch.setattr(budgets, "_ledger_last_error", None)

    budgets.flush_spend_spool()

    assert budgets.ledger_status()["last_error"] == "RuntimeError"
