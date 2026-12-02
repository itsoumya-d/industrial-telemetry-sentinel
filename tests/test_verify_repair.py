"""Tests for the telemetry verify-and-repair loop and JSONL ledger."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from telemetry_sentinel import load_rubric, repair_telemetry_output, verify_telemetry_output


def _clean_payload() -> dict:
    return {
        "gateway_id": "bldg-gw-01",
        "status": "ONLINE",
        "readings": [
            {
                "tag_id": "chiller_supply_temp",
                "protocol": "OEM_CLOUD_REST",
                "timestamp": "2026-11-30T10:00:00Z",
                "value": 44.5,
                "min_valid": 32.0,
                "max_valid": 90.0,
            }
        ],
    }


def test_verify_scores_clean_telemetry_payload_100() -> None:
    rubric = load_rubric()
    assert rubric["threshold"] == 80
    score = verify_telemetry_output(_clean_payload())
    assert score.passed is True
    assert score.score == 100


def test_broken_mechanical_fixture_repairs_to_pass(tmp_path: Path) -> None:
    broken = {
        "gateway_id": "bldg-gw-02",
        "readings": [
            {
                "tag_id": "  battery   soc\x07 ",
                "protocol": "GATEWAY_MODBUS_MQTT",
                "timestamp": "2026-11-30 10:00:00z",
                "value": 115.0,
                "min_valid": 0.0,
                "max_valid": 100.0,
            }
        ],
    }
    before = verify_telemetry_output(broken)
    assert before.passed is False
    assert before.score == 20

    ledger = tmp_path / "ledger.jsonl"
    result = repair_telemetry_output(broken, ledger_path=str(ledger))
    assert result.passed is True
    assert result.final_score == 100
    assert "status" in result.repaired_fields
    assert result.repaired_output["readings"][0]["tag_id"] == "battery soc"
    assert result.repaired_output["readings"][0]["timestamp"] == "2026-11-30T10:00:00Z"
    assert result.repaired_output["readings"][0]["value"] == 100.0


def test_non_mechanical_unknown_protocol_reported_and_untouched() -> None:
    payload = _clean_payload()
    payload["readings"][0]["protocol"] = "PROPRIETARY_SERIAL_BUS"
    payload["readings"][0]["timestamp"] = "2026-11-30 10:00:00z"

    result = repair_telemetry_output(payload)
    assert result.repaired_output["readings"][0]["protocol"] == "PROPRIETARY_SERIAL_BUS"
    assert result.repaired_output["readings"][0]["timestamp"] == "2026-11-30T10:00:00Z"
    assert any("protocol_catalog" in issue for issue in result.unresolved_issues)


def test_empty_or_malformed_payload_raises_error() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        verify_telemetry_output({})


def test_missing_rubric_file_raises_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        verify_telemetry_output(_clean_payload(), rubric_path=str(tmp_path / "missing.json"))


def test_repair_ledger_writes_one_jsonl_line_per_round(tmp_path: Path) -> None:
    broken = _clean_payload()
    del broken["status"]
    broken["readings"][0]["protocol"] = "UNKNOWN_VENDOR_PROTO"

    ledger = tmp_path / "audit.jsonl"
    result = repair_telemetry_output(broken, ledger_path=str(ledger), max_rounds=3)
    lines = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == result.rounds
    assert lines[0]["score_before"] == 60
    assert lines[0]["score_after"] == 80
    assert result.passed is True
