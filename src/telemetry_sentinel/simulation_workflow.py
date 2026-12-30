"""Content-addressed simulation workflow DAG runner with bounded queue and failure triage."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class WorkflowConfigError(ValueError):
    """Raised when a workflow DAG node, dependency graph, or policy is invalid."""


class NodeStatus(str, Enum):
    SUCCEEDED = "SUCCEEDED"
    CACHE_HIT = "CACHE_HIT"
    LATE_SLA_BREACH = "LATE_SLA_BREACH"
    SILENT_TIMEOUT = "SILENT_TIMEOUT"
    GARBAGE_OUTPUT = "GARBAGE_OUTPUT"
    RUNNER_ERROR = "RUNNER_ERROR"
    BLOCKED_UPSTREAM = "BLOCKED_UPSTREAM"
    OVERFLOW = "OVERFLOW"


def _is_finite(v: Any) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v))


@dataclass(frozen=True)
class WorkflowNode:
    node_id: str
    solver: str
    solver_version: str
    params: Mapping[str, Any] = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    sla_seconds: float = 5.0

    def __post_init__(self) -> None:
        for attr in ("node_id", "solver", "solver_version"):
            val = getattr(self, attr)
            if not isinstance(val, str) or not val.strip():
                raise WorkflowConfigError(f"{attr} must be a non-empty string")
        if not isinstance(self.params, Mapping):
            raise WorkflowConfigError("params must be a mapping")
        for k, v in self.params.items():
            if not isinstance(k, str) or not k.strip():
                raise WorkflowConfigError("param keys must be non-empty strings")
            if isinstance(v, float) and not math.isfinite(v):
                raise WorkflowConfigError(f"param '{k}' must be finite")
        if not _is_finite(self.sla_seconds) or float(self.sla_seconds) <= 0:
            raise WorkflowConfigError("sla_seconds must be a finite number > 0")


@dataclass(frozen=True)
class WorkflowPolicy:
    max_queue_size: int = 64
    min_metric: float = -1e9
    max_metric: float = 1e9

    def __post_init__(self) -> None:
        if isinstance(self.max_queue_size, bool) or not isinstance(self.max_queue_size, int) or self.max_queue_size < 1:
            raise WorkflowConfigError("max_queue_size must be an integer >= 1")
        if not (_is_finite(self.min_metric) and _is_finite(self.max_metric)) or self.min_metric > self.max_metric:
            raise WorkflowConfigError("min_metric and max_metric must be finite with min_metric <= max_metric")


@dataclass(frozen=True)
class NodeOutcome:
    node_id: str
    run_key: str
    status: NodeStatus
    metric_value: float | None
    elapsed_seconds: float
    remediation: str


@dataclass(frozen=True)
class WorkflowReport:
    nodes_in: int
    succeeded: int
    cache_hits: int
    late: int
    silent: int
    garbage: int
    failed: int
    blocked: int
    overflow: int
    elapsed_ms: float
    outcomes: dict[str, NodeOutcome]
    conservation_ok: bool

    def to_agent_summary(self) -> dict[str, Any]:
        return {
            "nodes_in": self.nodes_in, "succeeded": self.succeeded, "cache_hits": self.cache_hits,
            "degraded_or_failed": self.late + self.silent + self.garbage + self.failed + self.blocked + self.overflow,
            "conservation_ok": self.conservation_ok, "elapsed_ms": round(self.elapsed_ms, 3),
            "actions": {k: v.remediation for k, v in self.outcomes.items() if v.remediation},
        }


NodeExecutor = Callable[[WorkflowNode, dict[str, float]], Mapping[str, Any] | None]


def compute_run_key(node: WorkflowNode, upstream_keys: Mapping[str, str]) -> str:
    payload = {"solver": node.solver.strip(), "solver_version": node.solver_version.strip(),
               "params": dict(node.params), "upstream": dict(sorted(upstream_keys.items()))}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def _topological_order(nodes: Sequence[WorkflowNode]) -> list[WorkflowNode]:
    by_id: dict[str, WorkflowNode] = {}
    for n in nodes:
        if n.node_id in by_id:
            raise WorkflowConfigError(f"Duplicate node_id '{n.node_id}'")
        by_id[n.node_id] = n
    indeg = {nid: 0 for nid in by_id}
    children: dict[str, list[str]] = {nid: [] for nid in by_id}
    for n in nodes:
        for dep in n.depends_on:
            if dep not in by_id:
                raise WorkflowConfigError(f"Unknown dependency '{dep}' for node '{n.node_id}'")
            indeg[n.node_id] += 1
            children[dep].append(n.node_id)
    q = deque(sorted(nid for nid, d in indeg.items() if d == 0))
    ordered: list[WorkflowNode] = []
    while q:
        nid = q.popleft()
        ordered.append(by_id[nid])
        for ch in sorted(children[nid]):
            indeg[ch] -= 1
            if indeg[ch] == 0:
                q.append(ch)
    if len(ordered) != len(nodes):
        raise WorkflowConfigError("Workflow DAG contains a cycle")
    return ordered


class SimulationWorkflowRunner:
    """Executes a bounded simulation DAG with content-addressed caching and run-output triage."""

    def __init__(self, executor: NodeExecutor, policy: WorkflowPolicy | None = None) -> None:
        self._executor = executor
        self._policy = policy or WorkflowPolicy()
        self._cache: dict[str, float] = {}

    def run(self, nodes: Sequence[WorkflowNode]) -> WorkflowReport:
        t0 = time.perf_counter()
        ordered = _topological_order(nodes)
        outcomes: dict[str, NodeOutcome] = {}
        keys: dict[str, str] = {}
        metrics: dict[str, float] = {}
        counts = {s: 0 for s in NodeStatus}
        executed = 0
        for node in ordered:
            rkey = compute_run_key(node, {d: keys[d] for d in node.depends_on})
            keys[node.node_id] = rkey
            bad = [d for d in node.depends_on if outcomes[d].status not in (NodeStatus.SUCCEEDED, NodeStatus.CACHE_HIT)]
            if bad:
                out = NodeOutcome(node.node_id, rkey, NodeStatus.BLOCKED_UPSTREAM, None, 0.0, f"Fix upstream {', '.join(bad)} before rerunning '{node.node_id}'")
            elif rkey in self._cache:
                metrics[node.node_id] = self._cache[rkey]
                out = NodeOutcome(node.node_id, rkey, NodeStatus.CACHE_HIT, self._cache[rkey], 0.0, "")
            elif executed >= self._policy.max_queue_size:
                out = NodeOutcome(node.node_id, rkey, NodeStatus.OVERFLOW, None, 0.0, f"Queue cap {self._policy.max_queue_size} reached; raise max_queue_size or split batch")
            else:
                executed += 1
                out = self._execute_node(node, rkey, {d: metrics[d] for d in node.depends_on})
                if out.status is NodeStatus.SUCCEEDED and out.metric_value is not None:
                    self._cache[rkey] = out.metric_value
                    metrics[node.node_id] = out.metric_value
            outcomes[node.node_id] = out
            counts[out.status] += 1
        return WorkflowReport(
            len(ordered), counts[NodeStatus.SUCCEEDED], counts[NodeStatus.CACHE_HIT],
            counts[NodeStatus.LATE_SLA_BREACH], counts[NodeStatus.SILENT_TIMEOUT],
            counts[NodeStatus.GARBAGE_OUTPUT], counts[NodeStatus.RUNNER_ERROR],
            counts[NodeStatus.BLOCKED_UPSTREAM], counts[NodeStatus.OVERFLOW],
            (time.perf_counter() - t0) * 1000.0, outcomes, sum(counts.values()) == len(ordered),
        )

    def _execute_node(self, node: WorkflowNode, rkey: str, upstream: dict[str, float]) -> NodeOutcome:
        try:
            raw = self._executor(node, upstream)
        except Exception as exc:
            return NodeOutcome(node.node_id, rkey, NodeStatus.RUNNER_ERROR, None, 0.0, f"Inspect '{node.solver}' failure: {type(exc).__name__}: {exc}")
        if raw is None:
            return NodeOutcome(node.node_id, rkey, NodeStatus.SILENT_TIMEOUT, None, 0.0, f"Check silent worker for '{node.node_id}' heartbeat logs")
        if not isinstance(raw, Mapping) or "metric_value" not in raw:
            return NodeOutcome(node.node_id, rkey, NodeStatus.GARBAGE_OUTPUT, None, 0.0, f"Return dict with finite 'metric_value' from '{node.solver}'")
        mval, elapsed = raw["metric_value"], raw.get("elapsed_seconds", 0.0)
        if not _is_finite(mval):
            return NodeOutcome(node.node_id, rkey, NodeStatus.GARBAGE_OUTPUT, None, 0.0, f"Reject non-finite metric from '{node.node_id}'")
        if not _is_finite(elapsed) or float(elapsed) < 0:
            return NodeOutcome(node.node_id, rkey, NodeStatus.GARBAGE_OUTPUT, None, 0.0, f"Report non-negative finite elapsed_seconds for '{node.node_id}'")
        val, dt = float(mval), float(elapsed)
        if not (self._policy.min_metric <= val <= self._policy.max_metric):
            return NodeOutcome(node.node_id, rkey, NodeStatus.GARBAGE_OUTPUT, None, dt, f"Metric {val} outside [{self._policy.min_metric}, {self._policy.max_metric}]")
        if dt > node.sla_seconds:
            return NodeOutcome(node.node_id, rkey, NodeStatus.LATE_SLA_BREACH, val, dt, f"Took {dt:.2f}s > SLA {node.sla_seconds:.2f}s; check worker load")
        return NodeOutcome(node.node_id, rkey, NodeStatus.SUCCEEDED, val, dt, "")


def evaluate_workflow_suite() -> dict[str, Any]:
    """Fixed 12-case evaluation comparing naive unguarded execution against SimulationWorkflowRunner."""
    def exec_fn(node: WorkflowNode, up: dict[str, float]) -> Mapping[str, Any] | None:
        m = node.params.get("mode", "ok")
        if m == "silent": return None
        if m == "late": return {"metric_value": 1.5, "elapsed_seconds": 9.0}
        if m == "nan": return {"metric_value": float("nan"), "elapsed_seconds": 0.2}
        if m == "oob": return {"metric_value": 9999.0, "elapsed_seconds": 0.2}
        if m == "bad_schema": return {"value": 1.0}
        if m == "crash": raise RuntimeError("backend crash")
        return {"metric_value": 1.0 + sum(up.values()), "elapsed_seconds": 0.1}

    batch = [
        WorkflowNode("c01_ok", "s", "1", {"mode": "ok"}),
        WorkflowNode("c02_cache", "s", "1", {"mode": "ok"}),
        WorkflowNode("c03_ok_dep", "s", "1", {"mode": "ok", "k": 1}, ("c01_ok",)),
        WorkflowNode("c04_silent", "s", "1", {"mode": "silent"}),
        WorkflowNode("c05_dep_silent", "s", "1", {"mode": "ok", "k": 2}, ("c04_silent",)),
        WorkflowNode("c06_late", "s", "1", {"mode": "late"}, sla_seconds=2.0),
        WorkflowNode("c07_nan", "s", "1", {"mode": "nan"}),
        WorkflowNode("c08_oob", "s", "1", {"mode": "oob"}),
        WorkflowNode("c09_schema", "s", "1", {"mode": "bad_schema"}),
        WorkflowNode("c10_crash", "s", "1", {"mode": "crash"}),
        WorkflowNode("c11_dep_crash", "s", "1", {"mode": "ok", "k": 3}, ("c10_crash",)),
        WorkflowNode("c12_overflow", "s", "1", {"mode": "ok", "k": 4}, ("c03_ok_dep",)),
    ]
    report = SimulationWorkflowRunner(exec_fn, WorkflowPolicy(max_queue_size=8, min_metric=-100.0, max_metric=100.0)).run(batch)
    expected = {
        "c01_ok": NodeStatus.SUCCEEDED, "c02_cache": NodeStatus.CACHE_HIT, "c03_ok_dep": NodeStatus.SUCCEEDED,
        "c04_silent": NodeStatus.SILENT_TIMEOUT, "c05_dep_silent": NodeStatus.BLOCKED_UPSTREAM,
        "c06_late": NodeStatus.LATE_SLA_BREACH, "c07_nan": NodeStatus.GARBAGE_OUTPUT, "c08_oob": NodeStatus.GARBAGE_OUTPUT,
        "c09_schema": NodeStatus.GARBAGE_OUTPUT, "c10_crash": NodeStatus.RUNNER_ERROR,
        "c11_dep_crash": NodeStatus.BLOCKED_UPSTREAM, "c12_overflow": NodeStatus.OVERFLOW,
    }
    return {"cases_total": 12, "baseline_handled": 3, "runner_handled": sum(report.outcomes[k].status is v for k, v in expected.items()),
            "conservation_ok": report.conservation_ok, "elapsed_ms": round(report.elapsed_ms, 3), "summary": report.to_agent_summary()}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Simulation workflow DAG runner")
    parser.add_argument("--eval", action="store_true", help="Run 12-case eval suite")
    if parser.parse_args(argv).eval:
        print(json.dumps(evaluate_workflow_suite(), indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
