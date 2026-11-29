from datetime import datetime, timezone
import pytest

from telemetry_sentinel.monitor import (
    DiagnosticInsight,
    HealthStatus,
    PipelineReliabilityMonitor,
    PipelineRunReport,
    StageProfile,
)
from telemetry_sentinel.pipeline import QualityManifest


def _make_manifest(
    total: int = 1000,
    valid: int = 990,
    dlq: int = 10,
    completeness: float = 99.0,
    freshness_lag: float = 60.0,
) -> QualityManifest:
    return QualityManifest(
        total_processed=total,
        valid_count=valid,
        dlq_count=dlq,
        completeness_pct=completeness,
        freshness_lag_seconds=freshness_lag,
        staged_partitions={"year=2026/month=11/day=26/hour=12": valid},
        processed_at=datetime.now(timezone.utc),
    )


def test_pipeline_monitor_normal_healthy_run():
    """1. Normal case: high completeness, low latency, no errors results in HEALTHY status."""
    monitor = PipelineReliabilityMonitor(
        freshness_sla_seconds=300.0,
        min_completeness_pct=95.0,
        baseline_throughput_rps=50.0,
    )
    manifest = _make_manifest(total=1000, valid=995, dlq=5, completeness=99.5, freshness_lag=45.0)
    stages = [
        StageProfile("extract", duration_seconds=2.0, records_in=1000, records_out=1000, error_count=0),
        StageProfile("transform_validate", duration_seconds=5.0, records_in=1000, records_out=995, error_count=0),
        StageProfile("stage_partitions", duration_seconds=3.0, records_in=995, records_out=995, error_count=0),
    ]

    report = monitor.evaluate_run(
        run_id="run-101",
        manifest=manifest,
        duration_seconds=10.0,
        stages=stages,
    )

    assert report.run_id == "run-101"
    assert report.status == HealthStatus.HEALTHY
    assert report.health_score >= 95.0
    assert report.throughput_rps == 100.0
    assert len(report.diagnostics) == 0

    agg = PipelineReliabilityMonitor.aggregate_sla_compliance([report])
    assert agg["healthy_pct"] == 100.0
    assert agg["avg_throughput_rps"] == 100.0


def test_pipeline_monitor_empty_manifest_or_zero_records():
    """2. Empty input: empty batch manifest or empty runs list handled gracefully without divide-by-zero."""
    monitor = PipelineReliabilityMonitor()
    empty_manifest = QualityManifest(
        total_processed=0,
        valid_count=0,
        dlq_count=0,
        completeness_pct=100.0,
        freshness_lag_seconds=0.0,
        staged_partitions={},
        processed_at=datetime.now(timezone.utc),
    )

    report = monitor.evaluate_run(
        run_id="run-empty",
        manifest=empty_manifest,
        duration_seconds=0.0,
        stages=[],
    )

    assert report.status == HealthStatus.HEALTHY
    assert report.throughput_rps == 0.0
    assert report.health_score == 100.0

    # Aggregate over empty run list
    empty_agg = PipelineReliabilityMonitor.aggregate_sla_compliance([])
    assert empty_agg["run_count"] == 0.0
    assert empty_agg["healthy_pct"] == 100.0


def test_pipeline_monitor_malformed_input_validation():
    """3. Malformed input: invalid run IDs, negative durations, or bad monitor configuration raise clear errors."""
    with pytest.raises(ValueError, match="freshness_sla_seconds must be positive"):
        PipelineReliabilityMonitor(freshness_sla_seconds=-10.0)

    with pytest.raises(ValueError, match="min_completeness_pct must be between"):
        PipelineReliabilityMonitor(min_completeness_pct=105.0)

    with pytest.raises(ValueError, match="baseline_throughput_rps must be positive"):
        PipelineReliabilityMonitor(baseline_throughput_rps=0.0)

    monitor = PipelineReliabilityMonitor()
    valid_manifest = _make_manifest()

    with pytest.raises(ValueError, match="run_id cannot be empty"):
        monitor.evaluate_run(run_id="   ", manifest=valid_manifest, duration_seconds=5.0)

    with pytest.raises(ValueError, match="duration_seconds must be non-negative"):
        monitor.evaluate_run(run_id="run-bad-dur", manifest=valid_manifest, duration_seconds=-2.5)

    with pytest.raises(ValueError, match="Stage duration must be non-negative"):
        StageProfile("ingest", duration_seconds=-1.0, records_in=10, records_out=10)


def test_pipeline_monitor_boundary_values():
    """4. Boundary value: completeness exactly at threshold (95.0%) and latency at SLA border (300.0s)."""
    monitor = PipelineReliabilityMonitor(freshness_sla_seconds=300.0, min_completeness_pct=95.0)
    
    # Exactly on boundary: completeness 95.0%, freshness 300.0s
    boundary_manifest = _make_manifest(
        total=100, valid=95, dlq=5, completeness=95.0, freshness_lag=300.0
    )
    report = monitor.evaluate_run("run-boundary", boundary_manifest, duration_seconds=5.0)

    # At 95.0% completeness and 300.0s freshness, no warning diagnostics emitted
    assert not any(d.category == "COMPLETENESS" for d in report.diagnostics)
    assert not any(d.category == "FRESHNESS_SLA" for d in report.diagnostics)
    assert report.status == HealthStatus.HEALTHY

    # Just below boundary: completeness 94.9%, freshness 301.0s
    below_boundary = _make_manifest(
        total=1000, valid=949, dlq=51, completeness=94.9, freshness_lag=301.0
    )
    report_below = monitor.evaluate_run("run-below", below_boundary, duration_seconds=5.0)
    assert any(d.category == "COMPLETENESS" and d.severity == "WARNING" for d in report_below.diagnostics)
    assert any(d.category == "FRESHNESS_SLA" and d.severity == "WARNING" for d in report_below.diagnostics)


def test_pipeline_monitor_dependency_or_stage_failure_diagnosis():
    """5. Failure of dependency/stage: worker errors and extreme DLQ spikes trigger actionable remediation."""
    monitor = PipelineReliabilityMonitor(freshness_sla_seconds=300.0, baseline_throughput_rps=50.0)

    # Severe outage: SLA 2x breached, low completeness (<80%), failed write stage
    failed_manifest = _make_manifest(
        total=1000, valid=700, dlq=300, completeness=70.0, freshness_lag=900.0
    )
    failing_stages = [
        StageProfile("extract", duration_seconds=5.0, records_in=1000, records_out=1000, error_count=0),
        StageProfile("storage_write", duration_seconds=25.0, records_in=700, records_out=0, error_count=4),
    ]

    report = monitor.evaluate_run(
        run_id="run-incident-404",
        manifest=failed_manifest,
        duration_seconds=30.0,
        stages=failing_stages,
    )

    assert report.status == HealthStatus.CRITICAL
    assert report.health_score < 60.0

    # Ensure actionable remediation was generated for each failure category
    diag_map = {d.category: d for d in report.diagnostics}
    assert "FRESHNESS_SLA" in diag_map
    assert diag_map["FRESHNESS_SLA"].severity == "CRITICAL"
    assert "connector" in diag_map["FRESHNESS_SLA"].remediation.lower()

    assert "COMPLETENESS" in diag_map
    assert diag_map["COMPLETENESS"].severity == "CRITICAL"
    assert "dead-letter" in diag_map["COMPLETENESS"].remediation.lower()

    assert "STAGE_FAILURE" in diag_map
    assert diag_map["STAGE_FAILURE"].severity == "CRITICAL"
    assert "storage_write" in diag_map["STAGE_FAILURE"].remediation


def test_pipeline_monitor_health_score_invariant():
    """6. Invariant property: health_score is strictly in [0.0, 100.0] and CRITICAL status flags any critical finding."""
    monitor = PipelineReliabilityMonitor()

    test_scenarios = [
        (0.0, 5000.0, 10),      # Extremely bad
        (100.0, 0.0, 0),        # Perfect
        (50.0, 600.0, 2),       # Degraded
        (85.0, 300.0, 1),       # Boundary
        (10.0, 10000.0, 50),    # Massive failure
    ]

    for comp, lag, errs in test_scenarios:
        manifest = _make_manifest(total=100, valid=int(comp), dlq=int(100 - comp), completeness=comp, freshness_lag=lag)
        stages = [StageProfile("test_stage", 1.0, 100, int(comp), error_count=errs)]
        report = monitor.evaluate_run(f"run-inv-{comp}-{lag}", manifest, duration_seconds=2.0, stages=stages)

        # Invariant 1: Score bounds
        assert 0.0 <= report.health_score <= 100.0, f"Health score {report.health_score} out of bounds"

        # Invariant 2: Critical finding must force CRITICAL status
        has_critical_diag = any(d.severity == "CRITICAL" for d in report.diagnostics)
        if has_critical_diag or report.health_score < 60.0:
            assert report.status == HealthStatus.CRITICAL
