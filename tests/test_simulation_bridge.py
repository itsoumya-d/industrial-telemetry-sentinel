"""Tests for simulation solver adapter bridge, residual/bounds validation, and throughput."""

import json
import pytest

from telemetry_sentinel import (
    SimulationAdapterRegistry,
    SimulationCase,
    SimulationConfigError,
    SimulationSolverBridge,
    SolverBackendError,
    SolverPrediction,
    benchmark_simulation_bridge,
    default_surrogate_solver,
)
from telemetry_sentinel.cli import main as cli_main


def _reg_with_surrogate(primary_name: str, fn) -> SimulationAdapterRegistry:
    reg = SimulationAdapterRegistry()
    reg.register(primary_name, fn)
    reg.register("surrogate-v1", default_surrogate_solver)
    return reg


def test_1_normal_solver_routing_and_surrogate_fallback():
    """1. Normal case: healthy CFD predictions pass and non-converged cases fall back to surrogate."""
    def solver(c: SimulationCase) -> SolverPrediction:
        if c.case_id == "c2":
            return SolverPrediction(c.case_id, "partner-cfd", 0.3, 40.0, 5e-4, False, 3.0)
        return SolverPrediction(c.case_id, "partner-cfd", 0.22, 31.0, 2e-4, True, 2.0)

    bridge = SimulationSolverBridge(_reg_with_surrogate("partner-cfd", solver), fallback_solver="surrogate-v1")
    rep = bridge.run_batch([
        SimulationCase("c1", "partner-cfd", 5000, 1e5, 25.0),
        SimulationCase("c2", "partner-cfd", 5000, 1e5, 25.0),
    ])
    assert rep.rows_in == 2 and rep.rows_out == 2 and rep.rows_rejected == 0 and rep.fallback_recoveries == 1


def test_2_empty_cases_and_unknown_solver_rejected():
    """2. Empty/unknown input: empty case batch or unregistered solver raises SimulationConfigError."""
    reg = _reg_with_surrogate("ok-solver", default_surrogate_solver)
    bridge = SimulationSolverBridge(reg)
    with pytest.raises(SimulationConfigError, match="must not be empty"):
        bridge.run_batch([])
    with pytest.raises(SimulationConfigError, match="Unknown solver"):
        bridge.run_batch([SimulationCase("c1", "missing-solver", 100, 1e4, 10.0)])


def test_3_malformed_inputs_and_non_finite_predictions_handled():
    """3. Malformed input: invalid mesh/Reynolds fail case creation; NaN output quarantines row."""
    with pytest.raises(SimulationConfigError, match="mesh_nodes"):
        SimulationCase("c0", "s1", 0, 1e5, 10.0)
    with pytest.raises(SimulationConfigError, match="finite numeric"):
        SimulationCase("c0", "s1", 100, float("nan"), 10.0)

    def nan_solver(c: SimulationCase) -> SolverPrediction:
        return SolverPrediction(c.case_id, "bad-cfd", float("nan"), 20.0, 1e-4, True, 1.0)

    rep = SimulationSolverBridge(_reg_with_surrogate("bad-cfd", nan_solver)).run_batch([
        SimulationCase("c1", "bad-cfd", 1000, 1e4, 12.0),
    ])
    assert rep.rows_in == 1 and rep.rows_out == 0 and rep.rows_rejected == 1
    assert "non-finite drag_coeff" in rep.outcomes[0].reason


def test_4_boundary_exact_residual_and_single_node_mesh():
    """4. Boundary value: mesh_nodes=1 and residual==max_residual pass; +1e-5 over rejects cleanly."""
    def boundary_solver(c: SimulationCase) -> SolverPrediction:
        res = 1e-3 if c.case_id == "pass" else 1.01e-3
        return SolverPrediction(c.case_id, "edge", 0.25, 15.0, res, True, 1.0)

    rep = SimulationSolverBridge(_reg_with_surrogate("edge", boundary_solver)).run_batch([
        SimulationCase("pass", "edge", 1, 1.0, 0.0, max_residual=1e-3),
        SimulationCase("fail", "edge", 1, 1.0, 0.0, max_residual=1e-3),
    ])
    assert rep.rows_out == 1 and rep.rows_rejected == 1 and rep.outcomes[0].status == "passed"


def test_5_solver_timeout_raises_clear_backend_error():
    """5. Dependency failure: solver timeout without fallback raises SolverBackendError."""
    def down(_c: SimulationCase) -> SolverPrediction:
        raise TimeoutError("remote solver rpc timed out")

    bridge = SimulationSolverBridge(_reg_with_surrogate("rpc-cfd", down))
    with pytest.raises(SolverBackendError, match="remote solver rpc timed out"):
        bridge.run_batch([SimulationCase("c1", "rpc-cfd", 200, 1e4, 10.0)])


def test_6_invariant_row_conservation_and_order_invariant_digest():
    """6. Invariant: rows_in == rows_out + rows_rejected and batch_digest is order-invariant."""
    def half(c: SimulationCase) -> SolverPrediction:
        return SolverPrediction(c.case_id, "s", 0.2, 20.0, 1e-4, c.case_id == "c1", 1.0)

    bridge = SimulationSolverBridge(_reg_with_surrogate("s", half))
    c1, c2 = SimulationCase("c1", "s", 100, 1e4, 5.0), SimulationCase("c2", "s", 100, 1e4, 5.0)
    r_ab, r_ba = bridge.run_batch([c1, c2]), bridge.run_batch([c2, c1])
    assert r_ab.rows_in == r_ab.rows_out + r_ab.rows_rejected == 2
    assert r_ab.batch_digest == r_ba.batch_digest and len(r_ab.batch_digest) == 64


def test_7_benchmark_500_cases_and_cli_sim_eval(capsys):
    """7. Benchmark: 500-case batch conserves rows and CLI sim-eval prints metrics cleanly."""
    b = benchmark_simulation_bridge()
    assert b.rows_in == 500 and b.rows_out == 500 and b.rows_rejected == 0
    assert b.baseline_handled < b.bridge_handled == 500
    assert cli_main(["sim-eval"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["rows_in"] == 500 and out["bridge_handled"] == 500
