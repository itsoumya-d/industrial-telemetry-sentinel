"""Production inference pipeline readiness, KV-cache headroom, and telemetry gate."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import math
from typing import Callable, Sequence

VALID_QUANTIZATIONS = frozenset({"fp16", "bf16", "fp8", "int8", "int4"})
VALID_STATUSES = frozenset({"ok", "error"})


class InferencePipelineError(ValueError):
    """Typed error raised with a machine-readable stage on invalid specs or probe failure."""

    def __init__(self, stage: str, message: str) -> None:
        super().__init__(message)
        self.stage = stage


@dataclass(frozen=True)
class InferenceRuntimeSpec:
    model_id: str
    runtime: str
    memory_limit_mb: int
    model_weights_mb: int
    kv_cache_mb_per_seq: int
    max_batch_size: int
    quantization: str
    p95_latency_slo_ms: float
    min_throughput_rps: float
    max_queue_size: int
    silence_timeout_ms: int
    allowed_lateness_ms: int


@dataclass(frozen=True)
class InferenceEvent:
    event_id: str
    device_id: str
    event_ts_ms: int
    arrival_ts_ms: int
    latency_ms: float
    tokens_out: int
    status: str = "ok"
    error_msg: str = ""


@dataclass(frozen=True)
class PipelineReadinessReport:
    approved: bool
    memory_headroom_mb: int
    estimated_peak_mb: int
    p95_latency_ms: float
    throughput_rps: float
    events_in: int
    accepted_count: int
    rejected_count: int
    silent_devices: tuple[str, ...]
    alerts: tuple[str, ...]
    manifest_digest: str


def _is_pos_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _is_nonneg_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _is_finite_nonneg(v: object) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v)) and float(v) >= 0.0


def _validate_spec(s: InferenceRuntimeSpec) -> None:
    if not isinstance(s, InferenceRuntimeSpec):
        raise InferencePipelineError("malformed_spec", "spec must be an InferenceRuntimeSpec instance.")
    if not (isinstance(s.model_id, str) and s.model_id.strip()) or not (isinstance(s.runtime, str) and s.runtime.strip()):
        raise InferencePipelineError("malformed_spec", "model_id and runtime must be non-empty strings.")
    if not all(_is_pos_int(x) for x in (s.memory_limit_mb, s.model_weights_mb, s.max_batch_size, s.max_queue_size)):
        raise InferencePipelineError("malformed_spec", "memory/batch/queue bounds must be positive ints.")
    if not all(_is_nonneg_int(x) for x in (s.kv_cache_mb_per_seq, s.silence_timeout_ms, s.allowed_lateness_ms)):
        raise InferencePipelineError("malformed_spec", "kv_cache and timing windows must be non-negative ints.")
    if s.quantization not in VALID_QUANTIZATIONS:
        raise InferencePipelineError("malformed_spec", f"unsupported quantization {s.quantization!r}.")
    if not _is_finite_nonneg(s.p95_latency_slo_ms) or not _is_finite_nonneg(s.min_throughput_rps):
        raise InferencePipelineError("malformed_spec", "latency SLO and min_throughput_rps must be finite >= 0.")


def _digest(spec: InferenceRuntimeSpec, events: Sequence[InferenceEvent]) -> str:
    rows = sorted(
        (e.event_id, e.device_id, e.event_ts_ms, e.arrival_ts_ms, repr(e.latency_ms), e.tokens_out, e.status)
        for e in events
    )
    payload = {"model": spec.model_id, "runtime": spec.runtime, "quant": spec.quantization, "events": rows}
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()


def evaluate_inference_pipeline(
    spec: InferenceRuntimeSpec,
    events: Sequence[InferenceEvent],
    now_ts_ms: int,
    probe: Callable[[str], bool] | None = None,
) -> PipelineReadinessReport:
    """Validate container/KV-cache readiness and classify silent, late, and garbage events."""
    _validate_spec(spec)
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes)) or not events:
        raise InferencePipelineError("empty_input", "events sequence must be non-empty.")
    if not _is_nonneg_int(now_ts_ms):
        raise InferencePipelineError("malformed_spec", "now_ts_ms must be a non-negative int.")

    alerts: list[str] = []
    if probe is not None:
        try:
            healthy = bool(probe(spec.model_id))
        except Exception as exc:
            raise InferencePipelineError("probe_failed", f"runtime probe failed for {spec.model_id}: {exc}") from exc
        if not healthy:
            alerts.append(f"probe unhealthy for {spec.model_id} -> inspect container readiness and restart pod")

    peak_mb = spec.model_weights_mb + spec.kv_cache_mb_per_seq * spec.max_batch_size
    headroom_mb = spec.memory_limit_mb - peak_mb
    if headroom_mb < 0:
        alerts.append(
            f"KV-cache OOM risk ({peak_mb}MB > {spec.memory_limit_mb}MB) -> lower max_batch_size or quantize KV cache"
        )

    accepted: list[InferenceEvent] = []
    rejected_garbage = rejected_late = rejected_error = 0
    last_seen: dict[str, int] = {}
    for e in events:
        if (
            not isinstance(e, InferenceEvent)
            or not (isinstance(e.event_id, str) and e.event_id.strip())
            or not (isinstance(e.device_id, str) and e.device_id.strip())
            or not _is_nonneg_int(e.event_ts_ms)
            or not _is_nonneg_int(e.arrival_ts_ms)
            or not _is_nonneg_int(e.tokens_out)
            or not _is_finite_nonneg(e.latency_ms)
            or e.status not in VALID_STATUSES
        ):
            rejected_garbage += 1
            continue
        prev = last_seen.get(e.device_id)
        if prev is None or e.event_ts_ms > prev:
            last_seen[e.device_id] = e.event_ts_ms
        if e.status == "error":
            rejected_error += 1
        elif e.arrival_ts_ms - e.event_ts_ms > spec.allowed_lateness_ms:
            rejected_late += 1
        else:
            accepted.append(e)

    if rejected_garbage:
        alerts.append(f"{rejected_garbage} garbage event(s) quarantined -> fix client payload validation before serving")
    if rejected_late:
        alerts.append(f"{rejected_late} late event(s) dropped -> check edge clock skew and retry backpressure")
    if rejected_error:
        alerts.append(f"{rejected_error} error event(s) observed -> inspect runtime logs and rollback if recurring")

    if len(accepted) > spec.max_queue_size:
        alerts.append(f"queue overflow ({len(accepted)} > {spec.max_queue_size}) -> shed load or scale replicas")

    silent = tuple(sorted(d for d, ts in last_seen.items() if now_ts_ms - ts > spec.silence_timeout_ms))
    if silent:
        alerts.append(f"silent device(s) {','.join(silent)} -> check heartbeat and edge connectivity")

    if accepted:
        lats = sorted(float(e.latency_ms) for e in accepted)
        p95 = round(lats[min(len(lats) - 1, max(0, math.ceil(0.95 * len(lats)) - 1))], 4)
        span_s = max(1.0, (max(e.event_ts_ms for e in accepted) - min(e.event_ts_ms for e in accepted)) / 1000.0)
        rps = round(len(accepted) / span_s, 4)
        if p95 > spec.p95_latency_slo_ms + 1e-12:
            alerts.append(f"p95 latency breach ({p95}ms > {spec.p95_latency_slo_ms}ms) -> enable batching or reduce tokens")
        if rps + 1e-12 < spec.min_throughput_rps:
            alerts.append(f"throughput breach ({rps} rps < {spec.min_throughput_rps} rps) -> scale worker replicas")
    else:
        p95, rps = 0.0, 0.0
        alerts.append("zero accepted inference events -> halt rollout and inspect upstream gateway")

    rejected_total = rejected_garbage + rejected_late + rejected_error
    return PipelineReadinessReport(
        approved=len(alerts) == 0,
        memory_headroom_mb=headroom_mb,
        estimated_peak_mb=peak_mb,
        p95_latency_ms=p95,
        throughput_rps=rps,
        events_in=len(events),
        accepted_count=len(accepted),
        rejected_count=rejected_total,
        silent_devices=silent,
        alerts=tuple(sorted(alerts)),
        manifest_digest=_digest(spec, events),
    )


def run_inference_pipeline_eval() -> dict[str, int]:
    """Compare weight-only sizing check vs full readiness gate on 12 failure cases."""
    base = InferenceRuntimeSpec("m1", "vllm", 24000, 14000, 512, 8, "int8", 250.0, 2.0, 6, 5000, 1000)
    ok_ev = [InferenceEvent(f"e{i}", "d1", 1000 + i * 200, 1050 + i * 200, 90.0, 32) for i in range(4)]
    cases: list[tuple[InferenceRuntimeSpec, list[InferenceEvent], int, Callable[[str], bool] | None, bool]] = [
        (base, ok_ev, 2000, lambda _: True, True),
        (InferenceRuntimeSpec("m1", "vllm", 16000, 14000, 512, 8, "int8", 250.0, 2.0, 6, 5000, 1000), ok_ev, 2000, None, False),
        (base, ok_ev + [InferenceEvent("g1", "d1", 1900, 1950, float("nan"), 16)], 2000, None, False),
        (base, ok_ev + [InferenceEvent("l1", "d1", 1000, 4000, 90.0, 16)], 2000, None, False),
        (base, ok_ev, 9000, None, False),
        (base, [InferenceEvent(f"e{i}", "d1", 1000 + i * 100, 1020 + i * 100, 80.0, 16) for i in range(8)], 2000, None, False),
        (base, [InferenceEvent(f"e{i}", "d1", 1000 + i * 200, 1020 + i * 200, 400.0, 16) for i in range(4)], 2000, None, False),
        (base, [InferenceEvent("e1", "d1", 1000, 1020, 80.0, 16)], 1500, None, False),
        (base, ok_ev + [InferenceEvent("er", "d1", 1800, 1820, 90.0, 0, status="error")], 2000, None, False),
        (base, ok_ev, 2000, lambda _: False, False),
        (base, [InferenceEvent("e1", "d1", 1000, 5000, 80.0, 16)], 5500, None, False),
        (InferenceRuntimeSpec("m1", "vllm", 24000, 14000, 256, 8, "fp8", 200.0, 2.0, 6, 5000, 1000), ok_ev, 2000, lambda _: True, True),
    ]
    naive_ok = sum(1 for s, *_r, exp in cases if (s.model_weights_mb <= s.memory_limit_mb) == exp)
    gate_ok = sum(1 for s, evs, now, p, exp in cases if evaluate_inference_pipeline(s, evs, now, p).approved == exp)
    return {"total": len(cases), "naive_correct": naive_ok, "gate_correct": gate_ok}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--eval", action="store_true")
    args = parser.parse_args()
    if args.eval:
        print(json.dumps(run_inference_pipeline_eval()))


if __name__ == "__main__":
    main()
