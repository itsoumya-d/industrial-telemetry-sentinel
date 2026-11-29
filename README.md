# Industrial Telemetry Sentinel

Operational technology (OT) telemetry quality validator, hysteresis/chatter-suppressed alarm engine, and Overall Equipment Effectiveness (OEE) downtime analytics library in Python.

## Problem

Industrial time-series tags from PLCs, SCADA historians, and fleet sensors suffer from frozen/flatlined readings, out-of-range spikes, and chattering alarms that overwhelm operators during process upsets.

## Solution

- **Telemetry Data Quality Validation**: Flags stale/frozen sensors, physical range violations, and timestamp regressions with deterministic tag quality scoring.
- **Alarm Hysteresis & Chatter Suppression**: Applies configurable deadbands and sliding-window transition limits to isolate genuine process safety escalations from sensor noise.
- **OEE & Downtime Analytics**: Computes Availability, Performance, Quality, and composite OEE percentages with categorized downtime attribution.
- **Pipeline Reliability & Health Monitor**: Tracks batch pipeline freshness SLA drift, completeness drop-offs, and automated root-cause troubleshooting remediation.

## Pipeline Reliability & Health Monitor

Monitors telemetry ETL/ELT pipelines against data quality manifests, tracking freshness SLA drift, dead-letter reject ratios, throughput degradation, and stage error patterns with automated troubleshooting diagnostics.

### Example

```python
from telemetry_sentinel.monitor import PipelineReliabilityMonitor, StageProfile
from telemetry_sentinel.pipeline import QualityManifest

monitor = PipelineReliabilityMonitor(
    freshness_sla_seconds=300.0,
    min_completeness_pct=95.0,
    baseline_throughput_rps=50.0,
)

report = monitor.evaluate_run(
    run_id="batch-telemetry-01",
    manifest=manifest,
    duration_seconds=12.5,
    stages=[
        StageProfile("ingest", duration_seconds=3.0, records_in=1000, records_out=1000),
        StageProfile("validate_partition", duration_seconds=9.5, records_in=1000, records_out=995),
    ],
)

print(f"Status: {report.status.value}, Health Score: {report.health_score}/100")
for diag in report.diagnostics:
    print(f"[{diag.severity}] {diag.category}: {diag.message} -> {diag.remediation}")
```

### Limits

- In-memory single-node diagnostic evaluator; distributed cluster telemetry aggregation requires external state stores.
- Does not automatically retry downstream database mutations; relies on upstream pipeline executors for idempotency.

## Run Locally

```bash
python3 -m pip install -e ".[dev]"
pytest
```
