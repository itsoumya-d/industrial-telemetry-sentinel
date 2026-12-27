# industrial-telemetry-sentinel + HEROS-RL

Combines OT telemetry envelope verification (`industrial-telemetry-sentinel`) with zero-downtime migration compliance scoring (`HEROS-RL`) via `HEROS-RL`'s public JSON report or CLI subprocess interface (zero copied code).

```bash
python3 integrations/HEROS-RL/example.py --heros-rl-report integrations/HEROS-RL/fixtures/heros_rl_report.json
```

Limits: verifies caller-supplied telemetry payloads and HEROS-RL reward outputs; does not run database migrations directly or fetch remote repositories.
