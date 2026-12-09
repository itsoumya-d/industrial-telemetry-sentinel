# Telemetry Ops Skill (`telemetry-ops`)

Use this skill from Claude Code, Codex, or Cursor whenever inspecting, repairing, or optimizing industrial OT/HVAC/grid gateway telemetry batches without reading source files or guessing field fixes.

## Numbered Workflow

1. **Run the repository test baseline (read-only)**
   - Command: `PYTHONPATH=src pytest -v`
   - Good result: All existing tests pass (`exit 0`).

2. **Verify raw gateway payload compliance (read-only)**
   - Command: `PYTHONPATH=src python3 -m telemetry_sentinel.cli verify --input skills/telemetry-ops/fixtures/gateway_batch.json`
   - Good result: JSON report showing `score` (`20` on broken fixture, `passed: false`) and per-check breakdown (`exit 0` if `>= 80`, `exit 2` if below threshold).

3. **Dry-run mechanical repair plan before any file changes**
   - Command: `PYTHONPATH=src python3 -m telemetry_sentinel.cli repair --input skills/telemetry-ops/fixtures/gateway_batch.json`
   - Good result: Prints `status: "APPROVAL_REQUIRED"` with `projected_score`, `repaired_fields`, and `unresolved_issues` (`exit 2`), writing zero files until approved.

4. **Apply approved mechanical repairs and record JSONL ledger**
   - Stop for operator approval first. Then run:
   - Command: `PYTHONPATH=src python3 -m telemetry_sentinel.cli repair --input skills/telemetry-ops/fixtures/gateway_batch.json --approve --output /tmp/repaired_gateway.json --ledger /tmp/repair_ledger.jsonl`
   - Good result: Exits `0` with `status: "REPAIRED"`, `initial_score: 20`, `final_score: 100`, `passed: true`.

5. **Run trend forecasting and safe setpoint optimization**
   - Command: `PYTHONPATH=src python3 -m telemetry_sentinel.cli optimize --input skills/telemetry-ops/fixtures/feed_samples.json`
   - Good result: Exits `0`, prints `rows_in == rows_out + rows_rejected` (`12 == 10 + 2`), clamped `recommended_setpoint`, and `elapsed_ms`.

6. **Run synthetic postmortem guardrails**
   - Command: `PYTHONPATH=src python3 -m telemetry_sentinel.postmortem_guardrails`
   - Good result: Exits `0` with `incidents_in=1`, `passed_count=1`, `blocked_count=0`.
