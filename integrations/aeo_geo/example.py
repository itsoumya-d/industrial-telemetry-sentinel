#!/usr/bin/env python3
"""Runnable end-to-end fixture combining industrial-telemetry-sentinel with aeo_geo."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
for p in (str(ROOT), str(ROOT / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

from integrations.aeo_geo.adapter import (  # noqa: E402
    AeoGeoClient,
    evaluate_aeo_telemetry_suite,
    evaluate_telemetry_with_aeo,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify telemetry and aeo_geo visibility together.")
    parser.add_argument("--aeo-geo-url", required=True, help="Base URL of aeo_geo server.")
    args = parser.parse_args(argv)

    fixture_path = Path(__file__).resolve().parent / "fixtures" / "facility_compliance_fixture.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))

    client = AeoGeoClient(args.aeo_geo_url)
    report = evaluate_telemetry_with_aeo(
        fixture["telemetry"],
        fixture["website_url"],
        fixture["queries"],
        client,
        platform=fixture.get("platform", "Gemini"),
    )
    eval_summary = evaluate_aeo_telemetry_suite(fixture["judged_cases"])
    print(json.dumps({
        "gateway_id": fixture["telemetry"]["gateway_id"],
        "telemetry_passed": report.telemetry_passed,
        "citation_ratio": report.citation_ratio,
        "release_approved": report.release_approved,
        "eval_summary": eval_summary,
    }, indent=2))
    return 0 if report.release_approved else 2


if __name__ == "__main__":
    raise SystemExit(main())
