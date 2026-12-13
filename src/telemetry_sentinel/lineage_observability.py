"""Data contract evolution, hop-by-hop lineage DAG accounting, and operational observability."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import time
from typing import Any, Dict, List, Optional, Tuple


class LineageContractError(ValueError):
    """Raised when telemetry lineage, schema contracts, or hop counts are missing or malformed."""


@dataclass(frozen=True)
class ContractField:
    name: str
    dtype: str
    nullable: bool = False


@dataclass(frozen=True)
class SchemaViolation:
    code: str
    hop_id: str
    detail: str


@dataclass(frozen=True)
class PipelineHop:
    hop_id: str
    source: str
    target: str
    rows_in: int
    rows_out: int
    rows_rejected: int
    duration_ms: float
    partition_count: int = 1
    duplicate_count: int = 0
    upstream_hops: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ObservabilityReport:
    run_id: str
    status: str
    quality_score: float
    rows_in: int
    rows_out: int
    rows_rejected: int
    trace_id: str
    schema_drifts: List[str] = field(default_factory=list)
    lineage_edges: List[Tuple[str, str]] = field(default_factory=list)
    violations: List[SchemaViolation] = field(default_factory=list)
    span_attributes: Dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0


def _parse_fields(raw_fields: Any, label: str) -> Dict[str, ContractField]:
    if not isinstance(raw_fields, list):
        raise LineageContractError(f"contract '{label}' must be a list of field definitions")
    parsed: Dict[str, ContractField] = {}
    for item in raw_fields:
        if not isinstance(item, dict) or not item.get("name") or not item.get("dtype"):
            raise LineageContractError(f"contract '{label}' entry must include non-empty 'name' and 'dtype'")
        name = str(item["name"]).strip()
        dtype = str(item["dtype"]).strip().lower()
        parsed[name] = ContractField(name=name, dtype=dtype, nullable=bool(item.get("nullable", False)))
    return parsed


def _parse_hops(raw_hops: Any) -> List[PipelineHop]:
    if not isinstance(raw_hops, list) or not raw_hops:
        raise LineageContractError("run payload must include a non-empty 'hops' list")
    hops: List[PipelineHop] = []
    seen: set[str] = set()
    for entry in raw_hops:
        if not isinstance(entry, dict) or not entry.get("hop_id"):
            raise LineageContractError("each hop must be a dict with a non-empty 'hop_id'")
        hop_id = str(entry["hop_id"]).strip()
        if hop_id in seen:
            raise LineageContractError(f"duplicate hop_id '{hop_id}'")
        seen.add(hop_id)
        try:
            r_in = int(entry["rows_in"])
            r_out = int(entry["rows_out"])
            r_rej = int(entry.get("rows_rejected", 0))
            dur = float(entry["duration_ms"])
            parts = int(entry.get("partition_count", 1))
            dups = int(entry.get("duplicate_count", 0))
        except (KeyError, TypeError, ValueError) as exc:
            raise LineageContractError(f"hop '{hop_id}' has invalid numeric metrics: {exc}") from exc
        if min(r_in, r_out, r_rej, parts, dups) < 0 or dur < 0 or parts < 1:
            raise LineageContractError(f"hop '{hop_id}' counts and duration must be non-negative (partitions >= 1)")
        ups = tuple(str(u).strip() for u in (entry.get("upstream_hops") or []))
        for u in ups:
            if u not in seen or u == hop_id:
                raise LineageContractError(f"hop '{hop_id}' references unknown upstream hop '{u}' (order topological)")
        hops.append(
            PipelineHop(
                hop_id=hop_id,
                source=str(entry.get("source") or "unknown").strip(),
                target=str(entry.get("target") or "unknown").strip(),
                rows_in=r_in,
                rows_out=r_out,
                rows_rejected=r_rej,
                duration_ms=dur,
                partition_count=parts,
                duplicate_count=dups,
                upstream_hops=ups,
            )
        )
    return hops


class LineageObservabilityAuditor:
    """Validates data contracts, hop lineage conservation, and warehouse partition observability."""

    def __init__(
        self,
        max_latency_ms: float = 5000.0,
        max_reject_ratio: float = 0.05,
        max_partition_fanout: int = 100,
    ) -> None:
        if max_latency_ms <= 0 or not (0.0 <= max_reject_ratio <= 1.0) or max_partition_fanout < 1:
            raise LineageContractError("invalid SLA thresholds configured for auditor")
        self.max_latency_ms = max_latency_ms
        self.max_reject_ratio = max_reject_ratio
        self.max_partition_fanout = max_partition_fanout

    def audit_run(self, payload: Dict[str, Any]) -> ObservabilityReport:
        t0 = time.perf_counter()
        if not isinstance(payload, dict) or not payload:
            raise LineageContractError("run payload must be a non-empty JSON object")
        run_id = str(payload.get("run_id") or "").strip()
        if not run_id:
            raise LineageContractError("run payload must include a non-empty 'run_id'")

        contract = payload.get("contract")
        if not isinstance(contract, dict):
            raise LineageContractError("run payload must include a 'contract' mapping")
        expected = _parse_fields(contract.get("expected_fields"), "expected_fields")
        observed = _parse_fields(contract.get("observed_fields"), "observed_fields")
        hops = _parse_hops(payload.get("hops"))

        drifts: List[str] = []
        violations: List[SchemaViolation] = []
        for name, exp in expected.items():
            obs = observed.get(name)
            if obs is None:
                msg = f"-{name} (removed required column)"
                drifts.append(msg)
                violations.append(SchemaViolation("BREAKING_SCHEMA_DRIFT", hops[-1].hop_id, msg))
            elif obs.dtype != exp.dtype or (not exp.nullable and obs.nullable):
                msg = f"~{name} ({exp.dtype} -> {obs.dtype})"
                drifts.append(msg)
                violations.append(SchemaViolation("BREAKING_SCHEMA_DRIFT", hops[-1].hop_id, msg))
        for name, obs in observed.items():
            if name not in expected:
                if obs.nullable:
                    drifts.append(f"+{name} (compatible nullable addition)")
                else:
                    msg = f"+{name} (non-nullable additive field breaks backfills)"
                    drifts.append(msg)
                    violations.append(SchemaViolation("BREAKING_SCHEMA_DRIFT", hops[-1].hop_id, msg))

        edges: List[Tuple[str, str]] = []
        for hop in hops:
            for up in hop.upstream_hops:
                edges.append((up, hop.hop_id))
            if hop.rows_in != hop.rows_out + hop.rows_rejected:
                violations.append(
                    SchemaViolation(
                        "ROW_ACCOUNTING_MISMATCH",
                        hop.hop_id,
                        f"rows_in ({hop.rows_in}) != rows_out ({hop.rows_out}) + rows_rejected ({hop.rows_rejected})",
                    )
                )
            if hop.rows_in > 0 and (hop.rows_rejected / hop.rows_in) > self.max_reject_ratio:
                violations.append(SchemaViolation("REJECT_RATIO_EXCEEDED", hop.hop_id, f"{hop.rows_rejected}/{hop.rows_in}"))
            if hop.duration_ms > self.max_latency_ms:
                violations.append(SchemaViolation("LATENCY_SLA_BREACH", hop.hop_id, f"{hop.duration_ms:.2f}ms"))
            if hop.partition_count > self.max_partition_fanout:
                violations.append(SchemaViolation("PARTITION_FANOUT_HIGH", hop.hop_id, f"partitions={hop.partition_count}"))
            if hop.duplicate_count > 0:
                violations.append(SchemaViolation("DUPLICATE_ROWS_DETECTED", hop.hop_id, f"duplicates={hop.duplicate_count}"))

        root_in = sum(h.rows_in for h in hops if not h.upstream_hops)
        leaf_targets = {e[0] for e in edges}
        terminal_out = sum(h.rows_out for h in hops if h.hop_id not in leaf_targets)
        total_rejected = sum(h.rows_rejected for h in hops)
        score = max(0.0, 100.0 - 25.0 * len(violations))
        status = "CRITICAL" if violations else "HEALTHY"
        trace_seed = f"{run_id}|{'->'.join(h.hop_id for h in hops)}|{root_in}|{terminal_out}|{total_rejected}"
        trace_id = hashlib.sha256(trace_seed.encode("utf-8")).hexdigest()[:32]
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        return ObservabilityReport(
            run_id=run_id,
            status=status,
            quality_score=score,
            rows_in=root_in,
            rows_out=terminal_out,
            rows_rejected=total_rejected,
            trace_id=trace_id,
            schema_drifts=drifts,
            lineage_edges=edges,
            violations=violations,
            span_attributes={
                "telemetry.run_id": run_id,
                "telemetry.dataset": str(contract.get("dataset") or "unknown"),
                "telemetry.rows_in": root_in,
                "telemetry.rows_out": terminal_out,
                "telemetry.rows_rejected": total_rejected,
                "telemetry.hop_count": len(hops),
                "telemetry.violation_count": len(violations),
            },
            elapsed_ms=elapsed_ms,
        )


def evaluate_lineage_suite() -> Dict[str, Any]:
    """Evaluates a deterministic 24-case suite across contract, conservation, latency, and fanout checks."""
    auditor = LineageObservabilityAuditor(max_latency_ms=500.0, max_reject_ratio=0.05, max_partition_fanout=24)
    base_fields = [{"name": "pack_id", "dtype": "string", "nullable": False}, {"name": "soc_pct", "dtype": "float", "nullable": False}]
    cases: List[Tuple[Dict[str, Any], str]] = []
    for i in range(24):
        exp = list(base_fields)
        obs = list(base_fields)
        r_in, r_out, r_rej, dur, parts, dups, want = 1000, 980, 20, 120.0, 8, 0, "HEALTHY"
        if i % 6 == 1:
            obs = [{"name": "pack_id", "dtype": "int", "nullable": False}]
            want = "CRITICAL"
        elif i % 6 == 2:
            r_out = 900
            want = "CRITICAL"
        elif i % 6 == 3:
            r_out, r_rej = 940, 60
            want = "CRITICAL"
        elif i % 6 == 4:
            dur = 650.0
            want = "CRITICAL"
        elif i % 6 == 5:
            parts = 48
            want = "CRITICAL"
        payload = {
            "run_id": f"suite-case-{i:02d}",
            "contract": {"dataset": "bms_gold", "expected_fields": exp, "observed_fields": obs},
            "hops": [
                {"hop_id": "ingest", "source": "can", "target": "bronze", "rows_in": r_in, "rows_out": r_out, "rows_rejected": r_rej, "duration_ms": dur, "partition_count": parts, "duplicate_count": dups, "upstream_hops": []},
                {"hop_id": "silver", "source": "bronze", "target": "gold", "rows_in": r_out, "rows_out": r_out, "rows_rejected": 0, "duration_ms": 50.0, "partition_count": 4, "duplicate_count": 0, "upstream_hops": ["ingest"]},
            ],
        }
        cases.append((payload, want))

    t0 = time.perf_counter()
    matched = 0
    conserved_hops = 0
    for payload, want in cases:
        rep = auditor.audit_run(payload)
        if rep.status == want:
            matched += 1
        if rep.rows_in == rep.rows_out + rep.rows_rejected:
            conserved_hops += 1
    return {
        "total_cases": len(cases),
        "matched_cases": matched,
        "conserved_hops": conserved_hops,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }
