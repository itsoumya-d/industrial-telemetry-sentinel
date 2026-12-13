"""Tests for data quality, lineage DAG, schema-contract evolution, and observability."""
from __future__ import annotations

import pytest

from telemetry_sentinel.cli import main as cli_main
from telemetry_sentinel.lineage_observability import (
    LineageContractError,
    LineageObservabilityAuditor,
    evaluate_lineage_suite,
)


def _valid_run(
    *,
    rows_in: int = 1000,
    rows_out: int = 980,
    rows_rejected: int = 20,
    duration_ms: float = 120.0,
    partitions: int = 12,
    duplicates: int = 0,
    observed_fields: list[dict] | None = None,
) -> dict:
    expected = [
        {"name": "pack_id", "dtype": "string", "nullable": False},
        {"name": "cell_temp_c", "dtype": "float", "nullable": False},
        {"name": "soc_pct", "dtype": "float", "nullable": False},
    ]
    observed = observed_fields if observed_fields is not None else list(expected)
    return {
        "run_id": "run-bms-20261214-01",
        "contract": {
            "dataset": "battery_telemetry_gold",
            "version": "1.1.0",
            "expected_fields": expected,
            "observed_fields": observed,
        },
        "hops": [
            {
                "hop_id": "ingest_stream",
                "source": "raw_can_bus",
                "target": "bronze_telemetry",
                "rows_in": rows_in,
                "rows_out": rows_out,
                "rows_rejected": rows_rejected,
                "duration_ms": duration_ms,
                "partition_count": partitions,
                "duplicate_count": duplicates,
                "upstream_hops": [],
            },
            {
                "hop_id": "transform_warehouse",
                "source": "bronze_telemetry",
                "target": "battery_telemetry_gold",
                "rows_in": rows_out,
                "rows_out": rows_out,
                "rows_rejected": 0,
                "duration_ms": 80.0,
                "partition_count": partitions,
                "duplicate_count": 0,
                "upstream_hops": ["ingest_stream"],
            },
        ],
    }


def test_normal_lineage_and_observability_report() -> None:
    report = LineageObservabilityAuditor().audit_run(_valid_run())
    assert report.status == "HEALTHY"
    assert report.quality_score == 100.0
    assert report.rows_in == 1000
    assert report.rows_out == 980
    assert report.rows_rejected == 20
    assert report.rows_in == report.rows_out + report.rows_rejected
    assert report.lineage_edges == [("ingest_stream", "transform_warehouse")]
    assert report.violations == []
    assert report.span_attributes["telemetry.rows_in"] == 1000


def test_empty_input_raises_contract_error() -> None:
    auditor = LineageObservabilityAuditor()
    with pytest.raises(LineageContractError, match="non-empty"):
        auditor.audit_run({})
    with pytest.raises(LineageContractError, match="hops"):
        auditor.audit_run({"run_id": "r1", "contract": {"dataset": "x", "expected_fields": [], "observed_fields": []}, "hops": []})


def test_malformed_lineage_or_unknown_upstream_fails() -> None:
    auditor = LineageObservabilityAuditor()
    bad_up = _valid_run()
    bad_up["hops"][1]["upstream_hops"] = ["missing_hop"]
    with pytest.raises(LineageContractError, match="unknown upstream"):
        auditor.audit_run(bad_up)

    neg = _valid_run(rows_in=-5)
    with pytest.raises(LineageContractError, match="non-negative"):
        auditor.audit_run(neg)


def test_boundary_reject_ratio_latency_and_schema_evolution() -> None:
    auditor = LineageObservabilityAuditor(max_latency_ms=500.0, max_reject_ratio=0.05, max_partition_fanout=24)
    at_limit = auditor.audit_run(_valid_run(rows_in=1000, rows_out=950, rows_rejected=50, duration_ms=500.0, partitions=24))
    assert at_limit.status == "HEALTHY"

    over_limit = auditor.audit_run(_valid_run(rows_in=1000, rows_out=949, rows_rejected=51, duration_ms=500.5, partitions=25))
    assert over_limit.status == "CRITICAL"
    codes = {v.code for v in over_limit.violations}
    assert {"REJECT_RATIO_EXCEEDED", "LATENCY_SLA_BREACH", "PARTITION_FANOUT_HIGH"} <= codes

    # Safe nullable column addition vs breaking removal/type change
    additive = auditor.audit_run(_valid_run(observed_fields=[
        {"name": "pack_id", "dtype": "string", "nullable": False},
        {"name": "cell_temp_c", "dtype": "float", "nullable": False},
        {"name": "soc_pct", "dtype": "float", "nullable": False},
        {"name": "firmware_rev", "dtype": "string", "nullable": True},
    ]))
    assert additive.status == "HEALTHY"
    assert additive.schema_drifts == ["+firmware_rev (compatible nullable addition)"]

    breaking = auditor.audit_run(_valid_run(observed_fields=[
        {"name": "pack_id", "dtype": "int", "nullable": False},
        {"name": "cell_temp_c", "dtype": "float", "nullable": False},
    ]))
    assert breaking.status == "CRITICAL"
    assert any(v.code == "BREAKING_SCHEMA_DRIFT" for v in breaking.violations)


def test_cli_missing_file_returns_nonzero_with_error(tmp_path, capsys) -> None:
    rc = cli_main(["audit-lineage", "--input", str(tmp_path / "does_not_exist.json")])
    assert rc == 1
    captured = capsys.readouterr()
    assert "error" in captured.err.lower()


def test_row_conservation_idempotence_and_fixed_suite() -> None:
    auditor = LineageObservabilityAuditor()
    run = _valid_run()
    r1 = auditor.audit_run(run)
    r2 = auditor.audit_run(run)
    assert r1.trace_id == r2.trace_id
    assert r1.quality_score == r2.quality_score
    assert r1.lineage_edges == r2.lineage_edges

    # Silent row drop in hop 1 (rows_in 1000 != rows_out 900 + rejected 20) triggers violation
    dropped = _valid_run(rows_in=1000, rows_out=900, rows_rejected=20)
    rep_drop = auditor.audit_run(dropped)
    assert rep_drop.status == "CRITICAL"
    assert any(v.code == "ROW_ACCOUNTING_MISMATCH" for v in rep_drop.violations)

    summary = evaluate_lineage_suite()
    assert summary["total_cases"] == 24
    assert summary["matched_cases"] == 24
    assert summary["conserved_hops"] > 0
