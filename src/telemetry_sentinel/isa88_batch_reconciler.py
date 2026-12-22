"""ISA-88 batch-phase state machine and MES-to-ERP reconciliation engine.

Provides deterministic transition enforcement for industrial batch/recipe
execution, setpoint tolerance checks, mass-balance reconciliation, idempotent
event ingestion, and SHA-256 hash-chained audit logs suitable for MES/ERP
interface verification.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
from typing import Mapping, Sequence


class BatchPhaseState(str, Enum):
    """Subset of ISA-88 procedural control states."""

    IDLE = "IDLE"
    RUNNING = "RUNNING"
    HOLDING = "HOLDING"
    HELD = "HELD"
    RESTARTING = "RESTARTING"
    COMPLETING = "COMPLETING"
    COMPLETE = "COMPLETE"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    ABORTING = "ABORTING"
    ABORTED = "ABORTED"


ALLOWED_TRANSITIONS: dict[BatchPhaseState, frozenset[BatchPhaseState]] = {
    BatchPhaseState.IDLE: frozenset({BatchPhaseState.RUNNING, BatchPhaseState.ABORTING}),
    BatchPhaseState.RUNNING: frozenset(
        {
            BatchPhaseState.HOLDING,
            BatchPhaseState.COMPLETING,
            BatchPhaseState.STOPPING,
            BatchPhaseState.ABORTING,
        }
    ),
    BatchPhaseState.HOLDING: frozenset(
        {BatchPhaseState.HELD, BatchPhaseState.STOPPING, BatchPhaseState.ABORTING}
    ),
    BatchPhaseState.HELD: frozenset(
        {BatchPhaseState.RESTARTING, BatchPhaseState.STOPPING, BatchPhaseState.ABORTING}
    ),
    BatchPhaseState.RESTARTING: frozenset(
        {BatchPhaseState.RUNNING, BatchPhaseState.HOLDING, BatchPhaseState.STOPPING, BatchPhaseState.ABORTING}
    ),
    BatchPhaseState.COMPLETING: frozenset(
        {BatchPhaseState.COMPLETE, BatchPhaseState.STOPPING, BatchPhaseState.ABORTING}
    ),
    BatchPhaseState.COMPLETE: frozenset({BatchPhaseState.IDLE}),
    BatchPhaseState.STOPPING: frozenset({BatchPhaseState.STOPPED, BatchPhaseState.ABORTING}),
    BatchPhaseState.STOPPED: frozenset({BatchPhaseState.IDLE}),
    BatchPhaseState.ABORTING: frozenset({BatchPhaseState.ABORTED}),
    BatchPhaseState.ABORTED: frozenset({BatchPhaseState.IDLE}),
}


class ToleranceStatus(str, Enum):
    WITHIN_TOLERANCE = "WITHIN_TOLERANCE"
    WARN_DRIFT = "WARN_DRIFT"
    OUT_OF_SPEC = "OUT_OF_SPEC"


class BatchError(ValueError):
    """Raised when an invalid recipe, transition, or batch event is supplied."""


@dataclass(frozen=True)
class SetpointSpec:
    """Recipe parameter target and symmetric warning/spec tolerances."""

    parameter: str
    target: float
    warn_band: float
    spec_band: float
    unit: str = ""

    def __post_init__(self) -> None:
        if not self.parameter.strip():
            raise BatchError("parameter name must be non-blank")
        if self.warn_band < 0 or self.spec_band <= 0 or self.warn_band > self.spec_band:
            raise BatchError(
                f"invalid tolerance bands for {self.parameter}: "
                f"warn={self.warn_band}, spec={self.spec_band}"
            )


@dataclass(frozen=True)
class PhaseEvent:
    """Single timestamped phase transition or telemetry sample for a batch."""

    event_id: str
    batch_id: str
    recipe_id: str
    recipe_version: int
    timestamp_iso: str
    next_state: BatchPhaseState
    measurements: Mapping[str, float] = field(default_factory=dict)
    operator_note: str = ""


@dataclass(frozen=True)
class ParameterCheck:
    parameter: str
    target: float
    actual: float
    deviation: float
    status: ToleranceStatus
    unit: str


@dataclass(frozen=True)
class BatchAuditEntry:
    """Hash-chained ledger record for MES-to-ERP batch handoff verification."""

    sequence: int
    event_id: str
    batch_id: str
    from_state: BatchPhaseState
    to_state: BatchPhaseState
    timestamp_iso: str
    checks: tuple[ParameterCheck, ...]
    prev_hash: str
    entry_hash: str


@dataclass(frozen=True)
class MassBalanceResult:
    input_mass_kg: float
    output_mass_kg: float
    scrap_mass_kg: float
    holdup_mass_kg: float
    variance_kg: float
    variance_pct: float
    balanced: bool


@dataclass(frozen=True)
class BatchReleaseSummary:
    batch_id: str
    recipe_id: str
    recipe_version: int
    final_state: BatchPhaseState
    accepted_events: int
    duplicate_events: int
    warn_count: int
    out_of_spec_count: int
    mass_balance: MassBalanceResult | None
    release_ready: bool
    blocking_reasons: tuple[str, ...]
    head_hash: str


def _compute_entry_hash(
    *,
    sequence: int,
    event_id: str,
    batch_id: str,
    from_state: BatchPhaseState,
    to_state: BatchPhaseState,
    timestamp_iso: str,
    checks: Sequence[ParameterCheck],
    prev_hash: str,
) -> str:
    payload = {
        "sequence": sequence,
        "event_id": event_id,
        "batch_id": batch_id,
        "from_state": from_state.value,
        "to_state": to_state.value,
        "timestamp_iso": timestamp_iso,
        "checks": [
            {
                "parameter": c.parameter,
                "target": c.target,
                "actual": c.actual,
                "deviation": c.deviation,
                "status": c.status.value,
                "unit": c.unit,
            }
            for c in checks
        ],
        "prev_hash": prev_hash,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def verify_batch_chain(entries: Sequence[BatchAuditEntry]) -> bool:
    """Verify hash-chain integrity across an ordered sequence of audit entries."""

    expected_prev = "0" * 64
    for idx, entry in enumerate(entries, start=1):
        if entry.sequence != idx or entry.prev_hash != expected_prev:
            return False
        recomputed = _compute_entry_hash(
            sequence=entry.sequence,
            event_id=entry.event_id,
            batch_id=entry.batch_id,
            from_state=entry.from_state,
            to_state=entry.to_state,
            timestamp_iso=entry.timestamp_iso,
            checks=entry.checks,
            prev_hash=entry.prev_hash,
        )
        if recomputed != entry.entry_hash:
            return False
        expected_prev = entry.entry_hash
    return True


def reconcile_mass_balance(
    *,
    input_mass_kg: float,
    output_mass_kg: float,
    scrap_mass_kg: float = 0.0,
    holdup_mass_kg: float = 0.0,
    max_loss_pct: float = 1.5,
) -> MassBalanceResult:
    """Check conservation of mass for MES-to-ERP batch closure reconciliation."""

    if input_mass_kg <= 0 or output_mass_kg < 0 or scrap_mass_kg < 0 or holdup_mass_kg < 0:
        raise BatchError("mass inputs must be non-negative with positive input_mass_kg")
    if max_loss_pct < 0:
        raise BatchError("max_loss_pct must be non-negative")

    accounted = output_mass_kg + scrap_mass_kg + holdup_mass_kg
    variance_kg = round(input_mass_kg - accounted, 6)
    variance_pct = round(abs(variance_kg) / input_mass_kg * 100.0, 4)
    return MassBalanceResult(
        input_mass_kg=input_mass_kg,
        output_mass_kg=output_mass_kg,
        scrap_mass_kg=scrap_mass_kg,
        holdup_mass_kg=holdup_mass_kg,
        variance_kg=variance_kg,
        variance_pct=variance_pct,
        balanced=variance_pct <= max_loss_pct,
    )


def evaluate_setpoints(
    specs: Mapping[str, SetpointSpec],
    measurements: Mapping[str, float],
) -> tuple[ParameterCheck, ...]:
    """Evaluate observed phase readings against recipe warning/spec tolerances."""

    checks: list[ParameterCheck] = []
    for name in sorted(measurements):
        if name not in specs:
            continue
        spec = specs[name]
        actual = float(measurements[name])
        deviation = round(actual - spec.target, 6)
        abs_dev = abs(deviation)
        if abs_dev > spec.spec_band:
            status = ToleranceStatus.OUT_OF_SPEC
        elif abs_dev > spec.warn_band:
            status = ToleranceStatus.WARN_DRIFT
        else:
            status = ToleranceStatus.WITHIN_TOLERANCE
        checks.append(
            ParameterCheck(
                parameter=name,
                target=spec.target,
                actual=actual,
                deviation=deviation,
                status=status,
                unit=spec.unit,
            )
        )
    return tuple(checks)


class Isa88BatchReconciler:
    """Stateful batch-lifecycle validator and idempotent ERP-handoff ledger."""

    def __init__(
        self,
        *,
        batch_id: str,
        recipe_id: str,
        recipe_version: int,
        specs: Sequence[SetpointSpec],
    ) -> None:
        if not batch_id.strip() or not recipe_id.strip() or recipe_version < 1:
            raise BatchError("batch_id, recipe_id must be non-blank and recipe_version >= 1")
        self.batch_id = batch_id
        self.recipe_id = recipe_id
        self.recipe_version = recipe_version
        self._specs: dict[str, SetpointSpec] = {s.parameter: s for s in specs}
        self._state: BatchPhaseState = BatchPhaseState.IDLE
        self._seen_event_ids: set[str] = set()
        self._duplicate_count: int = 0
        self._warn_count: int = 0
        self._out_of_spec_count: int = 0
        self._entries: list[BatchAuditEntry] = []

    @property
    def state(self) -> BatchPhaseState:
        return self._state

    @property
    def entries(self) -> tuple[BatchAuditEntry, ...]:
        return tuple(self._entries)

    def ingest(self, event: PhaseEvent) -> tuple[bool, BatchAuditEntry | None]:
        """Ingest one phase event idempotently, enforcing ISA-88 transitions.

        Returns ``(accepted, audit_entry)`` where ``accepted=False`` marks a
        safely ignored duplicate ``event_id``.
        """

        if not event.event_id.strip():
            raise BatchError("event_id must be non-blank")
        if event.batch_id != self.batch_id:
            raise BatchError(f"batch_id mismatch: expected {self.batch_id}, got {event.batch_id}")
        if event.recipe_id != self.recipe_id or event.recipe_version != self.recipe_version:
            raise BatchError(
                f"recipe mismatch: expected {self.recipe_id}@v{self.recipe_version}, "
                f"got {event.recipe_id}@v{event.recipe_version}"
            )
        if event.event_id in self._seen_event_ids:
            self._duplicate_count += 1
            return False, None

        if event.next_state != self._state and event.next_state not in ALLOWED_TRANSITIONS[self._state]:
            raise BatchError(
                f"illegal ISA-88 transition for {self.batch_id}: "
                f"{self._state.value} -> {event.next_state.value}"
            )

        checks = evaluate_setpoints(self._specs, event.measurements)
        for c in checks:
            if c.status == ToleranceStatus.WARN_DRIFT:
                self._warn_count += 1
            elif c.status == ToleranceStatus.OUT_OF_SPEC:
                self._out_of_spec_count += 1

        prev_hash = self._entries[-1].entry_hash if self._entries else "0" * 64
        seq = len(self._entries) + 1
        entry_hash = _compute_entry_hash(
            sequence=seq,
            event_id=event.event_id,
            batch_id=self.batch_id,
            from_state=self._state,
            to_state=event.next_state,
            timestamp_iso=event.timestamp_iso,
            checks=checks,
            prev_hash=prev_hash,
        )
        entry = BatchAuditEntry(
            sequence=seq,
            event_id=event.event_id,
            batch_id=self.batch_id,
            from_state=self._state,
            to_state=event.next_state,
            timestamp_iso=event.timestamp_iso,
            checks=checks,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )
        self._seen_event_ids.add(event.event_id)
        self._state = event.next_state
        self._entries.append(entry)
        return True, entry

    def build_release_summary(
        self,
        mass_balance: MassBalanceResult | None = None,
    ) -> BatchReleaseSummary:
        """Determine whether the batch is safe for automated ERP release."""

        reasons: list[str] = []
        if self._state != BatchPhaseState.COMPLETE:
            reasons.append(f"final state is {self._state.value}, expected COMPLETE")
        if self._out_of_spec_count > 0:
            reasons.append(f"{self._out_of_spec_count} out-of-spec parameter reading(s)")
        if mass_balance is not None and not mass_balance.balanced:
            reasons.append(f"mass balance variance {mass_balance.variance_pct}% exceeds tolerance")
        if not verify_batch_chain(self._entries):
            reasons.append("audit hash chain integrity verification failed")

        head_hash = self._entries[-1].entry_hash if self._entries else "0" * 64
        return BatchReleaseSummary(
            batch_id=self.batch_id,
            recipe_id=self.recipe_id,
            recipe_version=self.recipe_version,
            final_state=self._state,
            accepted_events=len(self._entries),
            duplicate_events=self._duplicate_count,
            warn_count=self._warn_count,
            out_of_spec_count=self._out_of_spec_count,
            mass_balance=mass_balance,
            release_ready=len(reasons) == 0,
            blocking_reasons=tuple(reasons),
            head_hash=head_hash,
        )
