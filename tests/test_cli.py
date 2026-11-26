"""End-to-end CLI tests for main.py."""

from __future__ import annotations

import json
from pathlib import Path

from main import main


def test_cli_samples_both_and_json_out(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    json_out = tmp_path / "report.json"
    exit_code = main(
        [
            "samples/v1_schema.sql",
            "samples/v2_schema.sql",
            "--json-out",
            str(json_out),
        ]
    )
    assert exit_code == 0

    captured = capsys.readouterr()
    assert "AuditTrailDB :: Schema Diff & Migration Risk Report" in captured.out
    assert "JSON OUTPUT" in captured.out
    assert "[CRITICAL] DROPPED_TABLE :: legacy_sessions" in captured.out
    assert "[CRITICAL] DROPPED_COLUMN :: users.legacy_token" in captured.out
    assert "[WARNING] NARROWING_COLUMN_TYPE :: users.full_name" in captured.out
    assert "[WARNING] UNINDEXED_FOREIGN_KEY :: orders.fk_orders_user" in captured.out

    assert json_out.exists()
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["tool"] == "AuditTrailDB"
    assert payload["risk_report"]["counts"]["CRITICAL"] == 2
    assert payload["risk_report"]["counts"]["WARNING"] >= 3
    assert payload["risk_report"]["counts"]["INFO"] >= 1


def test_cli_json_only_and_fail_on_critical(capsys) -> None:  # type: ignore[no-untyped-def]
    exit_code = main(
        [
            "samples/v1_schema.sql",
            "samples/v2_schema.sql",
            "--format",
            "json",
            "--fail-on",
            "critical",
        ]
    )
    assert exit_code == 2

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["diff"]["has_changes"] is True


def test_cli_missing_file_returns_nonzero(capsys) -> None:  # type: ignore[no-untyped-def]
    exit_code = main(["nonexistent_v1.sql", "samples/v2_schema.sql"])
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "Error:" in captured.err
