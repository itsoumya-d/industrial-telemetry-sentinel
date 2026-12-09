"""End-to-end tests running documented telemetry-ops agent skill commands."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
GATEWAY_FIXTURE = REPO_ROOT / "skills" / "telemetry-ops" / "fixtures" / "gateway_batch.json"
FEED_FIXTURE = REPO_ROOT / "skills" / "telemetry-ops" / "fixtures" / "feed_samples.json"


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    src = str(REPO_ROOT / "src")
    env["PYTHONPATH"] = f"{src}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src
    return subprocess.run(
        [sys.executable, "-m", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_skill_commands_execute_end_to_end_on_fixtures(tmp_path: Path) -> None:
    verify_res = _run_cli("telemetry_sentinel.cli", "verify", "--input", str(GATEWAY_FIXTURE))
    assert verify_res.returncode == 2
    verify_json = json.loads(verify_res.stdout)
    assert verify_json["score"] == 20
    assert verify_json["passed"] is False

    out_file = tmp_path / "repaired.json"
    ledger_file = tmp_path / "ledger.jsonl"
    repair_res = _run_cli(
        "telemetry_sentinel.cli", "repair",
        "--input", str(GATEWAY_FIXTURE),
        "--approve",
        "--output", str(out_file),
        "--ledger", str(ledger_file),
    )
    assert repair_res.returncode == 0
    repair_json = json.loads(repair_res.stdout)
    assert repair_json["initial_score"] == 20
    assert repair_json["final_score"] == 100
    assert repair_json["passed"] is True
    assert out_file.is_file() and ledger_file.is_file()

    guard_res = _run_cli("telemetry_sentinel.postmortem_guardrails")
    assert guard_res.returncode == 0
    assert json.loads(guard_res.stdout)["passed_count"] == 1


def test_repair_stops_for_approval_before_writing_files(tmp_path: Path) -> None:
    out_file = tmp_path / "should_not_exist.json"
    ledger_file = tmp_path / "should_not_exist.jsonl"
    res = _run_cli(
        "telemetry_sentinel.cli", "repair",
        "--input", str(GATEWAY_FIXTURE),
        "--output", str(out_file),
        "--ledger", str(ledger_file),
    )
    assert res.returncode == 2
    body = json.loads(res.stdout)
    assert body["status"] == "APPROVAL_REQUIRED"
    assert not out_file.exists()
    assert not ledger_file.exists()


def test_optimize_conserves_rows_in_equals_out_plus_rejected() -> None:
    res = _run_cli("telemetry_sentinel.cli", "optimize", "--input", str(FEED_FIXTURE))
    assert res.returncode == 0
    body = json.loads(res.stdout)
    assert body["rows_in"] == 12
    assert body["rows_out"] == 10
    assert body["rows_rejected"] == 2
    assert body["rows_in"] == body["rows_out"] + body["rows_rejected"]
    assert body["recommendations"][0]["recommended_setpoint"] <= 70.0


def test_cli_rejects_missing_input_file_cleanly(tmp_path: Path) -> None:
    res = _run_cli("telemetry_sentinel.cli", "verify", "--input", str(tmp_path / "missing.json"))
    assert res.returncode == 1
    assert "not found" in res.stderr.lower()


def test_cli_rejects_empty_and_malformed_json_payloads(tmp_path: Path) -> None:
    empty_p = tmp_path / "empty.json"
    empty_p.write_text("{}", encoding="utf-8")
    r_empty = _run_cli("telemetry_sentinel.cli", "verify", "--input", str(empty_p))
    assert r_empty.returncode == 1
    assert "non-empty" in r_empty.stderr.lower()

    bad_p = tmp_path / "bad.json"
    bad_p.write_text("{not-json", encoding="utf-8")
    r_bad = _run_cli("telemetry_sentinel.cli", "optimize", "--input", str(bad_p))
    assert r_bad.returncode == 1
    assert "error" in r_bad.stderr.lower()


def test_repair_refuses_unknown_protocol_without_guessing(tmp_path: Path) -> None:
    bad_proto = {
        "gateway_id": "heat-gw-02",
        "status": "ONLINE",
        "readings": [{"tag_id": "  t1  ", "timestamp": "2026-12-08T10:00:00Z", "value": 50.0, "protocol": "UNKNOWN_PROTO"}],
    }
    p = tmp_path / "bad_proto.json"
    out_p = tmp_path / "out_proto.json"
    p.write_text(json.dumps(bad_proto), encoding="utf-8")
    res = _run_cli("telemetry_sentinel.cli", "repair", "--input", str(p), "--approve", "--output", str(out_p))
    assert res.returncode == 0
    body = json.loads(res.stdout)
    assert body["initial_score"] == 60
    assert body["final_score"] == 80
    assert any("protocol_catalog" in issue for issue in body["unresolved_issues"])
    saved = json.loads(out_p.read_text(encoding="utf-8"))
    assert saved["readings"][0]["protocol"] == "UNKNOWN_PROTO"
