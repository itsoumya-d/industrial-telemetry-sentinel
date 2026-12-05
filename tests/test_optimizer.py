from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
import random
import pytest

from telemetry_sentinel import TelemetrySample
from telemetry_sentinel.optimizer import (
    OperatingEnvelope,
    OperationalSetpointOptimizer,
    OptimizerError,
    load_telemetry_feed,
)


def _series(tag_id: str, values: list[float], start: datetime | None = None) -> list[TelemetrySample]:
    base = start or datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)
    return [TelemetrySample(tag_id=tag_id, timestamp=base + timedelta(minutes=5 * idx), value=val) for idx, val in enumerate(values)]


def test_optimizer_normal_forecast_and_setpoint() -> None:
    samples = _series("kiln_temp_c", [820.0 + i * 1.5 for i in range(12)]) + _series("airflow_lpm", [100.0 + i * 0.5 for i in range(12)])
    envelopes = [
        OperatingEnvelope(tag_id="kiln_temp_c", min_target=810.0, max_target=860.0, step_size=5.0, safety_limit=855.0, safety_margin=5.0, target_gain_weight=1.2, energy_penalty_weight=0.1),
        OperatingEnvelope(tag_id="airflow_lpm", min_target=95.0, max_target=130.0, step_size=5.0, safety_limit=125.0, safety_margin=5.0, target_gain_weight=1.0, energy_penalty_weight=0.2),
    ]
    report = OperationalSetpointOptimizer().run_batch(samples, envelopes, horizon_steps=3)
    assert report.rows_in == 24
    assert report.rows_out == 24
    assert report.rows_rejected == 0
    assert report.rows_in == report.rows_out + report.rows_rejected
    assert len(report.recommendations) == 2
    kiln_rec = next(r for r in report.recommendations if r.tag_id == "kiln_temp_c")
    assert 810.0 <= kiln_rec.recommended_setpoint <= 850.0
    assert kiln_rec.forecast.predicted_value > 836.0


def test_optimizer_empty_input_raises() -> None:
    opt = OperationalSetpointOptimizer()
    env = OperatingEnvelope(tag_id="kiln_temp_c", min_target=800.0, max_target=850.0, step_size=5.0, safety_limit=860.0, safety_margin=5.0)
    with pytest.raises(OptimizerError, match="non-empty"):
        opt.run_batch([], [env])
    with pytest.raises(OptimizerError, match="envelope"):
        opt.run_batch(_series("kiln_temp_c", [810.0, 812.0]), [])


def test_optimizer_malformed_input_rejected_or_raises() -> None:
    opt = OperationalSetpointOptimizer()
    with pytest.raises(OptimizerError, match="min_target"):
        OperatingEnvelope(tag_id="kiln_temp_c", min_target=900.0, max_target=800.0, step_size=5.0, safety_limit=920.0, safety_margin=5.0)
    bad_samples = _series("kiln_temp_c", [math.nan, math.inf, -math.inf])
    env = OperatingEnvelope(tag_id="kiln_temp_c", min_target=800.0, max_target=850.0, step_size=5.0, safety_limit=860.0, safety_margin=5.0)
    with pytest.raises(OptimizerError, match="valid"):
        opt.run_batch(bad_samples, [env])


def test_optimizer_boundary_exact_margin_clamp() -> None:
    samples = _series("pressure_kpa", [50.0, 50.0, 50.0, 50.0])
    env = OperatingEnvelope(tag_id="pressure_kpa", min_target=40.0, max_target=60.0, step_size=2.0, safety_limit=52.0, safety_margin=2.0, target_gain_weight=2.0, energy_penalty_weight=0.0)
    rec = OperationalSetpointOptimizer().recommend_setpoint(samples, env)
    assert rec.recommended_setpoint == 50.0
    assert rec.forecast.slope_per_step == 0.0
    assert rec.rows_in == 4 and rec.rows_out == 4 and rec.rows_rejected == 0


def test_optimizer_dependency_failures(tmp_path: Path) -> None:
    with pytest.raises(OptimizerError, match="not found"):
        load_telemetry_feed(tmp_path / "missing.json")
    corrupt = tmp_path / "bad.json"
    corrupt.write_text("{bad-json", encoding="utf-8")
    with pytest.raises(OptimizerError, match="Malformed"):
        load_telemetry_feed(corrupt)

    def _timeout_sink() -> dict:
        raise TimeoutError("historian read timed out")

    with pytest.raises(OptimizerError, match="timed out"):
        load_telemetry_feed(_timeout_sink, timeout_seconds=1.0)


def test_optimizer_conservation_and_idempotency_property() -> None:
    rng = random.Random(20261205)
    opt = OperationalSetpointOptimizer()
    env = OperatingEnvelope(tag_id="flow_rate", min_target=10.0, max_target=90.0, step_size=2.5, safety_limit=88.0, safety_margin=3.0)
    for trial in range(20):
        vals = [math.nan if (idx % 7 == 0 and trial % 2 == 1) else rng.uniform(20.0, 75.0) for idx in range(25)]
        samples = _series("flow_rate", vals)
        r1 = opt.run_batch(samples, [env])
        r2 = opt.run_batch(samples, [env])
        assert r1.rows_in == 25
        assert r1.rows_in == r1.rows_out + r1.rows_rejected
        assert r1.recommendations == r2.recommendations
        assert env.min_target <= r1.recommendations[0].recommended_setpoint <= 85.0


def test_optimizer_1000_row_throughput(tmp_path: Path) -> None:
    base = datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)
    readings = []
    for idx in range(1000):
        val: object = "BAD" if idx % 100 == 0 else round(750.0 + (idx % 50) * 0.8, 3)
        readings.append({"tag_id": "reactor_temp", "timestamp": (base + timedelta(seconds=10 * idx)).isoformat(), "value": val})
    feed_file = tmp_path / "feed_1000.json"
    feed_file.write_text(json.dumps({"stream_id": "plant-01", "readings": readings}), encoding="utf-8")
    samples, rejected_ingest = load_telemetry_feed(feed_file)
    assert rejected_ingest == 10
    assert len(samples) == 990
    env = OperatingEnvelope(tag_id="reactor_temp", min_target=740.0, max_target=800.0, step_size=2.0, safety_limit=795.0, safety_margin=5.0)
    report = OperationalSetpointOptimizer().run_batch(samples, [env])
    total_in = len(samples) + rejected_ingest
    assert total_in == 1000
    assert report.rows_out == 990
    assert report.elapsed_ms < 250.0
