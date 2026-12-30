# Industrial Telemetry Sentinel

[![CI](https://github.com/itsoumya-d/industrial-telemetry-sentinel/actions/workflows/ci.yml/badge.svg)](https://github.com/itsoumya-d/industrial-telemetry-sentinel/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue)
![Rust](https://img.shields.io/badge/rust-native%20core-orange)
![License](https://img.shields.io/badge/license-MIT-green)

**What it does:** Operational technology (OT) telemetry quality validator, hysteresis/chatter-suppressed alarm engine, OEE downtime analytics, bounded-memory watermarked ingest window, AI inference/schema readiness gates, and a Rust native gate core (`rust/evaluate_aeo_telemetry_suite`).

**Numbers it moves (verified locally & CI run [`52497212673`](https://github.com/itsoumya-d/industrial-telemetry-sentinel/actions/runs/52497212673)):**
- **Test suites:** **`113 passed`** in `10.86s` (`python3 -m pytest -q`) + **`8 passed`** in Rust (`1` parity over `12` fixtures + `7` unit tests)
- **Inference pipeline gate:** weight-only sizing **`2/12` -> `12/12`** failure cases
- **AI platform monitor:** latency/error-only baseline **`4/12` -> `12/12`** monitoring & schema cases (`0.027 ms`)
- **Bounded ingest window:** **`0/10` -> `10/10`** failure cases with exact count conservation (`0.352 ms`)
- **Lineage & observability:** **`24/24`** contract cases (`0.518 ms`)

**How to run it:**

```bash
python3 -m pip install -e ".[dev]"
pytest -v
(cd rust && cargo test --all)
```

---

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

## Verify-and-Repair Telemetry Loop

Scores OT telemetry envelopes against `src/telemetry_sentinel/rubric.json` (pass threshold **80 / 100**), mechanically normalizes formatting, UTC timestamps, default gateway status, and declared physical bounds for at most **3 rounds** into a JSONL audit ledger, and leaves non-mechanical faults untouched for human review.

| Check | Weight | Threshold / Pass Rule | Mechanical Repair |
| :--- | :---: | :--- | :--- |
| `required_envelope` | 20 | Non-empty `gateway_id`, `status`, `readings` | Defaults missing `status` to `"ONLINE"` |
| `tag_formatting` | 20 | Trimmed clean ASCII `tag_id` | Strips control characters & collapses whitespace |
| `timestamp_iso_utc` | 20 | Canonical UTC `YYYY-MM-DDTHH:MM:SSZ` | Normalizes ISO offsets / space separators |
| `value_bounds` | 20 | Numeric `value` inside `[min_valid, max_valid]` | Clamps spikes to declared bounds |
| `protocol_catalog` | 20 | Known protocol (`OEM_CLOUD_REST`, `GATEWAY_MODBUS_MQTT`, `OPC_UA`, `BACNET_IP`) | Non-mechanical: reported only |

### Before / After Example

```python
from telemetry_sentinel import repair_telemetry_output, verify_telemetry_output

broken = {
    "gateway_id": "bldg-gw-02",
    "readings": [{
        "tag_id": "  battery   soc\x07 ",
        "protocol": "GATEWAY_MODBUS_MQTT",
        "timestamp": "2026-11-30 10:00:00z",
        "value": 115.0,
        "min_valid": 0.0,
        "max_valid": 100.0,
    }],
}
before = verify_telemetry_output(broken)
# before.score == 20, before.passed == False

res = repair_telemetry_output(broken, ledger_path="./repair_ledger.jsonl")
# res.initial_score == 20, res.final_score == 100, res.passed == True
```

## Operational Trend Forecasting & Setpoint Optimizer

`telemetry_sentinel.optimizer` forecasts short-horizon tag drift via OLS linear regression, isolates non-finite or malformed feed rows with strict row conservation (`rows_in == rows_out + rows_rejected`), and searches discrete operating setpoints within bounded safety margins (`OperationalSetpointOptimizer`, `load_telemetry_feed`).

Measured on a 1,000-row batch (`pytest -v tests/test_optimizer.py`):
- Before: `0 / 7` optimizer checks (`ModuleNotFoundError: telemetry_sentinel.optimizer`)
- After: `7 / 7` passing (`33 / 33` full suite); 1,000-row run outputs `rows_in=1000, rows_out=990, rows_rejected=10` in `0.351 ms` with clamped safe setpoint `790.0` (under `safety_limit=795.0, safety_margin=5.0`).

### Runnable Example

```python
from datetime import datetime, timedelta, timezone
from telemetry_sentinel import OperatingEnvelope, OperationalSetpointOptimizer, TelemetrySample

base = datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)
samples = [TelemetrySample("kiln_temp_c", base + timedelta(minutes=5 * i), 820.0 + i * 1.5) for i in range(12)]
env = OperatingEnvelope(tag_id="kiln_temp_c", min_target=810.0, max_target=860.0, step_size=5.0, safety_limit=855.0, safety_margin=5.0)
report = OperationalSetpointOptimizer().run_batch(samples, [env], horizon_steps=3)
print(report.rows_in, report.rows_out, report.rows_rejected, report.recommendations[0].recommended_setpoint)
```

### Limits
- Fits single-tag univariate OLS linear trends and discrete candidate steps in memory; multi-tag coupled non-linear optimization and live OPC-UA PLC setpoint write-back are not covered yet.

## Post-Mortem Synthetic Checks & Guardrail Engine

`telemetry_sentinel.postmortem_guardrails` (`PostmortemGuardrailEngine`, `GuardrailPolicy`, `IncidentRecord`) turns blameless post-mortem root causes into repeatable automated guardrails covering latency SLOs, error budgets, FinOps token budgets, IAM least-privilege roles (`roles/owner`, `roles/editor`, wildcards rejected), `sm://` Secret Manager references, and synthetic probe health checks with deterministic SHA-256 audit digests.

Measured with `PYTHONPATH=src python3 -m telemetry_sentinel.postmortem_guardrails` and `pytest -v tests/test_postmortem_guardrails.py`:
- Before: `0 / 7` post-mortem guardrail checks (`ModuleNotFoundError: telemetry_sentinel.postmortem_guardrails`).
- After: `7 / 7` tests passing (`40 / 40` full suite in `0.17s`); single-command CLI outputs `incidents_in=1` (`passed_count=1`, `blocked_count=0`) in `0.053 ms` with exit code `0`.

```python
from telemetry_sentinel import IncidentRecord, PostmortemGuardrailEngine, RootCauseCategory

inc = IncidentRecord("INC-1", "pricing-api", RootCauseCategory.LATENCY_SLO_BREACH, 145.0, 0.1, 40.0, 18.0, ["roles/run.invoker"], {"API_KEY": "sm://projects/p/secrets/k"})
report = PostmortemGuardrailEngine().evaluate_batch([inc])
print(report.incidents_in, report.passed_count, report.blocked_count)
```

### Limits
- Evaluates in-memory policy bounds, secret-reference formats, IAM role lists, and injectable probe callbacks rather than calling cloud IAM or Terraform APIs directly.

## Simulation Solver Adapter Bridge

`telemetry_sentinel.simulation_bridge` (`SimulationAdapterRegistry`, `SimulationSolverBridge`, `SimulationCase`, `SolverPrediction`) integrates pluggable internal ML surrogates and external numerical solver adapters behind typed residual/physical bounds, surrogate fallback recovery, strict row conservation (`rows_in == rows_out + rows_rejected`), and deterministic SHA-256 batch digests.

Run the 500-case simulation benchmark:
```bash
PYTHONPATH=src python3 -m telemetry_sentinel.cli sim-eval
```

Measured on the 500-case solver/surrogate suite (`pytest -v tests/test_simulation_bridge.py`):
- Before (`flaky_cfd` without validation/fallback): `400 / 500` handled (`20%` lost to non-converged residuals and NaN outputs).
- After (`SimulationSolverBridge` with `surrogate-v1` fallback): `rows_in=500, rows_out=500, rows_rejected=0` (`bridge_handled=500` in `1.301 ms`, `7/7` tests passing).

### Limits
- Evaluates synchronous caller-registered Python solver callables over scalar summaries (`drag_coeff`, `peak_stress_mpa`, `residual`) rather than streaming full 3D mesh/field tensors or managing Kubernetes worker pods.

## Data Quality, Lineage & Operational Observability

`telemetry_sentinel.lineage_observability` (`LineageObservabilityAuditor`, `ObservabilityReport`, `PipelineHop`, `LineageContractError`) audits schema evolution contracts (flagging breaking removals or type shifts while allowing compatible nullable additions), hop-by-hop row conservation (`rows_in == rows_out + rows_rejected`), partition fanout skew, duplicate bursts, latency SLAs, and deterministic trace/span attributes.

```bash
PYTHONPATH=src python3 -m telemetry_sentinel.cli audit-lineage --input run_manifest.json
```

Measured on the 24-case lineage & observability contract suite (`pytest -v tests/test_lineage_observability.py`):
- Before (`telemetry_sentinel.lineage_observability` absent): `0 / 24` cases evaluated (`ModuleNotFoundError`).
- After: `24 / 24` cases matched (`0.518 ms`), `6 / 6` tests passing (`0.04s`), and a 200-row sample (`rows_in=200 == rows_out=195 + rows_rejected=5`) audited in `0.019 ms`.

### Limits
- Audits caller-provided JSON run manifests and declared stage counts in memory rather than querying live Airflow/Dagster metadata databases or cloud object stores directly.

## Run Locally

```bash
python3 -m pip install -e ".[dev]"
pytest
```

## Use it from an agent

Install the `telemetry-ops` skill for Claude Code, Codex, or Cursor:

```bash
git clone https://github.com/itsoumya-d/industrial-telemetry-sentinel.git
cd industrial-telemetry-sentinel && python3 -m pip install -e ".[dev]"
cp -r skills/telemetry-ops ~/.claude/skills/telemetry-ops
```

First prompt to give your agent: `Run the telemetry-ops skill on skills/telemetry-ops/fixtures/gateway_batch.json and feed_samples.json, stopping before any file changes.`

Measured with `PYTHONPATH=src pytest -v tests/test_agent_skill.py` and `PYTHONPATH=src python3 -m telemetry_sentinel.cli optimize --input skills/telemetry-ops/fixtures/feed_samples.json`:
- Before (`telemetry_sentinel.cli` and `skills/telemetry-ops` absent): `0 / 6` skill steps runnable (`No module named telemetry_sentinel.cli`), `0 / 6` tests passing.
- After: `6 / 6` skill steps verified (`6 / 6` tests passing), gateway fixture repaired `20 -> 100` only after `--approve`, and `rows_in=12 == rows_out=10 + rows_rejected=2` conserved in `0.043 ms`.

Limits: `cli.py` reads local JSON batch fixtures cleanly rather than polling live MQTT/OPC-UA broker sockets directly.

## AEO/GEO Disclosure Gate (`aeo_geo`)

Together, `industrial-telemetry-sentinel` and `aeo_geo` block operational disclosure releases unless both telemetry rubric verification (`verify_telemetry_output`) and `aeo_geo` `/api/ai-audit` citation checks pass (`baseline=6/12 -> combined=12/12` via `pytest -v tests/test_aeo_geo_integration.py`).
Run: `PYTHONPATH=src python3 integrations/aeo_geo/example.py --aeo-geo-url http://127.0.0.1:3000` (see [`integrations/aeo_geo/README.md`](integrations/aeo_geo/README.md)).
Limits: offline pytest integration executes a local stdlib `/api/ai-audit` stub rather than live external Gemini requests.

## AI Application Monitoring, Schema Registry & HITL Escalation

`telemetry_sentinel.ai_platform_monitor` (`AiApplicationMonitor`, `SchemaRegistry`, `DeployedAppTelemetry`, `DeploymentVerdict`) evaluates deployed AI applications across versioned schema contracts (`UNREGISTERED_SCHEMA`, `MISSING_REQUIRED_FIELD`, `SCHEMA_TYPE_DRIFT`), endpoint authentication enforcement (`AUTH_DISABLED`), secret hygiene (`RAW_SECRET_EXPOSED` with credential redaction), p95 latency/error SLAs, coherence thresholds, and confidence-based human-in-the-loop escalation (`ESCALATE_HUMAN` -> `COHERENT` after explicit reviewer approval).

```python
from telemetry_sentinel import AiApplicationMonitor, AppSchemaVersion, DeployedAppTelemetry, SchemaFieldSpec, SchemaRegistry

reg = SchemaRegistry()
reg.register(AppSchemaVersion("street-qa", 1, (SchemaFieldSpec("query", "string"), SchemaFieldSpec("bbox", "array"))))
report = AiApplicationMonitor(reg).evaluate_batch([
    DeployedAppTelemetry("street-qa-v1", "street-qa", 1, {"query": "string", "bbox": "array"}, 0.92, 0.89, 140.0, 0.2, True)
])
print(report.outcomes[0].verdict.value, report.apps_in)
```

```bash
PYTHONPATH=src python3 -m telemetry_sentinel.ai_platform_monitor --eval
PYTHONPATH=src pytest -v tests/test_ai_platform_monitor.py
```

Measured on the fixed 12-case monitoring & schema suite (`PYTHONPATH=src python3 -m telemetry_sentinel.ai_platform_monitor --eval`): naive latency/error-only baseline **`4 / 12` (`0.3333`)** -> governed monitoring + schema registry + HITL **`12 / 12` (`1.0000`)** in `0.027 ms` with exact verdict conservation (`6/6` tests passing in `tests/test_ai_platform_monitor.py`).

### Limits
- Evaluates caller-supplied application telemetry, declared schema types, and injected `runtime_probe` callbacks in memory rather than scraping live cloud telemetry collectors directly.

## Bounded-Memory Watermarked Ingest Window

`telemetry_sentinel.bounded_ingest_window` (`BoundedIngestWindow`, `WindowPolicy`, `StreamReading`) enforces a hard buffer cap (`max_buffer_size`) on high-rate sensor streams while classifying garbage/non-finite/out-of-range frames, late readings past the watermark (`allowed_lateness_ms`), duplicate `(sensor_id, ts_ms)` keys, silent devices (`silence_timeout_ms`), overflow evictions, and sink flush failures with actionable operator messages and exact count conservation (`received == accepted + dropped_garbage + dropped_late + dropped_duplicate`, `accepted == flushed + buffered + dropped_overflow`).

```bash
PYTHONPATH=src python3 -m telemetry_sentinel.bounded_ingest_window --eval
PYTHONPATH=src pytest -v tests/test_bounded_ingest_window.py
```

Measured on the 10-case failure suite (`PYTHONPATH=src python3 -m telemetry_sentinel.bounded_ingest_window --eval`):
- Before (naive unbounded list baseline / module absent): `0 / 10` failure cases handled.
- After (`BoundedIngestWindow`): `10 / 10` failure cases handled with conservation verified (`conservation_ok: true`, `0.352 ms`).

### Limits
- In-memory single-process window; does not persist buffer state across restarts or connect directly to Kafka/MQTT/OPC-UA brokers.

## Native core (Rust)

`rust/evaluate_aeo_telemetry_suite` is the Rust version of `evaluate_aeo_telemetry_suite` in `integrations/aeo_geo/adapter.py`. It evaluates telemetry-only release gating against combined telemetry and citation-ratio gating with typed structs, checked `i64` arithmetic, and `#![forbid(unsafe_code)]`.

Why native: A small pure-stdlib core enforces compile-time types on suite inputs, rejects non-finite thresholds and integer overflow explicitly, and provides a dependency-free gate implementation verified against Python parity fixtures.

Run its tests: `cd rust && cargo test --all`

Parity: the Rust code and the original give the same answer on all 12 cases of `fixtures/evaluate_aeo_telemetry_suite.json`, which `scripts/native_fixtures.py` writes by running the original.

## Combined Gate with HEROS-RL

`integrations/HEROS-RL/` pairs OT telemetry envelope verification (`industrial-telemetry-sentinel`) with zero-downtime migration compliance scoring (`HEROS-RL`) via `HEROS-RL`'s public JSON report or CLI subprocess interface (zero copied code).
Run: `python3 integrations/HEROS-RL/example.py --heros-rl-report integrations/HEROS-RL/fixtures/heros_rl_report.json` (exit `0` approved, `2` blocked).
Measured on the 12-case fixture: telemetry-only baseline `6 / 12` -> combined gate `12 / 12` (`0.669 ms`).

## Inference Pipeline Readiness & KV-Cache Telemetry Gate

`telemetry_sentinel.inference_pipeline_gate` validates container/runtime readiness before moving model prototypes into industrial production: checking `model_weights_mb + kv_cache_mb_per_seq * max_batch_size` memory headroom, bounded queue capacity, p95 latency and throughput SLOs, silent devices, late readings, garbage/non-finite telemetry, and runtime health probe failures with actionable operator alerts and order-invariant SHA-256 manifest digests.

```bash
PYTHONPATH=src python3 -m telemetry_sentinel.inference_pipeline_gate --eval
PYTHONPATH=src pytest -v tests/test_inference_pipeline_gate.py
```

Measured across the 12-case failure suite (`run_inference_pipeline_eval`): weight-only sizing check **`2 / 12`** -> `evaluate_inference_pipeline` **`12 / 12`** (`7/7` tests passing; exact event conservation `events_in == accepted_count + rejected_count`).

### Limits
- Validates caller-supplied runtime specs, batch telemetry events, and injected `probe` callbacks in memory; does not launch GPU containers, scrape live Kubernetes metrics, or execute CUDA/vLLM inference kernels directly.

## Content-Addressed Simulation Workflow DAG

`telemetry_sentinel.simulation_workflow` (`SimulationWorkflowRunner`, `WorkflowNode`, `WorkflowPolicy`, `compute_run_key`) schedules typed simulation DAGs in deterministic topological order with content-addressed SHA-256 caching, hard queue caps (`max_queue_size`), upstream failure isolation (`BLOCKED_UPSTREAM`), silent/late/garbage run triage, actionable remediation strings, and a JSON `to_agent_summary()` manifest.

```bash
PYTHONPATH=src python3 -m telemetry_sentinel.simulation_workflow --eval
PYTHONPATH=src pytest -v tests/test_simulation_workflow.py
```

Measured on the 12-case failure suite (`evaluate_workflow_suite`): unguarded baseline **`3 / 12`** -> `SimulationWorkflowRunner` **`12 / 12`** (`conservation_ok: true`, `0.205 ms`, `6/6` tests passing).

### Limits
- Runs synchronous in-process Python callables with an in-memory cache dictionary; does not distribute workers across cluster queues or persist artifacts to cloud object storage.
