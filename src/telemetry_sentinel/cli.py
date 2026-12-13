"""Thin CLI wrapper exposing telemetry_sentinel operations for coding agents."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Dict, Optional, Sequence

from telemetry_sentinel.lineage_observability import LineageObservabilityAuditor, evaluate_lineage_suite
from telemetry_sentinel.optimizer import OperatingEnvelope, OperationalSetpointOptimizer, OptimizerError, load_telemetry_feed
from telemetry_sentinel.simulation_bridge import benchmark_simulation_bridge
from telemetry_sentinel.verify_repair import repair_telemetry_output, verify_telemetry_output


def _load_json(path_str: str) -> Dict[str, Any]:
    target = Path(path_str)
    if not target.is_file():
        raise FileNotFoundError(f"Input file not found: {target}")
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data:
        raise ValueError("Input JSON must be a non-empty object")
    return data


def cmd_verify(input_path: str) -> int:
    payload = _load_json(input_path)
    res = verify_telemetry_output(payload)
    print(json.dumps({
        "score": res.score,
        "threshold": res.threshold,
        "passed": res.passed,
        "checks": [{"name": c.name, "passed": c.passed, "mechanical": c.mechanical, "detail": c.detail} for c in res.checks],
    }, indent=2))
    return 0 if res.passed else 2


def cmd_repair(input_path: str, approve: bool, output_path: Optional[str], ledger_path: Optional[str]) -> int:
    payload = _load_json(input_path)
    if not approve:
        preview = repair_telemetry_output(payload, ledger_path=None)
        print(json.dumps({
            "status": "APPROVAL_REQUIRED",
            "initial_score": preview.initial_score,
            "projected_score": preview.final_score,
            "repaired_fields": preview.repaired_fields,
            "unresolved_issues": preview.unresolved_issues,
            "hint": "Pass --approve with --output/--ledger to write repaired files.",
        }, indent=2))
        return 2
    res = repair_telemetry_output(payload, ledger_path=ledger_path)
    if output_path:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(res.repaired_output, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "REPAIRED" if res.passed else "NEEDS_HUMAN_REVIEW",
        "initial_score": res.initial_score,
        "final_score": res.final_score,
        "passed": res.passed,
        "rounds": res.rounds,
        "repaired_fields": res.repaired_fields,
        "unresolved_issues": res.unresolved_issues,
    }, indent=2))
    return 0 if res.passed else 2


def cmd_optimize(input_path: str, horizon_steps: int) -> int:
    payload = _load_json(input_path)
    env_raw = payload.get("envelope")
    if not isinstance(env_raw, dict):
        raise OptimizerError("Feed JSON must include an 'envelope' object")
    env = OperatingEnvelope(
        tag_id=str(env_raw["tag_id"]),
        min_target=float(env_raw["min_target"]),
        max_target=float(env_raw["max_target"]),
        step_size=float(env_raw["step_size"]),
        safety_limit=float(env_raw["safety_limit"]),
        safety_margin=float(env_raw.get("safety_margin", 0.0)),
    )
    accepted, feed_rejected = load_telemetry_feed(Path(input_path))
    report = OperationalSetpointOptimizer().run_batch(accepted, [env], horizon_steps=horizon_steps)
    rows_in = report.rows_in + feed_rejected
    rows_rejected = report.rows_rejected + feed_rejected
    recs = [{"tag_id": r.tag_id, "recommended_setpoint": r.recommended_setpoint, "predicted_value": r.forecast.predicted_value} for r in report.recommendations]
    print(json.dumps({
        "rows_in": rows_in,
        "rows_out": report.rows_out,
        "rows_rejected": rows_rejected,
        "elapsed_ms": round(report.elapsed_ms, 3),
        "recommendations": recs,
    }, indent=2))
    return 0


def cmd_sim_eval() -> int:
    b = benchmark_simulation_bridge()
    print(json.dumps(b.__dict__, indent=2))
    return 0 if b.rows_in == b.rows_out + b.rows_rejected == 500 else 1


def cmd_audit_lineage(input_path: str) -> int:
    payload = _load_json(input_path)
    report = LineageObservabilityAuditor().audit_run(payload)
    print(json.dumps({
        "run_id": report.run_id,
        "status": report.status,
        "quality_score": report.quality_score,
        "rows_in": report.rows_in,
        "rows_out": report.rows_out,
        "rows_rejected": report.rows_rejected,
        "trace_id": report.trace_id,
        "schema_drifts": report.schema_drifts,
        "lineage_edges": report.lineage_edges,
        "violations": [{"code": v.code, "hop_id": v.hop_id, "detail": v.detail} for v in report.violations],
        "elapsed_ms": round(report.elapsed_ms, 3),
    }, indent=2))
    return 0 if report.status == "HEALTHY" else 2


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="CLI entrypoint for industrial-telemetry-sentinel agent skills.")
    sub = parser.add_subparsers(dest="command", required=True)
    p_ver = sub.add_parser("verify", help="Score a telemetry batch against rubric.json")
    p_ver.add_argument("--input", required=True)
    p_rep = sub.add_parser("repair", help="Preview or apply mechanical telemetry repairs")
    p_rep.add_argument("--input", required=True)
    p_rep.add_argument("--approve", action="store_true", help="Confirm operator approval before writing files")
    p_rep.add_argument("--output")
    p_rep.add_argument("--ledger")
    p_opt = sub.add_parser("optimize", help="Run trend forecast and safe setpoint optimization")
    p_opt.add_argument("--input", required=True)
    p_opt.add_argument("--horizon-steps", type=int, default=3)
    sub.add_parser("sim-eval", help="Run 500-case simulation adapter bridge benchmark")
    p_lin = sub.add_parser("audit-lineage", help="Audit telemetry data contracts, hop lineage conservation, and observability")
    p_lin.add_argument("--input", required=True)

    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "verify":
            return cmd_verify(args.input)
        if args.command == "repair":
            return cmd_repair(args.input, args.approve, args.output, args.ledger)
        if args.command == "optimize":
            return cmd_optimize(args.input, args.horizon_steps)
        if args.command == "sim-eval":
            return cmd_sim_eval()
        if args.command == "audit-lineage":
            return cmd_audit_lineage(args.input)
        return 1
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
