"""Tests for production inference pipeline readiness and telemetry gating."""

from __future__ import annotations

import random
import unittest

from telemetry_sentinel.inference_pipeline_gate import (
    InferenceEvent,
    InferencePipelineError,
    InferenceRuntimeSpec,
    evaluate_inference_pipeline,
    run_inference_pipeline_eval,
)


def _spec(**kw: object) -> InferenceRuntimeSpec:
    defaults = dict(
        model_id="anomaly-llm-7b", runtime="vllm", memory_limit_mb=24000, model_weights_mb=14000,
        kv_cache_mb_per_seq=512, max_batch_size=8, quantization="int8", p95_latency_slo_ms=250.0,
        min_throughput_rps=5.0, max_queue_size=16, silence_timeout_ms=5000, allowed_lateness_ms=1000,
    )
    defaults.update(kw)
    return InferenceRuntimeSpec(**defaults)  # type: ignore[arg-type]


def _ev(eid: str, dev: str = "edge-1", ts: int = 1000, arr: int | None = None, lat: float = 80.0, tok: int = 64, status: str = "ok") -> InferenceEvent:
    return InferenceEvent(eid, dev, ts, ts + 50 if arr is None else arr, lat, tok, status)


class TestInferencePipelineGate(unittest.TestCase):
    def test_normal_case_approves_healthy_pipeline(self) -> None:
        events = [_ev(f"e{i}", ts=1000 + i * 200, lat=90.0 + i * 5) for i in range(6)]
        rep = evaluate_inference_pipeline(_spec(), events, now_ts_ms=2500)
        self.assertTrue(rep.approved)
        self.assertEqual((rep.events_in, rep.accepted_count, rep.rejected_count), (6, 6, 0))
        self.assertEqual(rep.memory_headroom_mb, 5904)
        self.assertEqual(rep.silent_devices, ())
        self.assertEqual(rep.alerts, ())
        self.assertEqual(len(rep.manifest_digest), 64)

    def test_empty_events_raises_typed_error(self) -> None:
        with self.assertRaises(InferencePipelineError) as ctx:
            evaluate_inference_pipeline(_spec(), [], now_ts_ms=2000)
        self.assertEqual(ctx.exception.stage, "empty_input")

    def test_malformed_spec_raises_typed_error(self) -> None:
        bads = [_spec(model_id=""), _spec(memory_limit_mb=0), _spec(max_batch_size=0),
                _spec(p95_latency_slo_ms=-1.0), _spec(quantization="fp99"), _spec(max_queue_size=0)]
        for bad in bads:
            with self.assertRaises(InferencePipelineError) as ctx:
                evaluate_inference_pipeline(bad, [_ev("e1")], now_ts_ms=2000)
            self.assertEqual(ctx.exception.stage, "malformed_spec")

    def test_boundary_kv_cache_and_exact_slo_limits(self) -> None:
        exact_mem = 14000 + 512 * 8
        rep = evaluate_inference_pipeline(
            _spec(memory_limit_mb=exact_mem, p95_latency_slo_ms=100.0, max_queue_size=2, min_throughput_rps=1.0),
            [_ev("e1", ts=1000, lat=100.0), _ev("e2", ts=2000, lat=100.0)],
            now_ts_ms=2500,
        )
        self.assertTrue(rep.approved)
        self.assertEqual(rep.memory_headroom_mb, 0)
        oom = evaluate_inference_pipeline(
            _spec(memory_limit_mb=exact_mem - 1),
            [_ev("e1", ts=1000, lat=80.0)],
            now_ts_ms=1500,
        )
        self.assertFalse(oom.approved)
        self.assertTrue(any("KV-cache" in a for a in oom.alerts))

    def test_probe_failure_raises_typed_error(self) -> None:
        def broken_probe(_model_id: str) -> bool:
            raise TimeoutError("runtime health endpoint timed out")

        with self.assertRaises(InferencePipelineError) as ctx:
            evaluate_inference_pipeline(_spec(), [_ev("e1")], now_ts_ms=1500, probe=broken_probe)
        self.assertEqual(ctx.exception.stage, "probe_failed")

    def test_property_event_conservation_and_order_invariance(self) -> None:
        events = [
            _ev("e1", "d1", ts=1000, lat=80.0),
            _ev("e2", "d1", ts=1200, arr=5000, lat=90.0),   # late
            _ev("e3", "d2", ts=1100, lat=float("nan")),     # garbage
            _ev("e4", "d1", ts=1400, lat=110.0),
            _ev("e5", "d3", ts=1000, lat=95.0, status="error"),
        ]
        ref = evaluate_inference_pipeline(_spec(silence_timeout_ms=2000, allowed_lateness_ms=1000), events, now_ts_ms=8000)
        self.assertEqual(ref.accepted_count + ref.rejected_count, ref.events_in)
        self.assertEqual(ref.rejected_count, 3)
        self.assertTrue(all("->" in a for a in ref.alerts))
        rng = random.Random(11)
        for _ in range(5):
            shuf = list(events)
            rng.shuffle(shuf)
            cur = evaluate_inference_pipeline(_spec(silence_timeout_ms=2000, allowed_lateness_ms=1000), shuf, now_ts_ms=8000)
            self.assertEqual((cur.manifest_digest, cur.accepted_count, cur.rejected_count, cur.alerts), (ref.manifest_digest, ref.accepted_count, ref.rejected_count, ref.alerts))

    def test_eval_suite_catches_all_12_cases(self) -> None:
        s = run_inference_pipeline_eval()
        self.assertEqual((s["total"], s["gate_correct"]), (12, 12))
        self.assertLess(s["naive_correct"], s["gate_correct"])


if __name__ == "__main__":
    unittest.main()
