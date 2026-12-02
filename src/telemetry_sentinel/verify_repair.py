"""Verify-and-repair quality loop for industrial OT telemetry payloads."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Set

VALID_PROTOCOLS: Set[str] = {
    "OEM_CLOUD_REST",
    "GATEWAY_MODBUS_MQTT",
    "OPC_UA",
    "BACNET_IP",
}
VALID_GATEWAY_STATUSES: Set[str] = {"ONLINE", "DEGRADED", "OFFLINE"}
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class TelemetryCheckResult:
    """Result of an individual rubric check."""

    name: str
    weight: int
    passed: bool
    mechanical: bool
    detail: str


@dataclass(frozen=True)
class TelemetryVerificationScore:
    """Aggregate rubric verification score and per-check breakdown."""

    score: int
    threshold: int
    passed: bool
    checks: List[TelemetryCheckResult]


@dataclass
class TelemetryRepairResult:
    """Result of bounded mechanical repair loop and JSONL ledger history."""

    repaired_output: Dict[str, Any]
    initial_score: int
    final_score: int
    passed: bool
    rounds: int
    repaired_fields: List[str]
    unresolved_issues: List[str]
    history: List[Dict[str, Any]] = field(default_factory=list)


def default_rubric_path() -> Path:
    """Return default rubric.json path inside package."""
    return Path(__file__).parent / "rubric.json"


def load_rubric(rubric_path: Optional[str] = None) -> Dict[str, Any]:
    """Load and validate telemetry rubric definition from disk."""
    path = Path(rubric_path) if rubric_path else default_rubric_path()
    data = json.loads(path.read_text(encoding="utf-8"))
    checks = data.get("checks", [])
    if sum(int(c["weight"]) for c in checks) != 100:
        raise ValueError("Rubric check weights must sum to 100")
    return data


def _clean_text(value: str) -> str:
    return _SPACE_RE.sub(" ", _CONTROL_RE.sub("", value)).strip()


def _parse_iso_utc(raw: Any) -> Optional[str]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = raw.strip().replace(" ", "T")
    if cleaned.endswith("z"):
        cleaned = cleaned[:-1] + "Z"
    try:
        iso_in = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
        dt = datetime.fromisoformat(iso_in)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def _is_clean_utc_iso(raw: Any) -> bool:
    if not isinstance(raw, str) or not raw.endswith("Z"):
        return False
    return _parse_iso_utc(raw) == raw


def verify_telemetry_output(
    payload: Dict[str, Any],
    rubric_path: Optional[str] = None,
) -> TelemetryVerificationScore:
    """Score a gateway telemetry batch from 0 to 100 against rubric.json."""
    if not isinstance(payload, dict) or not payload:
        raise ValueError("payload must be a non-empty dictionary")
    rubric = load_rubric(rubric_path)
    threshold = int(rubric.get("threshold", 80))
    readings = payload.get("readings")
    has_readings = isinstance(readings, list) and len(readings) > 0
    rows = readings if isinstance(readings, list) else []

    gw_ok = isinstance(payload.get("gateway_id"), str) and bool(payload["gateway_id"].strip())
    st_ok = payload.get("status") in VALID_GATEWAY_STATUSES
    env_ok = gw_ok and st_ok and has_readings

    fmt_ok = has_readings and all(
        isinstance(r, dict)
        and isinstance(r.get("tag_id"), str)
        and r["tag_id"] == _clean_text(r["tag_id"])
        and bool(r["tag_id"])
        for r in rows
    )
    ts_ok = has_readings and all(isinstance(r, dict) and _is_clean_utc_iso(r.get("timestamp")) for r in rows)

    def _bounds_valid(row: Any) -> bool:
        if not isinstance(row, dict):
            return False
        val = row.get("value")
        if not isinstance(val, (int, float)) or isinstance(val, bool) or math.isnan(val) or math.isinf(val):
            return False
        lo, hi = row.get("min_valid"), row.get("max_valid")
        if lo is not None and val < lo:
            return False
        if hi is not None and val > hi:
            return False
        return True

    bounds_ok = has_readings and all(_bounds_valid(r) for r in rows)
    proto_ok = has_readings and all(
        isinstance(r, dict) and r.get("protocol") in VALID_PROTOCOLS for r in rows
    )

    outcomes = {
        "required_envelope": (env_ok, "Valid gateway_id, status, and readings" if env_ok else "Missing gateway_id, status, or readings"),
        "tag_formatting": (fmt_ok, "Clean ASCII identifiers" if fmt_ok else "Dirty whitespace/control chars in tag_id"),
        "timestamp_iso_utc": (ts_ok, "Canonical UTC Z timestamps" if ts_ok else "Non-canonical timestamp format"),
        "value_bounds": (bounds_ok, "Readings within valid bounds" if bounds_ok else "Reading outside [min_valid, max_valid] or non-numeric"),
        "protocol_catalog": (proto_ok, "Known OT telemetry protocol" if proto_ok else "Unknown or missing telemetry protocol requires human review"),
    }

    checks: List[TelemetryCheckResult] = []
    score = 0
    for spec in rubric["checks"]:
        name = spec["name"]
        weight = int(spec["weight"])
        passed, detail = outcomes[name]
        if passed:
            score += weight
        checks.append(TelemetryCheckResult(name=name, weight=weight, passed=passed, mechanical=bool(spec["mechanical"]), detail=detail))
    return TelemetryVerificationScore(score=score, threshold=threshold, passed=score >= threshold, checks=checks)


def repair_telemetry_output(
    payload: Dict[str, Any],
    rubric_path: Optional[str] = None,
    ledger_path: Optional[str] = None,
    max_rounds: int = 3,
) -> TelemetryRepairResult:
    """Repair mechanical faults for up to 3 rounds and report non-mechanical defects."""
    working = copy.deepcopy(payload)
    initial = verify_telemetry_output(working, rubric_path=rubric_path)
    if initial.passed:
        return TelemetryRepairResult(
            repaired_output=working,
            initial_score=initial.score,
            final_score=initial.score,
            passed=True,
            rounds=0,
            repaired_fields=[],
            unresolved_issues=[],
        )

    applied: List[str] = []
    history: List[Dict[str, Any]] = []
    current = initial
    capped_rounds = min(max_rounds, int(load_rubric(rubric_path).get("max_rounds", 3)))

    for rnd in range(1, capped_rounds + 1):
        round_repairs: List[str] = []
        if working.get("status") not in VALID_GATEWAY_STATUSES:
            working["status"] = "ONLINE"
            round_repairs.append("status")

        rows = working.get("readings") if isinstance(working.get("readings"), list) else []
        for idx, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            tag = row.get("tag_id")
            if isinstance(tag, str) and tag != _clean_text(tag) and _clean_text(tag):
                row["tag_id"] = _clean_text(tag)
                round_repairs.append(f"readings[{idx}].tag_id")
            ts_norm = _parse_iso_utc(row.get("timestamp"))
            if ts_norm and row.get("timestamp") != ts_norm:
                row["timestamp"] = ts_norm
                round_repairs.append(f"readings[{idx}].timestamp")
            val = row.get("value")
            if isinstance(val, (int, float)) and not isinstance(val, bool) and not math.isnan(val):
                lo, hi = row.get("min_valid"), row.get("max_valid")
                if lo is not None and val < lo:
                    row["value"] = lo
                    round_repairs.append(f"readings[{idx}].value")
                elif hi is not None and val > hi:
                    row["value"] = hi
                    round_repairs.append(f"readings[{idx}].value")

        after = verify_telemetry_output(working, rubric_path=rubric_path)
        unresolved = [f"{c.name}: {c.detail}" for c in after.checks if not c.passed and not c.mechanical]
        entry = {
            "round": rnd,
            "score_before": current.score,
            "score_after": after.score,
            "passed": after.passed,
            "repaired_fields": round_repairs,
            "unresolved_issues": unresolved,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        history.append(entry)
        applied.extend(f for f in round_repairs if f not in applied)
        if ledger_path:
            lp = Path(ledger_path)
            lp.parent.mkdir(parents=True, exist_ok=True)
            with lp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")
        current = after
        if after.passed or not round_repairs:
            break

    final_unresolved = [f"{c.name}: {c.detail}" for c in current.checks if not c.passed]
    return TelemetryRepairResult(
        repaired_output=working,
        initial_score=initial.score,
        final_score=current.score,
        passed=current.passed,
        rounds=len(history),
        repaired_fields=applied,
        unresolved_issues=final_unresolved,
        history=history,
    )
