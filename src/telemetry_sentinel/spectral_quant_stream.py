"""Real-time ion-count quantification, interference QC, and hash-chained batch audit trails."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum


class SpectralConfigError(ValueError):
    """Raised when kinetic method specs, detector parameters, or readings are invalid."""


class SpectralQcFlag(str, Enum):
    PASS = "PASS"
    BELOW_LOD = "BELOW_LOD"
    DEAD_TIME_SATURATED = "DEAD_TIME_SATURATED"
    INTERFERENCE_WARN = "INTERFERENCE_WARN"
    BLANK_DRIFT = "BLANK_DRIFT"
    NON_FINITE = "NON_FINITE"


def _non_empty(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SpectralConfigError(f"{name} must be a non-empty string")
    return value.strip()


def _finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise SpectralConfigError(f"{name} must be finite numeric")
    return float(value)


@dataclass(frozen=True)
class ReagentKineticSpec:
    """Kinetic specification for converting raw product/reagent ion counts to ppb."""

    analyte_id: str
    reagent_ion_mz: int
    product_ion_mz: int
    rate_constant_cm3_s: float
    branching_ratio: float
    residence_time_s: float
    number_density_cm3: float
    lod_ppb: float
    blank_cps_limit: float
    max_detector_cps: float = 1_000_000.0
    dead_time_s: float = 2.0e-8
    interference_ratio_limit: float = 0.25

    def __post_init__(self) -> None:
        _non_empty(self.analyte_id, "analyte_id")
        if isinstance(self.reagent_ion_mz, bool) or not isinstance(self.reagent_ion_mz, int) or self.reagent_ion_mz <= 0:
            raise SpectralConfigError("reagent_ion_mz must be a positive integer")
        if isinstance(self.product_ion_mz, bool) or not isinstance(self.product_ion_mz, int) or self.product_ion_mz <= 0:
            raise SpectralConfigError("product_ion_mz must be a positive integer")
        k = _finite(self.rate_constant_cm3_s, "rate_constant_cm3_s")
        br = _finite(self.branching_ratio, "branching_ratio")
        tau = _finite(self.residence_time_s, "residence_time_s")
        n0 = _finite(self.number_density_cm3, "number_density_cm3")
        lod = _finite(self.lod_ppb, "lod_ppb")
        b_lim = _finite(self.blank_cps_limit, "blank_cps_limit")
        max_cps = _finite(self.max_detector_cps, "max_detector_cps")
        dt = _finite(self.dead_time_s, "dead_time_s")
        int_lim = _finite(self.interference_ratio_limit, "interference_ratio_limit")
        if k <= 0:
            raise SpectralConfigError("rate_constant_cm3_s must be > 0")
        if not (0 < br <= 1.0):
            raise SpectralConfigError("branching_ratio must be in (0, 1]")
        if tau <= 0:
            raise SpectralConfigError("residence_time_s must be > 0")
        if n0 <= 0:
            raise SpectralConfigError("number_density_cm3 must be > 0")
        if lod < 0:
            raise SpectralConfigError("lod_ppb must be >= 0")
        if b_lim < 0:
            raise SpectralConfigError("blank_cps_limit must be >= 0")
        if max_cps <= 0:
            raise SpectralConfigError("max_detector_cps must be > 0")
        if dt < 0:
            raise SpectralConfigError("dead_time_s must be >= 0")
        if int_lim < 0:
            raise SpectralConfigError("interference_ratio_limit must be >= 0")


@dataclass(frozen=True)
class IonScanReading:
    """Single acquisition scan for one analyte channel."""

    sample_id: str
    analyte_id: str
    timestamp_ms: int
    reagent_cps: float
    product_cps: float
    blank_cps: float = 0.0
    reference_ratio: float | None = None
    expected_ratio: float | None = None
    pressure_factor: float = 1.0
    is_blank: bool = False


@dataclass(frozen=True)
class QuantifiedRecord:
    """Quantified reading with QC classification and chained SHA-256 audit hash."""

    sample_id: str
    analyte_id: str
    timestamp_ms: int
    corrected_reagent_cps: float
    corrected_product_cps: float
    concentration_ppb: float
    qc_flag: SpectralQcFlag
    prev_hash: str
    record_hash: str


@dataclass(frozen=True)
class SpectralBatchSummary:
    """Aggregate statistics and integrity metadata for a quantified run sequence."""

    total_scans: int
    passed_scans: int
    below_lod_scans: int
    flagged_scans: int
    median_ppb_by_analyte: dict[str, float]
    p95_ppb_by_analyte: dict[str, float]
    chain_head_hash: str
    manifest_digest: str


def correct_dead_time(observed_cps: float, dead_time_s: float) -> float:
    """Apply non-paralyzable detector dead-time correction: n = m / (1 - m * tau)."""
    m = _finite(observed_cps, "observed_cps")
    dt = _finite(dead_time_s, "dead_time_s")
    if m < 0:
        raise SpectralConfigError("observed_cps must be >= 0")
    if dt == 0:
        return m
    denom = 1.0 - (m * dt)
    if denom <= 0.05:
        raise SpectralConfigError("detector dead-time saturation limit exceeded")
    return m / denom


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return ordered[lo]
    frac = idx - lo
    return ordered[lo] + frac * (ordered[hi] - ordered[lo])


def _hash_record(payload: Mapping[str, object]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class SpectralQuantEngine:
    """Deterministic streaming quantifier with interference checks and chained audit logs."""

    GENESIS_HASH = "0" * 64

    def __init__(self, specs: Iterable[ReagentKineticSpec]) -> None:
        self._specs: dict[str, ReagentKineticSpec] = {}
        for spec in specs:
            if spec.analyte_id in self._specs:
                raise SpectralConfigError(f"duplicate analyte_id: {spec.analyte_id}")
            self._specs[spec.analyte_id] = spec
        if not self._specs:
            raise SpectralConfigError("at least one ReagentKineticSpec is required")
        self._prev_hash = self.GENESIS_HASH

    @property
    def chain_head(self) -> str:
        return self._prev_hash

    def process_scan(self, reading: IonScanReading) -> QuantifiedRecord:
        _non_empty(reading.sample_id, "sample_id")
        if reading.analyte_id not in self._specs:
            raise SpectralConfigError(f"unknown analyte_id: {reading.analyte_id}")
        if isinstance(reading.timestamp_ms, bool) or not isinstance(reading.timestamp_ms, int) or reading.timestamp_ms < 0:
            raise SpectralConfigError("timestamp_ms must be a non-negative integer")
        spec = self._specs[reading.analyte_id]

        # Handle non-finite inputs explicitly instead of crashing the stream.
        raw_vals = (reading.reagent_cps, reading.product_cps, reading.blank_cps, reading.pressure_factor)
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) for v in raw_vals):
            return self._emit(reading, 0.0, 0.0, 0.0, SpectralQcFlag.NON_FINITE)

        reagent_cps = float(reading.reagent_cps)
        product_cps = float(reading.product_cps)
        blank_cps = float(reading.blank_cps)
        pressure_factor = float(reading.pressure_factor)

        if reagent_cps <= 0 or product_cps < 0 or blank_cps < 0 or pressure_factor <= 0:
            raise SpectralConfigError("ion counts and pressure_factor must be non-negative (reagent/pressure > 0)")

        if reagent_cps >= spec.max_detector_cps or product_cps >= spec.max_detector_cps:
            return self._emit(reading, reagent_cps, product_cps, 0.0, SpectralQcFlag.DEAD_TIME_SATURATED)

        try:
            corr_reagent = correct_dead_time(reagent_cps, spec.dead_time_s)
            corr_product_raw = correct_dead_time(product_cps, spec.dead_time_s)
        except SpectralConfigError:
            return self._emit(reading, reagent_cps, product_cps, 0.0, SpectralQcFlag.DEAD_TIME_SATURATED)

        net_product = max(0.0, corr_product_raw - blank_cps)

        # Convert ion count ratio to mixing ratio (ppb) using kinetic reaction equation:
        # [VOC] = (Ip / (Ir * k * br * tau)) / n0 * 1e9 * pressure_factor
        denom = corr_reagent * spec.rate_constant_cm3_s * spec.branching_ratio * spec.residence_time_s * spec.number_density_cm3
        conc_ppb = (net_product / denom) * 1.0e9 * pressure_factor

        flag = SpectralQcFlag.PASS
        if reading.is_blank and corr_product_raw > spec.blank_cps_limit:
            flag = SpectralQcFlag.BLANK_DRIFT
        elif reading.reference_ratio is not None and reading.expected_ratio is not None:
            ref_r = _finite(reading.reference_ratio, "reference_ratio")
            exp_r = _finite(reading.expected_ratio, "expected_ratio")
            if exp_r <= 0:
                raise SpectralConfigError("expected_ratio must be > 0")
            rel_err = abs(ref_r - exp_r) / exp_r
            if rel_err > spec.interference_ratio_limit:
                flag = SpectralQcFlag.INTERFERENCE_WARN
        elif conc_ppb < spec.lod_ppb and not reading.is_blank:
            flag = SpectralQcFlag.BELOW_LOD

        return self._emit(
            reading,
            round(corr_reagent, 4),
            round(net_product, 4),
            round(conc_ppb, 6),
            flag,
        )

    def _emit(
        self,
        reading: IonScanReading,
        corr_reagent: float,
        corr_product: float,
        conc_ppb: float,
        flag: SpectralQcFlag,
    ) -> QuantifiedRecord:
        prev = self._prev_hash
        payload = {
            "prev_hash": prev,
            "sample_id": reading.sample_id,
            "analyte_id": reading.analyte_id,
            "timestamp_ms": reading.timestamp_ms,
            "corrected_reagent_cps": corr_reagent,
            "corrected_product_cps": corr_product,
            "concentration_ppb": conc_ppb,
            "qc_flag": flag.value,
        }
        digest = _hash_record(payload)
        self._prev_hash = digest
        return QuantifiedRecord(
            sample_id=reading.sample_id,
            analyte_id=reading.analyte_id,
            timestamp_ms=reading.timestamp_ms,
            corrected_reagent_cps=corr_reagent,
            corrected_product_cps=corr_product,
            concentration_ppb=conc_ppb,
            qc_flag=flag,
            prev_hash=prev,
            record_hash=digest,
        )

    def process_batch(self, readings: Iterable[IonScanReading]) -> tuple[list[QuantifiedRecord], SpectralBatchSummary]:
        records = [self.process_scan(r) for r in readings]
        by_analyte: dict[str, list[float]] = {}
        passed = 0
        below_lod = 0
        flagged = 0
        for rec in records:
            if rec.qc_flag is SpectralQcFlag.PASS:
                passed += 1
                by_analyte.setdefault(rec.analyte_id, []).append(rec.concentration_ppb)
            elif rec.qc_flag is SpectralQcFlag.BELOW_LOD:
                below_lod += 1
                by_analyte.setdefault(rec.analyte_id, []).append(rec.concentration_ppb)
            else:
                flagged += 1

        medians = {k: round(_percentile(v, 50.0), 6) for k, v in sorted(by_analyte.items())}
        p95s = {k: round(_percentile(v, 95.0), 6) for k, v in sorted(by_analyte.items())}
        manifest_digest = _hash_record(
            {
                "total_scans": len(records),
                "passed_scans": passed,
                "below_lod_scans": below_lod,
                "flagged_scans": flagged,
                "chain_head_hash": self._prev_hash,
                "medians": medians,
                "p95s": p95s,
            }
        )
        summary = SpectralBatchSummary(
            total_scans=len(records),
            passed_scans=passed,
            below_lod_scans=below_lod,
            flagged_scans=flagged,
            median_ppb_by_analyte=medians,
            p95_ppb_by_analyte=p95s,
            chain_head_hash=self._prev_hash,
            manifest_digest=manifest_digest,
        )
        return records, summary


def verify_audit_chain(records: Sequence[QuantifiedRecord]) -> bool:
    """Verify hash-chain continuity across an ordered sequence of quantified records."""
    expected_prev = SpectralQuantEngine.GENESIS_HASH
    for rec in records:
        if rec.prev_hash != expected_prev:
            return False
        recomputed = _hash_record(
            {
                "prev_hash": rec.prev_hash,
                "sample_id": rec.sample_id,
                "analyte_id": rec.analyte_id,
                "timestamp_ms": rec.timestamp_ms,
                "corrected_reagent_cps": rec.corrected_reagent_cps,
                "corrected_product_cps": rec.corrected_product_cps,
                "concentration_ppb": rec.concentration_ppb,
                "qc_flag": rec.qc_flag.value,
            }
        )
        if recomputed != rec.record_hash:
            return False
        expected_prev = rec.record_hash
    return True
