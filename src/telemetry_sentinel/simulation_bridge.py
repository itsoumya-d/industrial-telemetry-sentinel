"""Cloud-ready simulation tool adapter bridge, validation gate, and throughput benchmark."""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any


class SimulationConfigError(ValueError):
    """Raised when simulation case parameters or adapter registrations are invalid."""


class SolverBackendError(RuntimeError):
    """Raised when an internal or partner solver adapter fails or returns invalid output."""


@dataclass(frozen=True)
class SimulationCase:
    """Typed boundary input for an engineering simulation or surrogate inference run."""
    case_id: str
    solver_name: str
    mesh_nodes: int
    reynolds_number: float
    inlet_velocity_ms: float
    max_residual: float = 1e-3

    def __post_init__(self) -> None:
        if not isinstance(self.case_id, str) or not self.case_id.strip():
            raise SimulationConfigError("case_id must be a non-empty string")
        if not isinstance(self.solver_name, str) or not self.solver_name.strip():
            raise SimulationConfigError("solver_name must be a non-empty string")
        if isinstance(self.mesh_nodes, bool) or not isinstance(self.mesh_nodes, int) or self.mesh_nodes < 1:
            raise SimulationConfigError("mesh_nodes must be an integer >= 1")
        for name, val in (
            ("reynolds_number", self.reynolds_number),
            ("inlet_velocity_ms", self.inlet_velocity_ms),
            ("max_residual", self.max_residual),
        ):
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise SimulationConfigError(f"{name} must be finite numeric")
        if self.reynolds_number <= 0 or self.inlet_velocity_ms < 0 or self.max_residual <= 0:
            raise SimulationConfigError("reynolds_number > 0, inlet_velocity_ms >= 0, max_residual > 0 required")


@dataclass(frozen=True)
class SolverPrediction:
    """Validated physical output emitted by an internal surrogate or partner solver."""
    case_id: str
    solver_name: str
    drag_coeff: float
    peak_stress_mpa: float
    residual: float
    converged: bool
    runtime_ms: float


@dataclass(frozen=True)
class CaseExecutionOutcome:
    case_id: str
    solver_used: str
    status: str  # "passed" | "fallback_passed" | "rejected"
    prediction: SolverPrediction | None
    reason: str = ""


@dataclass(frozen=True)
class SimulationBatchReport:
    rows_in: int
    rows_out: int
    rows_rejected: int
    fallback_recoveries: int
    elapsed_ms: float
    outcomes: tuple[CaseExecutionOutcome, ...]
    batch_digest: str


@dataclass(frozen=True)
class SimulationBenchmarkSummary:
    rows_in: int
    rows_out: int
    rows_rejected: int
    baseline_handled: int
    bridge_handled: int
    elapsed_ms: float


SolverAdapterFn = Callable[[SimulationCase], SolverPrediction]


def default_surrogate_solver(case: SimulationCase) -> SolverPrediction:
    """Deterministic lightweight surrogate physics predictor for offline tests and fallback."""
    drag = round(0.18 + (1.2e4 / (case.reynolds_number + 1.0)) * 0.05, 5)
    stress = round(12.5 + 0.42 * case.inlet_velocity_ms + math.log10(case.mesh_nodes + 1), 4)
    return SolverPrediction(case.case_id, "surrogate-v1", drag, stress, case.max_residual * 0.25, True, 0.8)


class SimulationAdapterRegistry:
    """Typed registry mapping external/internal simulation tool names to adapter callables."""

    def __init__(self) -> None:
        self._adapters: dict[str, SolverAdapterFn] = {}

    def register(self, solver_name: str, adapter: SolverAdapterFn, allow_replace: bool = False) -> None:
        if not isinstance(solver_name, str) or not solver_name.strip():
            raise SimulationConfigError("solver_name must be non-empty")
        if not callable(adapter):
            raise SimulationConfigError(f"Adapter for '{solver_name}' must be callable")
        key = solver_name.strip()
        if key in self._adapters and not allow_replace:
            raise SimulationConfigError(f"Solver '{key}' is already registered")
        self._adapters[key] = adapter

    def resolve(self, solver_name: str) -> SolverAdapterFn:
        key = solver_name.strip()
        if key not in self._adapters:
            raise SimulationConfigError(f"Unknown solver '{key}'; registered: {sorted(self._adapters)}")
        return self._adapters[key]


class SimulationSolverBridge:
    """Executes simulation cases via registered adapters with strict conservation and fallback."""

    def __init__(self, registry: SimulationAdapterRegistry, fallback_solver: str | None = None) -> None:
        self._registry = registry
        self._fallback_solver = fallback_solver.strip() if isinstance(fallback_solver, str) and fallback_solver.strip() else None
        if self._fallback_solver is not None:
            self._registry.resolve(self._fallback_solver)

    def _validate_prediction(self, case: SimulationCase, pred: Any) -> str | None:
        if not isinstance(pred, SolverPrediction):
            return "adapter did not return SolverPrediction"
        if pred.case_id != case.case_id:
            return f"mismatched case_id '{pred.case_id}'"
        for fname, val in (("drag_coeff", pred.drag_coeff), ("peak_stress_mpa", pred.peak_stress_mpa), ("residual", pred.residual), ("runtime_ms", pred.runtime_ms)):
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                return f"non-finite {fname}={val!r}"
        if pred.drag_coeff < 0 or pred.peak_stress_mpa < 0 or pred.residual < 0 or pred.runtime_ms <= 0:
            return "negative physical output or non-positive runtime_ms"
        if not pred.converged:
            return "solver reported converged=False"
        if pred.residual > case.max_residual:
            return f"residual {pred.residual} exceeds max_residual {case.max_residual}"
        return None

    def _invoke(self, solver_name: str, case: SimulationCase) -> SolverPrediction:
        adapter = self._registry.resolve(solver_name)
        try:
            return adapter(case)
        except Exception as exc:
            raise SolverBackendError(f"Solver '{solver_name}' failed on '{case.case_id}': {exc}") from exc

    def run_batch(self, cases: Sequence[SimulationCase]) -> SimulationBatchReport:
        """Runs cases through registered adapters while enforcing rows_in == rows_out + rows_rejected."""
        if not cases:
            raise SimulationConfigError("cases must not be empty")
        t0 = time.perf_counter()
        seen: set[str] = set()
        outcomes: list[CaseExecutionOutcome] = []
        canonical: list[dict[str, object]] = []
        rows_out, rows_rejected, fallbacks = 0, 0, 0

        for c in cases:
            if c.case_id in seen:
                raise SimulationConfigError(f"Duplicate case_id: '{c.case_id}'")
            seen.add(c.case_id)
            primary_err: str | None = None
            pred: SolverPrediction | None = None
            try:
                pred = self._invoke(c.solver_name, c)
                primary_err = self._validate_prediction(c, pred)
            except SolverBackendError as exc:
                if self._fallback_solver is None:
                    raise
                primary_err = str(exc)

            if primary_err is None and pred is not None:
                rows_out += 1
                outcomes.append(CaseExecutionOutcome(c.case_id, pred.solver_name, "passed", pred))
                canonical.append({"case": c.case_id, "status": "passed", "solver": pred.solver_name})
                continue

            if self._fallback_solver is not None and self._fallback_solver != c.solver_name:
                fb_pred = self._invoke(self._fallback_solver, c)
                fb_err = self._validate_prediction(c, fb_pred)
                if fb_err is None:
                    rows_out += 1
                    fallbacks += 1
                    outcomes.append(CaseExecutionOutcome(c.case_id, fb_pred.solver_name, "fallback_passed", fb_pred, primary_err or ""))
                    canonical.append({"case": c.case_id, "status": "fallback_passed", "solver": fb_pred.solver_name})
                    continue
                primary_err = f"{primary_err}; fallback '{self._fallback_solver}': {fb_err}"

            rows_rejected += 1
            outcomes.append(CaseExecutionOutcome(c.case_id, c.solver_name, "rejected", None, primary_err or "invalid"))
            canonical.append({"case": c.case_id, "status": "rejected", "solver": c.solver_name})

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        digest_src = json.dumps(sorted(canonical, key=lambda x: str(x["case"])), sort_keys=True)
        return SimulationBatchReport(
            len(cases), rows_out, rows_rejected, fallbacks, elapsed_ms,
            tuple(outcomes), hashlib.sha256(digest_src.encode("utf-8")).hexdigest(),
        )


def benchmark_simulation_bridge() -> SimulationBenchmarkSummary:
    """Measures 500-case simulation bridge throughput, fallback recovery, and conservation."""
    def flaky_cfd(case: SimulationCase) -> SolverPrediction:
        idx = int(case.case_id.split("-")[1])
        if idx % 10 == 0:
            return SolverPrediction(case.case_id, "cfd-openfoam", 0.3, 40.0, case.max_residual * 5.0, True, 2.0)
        if idx % 10 == 1:
            return SolverPrediction(case.case_id, "cfd-openfoam", float("nan"), 40.0, 1e-4, True, 2.0)
        return SolverPrediction(case.case_id, "cfd-openfoam", 0.24, 38.0, 2e-4, True, 1.5)

    reg = SimulationAdapterRegistry()
    reg.register("cfd-openfoam", flaky_cfd)
    reg.register("surrogate-v1", default_surrogate_solver)
    cases = [SimulationCase(f"sim-{i:04d}", "cfd-openfoam", 10_000 + i, 5e5, 32.0) for i in range(500)]
    baseline_handled = sum(1 for i in range(500) if i % 10 not in (0, 1))
    report = SimulationSolverBridge(reg, fallback_solver="surrogate-v1").run_batch(cases)
    return SimulationBenchmarkSummary(
        report.rows_in, report.rows_out, report.rows_rejected, baseline_handled, report.rows_out, report.elapsed_ms
    )
