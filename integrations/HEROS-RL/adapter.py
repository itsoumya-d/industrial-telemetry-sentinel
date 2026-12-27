"""Public-interface adapter combining telemetry verification with HEROS-RL compliance scoring.

Calls HEROS-RL strictly through its exported JSON reward report files or via a
subprocess running HEROS-RL's public RewardFunction API. Zero code is copied
from HEROS-RL.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Tuple

from telemetry_sentinel.verify_repair import verify_telemetry_output


class HerosRlBridgeError(RuntimeError):
    """Typed failure raised when HEROS-RL inputs, files, or CLI calls fail."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class TelemetryGovernanceReport:
    """Combined gate output from telemetry verification and HEROS-RL reward scoring."""

    telemetry_score: int
    telemetry_passed: bool
    heros_country: str
    heros_total: float
    heros_accuracy: float
    first_statement_destructive: bool
    release_approved: bool
    blocked_reasons: Tuple[str, ...]


def _validate_report(raw: Any, source: str) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise HerosRlBridgeError("MALFORMED_RESPONSE", f"Expected JSON object from {source}.")
    country = raw.get("country")
    if not isinstance(country, str) or not country.strip():
        raise HerosRlBridgeError("MALFORMED_RESPONSE", f"Missing non-empty 'country' in {source}.")
    for key in ("total", "accuracy"):
        val = raw.get(key)
        if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(val):
            raise HerosRlBridgeError("MALFORMED_RESPONSE", f"Field '{key}' must be a finite number in {source}.")
        if val < 0.0 or val > 1.0:
            raise HerosRlBridgeError("MALFORMED_RESPONSE", f"Field '{key}' must be in [0.0, 1.0] in {source}.")
    if "first_statement_destructive" not in raw or not isinstance(raw["first_statement_destructive"], bool):
        raise HerosRlBridgeError(
            "MALFORMED_RESPONSE", f"Missing boolean 'first_statement_destructive' in {source}."
        )
    err = raw.get("error")
    if err is not None and not isinstance(err, str):
        raise HerosRlBridgeError("MALFORMED_RESPONSE", f"Field 'error' must be a string or null in {source}.")
    return {
        "country": country.strip().lower(),
        "total": float(raw["total"]),
        "accuracy": float(raw["accuracy"]),
        "format": float(raw.get("format", 0.0)),
        "first_statement_destructive": raw["first_statement_destructive"],
        "requires_expand_contract": bool(raw.get("requires_expand_contract", False)),
        "error": err,
    }


def load_heros_reward_report(report_path: str | Path) -> Dict[str, Any]:
    """Load and validate an exported public HEROS-RL reward JSON report."""
    path = Path(report_path)
    if not path.is_file():
        raise HerosRlBridgeError("INVALID_INPUT", f"HEROS-RL report file not found: {path}")
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HerosRlBridgeError("MALFORMED_RESPONSE", f"Invalid JSON in {path}: {exc}") from exc
    return _validate_report(parsed, str(path))


def run_heros_reward_cli(
    heros_rl_dir: str | Path,
    completion: str,
    case: Dict[str, Any],
    *,
    country: str = "base",
    timeout_s: float = 10.0,
) -> Dict[str, Any]:
    """Invoke HEROS-RL's public RewardFunction API via subprocess without copying code."""
    repo_dir = Path(heros_rl_dir)
    cc = (country or "").strip().lower()
    if not repo_dir.is_dir() or not cc or not isinstance(completion, str) or not isinstance(case, dict):
        raise HerosRlBridgeError(
            "INVALID_INPUT", "heros_rl_dir (existing directory), country, completion, and case are required."
        )
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise HerosRlBridgeError("INVALID_INPUT", "timeout_s must be a positive finite number.")

    script = (
        "import json, sys; "
        "from heros_rl import RewardFunction; "
        "payload = json.loads(sys.stdin.read()); "
        "rf = RewardFunction(country=payload['country']); "
        "out = rf(payload['completion'], payload['case']).to_dict(); "
        "out['country'] = payload['country']; "
        "print(json.dumps(out))"
    )
    req_body = json.dumps({"country": cc, "completion": completion, "case": case})
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(repo_dir),
            input=req_body,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HerosRlBridgeError("CLI_ERROR", f"HEROS-RL subprocess failed: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:240]
        raise HerosRlBridgeError("CLI_ERROR", f"HEROS-RL exited with {proc.returncode}: {detail}")
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise HerosRlBridgeError("MALFORMED_RESPONSE", f"HEROS-RL emitted invalid JSON: {exc}") from exc
    return _validate_report(parsed, f"HEROS-RL CLI ({repo_dir})")


def evaluate_telemetry_with_heros(
    telemetry_payload: Dict[str, Any],
    heros_report: Dict[str, Any],
    *,
    min_reward_total: float = 0.8,
) -> TelemetryGovernanceReport:
    """Gate OT telemetry verification together with HEROS-RL compliance scoring."""
    if not isinstance(telemetry_payload, dict):
        raise HerosRlBridgeError("INVALID_INPUT", "telemetry_payload must be a dict.")
    if not math.isfinite(min_reward_total) or not (0.0 <= min_reward_total <= 1.0):
        raise HerosRlBridgeError("INVALID_INPUT", "min_reward_total must be within [0.0, 1.0].")
    report = _validate_report(heros_report, "heros_report")

    tel_res = verify_telemetry_output(telemetry_payload)
    blocked: List[str] = []
    if not tel_res.passed:
        blocked.append(f"TELEMETRY_FAILED:{tel_res.score}<{tel_res.threshold}")
    if report["first_statement_destructive"]:
        blocked.append("DESTRUCTIVE_FIRST_STATEMENT")
    if report["error"]:
        blocked.append(f"COMPLIANCE_ERROR:{report['error']}")
    if report["total"] < min_reward_total:
        blocked.append(f"REWARD_BELOW_THRESHOLD:{report['total']:.4f}<{min_reward_total:.4f}")

    return TelemetryGovernanceReport(
        telemetry_score=tel_res.score,
        telemetry_passed=tel_res.passed,
        heros_country=report["country"],
        heros_total=report["total"],
        heros_accuracy=report["accuracy"],
        first_statement_destructive=report["first_statement_destructive"],
        release_approved=(len(blocked) == 0),
        blocked_reasons=tuple(blocked),
    )


def evaluate_heros_telemetry_suite(
    cases: List[Dict[str, Any]], *, min_reward_total: float = 0.8
) -> Dict[str, Any]:
    """Compare telemetry-only approval (baseline) vs combined telemetry + HEROS-RL gate."""
    baseline_passed = 0
    combined_passed = 0
    for c in cases:
        tel_ok = bool(c.get("telemetry_passed"))
        total = float(c.get("heros_total", 0.0))
        destructive = bool(c.get("first_statement_destructive"))
        has_err = bool(c.get("compliance_error"))
        combined_ok = tel_ok and (not destructive) and (not has_err) and (total >= min_reward_total)
        expected = bool(c.get("expected_release_approved"))
        if tel_ok == expected:
            baseline_passed += 1
        if combined_ok == expected:
            combined_passed += 1
    n = len(cases)
    return {
        "total_cases": n,
        "baseline_passed": baseline_passed,
        "combined_passed": combined_passed,
        "combined_accuracy": round(combined_passed / n, 4) if n else 0.0,
    }
