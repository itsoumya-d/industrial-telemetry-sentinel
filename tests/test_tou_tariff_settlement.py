"""Tests for smart-meter TOU interval settlement and audit chain integrity."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from telemetry_sentinel.tou_tariff_settlement import (
    FreeSlotSelection,
    MeterInterval,
    TariffConfigError,
    TouTariffPlan,
    settle_meter_intervals,
    verify_settlement_chain,
)

PLAN = TouTariffPlan(
    plan_id="residential-tou-2026",
    peak_hours=frozenset({7, 8, 17, 18, 19, 20}),
    off_peak_windows=frozenset(list(range(9, 17)) + list(range(21, 24)) + list(range(0, 7))),
    peak_rate_subcents_per_kwh=3500,       # 35.00 c/kWh
    off_peak_rate_subcents_per_kwh=2000,   # 20.00 c/kWh
    solar_export_rate_subcents_per_kwh=1200,  # 12.00 c/kWh
    daily_fixed_charge_subcents=12000,     # 120.00 c/day
    free_weekdays=frozenset({6}),          # Sunday free
)


def _dt(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


def test_free_slot_peak_offpeak_and_solar_credit_settlement() -> None:
    # 2026-12-22 is Tuesday (weekday 1)
    intervals = [
        MeterInterval("ICP0001234567", _dt(22, 8, 0), import_wh=1000),            # PEAK: 3500 sub
        MeterInterval("ICP0001234567", _dt(22, 11, 0), import_wh=2000),           # FREE_SLOT: 0
        MeterInterval("ICP0001234567", _dt(22, 11, 30), import_wh=1500),          # FREE_SLOT: 0
        MeterInterval("ICP0001234567", _dt(22, 13, 0), import_wh=1000, export_wh=2500),  # OFF_PEAK: 2000 - 3000
    ]
    summary = settle_meter_intervals(
        intervals,
        PLAN,
        free_slot=FreeSlotSelection(start_hour=11, selected_before_midnight=True),
    )

    assert summary.status == "SETTLED"
    assert summary.free_import_wh == 3500
    assert summary.total_import_wh == 5500
    assert summary.total_export_wh == 2500
    assert summary.import_charge_subcents == 5500
    assert summary.export_credit_subcents == 3000
    # 5500 - 3000 + 12000 = 14500 subcents = 145 cents ($1.45)
    assert summary.net_payable_cents == 145
    assert verify_settlement_chain(summary) is True

    tampered = replace(summary, net_payable_cents=0)
    assert verify_settlement_chain(tampered) is False


def test_free_sunday_and_missing_interval_holds_for_review() -> None:
    # 2026-12-20 is Sunday (weekday 6)
    intervals = [
        MeterInterval("ICP0009999999", _dt(20, 18, 0), import_wh=4000, export_wh=1000),
        MeterInterval("ICP0009999999", _dt(20, 18, 30), import_wh=0, quality="MISSING"),
    ]
    plan_no_fixed = replace(PLAN, daily_fixed_charge_subcents=0)
    summary = settle_meter_intervals(intervals, plan_no_fixed)

    assert summary.status == "HELD_FOR_REVIEW"
    assert summary.missing_interval_count == 1
    assert summary.free_import_wh == 4000
    assert summary.import_charge_subcents == 0
    assert summary.export_credit_subcents == 1200
    assert summary.net_payable_cents == -12  # Net credit -12 cents
    assert verify_settlement_chain(summary) is True


def test_rejects_invalid_free_slot_duplicates_and_mixed_icps() -> None:
    with pytest.raises(TariffConfigError):
        settle_meter_intervals(
            [MeterInterval("ICP1", _dt(22, 7, 0), import_wh=500)],
            PLAN,
            free_slot=FreeSlotSelection(start_hour=7),  # Peak hour
        )

    with pytest.raises(TariffConfigError):
        settle_meter_intervals(
            [
                MeterInterval("ICP1", _dt(22, 10, 0), import_wh=500),
                MeterInterval("ICP1", _dt(22, 10, 0), import_wh=500),
            ],
            PLAN,
        )

    with pytest.raises(TariffConfigError):
        settle_meter_intervals(
            [
                MeterInterval("ICP1", _dt(22, 10, 0), import_wh=500),
                MeterInterval("ICP2", _dt(22, 10, 30), import_wh=500),
            ],
            PLAN,
        )
