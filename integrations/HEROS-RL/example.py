#!/usr/bin/env python3
"""Runnable end-to-end fixture combining industrial-telemetry-sentinel with HEROS-RL."""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
for p in (str(ROOT), str(ROOT / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)


def _load_adapter():
    adapter_path = Path(__file__).resolve().parent / "adapter.py"
    spec = importlib.util.spec_from_file_location("heros_rl_adapter", adapter_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load adapter from {adapter_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Gate telemetry verification with HEROS-RL compliance scoring.")
    parser.add_argument(
        "--heros-rl-report",
        default=str(Path(__file__).resolve().parent / "fixtures" / "heros_rl_report.json"),
        help="Path to public HEROS-RL JSON reward report.",
    )
    args = parser.parse_args(argv)

    adapter = _load_adapter()
    fixture_path = Path(__file__).resolve().parent / "fixtures" / "telemetry_governance_fixture.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))

    t0 = time.perf_counter()
    heros_report = adapter.load_heros_reward_report(args.heros_rl_report)
    report = adapter.evaluate_telemetry_with_heros(
        fixture["telemetry"],
        heros_report,
        min_reward_total=fixture.get("min_reward_total", 0.8),
    )
    eval_summary = adapter.evaluate_heros_telemetry_suite(
        fixture["judged_cases"],
        min_reward_total=fixture.get("min_reward_total", 0.8),
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    print(
        json.dumps(
            {
                "gateway_id": fixture["telemetry"]["gateway_id"],
                "telemetry_passed": report.telemetry_passed,
                "heros_country": report.heros_country,
                "heros_total": report.heros_total,
                "release_approved": report.release_approved,
                "blocked_reasons": list(report.blocked_reasons),
                "eval_summary": eval_summary,
                "elapsed_ms": elapsed_ms,
            },
            indent=2,
        )
    )
    return 0 if report.release_approved else 2


if __name__ == "__main__":
    raise SystemExit(main())
