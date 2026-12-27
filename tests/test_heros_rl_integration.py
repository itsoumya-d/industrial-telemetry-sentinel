import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_PATH = ROOT / "integrations" / "HEROS-RL" / "adapter.py"
EXAMPLE_PATH = ROOT / "integrations" / "HEROS-RL" / "example.py"
FIXTURE_PATH = ROOT / "integrations" / "HEROS-RL" / "fixtures" / "telemetry_governance_fixture.json"
REPORT_PATH = ROOT / "integrations" / "HEROS-RL" / "fixtures" / "heros_rl_report.json"

_spec = importlib.util.spec_from_file_location("heros_rl_adapter_test", ADAPTER_PATH)
assert _spec is not None and _spec.loader is not None
adapter = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = adapter
_spec.loader.exec_module(adapter)

FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
HEALTHY_REPORT = json.loads(REPORT_PATH.read_text(encoding="utf-8"))


def test_evaluate_telemetry_with_heros_approves_when_both_pass():
    res = adapter.evaluate_telemetry_with_heros(FIXTURE["telemetry"], HEALTHY_REPORT)
    assert res.release_approved is True
    assert res.telemetry_passed is True
    assert res.heros_country == "gb"
    assert res.heros_total == pytest.approx(0.96)
    assert res.blocked_reasons == ()


def test_blocks_destructive_low_reward_and_compliance_errors():
    bad_report = dict(HEALTHY_REPORT, first_statement_destructive=True, total=0.45, error="DROP blocked")
    res = adapter.evaluate_telemetry_with_heros(FIXTURE["telemetry"], bad_report, min_reward_total=0.8)
    assert res.release_approved is False
    assert "DESTRUCTIVE_FIRST_STATEMENT" in res.blocked_reasons
    assert any(r.startswith("COMPLIANCE_ERROR:") for r in res.blocked_reasons)
    assert any(r.startswith("REWARD_BELOW_THRESHOLD:") for r in res.blocked_reasons)


def test_blocks_failed_telemetry_even_when_heros_passes():
    bad_telemetry = {"gateway_id": "", "status": "", "readings": []}
    res = adapter.evaluate_telemetry_with_heros(bad_telemetry, HEALTHY_REPORT)
    assert res.release_approved is False
    assert any(r.startswith("TELEMETRY_FAILED:") for r in res.blocked_reasons)


def test_rejects_missing_file_malformed_json_and_out_of_range_scores(tmp_path):
    with pytest.raises(adapter.HerosRlBridgeError) as missing:
        adapter.load_heros_reward_report(tmp_path / "missing.json")
    assert missing.value.code == "INVALID_INPUT"

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken", encoding="utf-8")
    with pytest.raises(adapter.HerosRlBridgeError) as malformed:
        adapter.load_heros_reward_report(bad_json)
    assert malformed.value.code == "MALFORMED_RESPONSE"

    out_of_range = tmp_path / "range.json"
    out_of_range.write_text(json.dumps(dict(HEALTHY_REPORT, total=1.5)), encoding="utf-8")
    with pytest.raises(adapter.HerosRlBridgeError) as bad_range:
        adapter.load_heros_reward_report(out_of_range)
    assert bad_range.value.code == "MALFORMED_RESPONSE"


def test_run_heros_reward_cli_errors_cleanly_on_invalid_repo_dir(tmp_path):
    with pytest.raises(adapter.HerosRlBridgeError) as bad_dir:
        adapter.run_heros_reward_cli(tmp_path / "nope", "plan", {})
    assert bad_dir.value.code == "INVALID_INPUT"

    with pytest.raises(adapter.HerosRlBridgeError) as cli_err:
        adapter.run_heros_reward_cli(tmp_path, "plan", {})
    assert cli_err.value.code == "CLI_ERROR"


def test_example_cli_end_to_end_and_12_case_eval(tmp_path):
    proc = subprocess.run(
        [sys.executable, str(EXAMPLE_PATH), "--heros-rl-report", str(REPORT_PATH)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["release_approved"] is True
    assert out["eval_summary"]["total_cases"] == 12
    assert out["eval_summary"]["baseline_passed"] == 6
    assert out["eval_summary"]["combined_passed"] == 12

    blocked_path = tmp_path / "blocked.json"
    blocked_path.write_text(json.dumps(dict(HEALTHY_REPORT, first_statement_destructive=True)), encoding="utf-8")
    blocked = subprocess.run(
        [sys.executable, str(EXAMPLE_PATH), "--heros-rl-report", str(blocked_path)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert blocked.returncode == 2
    assert json.loads(blocked.stdout)["release_approved"] is False
