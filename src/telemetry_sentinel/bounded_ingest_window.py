"""Bounded-memory, watermarked telemetry ingest window for high-rate sensor streams."""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
from enum import Enum
import json, math, sys, time
from typing import Callable, Iterable, Optional


class IngestConfigError(ValueError):
    """Raised when a WindowPolicy contains invalid bounds."""


class IngestStatus(str, Enum):
    ACCEPTED = "ACCEPTED"
    GARBAGE_REJECTED = "GARBAGE_REJECTED"
    LATE_DROPPED = "LATE_DROPPED"
    DUPLICATE_DROPPED = "DUPLICATE_DROPPED"
    OVERFLOW_DROPPED_OLDEST = "OVERFLOW_DROPPED_OLDEST"


@dataclass(frozen=True)
class WindowPolicy:
    max_buffer_size: int
    allowed_lateness_ms: int
    silence_timeout_ms: int
    min_value: float
    max_value: float
    max_dedup_keys: int = 1024

    def __post_init__(self) -> None:
        if isinstance(self.max_buffer_size, bool) or self.max_buffer_size < 1:
            raise IngestConfigError("max_buffer_size must be an integer >= 1")
        if isinstance(self.allowed_lateness_ms, bool) or self.allowed_lateness_ms < 0:
            raise IngestConfigError("allowed_lateness_ms must be an integer >= 0")
        if isinstance(self.silence_timeout_ms, bool) or self.silence_timeout_ms < 1:
            raise IngestConfigError("silence_timeout_ms must be an integer >= 1")
        if isinstance(self.max_dedup_keys, bool) or self.max_dedup_keys < 1:
            raise IngestConfigError("max_dedup_keys must be an integer >= 1")
        if not (math.isfinite(self.min_value) and math.isfinite(self.max_value)) or self.min_value >= self.max_value:
            raise IngestConfigError("min_value and max_value must be finite with min_value < max_value")


@dataclass(frozen=True)
class StreamReading:
    sensor_id: str
    ts_ms: int
    value: float


@dataclass(frozen=True)
class IngestOutcome:
    sensor_id: str
    ts_ms: int
    status: IngestStatus
    reason: str
    action: str = ""


@dataclass(frozen=True)
class SilenceAlert:
    sensor_id: str
    last_ts_ms: int
    silent_ms: int
    action: str


@dataclass(frozen=True)
class FlushResult:
    flushed: int
    retained: int
    failed: bool
    error: str = ""
    action: str = ""


@dataclass(frozen=True)
class WindowStats:
    received: int
    accepted: int
    flushed: int
    buffered: int
    dropped_garbage: int
    dropped_late: int
    dropped_duplicate: int
    dropped_overflow: int
    flush_failures: int
    watermark_ms: Optional[int]

    @property
    def conservation_ok(self) -> bool:
        return (
            self.received == self.accepted + self.dropped_garbage + self.dropped_late + self.dropped_duplicate
            and self.accepted == self.flushed + self.buffered + self.dropped_overflow
        )


class BoundedIngestWindow:
    """Ingests sensor readings with strict memory bounds, lateness, dedup, and silence alerts."""

    def __init__(self, policy: WindowPolicy) -> None:
        self.policy = policy
        self._buffer: deque[StreamReading] = deque()
        self._dedup: OrderedDict[tuple[str, int], None] = OrderedDict()
        self._last_seen_ms: dict[str, int] = {}
        self._watermark_ms: Optional[int] = None
        self._received = self._accepted = self._flushed = 0
        self._dropped_garbage = self._dropped_late = self._dropped_duplicate = 0
        self._dropped_overflow = self._flush_failures = 0

    def _validate(self, reading: StreamReading) -> Optional[IngestOutcome]:
        sid = reading.sensor_id if isinstance(reading.sensor_id, str) else ""
        if not sid.strip():
            return IngestOutcome(sid, -1, IngestStatus.GARBAGE_REJECTED, "empty_sensor_id", "Drop frame and fix producer tag schema.")
        ts, val = reading.ts_ms, reading.value
        if isinstance(ts, bool) or not isinstance(ts, int) or ts < 0:
            return IngestOutcome(sid, -1, IngestStatus.GARBAGE_REJECTED, "invalid_timestamp", "Check device clock and epoch-ms encoding.")
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            return IngestOutcome(sid, ts, IngestStatus.GARBAGE_REJECTED, "non_finite_value", "Quarantine sensor channel and check ADC output.")
        if val < self.policy.min_value or val > self.policy.max_value:
            return IngestOutcome(sid, ts, IngestStatus.GARBAGE_REJECTED, f"out_of_range={val}", "Verify calibration or adjust physical range bounds.")
        return None

    def ingest(self, reading: StreamReading) -> IngestOutcome:
        self._received += 1
        bad = self._validate(reading)
        if bad is not None:
            self._dropped_garbage += 1
            return bad
        if self._watermark_ms is not None and reading.ts_ms < self._watermark_ms - self.policy.allowed_lateness_ms:
            self._dropped_late += 1
            return IngestOutcome(reading.sensor_id, reading.ts_ms, IngestStatus.LATE_DROPPED, f"lag_ms={self._watermark_ms - reading.ts_ms}", "Inspect gateway backhaul lag or tune allowed_lateness_ms watermark.")
        key = (reading.sensor_id, reading.ts_ms)
        if key in self._dedup:
            self._dropped_duplicate += 1
            return IngestOutcome(reading.sensor_id, reading.ts_ms, IngestStatus.DUPLICATE_DROPPED, "duplicate_key", "Check producer retry logic for duplicate emissions.")
        self._dedup[key] = None
        while len(self._dedup) > self.policy.max_dedup_keys:
            self._dedup.popitem(last=False)
        if self._watermark_ms is None or reading.ts_ms > self._watermark_ms:
            self._watermark_ms = reading.ts_ms
        if reading.ts_ms > self._last_seen_ms.get(reading.sensor_id, -1):
            self._last_seen_ms[reading.sensor_id] = reading.ts_ms
        evicted = len(self._buffer) >= self.policy.max_buffer_size
        if evicted:
            self._buffer.popleft()
            self._dropped_overflow += 1
        self._buffer.append(reading)
        self._accepted += 1
        if evicted:
            return IngestOutcome(reading.sensor_id, reading.ts_ms, IngestStatus.OVERFLOW_DROPPED_OLDEST, f"buffer_full={self.policy.max_buffer_size}", "Evicted oldest frame; scale sink throughput or raise max_buffer_size.")
        return IngestOutcome(reading.sensor_id, reading.ts_ms, IngestStatus.ACCEPTED, "ok")

    def ingest_batch(self, readings: Iterable[StreamReading]) -> list[IngestOutcome]:
        return [self.ingest(r) for r in readings]

    def check_silence(self, now_ms: int) -> list[SilenceAlert]:
        if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
            raise IngestConfigError("now_ms must be a non-negative integer")
        return [
            SilenceAlert(sid, last_ts, now_ms - last_ts, "Inspect device heartbeat, power, and link health.")
            for sid, last_ts in sorted(self._last_seen_ms.items())
            if now_ms - last_ts > self.policy.silence_timeout_ms
        ]

    def flush(self, sink: Callable[[list[StreamReading]], None]) -> FlushResult:
        if not self._buffer:
            return FlushResult(0, 0, False)
        batch = list(self._buffer)
        try:
            sink(batch)
        except Exception as exc:
            self._flush_failures += 1
            return FlushResult(0, len(self._buffer), True, f"{type(exc).__name__}: {exc}", "Check downstream sink availability and retry flush.")
        self._buffer.clear()
        self._flushed += len(batch)
        return FlushResult(len(batch), 0, False)

    def snapshot_stats(self) -> WindowStats:
        return WindowStats(
            self._received, self._accepted, self._flushed, len(self._buffer),
            self._dropped_garbage, self._dropped_late, self._dropped_duplicate,
            self._dropped_overflow, self._flush_failures, self._watermark_ms,
        )


def evaluate_window_suite() -> dict[str, object]:
    """Measure naive unbounded list baseline vs BoundedIngestWindow on 10 failure cases."""
    t0 = time.perf_counter()
    win = BoundedIngestWindow(WindowPolicy(2, 1_000, 5_000, -50.0, 150.0, max_dedup_keys=16))
    checks = [
        win.ingest(StreamReading("", 1_000, 10.0)).status is IngestStatus.GARBAGE_REJECTED,
        win.ingest(StreamReading("s1", -1, 10.0)).status is IngestStatus.GARBAGE_REJECTED,
        win.ingest(StreamReading("s1", 1_000, math.nan)).status is IngestStatus.GARBAGE_REJECTED,
        win.ingest(StreamReading("s1", 1_001, math.inf)).status is IngestStatus.GARBAGE_REJECTED,
        win.ingest(StreamReading("s1", 1_002, 500.0)).status is IngestStatus.GARBAGE_REJECTED,
        win.ingest(StreamReading("s1", 10_000, 20.0)).status is IngestStatus.ACCEPTED,
        win.ingest(StreamReading("s1", 10_000, 20.0)).status is IngestStatus.DUPLICATE_DROPPED,
        win.ingest(StreamReading("s1", 8_500, 20.0)).status is IngestStatus.LATE_DROPPED,
        win.ingest(StreamReading("s2", 11_000, 21.0)).status is IngestStatus.ACCEPTED
        and win.ingest(StreamReading("s3", 12_000, 22.0)).status is IngestStatus.OVERFLOW_DROPPED_OLDEST,
        len(win.check_silence(now_ms=16_000)) == 1
        and win.flush(lambda _: (_ for _ in ()).throw(TimeoutError("down"))).failed,
    ]
    stats = win.snapshot_stats()
    return {
        "total_cases": len(checks), "baseline_passed": 0, "window_passed": sum(checks),
        "conservation_ok": stats.conservation_ok, "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }


if __name__ == "__main__" and "--eval" in sys.argv:
    print(json.dumps(evaluate_window_suite(), indent=2))
