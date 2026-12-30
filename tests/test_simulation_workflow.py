"""Tests for content-addressed simulation workflow DAG runner."""

from __future__ import annotations

import pytest

from telemetry_sentinel.simulation_workflow import (
    NodeStatus,
    SimulationWorkflowRunner,
    WorkflowConfigError,
    WorkflowNode,
    WorkflowPolicy,
    compute_run_key,
    evaluate_workflow_suite,
)


def _node(node_id: str, params: dict | None = None, depends_on: tuple[str, ...] = (), sla: float = 5.0) -> WorkflowNode:
    return WorkflowNode(node_id, "solver_a", "1.0", params if params is not None else {"step": 1}, depends_on, sla)


def test_normal_dag_and_content_addressed_cache_hit() -> None:
    calls: list[str] = []

    def executor(node: WorkflowNode, upstream: dict[str, float]) -> dict:
        calls.append(node.node_id)
        return {"metric_value": (sum(upstream.values()) if upstream else 10.0) + float(node.params["step"]), "elapsed_seconds": 0.2}

    nodes = [_node("prep", {"step": 2}), _node("solve", {"step": 5}, ("prep",))]
    runner = SimulationWorkflowRunner(executor, WorkflowPolicy(max_queue_size=8))
    first = runner.run(nodes)
    assert (first.nodes_in, first.succeeded, first.cache_hits, first.outcomes["solve"].metric_value) == (2, 2, 0, 17.0)
    second = runner.run(nodes)
    assert (second.cache_hits, second.succeeded, calls) == (2, 0, ["prep", "solve"])
    assert second.outcomes["solve"].run_key == first.outcomes["solve"].run_key


def test_empty_input_returns_zero_report() -> None:
    report = SimulationWorkflowRunner(lambda n, u: {"metric_value": 1.0, "elapsed_seconds": 0.1}).run([])
    assert (report.nodes_in, report.succeeded, report.blocked, report.conservation_ok) == (0, 0, 0, True)


def test_malformed_dag_cycle_and_invalid_params_rejected() -> None:
    with pytest.raises(WorkflowConfigError, match="non-empty"):
        _node("   ")
    with pytest.raises(WorkflowConfigError, match="finite"):
        _node("bad", {"lr": float("nan")})
    with pytest.raises(WorkflowConfigError, match="max_queue_size"):
        WorkflowPolicy(max_queue_size=0)
    runner = SimulationWorkflowRunner(lambda n, u: {"metric_value": 1.0, "elapsed_seconds": 0.1})
    with pytest.raises(WorkflowConfigError, match="cycle"):
        runner.run([_node("a", depends_on=("b",)), _node("b", depends_on=("a",))])
    with pytest.raises(WorkflowConfigError, match="Unknown dependency"):
        runner.run([_node("a", depends_on=("missing",))])


def test_boundary_queue_capacity_blocks_overflow_with_action() -> None:
    runner = SimulationWorkflowRunner(lambda n, u: {"metric_value": 1.0, "elapsed_seconds": 0.1}, WorkflowPolicy(2, 0.0, 100.0))
    report = runner.run([_node("n1", {"step": 1}), _node("n2", {"step": 2}), _node("n3", {"step": 3})])
    assert (report.succeeded, report.overflow, report.conservation_ok) == (2, 1, True)
    assert report.outcomes["n3"].status is NodeStatus.OVERFLOW and "max_queue_size" in report.outcomes["n3"].remediation


def test_silent_late_garbage_and_dependency_failure_triage() -> None:
    def executor(node: WorkflowNode, upstream: dict[str, float]) -> dict | None:
        if node.node_id == "silent": return None
        if node.node_id == "late": return {"metric_value": 4.0, "elapsed_seconds": 9.5}
        if node.node_id == "garbage": return {"metric_value": float("inf"), "elapsed_seconds": 0.1}
        if node.node_id == "crash": raise RuntimeError("worker socket closed")
        return {"metric_value": 2.0, "elapsed_seconds": 0.1}

    nodes = [_node("silent"), _node("late", sla=2.0), _node("garbage"), _node("crash"), _node("down", depends_on=("garbage",))]
    report = SimulationWorkflowRunner(executor, WorkflowPolicy(min_metric=0.0, max_metric=10.0)).run(nodes)
    assert report.outcomes["silent"].status is NodeStatus.SILENT_TIMEOUT
    assert report.outcomes["late"].status is NodeStatus.LATE_SLA_BREACH
    assert report.outcomes["garbage"].status is NodeStatus.GARBAGE_OUTPUT
    assert report.outcomes["crash"].status is NodeStatus.RUNNER_ERROR
    assert report.outcomes["down"].status is NodeStatus.BLOCKED_UPSTREAM
    assert all(o.remediation for o in report.outcomes.values())


def test_property_conservation_and_canonical_run_key() -> None:
    assert compute_run_key(_node("x", {"b": 2, "a": 1}), {"p": "abc"}) == compute_run_key(_node("x", {"a": 1, "b": 2}), {"p": "abc"})
    assert compute_run_key(_node("x", {"a": 1, "b": 2}), {"p": "abc"}) != compute_run_key(_node("x", {"a": 1, "b": 3}), {"p": "abc"})
    summary = evaluate_workflow_suite()
    assert (summary["cases_total"], summary["runner_handled"], summary["conservation_ok"]) == (12, 12, True)
    assert summary["baseline_handled"] < summary["runner_handled"]
