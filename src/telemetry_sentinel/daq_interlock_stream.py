"""High-frequency DAQ frame validator, M-of-N latched safety interlock, and time-series exporter."""

from __future__ import annotations

import hashlib
import json
import math
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum


class DaqConfigError(ValueError):
    """Raised when DAQ channel specifications, baselines, or export parameters are invalid."""


class InterlockState(str, Enum):
    NOMINAL = "NOMINAL"
    PRE_ALARM = "PRE_ALARM"
    TRIPPED = "TRIPPED"
    LATCHED = "LATCHED"


class DaqFrameStatus(str, Enum):
    ACCEPTED = "ACCEPTED"
    OUT_OF_RANGE = "OUT_OF_RANGE"
    SATURATED = "SATURATED"
    SEQUENCE_GAP = "SEQUENCE_GAP"
    CLOCK_SKEW = "CLOCK_SKEW"
    NON_FINITE = "NON_FINITE"


def _ensure_non_empty(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DaqConfigError(f"{field_name} must be a non-empty string")
    return value.strip()


def _ensure_finite(value: float, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise DaqConfigError(f"{field_name} must be finite numeric")
    return float(value)


@dataclass(frozen=True)
class DaqChannelSpec:
    """Configuration for a polled or streamed hardware telemetry channel."""

    channel_id: str
    unit: str
    min_valid: float
    max_valid: float
    trip_low: float
    trip_high: float
    hysteresis: float = 0.0
    m_of_n: int = 2
    window_size: int = 3
    adc_rail_low: float | None = None
    adc_rail_high: float | None = None
    max_step_ns: int | None = None
    latching: bool = True

    def __post_init__(self) -> None:
        _ensure_non_empty(self.channel_id, "channel_id")
        _ensure_non_empty(self.unit, "unit")
        min_v = _ensure_finite(self.min_valid, "min_valid")
        max_v = _ensure_finite(self.max_valid, "max_valid")
        t_low = _ensure_finite(self.trip_low, "trip_low")
        t_high = _ensure_finite(self.trip_high, "trip_high")
        hyst = _ensure_finite(self.hysteresis, "hysteresis")
        if min_v > max_v:
            raise DaqConfigError("min_valid must be <= max_valid")
        if t_low >= t_high:
            raise DaqConfigError("trip_low must be < trip_high")
        if hyst < 0 or (t_low + hyst) >= (t_high - hyst):
            raise DaqConfigError("hysteresis must be non-negative and keep a non-empty safe band")
        if isinstance(self.window_size, bool) or not isinstance(self.window_size, int) or self.window_size < 1:
            raise DaqConfigError("window_size must be an integer >= 1")
        if (
            isinstance(self.m_of_n, bool)
            or not isinstance(self.m_of_n, int)
            or self.m_of_n < 1
            or self.m_of_n > self.window_size
        ):
            raise DaqConfigError("m_of_n must satisfy 1 <= m_of_n <= window_size")
        if self.adc_rail_low is not None:
            _ensure_finite(self.adc_rail_low, "adc_rail_low")
        if self.adc_rail_high is not None:
            _ensure_finite(self.adc_rail_high, "adc_rail_high")
        if self.adc_rail_low is not None and self.adc_rail_high is not None and self.adc_rail_low >= self.adc_rail_high:
            raise DaqConfigError("adc_rail_low must be < adc_rail_high")
        if self.max_step_ns is not None and (isinstance(self.max_step_ns, bool) or self.max_step_ns <= 0):
            raise DaqConfigError("max_step_ns must be positive when set")


@dataclass(frozen=True)
class DaqFrame:
    """Single deterministic hardware/PLC/bus telemetry sample."""

    channel_id: str
    seq_no: int
    timestamp_ns: int
    value: float
    tags: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _ensure_non_empty(self.channel_id, "channel_id")
        if isinstance(self.seq_no, bool) or not isinstance(self.seq_no, int) or self.seq_no < 0:
            raise DaqConfigError("seq_no must be an integer >= 0")
        if isinstance(self.timestamp_ns, bool) or not isinstance(self.timestamp_ns, int) or self.timestamp_ns < 0:
            raise DaqConfigError("timestamp_ns must be an integer >= 0")


@dataclass(frozen=True)
class ChannelInterlockDecision:
    channel_id: str
    seq_no: int
    timestamp_ns: int
    frame_status: DaqFrameStatus
    interlock_state: InterlockState
    tripped: bool
    breach_count: int
    detail: str = ""


@dataclass(frozen=True)
class SimulationChannelBaseline:
    """Expected steady-state simulation envelope used to flag telemetry model drift."""

    channel_id: str
    expected_mean: float
    max_abs_deviation: float
    max_rms_residual: float

    def __post_init__(self) -> None:
        _ensure_non_empty(self.channel_id, "channel_id")
        _ensure_finite(self.expected_mean, "expected_mean")
        dev = _ensure_finite(self.max_abs_deviation, "max_abs_deviation")
        rms = _ensure_finite(self.max_rms_residual, "max_rms_residual")
        if dev <= 0 or rms <= 0:
            raise DaqConfigError("max_abs_deviation and max_rms_residual must be > 0")


@dataclass(frozen=True)
class SimulationDriftResult:
    channel_id: str
    sample_count: int
    observed_mean: float
    mean_abs_error: float
    rms_residual: float
    drifted: bool


@dataclass(frozen=True)
class RunTelemetryReport:
    run_id: str
    frames_total: int
    frames_accepted: int
    dropped_sequences: int
    saturated_count: int
    clock_skew_count: int
    out_of_range_count: int
    interlock_trips: int
    active_latched_channels: tuple[str, ...]
    simulation_drift_channels: tuple[str, ...]
    drift_results: tuple[SimulationDriftResult, ...]
    line_protocol_lines: tuple[str, ...]
    decisions: tuple[ChannelInterlockDecision, ...]
    run_digest: str


def _escape_measurement(name: str) -> str:
    return name.replace("\\", "\\\\").replace(",", "\\,").replace(" ", "\\ ")


def _escape_tag_or_field_key(name: str) -> str:
    return name.replace("\\", "\\\\").replace(",", "\\,").replace("=", "\\=").replace(" ", "\\ ")


def _escape_field_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def format_influx_line_protocol(
    measurement: str,
    frame: DaqFrame,
    status: DaqFrameStatus,
    state: InterlockState,
) -> str:
    """Serialize a validated DAQ frame into InfluxDB Line Protocol with nanosecond precision."""
    clean_measurement = _escape_measurement(_ensure_non_empty(measurement, "measurement"))
    tags: dict[str, str] = {"channel": frame.channel_id}
    for k, v in frame.tags.items():
        if str(k).strip() and str(v).strip():
            tags[str(k).strip()] = str(v).strip()
    tag_part = ",".join(
        f"{_escape_tag_or_field_key(k)}={_escape_tag_or_field_key(tags[k])}"
        for k in sorted(tags)
    )
    finite_val = frame.value if math.isfinite(frame.value) else 0.0
    fields = [
        f"value={float(finite_val)}",
        f"seq={frame.seq_no}i",
        f"valid={'true' if status == DaqFrameStatus.ACCEPTED else 'false'}",
        f"status={_escape_field_str(status.value)}",
        f"interlock={_escape_field_str(state.value)}",
    ]
    return f"{clean_measurement},{tag_part} {','.join(fields)} {frame.timestamp_ns}"


@dataclass
class _ChannelRuntimeState:
    last_seq: int | None = None
    last_ts_ns: int | None = None
    last_good_value: float | None = None
    state: InterlockState = InterlockState.NOMINAL
    breach_window: deque[bool] = field(default_factory=deque)


class DaqInterlockMonitor:
    """Stateful multi-channel DAQ stream validator, M-of-N interlock FSM, and run exporter."""

    def __init__(self, specs: Sequence[DaqChannelSpec]) -> None:
        if not specs:
            raise DaqConfigError("At least one DaqChannelSpec is required")
        self._specs: dict[str, DaqChannelSpec] = {}
        self._runtime: dict[str, _ChannelRuntimeState] = {}
        for spec in specs:
            if spec.channel_id in self._specs:
                raise DaqConfigError(f"Duplicate channel_id: {spec.channel_id}")
            self._specs[spec.channel_id] = spec
            self._runtime[spec.channel_id] = _ChannelRuntimeState(
                breach_window=deque(maxlen=spec.window_size)
            )
        self._dropped_sequences = 0
        self._interlock_trips = 0

    def get_state(self, channel_id: str) -> InterlockState:
        if channel_id not in self._runtime:
            raise DaqConfigError(f"Unknown channel_id: {channel_id}")
        return self._runtime[channel_id].state

    def reset_latch(self, channel_id: str) -> bool:
        """Reset a LATCHED interlock once the latest finite sample is inside the hysteresis safe band."""
        if channel_id not in self._specs:
            raise DaqConfigError(f"Unknown channel_id: {channel_id}")
        spec = self._specs[channel_id]
        rt = self._runtime[channel_id]
        if rt.state != InterlockState.LATCHED:
            return False
        if rt.last_good_value is None:
            return False
        safe_low = spec.trip_low + spec.hysteresis
        safe_high = spec.trip_high - spec.hysteresis
        if not (safe_low <= rt.last_good_value <= safe_high):
            return False
        rt.breach_window.clear()
        rt.state = InterlockState.NOMINAL
        return True

    def process_frame(self, frame: DaqFrame) -> ChannelInterlockDecision:
        if frame.channel_id not in self._specs:
            raise DaqConfigError(f"Unregistered channel_id: {frame.channel_id}")
        spec = self._specs[frame.channel_id]
        rt = self._runtime[frame.channel_id]

        # Sequence continuity and monotonic timestamp checks.
        seq_gap = 0
        if rt.last_seq is not None and frame.seq_no > rt.last_seq + 1:
            seq_gap = frame.seq_no - (rt.last_seq + 1)
            self._dropped_sequences += seq_gap

        clock_skew = False
        if rt.last_ts_ns is not None:
            if frame.timestamp_ns <= rt.last_ts_ns:
                clock_skew = True
            elif spec.max_step_ns is not None and (frame.timestamp_ns - rt.last_ts_ns) > spec.max_step_ns:
                clock_skew = True

        rt.last_seq = max(rt.last_seq, frame.seq_no) if rt.last_seq is not None else frame.seq_no
        if rt.last_ts_ns is None or frame.timestamp_ns > rt.last_ts_ns:
            rt.last_ts_ns = frame.timestamp_ns

        # Frame quality classification (non-finite > clock skew > saturation > physical bounds > seq gap).
        if not math.isfinite(frame.value):
            status = DaqFrameStatus.NON_FINITE
            detail = "non-finite sample rejected"
        elif clock_skew:
            status = DaqFrameStatus.CLOCK_SKEW
            detail = "timestamp regression or step violation"
        elif (spec.adc_rail_low is not None and frame.value <= spec.adc_rail_low) or (
            spec.adc_rail_high is not None and frame.value >= spec.adc_rail_high
        ):
            status = DaqFrameStatus.SATURATED
            detail = "ADC rail saturation detected"
        elif frame.value < spec.min_valid or frame.value > spec.max_valid:
            status = DaqFrameStatus.OUT_OF_RANGE
            detail = f"value {frame.value} outside [{spec.min_valid}, {spec.max_valid}] {spec.unit}"
        elif seq_gap > 0:
            status = DaqFrameStatus.SEQUENCE_GAP
            detail = f"missed {seq_gap} sequence frame(s)"
        else:
            status = DaqFrameStatus.ACCEPTED
            detail = "nominal"

        rising_trip = False
        if status in (DaqFrameStatus.ACCEPTED, DaqFrameStatus.SEQUENCE_GAP):
            rt.last_good_value = float(frame.value)
            breach = frame.value >= spec.trip_high or frame.value <= spec.trip_low
            rt.breach_window.append(breach)
            breach_count = sum(1 for b in rt.breach_window if b)

            prev_tripped = rt.state in (InterlockState.TRIPPED, InterlockState.LATCHED)
            if rt.state == InterlockState.LATCHED:
                pass
            elif breach_count >= spec.m_of_n:
                rt.state = InterlockState.LATCHED if spec.latching else InterlockState.TRIPPED
                if not prev_tripped:
                    self._interlock_trips += 1
                    rising_trip = True
            elif rt.state == InterlockState.TRIPPED:
                safe_low = spec.trip_low + spec.hysteresis
                safe_high = spec.trip_high - spec.hysteresis
                if breach_count == 0 and safe_low <= frame.value <= safe_high:
                    rt.state = InterlockState.NOMINAL
            elif breach_count > 0:
                rt.state = InterlockState.PRE_ALARM
            else:
                rt.state = InterlockState.NOMINAL
        else:
            breach_count = sum(1 for b in rt.breach_window if b)

        return ChannelInterlockDecision(
            channel_id=frame.channel_id,
            seq_no=frame.seq_no,
            timestamp_ns=frame.timestamp_ns,
            frame_status=status,
            interlock_state=rt.state,
            tripped=rising_trip,
            breach_count=breach_count,
            detail=detail,
        )

    def reconcile_simulation(
        self,
        baselines: Sequence[SimulationChannelBaseline],
        accepted_values: Mapping[str, Sequence[float]],
    ) -> tuple[SimulationDriftResult, ...]:
        """Compare observed valid telemetry windows against steady-state simulation baselines."""
        results: list[SimulationDriftResult] = []
        for base in baselines:
            vals = list(accepted_values.get(base.channel_id, ()))
            if not vals:
                results.append(
                    SimulationDriftResult(
                        channel_id=base.channel_id,
                        sample_count=0,
                        observed_mean=0.0,
                        mean_abs_error=base.max_abs_deviation,
                        rms_residual=base.max_rms_residual,
                        drifted=True,
                    )
                )
                continue
            mean_obs = sum(vals) / len(vals)
            abs_err = abs(mean_obs - base.expected_mean)
            rms = math.sqrt(sum((v - base.expected_mean) ** 2 for v in vals) / len(vals))
            drifted = abs_err > base.max_abs_deviation or rms > base.max_rms_residual
            results.append(
                SimulationDriftResult(
                    channel_id=base.channel_id,
                    sample_count=len(vals),
                    observed_mean=round(mean_obs, 6),
                    mean_abs_error=round(abs_err, 6),
                    rms_residual=round(rms, 6),
                    drifted=drifted,
                )
            )
        return tuple(results)

    def ingest_run(
        self,
        run_id: str,
        measurement: str,
        frames: Iterable[DaqFrame],
        baselines: Sequence[SimulationChannelBaseline] = (),
    ) -> RunTelemetryReport:
        clean_run = _ensure_non_empty(run_id, "run_id")
        clean_measurement = _ensure_non_empty(measurement, "measurement")
        decisions: list[ChannelInterlockDecision] = []
        lines: list[str] = []
        accepted_vals: dict[str, list[float]] = {}
        accepted = 0
        saturated = 0
        skewed = 0
        oor = 0

        for frame in frames:
            dec = self.process_frame(frame)
            decisions.append(dec)
            lines.append(
                format_influx_line_protocol(
                    clean_measurement,
                    frame,
                    dec.frame_status,
                    dec.interlock_state,
                )
            )
            if dec.frame_status in (DaqFrameStatus.ACCEPTED, DaqFrameStatus.SEQUENCE_GAP):
                if dec.frame_status == DaqFrameStatus.ACCEPTED:
                    accepted += 1
                accepted_vals.setdefault(frame.channel_id, []).append(float(frame.value))
            elif dec.frame_status == DaqFrameStatus.SATURATED:
                saturated += 1
            elif dec.frame_status == DaqFrameStatus.CLOCK_SKEW:
                skewed += 1
            elif dec.frame_status == DaqFrameStatus.OUT_OF_RANGE:
                oor += 1

        drift_results = self.reconcile_simulation(baselines, accepted_vals)
        drifted_channels = tuple(r.channel_id for r in drift_results if r.drifted)
        latched = tuple(
            cid for cid, rt in sorted(self._runtime.items()) if rt.state == InterlockState.LATCHED
        )
        digest_payload = {
            "run_id": clean_run,
            "frames_total": len(decisions),
            "frames_accepted": accepted,
            "dropped_sequences": self._dropped_sequences,
            "interlock_trips": self._interlock_trips,
            "latched": latched,
            "drifted": drifted_channels,
        }
        digest = hashlib.sha256(json.dumps(digest_payload, sort_keys=True).encode()).hexdigest()

        return RunTelemetryReport(
            run_id=clean_run,
            frames_total=len(decisions),
            frames_accepted=accepted,
            dropped_sequences=self._dropped_sequences,
            saturated_count=saturated,
            clock_skew_count=skewed,
            out_of_range_count=oor,
            interlock_trips=self._interlock_trips,
            active_latched_channels=latched,
            simulation_drift_channels=drifted_channels,
            drift_results=drift_results,
            line_protocol_lines=tuple(lines),
            decisions=tuple(decisions),
            run_digest=digest,
        )
