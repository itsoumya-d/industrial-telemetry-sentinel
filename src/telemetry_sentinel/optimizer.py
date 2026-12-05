"""Operational trend forecasting and constraint-safe setpoint optimization."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
from typing import Any, Callable, Dict, List, Sequence, Tuple, Union

from telemetry_sentinel.models import TelemetrySample


class OptimizerError(ValueError):
    """Raised when telemetry inputs, envelopes, or external feeds are invalid."""


@dataclass(frozen=True)
class OperatingEnvelope:
    tag_id: str
    min_target: float
    max_target: float
    step_size: float
    safety_limit: float
    safety_margin: float = 0.0
    target_gain_weight: float = 1.0
    energy_penalty_weight: float = 0.1

    def __post_init__(self) -> None:
        if not self.tag_id or not self.tag_id.strip():
            raise OptimizerError("OperatingEnvelope requires a non-empty tag_id")
        if self.min_target > self.max_target:
            raise OptimizerError("OperatingEnvelope min_target cannot exceed max_target")
        if self.step_size <= 0 or not math.isfinite(self.step_size):
            raise OptimizerError("OperatingEnvelope step_size must be a positive finite number")
        if self.safety_margin < 0 or not math.isfinite(self.safety_margin):
            raise OptimizerError("OperatingEnvelope safety_margin must be non-negative and finite")


@dataclass(frozen=True)
class ForecastResult:
    tag_id: str
    sample_count: int
    last_value: float
    slope_per_step: float
    predicted_value: float
    residual_std: float


@dataclass(frozen=True)
class OptimizationRecommendation:
    tag_id: str
    rows_in: int
    rows_out: int
    rows_rejected: int
    forecast: ForecastResult
    recommended_setpoint: float
    expected_utility: float
    baseline_utility: float
    utility_delta: float


@dataclass(frozen=True)
class BatchOptimizationReport:
    rows_in: int
    rows_out: int
    rows_rejected: int
    elapsed_ms: float
    recommendations: Tuple[OptimizationRecommendation, ...]


def _parse_iso_ts(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Missing timestamp")
    dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_telemetry_feed(
    source: Union[Path, Callable[[], Dict[str, Any]]],
    timeout_seconds: float = 5.0,
) -> Tuple[List[TelemetrySample], int]:
    """Load validated TelemetrySample records from a JSON file or callable feed."""
    t0 = time.perf_counter()
    if callable(source):
        try:
            payload = source()
        except TimeoutError as exc:
            raise OptimizerError(f"Telemetry feed read timed out: {exc}") from exc
        except Exception as exc:
            raise OptimizerError(f"Telemetry feed source failed: {exc}") from exc
    else:
        path = Path(source)
        if not path.is_file():
            raise OptimizerError(f"Telemetry feed file not found: {path}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise OptimizerError(f"Malformed JSON in telemetry feed {path}: {exc}") from exc

    if (time.perf_counter() - t0) > timeout_seconds:
        raise OptimizerError(f"Telemetry feed exceeded timeout budget ({timeout_seconds}s)")
    if not isinstance(payload, dict) or not isinstance(payload.get("readings"), list):
        raise OptimizerError("Telemetry feed payload must be a JSON object with a 'readings' list")

    accepted: List[TelemetrySample] = []
    rejected = 0
    for row in payload["readings"]:
        if not isinstance(row, dict):
            rejected += 1
            continue
        tag, val = row.get("tag_id"), row.get("value")
        if not isinstance(tag, str) or not tag.strip() or isinstance(val, bool):
            rejected += 1
            continue
        try:
            num, ts = float(val), _parse_iso_ts(row.get("timestamp"))
        except (TypeError, ValueError):
            rejected += 1
            continue
        if not math.isfinite(num):
            rejected += 1
            continue
        accepted.append(TelemetrySample(tag_id=tag.strip(), timestamp=ts, value=num))
    return accepted, rejected


class OperationalSetpointOptimizer:
    """Forecasts telemetry drift and searches bounded, safety-compliant setpoints."""

    @staticmethod
    def _filter_tag_samples(samples: Sequence[TelemetrySample], tag_id: str) -> Tuple[List[TelemetrySample], int]:
        valid: List[TelemetrySample] = []
        rejected = 0
        for s in (r for r in samples if r.tag_id == tag_id):
            if isinstance(s.value, bool) or not math.isfinite(s.value):
                rejected += 1
            else:
                valid.append(s)
        valid.sort(key=lambda s: s.timestamp)
        return valid, rejected

    def forecast_tag_horizon(
        self, samples: Sequence[TelemetrySample], tag_id: str, horizon_steps: int = 3
    ) -> Tuple[ForecastResult, int, int, int]:
        """Compute deterministic OLS trend forecast and exact row accounting."""
        if not samples:
            raise OptimizerError("Input samples must be non-empty")
        if horizon_steps < 1:
            raise OptimizerError("horizon_steps must be at least 1")
        valid, rejected = self._filter_tag_samples(samples, tag_id)
        rows_in = len(valid) + rejected
        if not valid:
            raise OptimizerError(f"No valid finite telemetry samples found for tag '{tag_id}'")

        n, ys = len(valid), [s.value for s in valid]
        if n == 1:
            return ForecastResult(tag_id, 1, ys[0], 0.0, ys[0], 0.0), rows_in, 1, rejected

        mean_x, mean_y = (n - 1) / 2.0, sum(ys) / n
        denom = sum((i - mean_x) ** 2 for i in range(n))
        slope = sum((i - mean_x) * (ys[i] - mean_y) for i in range(n)) / denom if denom > 0 else 0.0
        intercept = mean_y - slope * mean_x
        residuals = [ys[i] - (intercept + slope * i) for i in range(n)]
        residual_std = math.sqrt(sum(r * r for r in residuals) / n)
        predicted = round(intercept + slope * (n - 1 + horizon_steps), 6)
        res = ForecastResult(tag_id, n, round(ys[-1], 6), round(slope, 6), predicted, round(residual_std, 6))
        return res, rows_in, n, rejected

    def recommend_setpoint(
        self, samples: Sequence[TelemetrySample], envelope: OperatingEnvelope, horizon_steps: int = 3
    ) -> OptimizationRecommendation:
        """Select optimal discrete setpoint inside safety-bounded operating window."""
        forecast, rows_in, rows_out, rows_rejected = self.forecast_tag_horizon(samples, envelope.tag_id, horizon_steps)
        effective_upper = min(envelope.max_target, envelope.safety_limit - envelope.safety_margin)
        if effective_upper < envelope.min_target:
            raise OptimizerError(f"Safe operating ceiling {effective_upper:.4f} falls below min_target {envelope.min_target:.4f} for tag '{envelope.tag_id}'")

        steps = int(math.floor((effective_upper - envelope.min_target + 1e-9) / envelope.step_size))
        candidates = [min(round(envelope.min_target + i * envelope.step_size, 6), effective_upper) for i in range(steps + 1)] or [round(envelope.min_target, 6)]

        def _score(sp: float) -> float:
            delta = max(0.0, sp - forecast.predicted_value)
            return round(envelope.target_gain_weight * sp - envelope.energy_penalty_weight * delta - 0.05 * forecast.residual_std, 6)

        baseline_sp = min(max(forecast.last_value, envelope.min_target), effective_upper)
        baseline_util = _score(baseline_sp)
        best_sp = max(candidates, key=lambda c: (_score(c), -c))
        best_util = _score(best_sp)
        return OptimizationRecommendation(envelope.tag_id, rows_in, rows_out, rows_rejected, forecast, best_sp, best_util, baseline_util, round(best_util - baseline_util, 6))

    def run_batch(
        self, samples: Sequence[TelemetrySample], envelopes: Sequence[OperatingEnvelope], horizon_steps: int = 3
    ) -> BatchOptimizationReport:
        """Optimize all configured envelopes with conserved row accounting and timing."""
        if not samples:
            raise OptimizerError("Input samples must be non-empty")
        if not envelopes:
            raise OptimizerError("At least one OperatingEnvelope is required (empty envelope list)")
        t0 = time.perf_counter()
        recs = tuple(self.recommend_setpoint(samples, env, horizon_steps=horizon_steps) for env in envelopes)
        rows_out = sum(r.rows_out for r in recs)
        rows_rejected = sum(r.rows_rejected for r in recs)
        return BatchOptimizationReport(rows_out + rows_rejected, rows_out, rows_rejected, round((time.perf_counter() - t0) * 1000.0, 3), recs)
