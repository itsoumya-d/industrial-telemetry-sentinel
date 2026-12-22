"""Unit tests for the ISA-88 batch-phase state machine and MES/ERP reconciler."""

from __future__ import annotations

from dataclasses import replace
import pytest

from telemetry_sentinel.isa88_batch_reconciler import (
    BatchError,
    BatchPhaseState,
    Isa88BatchReconciler,
    PhaseEvent,
    SetpointSpec,
    ToleranceStatus,
    reconcile_mass_balance,
    verify_batch_chain,
)


def _specs() -> list[SetpointSpec]:
    return [
        SetpointSpec("pasteurize_temp_c", target=72.5, warn_band=0.5, spec_band=1.5, unit="C"),
        SetpointSpec("ph", target=6.7, warn_band=0.1, spec_band=0.25, unit="pH"),
    ]


def test_full_happy_path_hold_restart_complete_and_chain_integrity() -> None:
    rec = Isa88BatchReconciler(
        batch_id="BATCH-2026-001",
        recipe_id="REC-DAIRY-A",
        recipe_version=3,
        specs=_specs(),
    )

    events = [
        PhaseEvent("e1", "BATCH-2026-001", "REC-DAIRY-A", 3, "2026-12-22T01:00:00Z", BatchPhaseState.RUNNING, {"pasteurize_temp_c": 72.6, "ph": 6.72}),
        PhaseEvent("e2", "BATCH-2026-001", "REC-DAIRY-A", 3, "2026-12-22T01:05:00Z", BatchPhaseState.HOLDING, {"pasteurize_temp_c": 73.2}),
        PhaseEvent("e3", "BATCH-2026-001", "REC-DAIRY-A", 3, "2026-12-22T01:06:00Z", BatchPhaseState.HELD),
        PhaseEvent("e4", "BATCH-2026-001", "REC-DAIRY-A", 3, "2026-12-22T01:10:00Z", BatchPhaseState.RESTARTING),
        PhaseEvent("e5", "BATCH-2026-001", "REC-DAIRY-A", 3, "2026-12-22T01:11:00Z", BatchPhaseState.RUNNING, {"pasteurize_temp_c": 72.4}),
        PhaseEvent("e6", "BATCH-2026-001", "REC-DAIRY-A", 3, "2026-12-22T01:25:00Z", BatchPhaseState.COMPLETING),
        PhaseEvent("e7", "BATCH-2026-001", "REC-DAIRY-A", 3, "2026-12-22T01:26:00Z", BatchPhaseState.COMPLETE),
    ]
    for ev in events:
        accepted, entry = rec.ingest(ev)
        assert accepted is True
        assert entry is not None

    # Duplicate replay is ignored safely without mutating audit chain
    accepted_dup, entry_dup = rec.ingest(events[0])
    assert accepted_dup is False
    assert entry_dup is None

    assert verify_batch_chain(rec.entries) is True
    assert rec.entries[1].checks[0].status == ToleranceStatus.WARN_DRIFT

    mb = reconcile_mass_balance(
        input_mass_kg=1000.0,
        output_mass_kg=985.0,
        scrap_mass_kg=6.0,
        holdup_mass_kg=4.0,
        max_loss_pct=1.0,
    )
    assert mb.balanced is True
    assert mb.variance_pct == 0.5

    summary = rec.build_release_summary(mass_balance=mb)
    assert summary.release_ready is True
    assert summary.accepted_events == 7
    assert summary.duplicate_events == 1
    assert summary.warn_count == 1
    assert summary.out_of_spec_count == 0
    assert summary.blocking_reasons == ()


def test_illegal_transition_and_recipe_mismatch_are_rejected() -> None:
    rec = Isa88BatchReconciler(
        batch_id="BATCH-ERR",
        recipe_id="REC-CIP",
        recipe_version=1,
        specs=_specs(),
    )
    with pytest.raises(BatchError, match="illegal ISA-88 transition"):
        rec.ingest(PhaseEvent("e1", "BATCH-ERR", "REC-CIP", 1, "2026-12-22T01:00:00Z", BatchPhaseState.COMPLETE))

    with pytest.raises(BatchError, match="recipe mismatch"):
        rec.ingest(PhaseEvent("e2", "BATCH-ERR", "REC-CIP", 2, "2026-12-22T01:01:00Z", BatchPhaseState.RUNNING))


def test_out_of_spec_and_mass_imbalance_block_erp_release() -> None:
    rec = Isa88BatchReconciler(
        batch_id="BATCH-OOS",
        recipe_id="REC-DAIRY-A",
        recipe_version=3,
        specs=_specs(),
    )
    rec.ingest(PhaseEvent("e1", "BATCH-OOS", "REC-DAIRY-A", 3, "2026-12-22T01:00:00Z", BatchPhaseState.RUNNING, {"pasteurize_temp_c": 75.5}))
    rec.ingest(PhaseEvent("e2", "BATCH-OOS", "REC-DAIRY-A", 3, "2026-12-22T01:05:00Z", BatchPhaseState.COMPLETING))
    rec.ingest(PhaseEvent("e3", "BATCH-OOS", "REC-DAIRY-A", 3, "2026-12-22T01:06:00Z", BatchPhaseState.COMPLETE))

    mb = reconcile_mass_balance(input_mass_kg=500.0, output_mass_kg=470.0, max_loss_pct=1.5)
    assert mb.balanced is False

    summary = rec.build_release_summary(mass_balance=mb)
    assert summary.release_ready is False
    assert summary.out_of_spec_count == 1
    assert len(summary.blocking_reasons) == 2


def test_tampered_audit_entry_fails_chain_verification() -> None:
    rec = Isa88BatchReconciler(
        batch_id="BATCH-TAMPER",
        recipe_id="REC-1",
        recipe_version=1,
        specs=_specs(),
    )
    rec.ingest(PhaseEvent("e1", "BATCH-TAMPER", "REC-1", 1, "2026-12-22T01:00:00Z", BatchPhaseState.RUNNING))
    rec.ingest(PhaseEvent("e2", "BATCH-TAMPER", "REC-1", 1, "2026-12-22T01:02:00Z", BatchPhaseState.ABORTING))
    tampered = list(rec.entries)
    tampered[0] = replace(tampered[0], event_id="e1-forged")
    assert verify_batch_chain(tampered) is False
