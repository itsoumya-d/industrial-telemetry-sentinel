"""Unit tests for high-frequency DAQ interlock validation and telemetry export."""

from __future__ import annotations

import math
import pytest

from telemetry_sentinel import (
    DaqChannelSpec,
    DaqConfigError,
    DaqFrame,
    DaqFrameStatus,
    DaqInterlockMonitor,
    InterlockState,
    SimulationChannelBaseline,
    format_influx_line_protocol,
)


def _cryo_spec(*, latching: bool = True) -> DaqChannelSpec:
    return DaqChannelSpec(
        channel_id="cryo_temp_a",
        unit="K",
        min_valid=0.0,
        max_valid=350.0,
        trip_low=4.0,
        trip_high=45.0,
        hysteresis=3.0,
        m_of_n=2,
        window_size=3,
        adc_rail_low=0.0,
        adc_rail_high=400.0,
        max_step_ns=5_000_000,
        latching=latching,
    )


def test_config_validation_guards() -> None:
    with pytest.raises(DaqConfigError):
        DaqInterlockMonitor([])
    with pytest.raises(DaqConfigError):
        DaqChannelSpec("", "K", 0, 10, 1, 9)
    with pytest.raises(DaqConfigError):
        DaqChannelSpec("c1", "K", 20, 10, 1, 9)
    with pytest.raises(DaqConfigError):
        DaqChannelSpec("c1", "K", 0, 10, 9, 9)
    with pytest.raises(DaqConfigError):
        DaqChannelSpec("c1", "K", 0, 10, 2, 8, hysteresis=3.5)
    with pytest.raises(DaqConfigError):
        DaqChannelSpec("c1", "K", 0, 10, 2, 8, m_of_n=4, window_size=3)
    with pytest.raises(DaqConfigError):
        DaqChannelSpec("c1", "K", 0, 10, 2, 8, adc_rail_low=5, adc_rail_high=5)
    with pytest.raises(DaqConfigError):
        DaqChannelSpec("c1", "K", 0, 10, 2, 8, max_step_ns=0)
    with pytest.raises(DaqConfigError):
        DaqInterlockMonitor([_cryo_spec(), _cryo_spec()])
    with pytest.raises(DaqConfigError):
        DaqFrame("c1", -1, 1000, 1.0)
    with pytest.raises(DaqConfigError):
        DaqFrame("c1", 1, -1, 1.0)
    with pytest.raises(DaqConfigError):
        SimulationChannelBaseline("c1", 20.0, 0.0, 1.0)


def test_m_of_n_latched_interlock_and_safe_reset() -> None:
    mon = DaqInterlockMonitor([_cryo_spec(latching=True)])

    # Single spike enters PRE_ALARM without tripping.
    d0 = mon.process_frame(DaqFrame("cryo_temp_a", 0, 1_000_000, 20.0))
    assert d0.frame_status == DaqFrameStatus.ACCEPTED
    assert d0.interlock_state == InterlockState.NOMINAL

    d1 = mon.process_frame(DaqFrame("cryo_temp_a", 1, 2_000_000, 46.0))
    assert d1.interlock_state == InterlockState.PRE_ALARM
    assert not d1.tripped

    # Return momentarily below limit, then second breach inside 3-sample window trips & latches.
    d2 = mon.process_frame(DaqFrame("cryo_temp_a", 2, 3_000_000, 43.0))
    assert d2.interlock_state == InterlockState.PRE_ALARM
    d3 = mon.process_frame(DaqFrame("cryo_temp_a", 3, 4_000_000, 47.0))
    assert d3.interlock_state == InterlockState.LATCHED
    assert d3.tripped is True
    assert d3.breach_count == 2

    # Nominal reading inside hysteresis edge (43.5 > 45 - 3 = 42) must block latch reset.
    mon.process_frame(DaqFrame("cryo_temp_a", 4, 5_000_000, 43.5))
    assert mon.reset_latch("cryo_temp_a") is False
    assert mon.get_state("cryo_temp_a") == InterlockState.LATCHED

    # Settling cleanly inside safe band enables reset.
    mon.process_frame(DaqFrame("cryo_temp_a", 5, 6_000_000, 22.0))
    assert mon.reset_latch("cryo_temp_a") is True
    assert mon.get_state("cryo_temp_a") == InterlockState.NOMINAL
    assert mon.reset_latch("cryo_temp_a") is False


def test_non_latching_trip_clears_only_after_hysteresis_settle() -> None:
    mon = DaqInterlockMonitor([_cryo_spec(latching=False)])
    mon.process_frame(DaqFrame("cryo_temp_a", 0, 1_000_000, 3.5))
    d1 = mon.process_frame(DaqFrame("cryo_temp_a", 1, 2_000_000, 3.2))
    assert d1.interlock_state == InterlockState.TRIPPED
    assert d1.tripped is True

    # Two readings above 4.0 but within lower hysteresis (4.0 + 3.0 = 7.0) stay TRIPPED once window clears.
    mon.process_frame(DaqFrame("cryo_temp_a", 2, 3_000_000, 5.0))
    mon.process_frame(DaqFrame("cryo_temp_a", 3, 4_000_000, 5.5))
    d4 = mon.process_frame(DaqFrame("cryo_temp_a", 4, 5_000_000, 6.0))
    assert d4.breach_count == 0
    assert d4.interlock_state == InterlockState.TRIPPED

    d5 = mon.process_frame(DaqFrame("cryo_temp_a", 5, 6_000_000, 15.0))
    assert d5.interlock_state == InterlockState.NOMINAL


def test_quality_anomalies_and_line_protocol_escaping() -> None:
    spec = DaqChannelSpec(
        channel_id="coil_bus_v",
        unit="V",
        min_valid=-10.0,
        max_valid=90.0,
        trip_low=0.5,
        trip_high=80.0,
        hysteresis=1.0,
        m_of_n=2,
        window_size=2,
        adc_rail_low=-100.0,
        adc_rail_high=100.0,
        max_step_ns=2_000_000,
    )
    mon = DaqInterlockMonitor([spec])

    frames = [
        DaqFrame("coil_bus_v", 0, 1_000_000, 24.0, tags={"rack zone": "bay 1,north", "bus=id": "A"}),
        DaqFrame("coil_bus_v", 2, 2_000_000, 25.0),  # skipped seq 1
        DaqFrame("coil_bus_v", 3, 2_000_000, 25.0),  # duplicate ts -> clock skew
        DaqFrame("coil_bus_v", 4, 6_000_000, 25.0),  # step 4ms > 2ms -> clock skew
        DaqFrame("coil_bus_v", 5, 7_000_000, 100.0),  # ADC rail saturation
        DaqFrame("coil_bus_v", 6, 8_000_000, 95.0),   # physical out of range
        DaqFrame("coil_bus_v", 7, 9_000_000, math.nan),
    ]
    baselines = [
        SimulationChannelBaseline("coil_bus_v", expected_mean=24.5, max_abs_deviation=0.5, max_rms_residual=1.0),
        SimulationChannelBaseline("missing_ch", expected_mean=1.0, max_abs_deviation=0.2, max_rms_residual=0.2),
    ]
    report = mon.ingest_run("shot_042", "cryo telemetry", frames, baselines=baselines)

    assert report.frames_total == 7
    assert report.frames_accepted == 1
    assert report.dropped_sequences == 1
    assert report.clock_skew_count == 2
    assert report.saturated_count == 1
    assert report.out_of_range_count == 1
    assert report.decisions[-1].frame_status == DaqFrameStatus.NON_FINITE
    assert report.simulation_drift_channels == ("missing_ch",)
    assert len(report.run_digest) == 64

    first_lp = report.line_protocol_lines[0]
    assert first_lp.startswith(r"cryo\ telemetry,bus\=id=A,channel=coil_bus_v,rack\ zone=bay\ 1\,north ")
    assert "value=24.0,seq=0i,valid=true" in first_lp
    assert first_lp.endswith(" 1000000")

    nan_lp = format_influx_line_protocol("m", DaqFrame("c", 0, 10, math.inf), DaqFrameStatus.NON_FINITE, InterlockState.NOMINAL)
    assert "value=0.0,seq=0i,valid=false" in nan_lp


def test_simulation_drift_flags_bias_and_unknown_channel_errors() -> None:
    mon = DaqInterlockMonitor([_cryo_spec()])
    with pytest.raises(DaqConfigError):
        mon.get_state("unknown")
    with pytest.raises(DaqConfigError):
        mon.reset_latch("unknown")
    with pytest.raises(DaqConfigError):
        mon.process_frame(DaqFrame("unknown", 0, 100, 1.0))

    frames = [DaqFrame("cryo_temp_a", i, (i + 1) * 1_000_000, 32.0) for i in range(4)]
    report = mon.ingest_run(
        "shot_043",
        "daq_stream",
        frames,
        baselines=[SimulationChannelBaseline("cryo_temp_a", expected_mean=20.0, max_abs_deviation=2.0, max_rms_residual=3.0)],
    )
    assert report.simulation_drift_channels == ("cryo_temp_a",)
    assert report.drift_results[0].mean_abs_error == 12.0
