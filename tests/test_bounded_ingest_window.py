"""Tests for bounded-memory watermarked telemetry ingest window."""

from __future__ import annotations

import math
import pytest

from telemetry_sentinel.bounded_ingest_window import (
    BoundedIngestWindow, IngestConfigError, IngestStatus, StreamReading, WindowPolicy, evaluate_window_suite,
)


def _policy(**overrides) -> WindowPolicy:
    defaults = dict(max_buffer_size=4, allowed_lateness_ms=1_000, silence_timeout_ms=5_000, min_value=-50.0, max_value=150.0, max_dedup_keys=16)
    defaults.update(overrides)
    return WindowPolicy(**defaults)


def test_normal_ingest_and_flush_conserves_counts() -> None:
    window = BoundedIngestWindow(_policy())
    outcomes = window.ingest_batch([
        StreamReading("well-01", 1_000, 42.5),
        StreamReading("well-01", 2_000, 43.0),
        StreamReading("well-02", 2_500, 18.2),
    ])
    assert [o.status for o in outcomes] == [IngestStatus.ACCEPTED] * 3
    flushed: list[list[StreamReading]] = []
    res = window.flush(flushed.append)
    assert res.flushed == 3 and not res.failed and len(flushed[0]) == 3
    stats = window.snapshot_stats()
    assert (stats.received, stats.accepted, stats.flushed, stats.buffered) == (3, 3, 3, 0)
    assert stats.conservation_ok is True


def test_empty_input_and_invalid_policy_boundaries() -> None:
    window = BoundedIngestWindow(_policy())
    assert window.ingest_batch([]) == [] and window.check_silence(now_ms=10_000) == []
    assert window.flush(lambda _: None).flushed == 0 and window.snapshot_stats().conservation_ok is True
    for bad_kwargs in (
        dict(max_buffer_size=0, allowed_lateness_ms=100, silence_timeout_ms=500, min_value=0.0, max_value=10.0),
        dict(max_buffer_size=4, allowed_lateness_ms=-1, silence_timeout_ms=500, min_value=0.0, max_value=10.0),
        dict(max_buffer_size=4, allowed_lateness_ms=100, silence_timeout_ms=500, min_value=10.0, max_value=10.0),
    ):
        with pytest.raises(IngestConfigError):
            WindowPolicy(**bad_kwargs)


def test_garbage_and_malformed_readings_are_rejected_with_actions() -> None:
    window = BoundedIngestWindow(_policy())
    bad = [
        StreamReading("", 1_000, 20.0), StreamReading("s1", -5, 20.0), StreamReading("s1", 1_000, math.nan),
        StreamReading("s1", 1_001, math.inf), StreamReading("s1", 1_002, "bad"),  # type: ignore[arg-type]
        StreamReading("s1", 1_003, 999.0), StreamReading("s1", True, 20.0),  # type: ignore[arg-type]
    ]
    outcomes = window.ingest_batch(bad)
    assert all(o.status is IngestStatus.GARBAGE_REJECTED and bool(o.action) for o in outcomes)
    stats = window.snapshot_stats()
    assert stats.accepted == 0 and stats.dropped_garbage == len(bad) and stats.conservation_ok is True


def test_late_reading_dropped_and_exact_lateness_boundary_accepted() -> None:
    window = BoundedIngestWindow(_policy(allowed_lateness_ms=1_000))
    assert window.ingest(StreamReading("s1", 10_000, 10.0)).status is IngestStatus.ACCEPTED
    assert window.ingest(StreamReading("s1", 9_000, 11.0)).status is IngestStatus.ACCEPTED
    late = window.ingest(StreamReading("s1", 8_999, 12.0))
    assert late.status is IngestStatus.LATE_DROPPED and "lag_ms=1001" in late.reason and "watermark" in late.action.lower()


def test_silent_device_detected_at_exact_timeout_boundary() -> None:
    window = BoundedIngestWindow(_policy(silence_timeout_ms=5_000))
    window.ingest(StreamReading("node-a", 1_000, 10.0))
    window.ingest(StreamReading("node-b", 4_000, 10.0))
    assert window.check_silence(now_ms=6_000) == []
    alerts = window.check_silence(now_ms=6_001)
    assert [a.sensor_id for a in alerts] == ["node-a"] and alerts[0].silent_ms == 5_001 and "heartbeat" in alerts[0].action.lower()


def test_overflow_enforces_bounded_buffer_and_dedup_suppresses_repeats() -> None:
    window = BoundedIngestWindow(_policy(max_buffer_size=2, max_dedup_keys=8))
    assert window.ingest(StreamReading("s1", 1_000, 1.0)).status is IngestStatus.ACCEPTED
    assert window.ingest(StreamReading("s1", 1_000, 1.0)).status is IngestStatus.DUPLICATE_DROPPED
    assert window.ingest(StreamReading("s1", 2_000, 2.0)).status is IngestStatus.ACCEPTED
    ovf = window.ingest(StreamReading("s1", 3_000, 3.0))
    assert ovf.status is IngestStatus.OVERFLOW_DROPPED_OLDEST and "buffer" in ovf.action.lower()
    stats = window.snapshot_stats()
    assert (stats.buffered, stats.dropped_duplicate, stats.dropped_overflow) == (2, 1, 1) and stats.conservation_ok is True


def test_sink_failure_retains_bounded_batch_without_crashing() -> None:
    window = BoundedIngestWindow(_policy(max_buffer_size=4))
    window.ingest_batch([StreamReading("s1", 1_000, 10.0), StreamReading("s1", 2_000, 11.0)])
    def failing_sink(_batch: list[StreamReading]) -> None:
        raise TimeoutError("downstream historian timeout")
    res = window.flush(failing_sink)
    assert res.failed is True and res.flushed == 0 and "TimeoutError" in res.error and "retry" in res.action.lower()
    stats = window.snapshot_stats()
    assert stats.buffered == 2 and stats.flush_failures == 1 and stats.conservation_ok is True


def test_property_conservation_invariant_and_suite_eval() -> None:
    suite = evaluate_window_suite()
    assert suite["baseline_passed"] == 0 and suite["window_passed"] == suite["total_cases"] == 10 and suite["conservation_ok"] is True
