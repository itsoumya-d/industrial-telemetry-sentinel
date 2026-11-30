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

## Building Gateway & OEM Device Connector Framework

Normalizes heterogeneous building management, DERMS (Distributed Energy Resource Management Systems), and equipment telemetry (EV chargers, battery storage, HVAC thermostats, solar inverters) from building edge gateways and OEM cloud APIs into canonical `TelemetrySample` streams.

### Example

```python
from telemetry_sentinel.connector import (
    BuildingGatewayConnector,
    DeviceType,
    ProtocolType,
)

connector = BuildingGatewayConnector(max_batch_devices=500)

payload = {
    "gateway_id": "bldg-gw-01",
    "status": "ONLINE",
    "readings": [
        {
            "device_id": "ev-charger-101",
            "device_type": "EV_CHARGER",
            "protocol": "OEM_CLOUD_REST",
            "timestamp": "2026-11-30T10:00:00Z",
            "metrics": {
                "charging_power_kw": 22.5,
                "active_current_a": 32.0,
            },
        },
        {
            "device_id": "battery-pack-02",
            "device_type": "BATTERY_STORAGE",
            "protocol": "GATEWAY_MODBUS_MQTT",
            "timestamp": "2026-11-30T10:00:00Z",
            "metrics": {
                "soc_pct": 85.5,
                "internal_temp_deg_f": 77.0,
            },
        },
    ],
}

result = connector.ingest_batch(payload)
print(f"Status: {result.connection_status.value}, Devices: {result.device_count}")
for sample in result.accepted_samples:
    print(f" - {sample.tag_id} = {sample.value} at {sample.timestamp}")
```

### Key Capabilities

- **Automatic Unit Normalization:** Converts electrical power (kW to W) and temperature (°F to °C), clamping percentage metrics within strict 0..100% operational bounds.
- **Hierarchical Tag Canonicalization:** Standardizes multi-tenant tag namespaces in deterministic `{gateway_id}.{device_id}.{metric}` format.
- **Malformed Isolation:** Isolates unparseable timestamps, non-numeric metrics, and missing device keys into `rejected_records` without dropping entire gateway batches.
- **Cryptographic Batch Digest:** Computes deterministic SHA-256 batch checksums over accepted sample sequences for tamper-evident data ingestion.

### Limits

- Normalization handles in-process transformations; direct edge protocol listeners (Modbus RTU over RS-485, BACnet IP polling) require local gateway daemons.

## Run Locally

```bash
python3 -m pip install -e ".[dev]"
pytest
```
