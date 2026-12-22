"""Smart-meter Time-of-Use (TOU) interval settlement and load-shifting validator.

Validates 30-minute electricity metering intervals (ICP/meter reads), applies
peak/off-peak/shoulder/free-slot/free-day retail tariff rules in exact integer
sub-cents (1/100th of a cent = 1/10,000th of a dollar) to prevent floating-point
drift, credits solar export feed-in, validates flexible off-peak slot windows,
and emits a deterministic SHA-256 hash-chained settlement audit ledger.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Sequence

SUBCENTS_PER_CENT = 100


class TariffConfigError(ValueError):
    """Raised when a tariff schedule or free-slot selection is invalid."""


@dataclass(frozen=True)
class MeterInterval:
    """Single 30-minute smart-meter interval read for one ICP/meter channel."""

    icp_id: str
    interval_start_utc: datetime
    import_wh: int
    export_wh: int = 0
    quality: str = "ACTUAL"  # ACTUAL | ESTIMATED | MISSING


@dataclass(frozen=True)
class TouTariffPlan:
    """Integer sub-cent tariff schedule (rate per kWh in 1/100th of a cent)."""

    plan_id: str
    peak_hours: frozenset[int]
    off_peak_windows: frozenset[int]
    peak_rate_subcents_per_kwh: int
    off_peak_rate_subcents_per_kwh: int
    solar_export_rate_subcents_per_kwh: int
    daily_fixed_charge_subcents: int = 0
    free_weekdays: frozenset[int] = frozenset()  # 0=Mon .. 6=Sun


@dataclass(frozen=True)
class FreeSlotSelection:
    """Daily free 60-minute off-peak slot (two consecutive 30-minute intervals)."""

    start_hour: int
    selected_before_midnight: bool = True


@dataclass(frozen=True)
class IntervalSettlementLine:
    """Auditable pricing breakdown for one smart-meter interval."""

    icp_id: str
    interval_start_iso: str
    band: str  # PEAK | OFF_PEAK | FREE_SLOT | FREE_DAY | MISSING_HOLD
    import_wh: int
    export_wh: int
    import_charge_subcents: int
    export_credit_subcents: int
    net_subcents: int
    quality: str
    line_digest: str
    chain_digest: str


@dataclass(frozen=True)
class DailySettlementSummary:
    """Reconciled daily smart-meter settlement statement."""

    plan_id: str
    icp_id: str
    interval_count: int
    missing_interval_count: int
    estimated_interval_count: int
    total_import_wh: int
    total_export_wh: int
    free_import_wh: int
    import_charge_subcents: int
    export_credit_subcents: int
    fixed_charge_subcents: int
    net_payable_cents: int
    status: str  # SETTLED | HELD_FOR_REVIEW
    warnings: tuple[str, ...] = field(default_factory=tuple)
    lines: tuple[IntervalSettlementLine, ...] = field(default_factory=tuple)
    settlement_digest: str = ""


def _sha256_json(payload: object) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _wh_to_subcents(wh: int, rate_subcents_per_kwh: int) -> int:
    # Exact half-up integer rounding: (wh * rate) / 1000
    return (wh * rate_subcents_per_kwh + 500) // 1000


def validate_free_slot(selection: FreeSlotSelection, plan: TouTariffPlan) -> None:
    """Ensure the selected free 60-minute slot lies entirely in off-peak hours."""
    if not (0 <= selection.start_hour <= 23):
        raise TariffConfigError(f"start_hour out of range: {selection.start_hour}")
    if selection.start_hour not in plan.off_peak_windows:
        raise TariffConfigError(
            f"free slot hour {selection.start_hour} is outside off-peak windows"
        )
    if selection.start_hour in plan.peak_hours:
        raise TariffConfigError(
            f"free slot hour {selection.start_hour} overlaps peak hours"
        )


def settle_meter_intervals(
    intervals: Sequence[MeterInterval],
    plan: TouTariffPlan,
    *,
    free_slot: FreeSlotSelection | None = None,
) -> DailySettlementSummary:
    """Price smart-meter intervals deterministically and return a hash-chained report."""
    if not intervals:
        raise TariffConfigError("at least one meter interval is required")
    if (
        plan.peak_rate_subcents_per_kwh < 0
        or plan.off_peak_rate_subcents_per_kwh < 0
        or plan.solar_export_rate_subcents_per_kwh < 0
        or plan.daily_fixed_charge_subcents < 0
    ):
        raise TariffConfigError("tariff rates and fixed charges must be non-negative")
    if free_slot is not None:
        validate_free_slot(free_slot, plan)

    icp_ids = {iv.icp_id for iv in intervals}
    if len(icp_ids) != 1:
        raise TariffConfigError("all intervals in a daily settlement must share one icp_id")
    icp_id = next(iter(icp_ids))

    ordered = sorted(intervals, key=lambda x: x.interval_start_utc)
    seen_starts: set[str] = set()
    warnings: list[str] = []
    lines: list[IntervalSettlementLine] = []
    prev_chain = "0" * 64

    total_import_wh = 0
    total_export_wh = 0
    free_import_wh = 0
    total_import_sub = 0
    total_export_sub = 0
    missing_count = 0
    estimated_count = 0

    for iv in ordered:
        dt = iv.interval_start_utc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        iso = dt.astimezone(timezone.utc).isoformat()
        if iso in seen_starts:
            raise TariffConfigError(f"duplicate meter interval timestamp: {iso}")
        seen_starts.add(iso)

        if iv.import_wh < 0 or iv.export_wh < 0:
            raise TariffConfigError(f"negative meter energy at {iso}")

        quality = iv.quality.upper()
        if quality == "MISSING":
            missing_count += 1
            warnings.append(f"missing_interval:{iso}")
            band = "MISSING_HOLD"
            imp_sub = 0
            exp_sub = 0
        else:
            if quality == "ESTIMATED":
                estimated_count += 1
                warnings.append(f"estimated_interval:{iso}")
            elif quality != "ACTUAL":
                raise TariffConfigError(f"invalid interval quality: {iv.quality}")

            hour = dt.hour
            if dt.weekday() in plan.free_weekdays:
                band = "FREE_DAY"
                imp_sub = 0
                free_import_wh += iv.import_wh
            elif (
                free_slot is not None
                and free_slot.selected_before_midnight
                and hour == free_slot.start_hour
            ):
                band = "FREE_SLOT"
                imp_sub = 0
                free_import_wh += iv.import_wh
            elif hour in plan.peak_hours:
                band = "PEAK"
                imp_sub = _wh_to_subcents(iv.import_wh, plan.peak_rate_subcents_per_kwh)
            else:
                band = "OFF_PEAK"
                imp_sub = _wh_to_subcents(
                    iv.import_wh, plan.off_peak_rate_subcents_per_kwh
                )

            exp_sub = _wh_to_subcents(iv.export_wh, plan.solar_export_rate_subcents_per_kwh)
            total_import_wh += iv.import_wh
            total_export_wh += iv.export_wh
            total_import_sub += imp_sub
            total_export_sub += exp_sub

        net_sub = imp_sub - exp_sub
        line_digest = _sha256_json(
            {
                "icp_id": iv.icp_id,
                "iso": iso,
                "band": band,
                "import_wh": iv.import_wh,
                "export_wh": iv.export_wh,
                "import_charge_subcents": imp_sub,
                "export_credit_subcents": exp_sub,
                "quality": quality,
            }
        )
        chain_digest = _sha256_json({"prev": prev_chain, "line": line_digest})
        prev_chain = chain_digest

        lines.append(
            IntervalSettlementLine(
                icp_id=iv.icp_id,
                interval_start_iso=iso,
                band=band,
                import_wh=iv.import_wh,
                export_wh=iv.export_wh,
                import_charge_subcents=imp_sub,
                export_credit_subcents=exp_sub,
                net_subcents=net_sub,
                quality=quality,
                line_digest=line_digest,
                chain_digest=chain_digest,
            )
        )

    net_sub_total = total_import_sub - total_export_sub + plan.daily_fixed_charge_subcents
    # Round half-up to whole cents (supports net credit values).
    if net_sub_total >= 0:
        net_cents = (net_sub_total + SUBCENTS_PER_CENT // 2) // SUBCENTS_PER_CENT
    else:
        net_cents = -((-net_sub_total + SUBCENTS_PER_CENT // 2) // SUBCENTS_PER_CENT)

    status = "HELD_FOR_REVIEW" if missing_count > 0 else "SETTLED"
    settlement_digest = _sha256_json(
        {
            "plan_id": plan.plan_id,
            "icp_id": icp_id,
            "status": status,
            "interval_count": len(lines),
            "net_payable_cents": net_cents,
            "tail_chain": prev_chain,
        }
    )

    return DailySettlementSummary(
        plan_id=plan.plan_id,
        icp_id=icp_id,
        interval_count=len(lines),
        missing_interval_count=missing_count,
        estimated_interval_count=estimated_count,
        total_import_wh=total_import_wh,
        total_export_wh=total_export_wh,
        free_import_wh=free_import_wh,
        import_charge_subcents=total_import_sub,
        export_credit_subcents=total_export_sub,
        fixed_charge_subcents=plan.daily_fixed_charge_subcents,
        net_payable_cents=net_cents,
        status=status,
        warnings=tuple(warnings),
        lines=tuple(lines),
        settlement_digest=settlement_digest,
    )


def verify_settlement_chain(summary: DailySettlementSummary) -> bool:
    """Recompute and verify the SHA-256 hash chain across settlement lines."""
    prev = "0" * 64
    for line in summary.lines:
        expected_line = _sha256_json(
            {
                "icp_id": line.icp_id,
                "iso": line.interval_start_iso,
                "band": line.band,
                "import_wh": line.import_wh,
                "export_wh": line.export_wh,
                "import_charge_subcents": line.import_charge_subcents,
                "export_credit_subcents": line.export_credit_subcents,
                "quality": line.quality,
            }
        )
        if expected_line != line.line_digest:
            return False
        expected_chain = _sha256_json({"prev": prev, "line": expected_line})
        if expected_chain != line.chain_digest:
            return False
        prev = expected_chain
    expected_summary = _sha256_json(
        {
            "plan_id": summary.plan_id,
            "icp_id": summary.icp_id,
            "status": summary.status,
            "interval_count": summary.interval_count,
            "net_payable_cents": summary.net_payable_cents,
            "tail_chain": prev,
        }
    )
    return expected_summary == summary.settlement_digest
