"""Tests for spectral ion-count quantification, interference QC, and hash-chained audit logs."""

from __future__ import annotations

import math
from dataclasses import replace

import pytest

from telemetry_sentinel import (
    IonScanReading,
    ReagentKineticSpec,
    SpectralConfigError,
    SpectralQcFlag,
    SpectralQuantEngine,
    correct_dead_time,
    verify_audit_chain,
)


def _benzene_spec(**overrides) -> ReagentKineticSpec:
    defaults = dict(
        analyte_id="benzene",
        reagent_ion_mz=30,
        product_ion_mz=78,
        rate_constant_cm3_s=3.6e-10,
        branching_ratio=1.0,
        residence_time_s=0.005,
        number_density_cm3=1.0e16,
        lod_ppb=0.5,
        blank_cps_limit=25.0,
        max_detector_cps=5_000_000.0,
        dead_time_s=2.0e-8,
        interference_ratio_limit=0.2,
    )
    defaults.update(overrides)
    return ReagentKineticSpec(**defaults)


def test_dead_time_correction_and_limits() -> None:
    assert correct_dead_time(1000.0, 0.0) == 1000.0
    corrected = correct_dead_time(1_000_000.0, 2.0e-8)
    assert corrected == pytest.approx(1_000_000.0 / 0.98, rel=1e-9)
    with pytest.raises(SpectralConfigError):
        correct_dead_time(-5.0, 1e-8)
    with pytest.raises(SpectralConfigError):
        correct_dead_time(50_000_000.0, 2.0e-8)


def test_spec_validation_rejects_invalid_inputs() -> None:
    with pytest.raises(SpectralConfigError):
        _benzene_spec(analyte_id="   ")
    with pytest.raises(SpectralConfigError):
        _benzene_spec(branching_ratio=1.5)
    with pytest.raises(SpectralConfigError):
        _benzene_spec(rate_constant_cm3_s=0.0)
    with pytest.raises(SpectralConfigError):
        _benzene_spec(reagent_ion_mz=True)  # type: ignore[arg-type]
    with pytest.raises(SpectralConfigError):
        SpectralQuantEngine([])
    with pytest.raises(SpectralConfigError):
        SpectralQuantEngine([_benzene_spec(), _benzene_spec()])


def test_quantification_qc_flags_and_batch_summary() -> None:
    engine = SpectralQuantEngine([_benzene_spec()])
    readings = [
        IonScanReading("S1", "benzene", 1000, reagent_cps=1_000_000.0, product_cps=500.0, blank_cps=10.0),
        IonScanReading("S2", "benzene", 2000, reagent_cps=1_000_000.0, product_cps=12.0, blank_cps=10.0),
        IonScanReading(
            "S3",
            "benzene",
            3000,
            reagent_cps=1_000_000.0,
            product_cps=600.0,
            reference_ratio=1.5,
            expected_ratio=1.0,
        ),
        IonScanReading("S4", "benzene", 4000, reagent_cps=1_000_000.0, product_cps=40.0, is_blank=True),
        IonScanReading("S5", "benzene", 5000, reagent_cps=6_000_000.0, product_cps=100.0),
        IonScanReading("S6", "benzene", 6000, reagent_cps=math.nan, product_cps=100.0),
    ]
    records, summary = engine.process_batch(readings)
    flags = [r.qc_flag for r in records]
    assert flags == [
        SpectralQcFlag.PASS,
        SpectralQcFlag.BELOW_LOD,
        SpectralQcFlag.INTERFERENCE_WARN,
        SpectralQcFlag.BLANK_DRIFT,
        SpectralQcFlag.DEAD_TIME_SATURATED,
        SpectralQcFlag.NON_FINITE,
    ]
    assert records[0].concentration_ppb > 25.0
    assert summary.total_scans == 6
    assert summary.passed_scans == 1
    assert summary.below_lod_scans == 1
    assert summary.flagged_scans == 4
    assert "benzene" in summary.median_ppb_by_analyte
    assert summary.p95_ppb_by_analyte["benzene"] >= summary.median_ppb_by_analyte["benzene"]
    assert verify_audit_chain(records) is True

    # Tampering with any record must break chain verification.
    tampered = list(records)
    tampered[2] = replace(tampered[2], concentration_ppb=999.0)
    assert verify_audit_chain(tampered) is False


def test_deterministic_manifest_and_errors() -> None:
    batch = [
        IonScanReading("A1", "benzene", 100, reagent_cps=500_000.0, product_cps=300.0),
        IonScanReading("A2", "benzene", 200, reagent_cps=500_000.0, product_cps=450.0),
    ]
    _, s1 = SpectralQuantEngine([_benzene_spec()]).process_batch(batch)
    _, s2 = SpectralQuantEngine([_benzene_spec()]).process_batch(batch)
    assert s1.manifest_digest == s2.manifest_digest
    assert s1.chain_head_hash == s2.chain_head_hash

    eng = SpectralQuantEngine([_benzene_spec()])
    with pytest.raises(SpectralConfigError):
        eng.process_scan(IonScanReading("X", "unknown", 1, 100.0, 10.0))
    with pytest.raises(SpectralConfigError):
        eng.process_scan(IonScanReading("X", "benzene", -1, 100.0, 10.0))
    with pytest.raises(SpectralConfigError):
        eng.process_scan(
            IonScanReading("X", "benzene", 1, 100.0, 10.0, reference_ratio=1.0, expected_ratio=0.0)
        )
