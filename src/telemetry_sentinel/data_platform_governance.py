"""Enterprise data platform governance, BI asset ownership, integration consolidation, and FinOps auditor."""

from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol

SUPPORTED_INTEGRATION_PATTERNS = frozenset({"api", "event", "cdc", "point_to_point", "batch_file"})
CRITICAL_PATTERNS = frozenset({"api", "event", "cdc"})


class PlatformGovernanceConfigError(ValueError):
    """Raised when data domain, integration, FinOps, or policy inputs violate structural rules."""


class PlatformTelemetryProbeError(RuntimeError):
    """Raised when an external platform health probe fails or returns invalid data."""


class PlatformHealthProbeProtocol(Protocol):
    """Optional external probe supplying live availability and latency metrics for an interface."""

    def fetch_interface_health(self, interface_id: str) -> tuple[float, float]:
        """Return (availability_pct, p99_latency_ms)."""


def _require_non_empty(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PlatformGovernanceConfigError(f"{field_name} must be a non-empty string")
    return value.strip()


def _require_finite(value: float, field_name: str, *, allow_zero: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise PlatformGovernanceConfigError(f"{field_name} must be a finite number")
    val = float(value)
    if val < 0.0 or (not allow_zero and val == 0.0):
        raise PlatformGovernanceConfigError(f"{field_name} must be {'non-negative' if allow_zero else 'positive'}")
    return val


def _require_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise PlatformGovernanceConfigError(f"{field_name} must be a boolean")
    return value


@dataclass(frozen=True)
class DataDomainAsset:
    domain_id: str
    product_owner: str
    data_steward: str
    authoritative_source: str
    lineage_complete: bool
    metadata_catalogued: bool
    retention_days: int
    rbac_enforced: bool
    bi_certified: bool = True

    def __post_init__(self) -> None:
        _require_non_empty(self.domain_id, "domain_id")
        _require_non_empty(self.product_owner, "product_owner")
        _require_non_empty(self.data_steward, "data_steward")
        _require_non_empty(self.authoritative_source, "authoritative_source")
        _require_bool(self.lineage_complete, "lineage_complete")
        _require_bool(self.metadata_catalogued, "metadata_catalogued")
        _require_bool(self.rbac_enforced, "rbac_enforced")
        _require_bool(self.bi_certified, "bi_certified")
        if isinstance(self.retention_days, bool) or not isinstance(self.retention_days, int) or self.retention_days <= 0:
            raise PlatformGovernanceConfigError("retention_days must be a positive integer")


@dataclass(frozen=True)
class IntegrationInterface:
    interface_id: str
    pattern: str
    reusable: bool
    observability_enabled: bool
    availability_pct: float
    p99_latency_ms: float
    dr_tested: bool = True

    def __post_init__(self) -> None:
        _require_non_empty(self.interface_id, "interface_id")
        pat = _require_non_empty(self.pattern, "pattern").lower()
        if pat not in SUPPORTED_INTEGRATION_PATTERNS:
            raise PlatformGovernanceConfigError(f"unsupported integration pattern: {self.pattern}")
        object.__setattr__(self, "pattern", pat)
        _require_bool(self.reusable, "reusable")
        _require_bool(self.observability_enabled, "observability_enabled")
        _require_bool(self.dr_tested, "dr_tested")
        avail = _require_finite(self.availability_pct, "availability_pct")
        if avail > 100.0:
            raise PlatformGovernanceConfigError("availability_pct cannot exceed 100.0")
        _require_finite(self.p99_latency_ms, "p99_latency_ms")


@dataclass(frozen=True)
class PlatformFinOpsSpend:
    workload_id: str
    monthly_budget_nzd: float
    monthly_actual_nzd: float
    idle_waste_pct: float = 0.0

    def __post_init__(self) -> None:
        _require_non_empty(self.workload_id, "workload_id")
        _require_finite(self.monthly_budget_nzd, "monthly_budget_nzd", allow_zero=False)
        _require_finite(self.monthly_actual_nzd, "monthly_actual_nzd")
        waste = _require_finite(self.idle_waste_pct, "idle_waste_pct")
        if waste > 100.0:
            raise PlatformGovernanceConfigError("idle_waste_pct cannot exceed 100.0")

    @property
    def variance_pct(self) -> float:
        return round(((self.monthly_actual_nzd - self.monthly_budget_nzd) / self.monthly_budget_nzd) * 100.0, 2)


@dataclass(frozen=True)
class PlatformGovernancePolicy:
    min_availability_pct: float = 99.9
    max_p99_latency_ms: float = 350.0
    max_point_to_point_ratio: float = 0.15
    max_budget_overrun_pct: float = 10.0
    max_idle_waste_pct: float = 15.0
    require_bi_certification: bool = True

    def __post_init__(self) -> None:
        avail = _require_finite(self.min_availability_pct, "min_availability_pct")
        if avail > 100.0:
            raise PlatformGovernanceConfigError("min_availability_pct cannot exceed 100.0")
        _require_finite(self.max_p99_latency_ms, "max_p99_latency_ms", allow_zero=False)
        ratio = _require_finite(self.max_point_to_point_ratio, "max_point_to_point_ratio")
        if ratio > 1.0:
            raise PlatformGovernanceConfigError("max_point_to_point_ratio cannot exceed 1.0")
        _require_finite(self.max_budget_overrun_pct, "max_budget_overrun_pct")
        waste = _require_finite(self.max_idle_waste_pct, "max_idle_waste_pct")
        if waste > 100.0:
            raise PlatformGovernanceConfigError("max_idle_waste_pct cannot exceed 100.0")
        _require_bool(self.require_bi_certification, "require_bi_certification")


@dataclass(frozen=True)
class PortfolioAuditReport:
    portfolio_id: str
    status: str
    governed_domain_pct: float
    point_to_point_ratio: float
    total_budget_nzd: float
    total_actual_nzd: float
    budget_variance_pct: float
    findings: List[str] = field(default_factory=list)
    audit_digest: str = ""


def _resolve_interface(
    iface: IntegrationInterface,
    probe: Optional[PlatformHealthProbeProtocol],
) -> tuple[float, float]:
    if probe is None:
        return iface.availability_pct, iface.p99_latency_ms
    try:
        raw = probe.fetch_interface_health(iface.interface_id)
    except Exception as exc:  # pragma: no cover - defensive wrapper
        raise PlatformTelemetryProbeError(f"health probe failed for {iface.interface_id}: {exc}") from exc
    if not isinstance(raw, tuple) or len(raw) != 2:
        raise PlatformTelemetryProbeError("health probe must return (availability_pct, p99_latency_ms)")
    avail, p99 = raw
    if (
        isinstance(avail, bool)
        or isinstance(p99, bool)
        or not isinstance(avail, (int, float))
        or not isinstance(p99, (int, float))
        or not math.isfinite(avail)
        or not math.isfinite(p99)
        or avail < 0.0
        or avail > 100.0
        or p99 < 0.0
    ):
        raise PlatformTelemetryProbeError("probe availability_pct and p99_latency_ms must be valid finite bounds")
    return float(avail), float(p99)


def audit_data_platform_portfolio(
    portfolio_id: str,
    domains: List[DataDomainAsset],
    interfaces: List[IntegrationInterface],
    workloads: List[PlatformFinOpsSpend],
    *,
    policy: Optional[PlatformGovernancePolicy] = None,
    probe: Optional[PlatformHealthProbeProtocol] = None,
) -> PortfolioAuditReport:
    """Audit domain governance, BI ownership, IT/OT integration consolidation, and FinOps posture."""
    pid = _require_non_empty(portfolio_id, "portfolio_id")
    if not domains or not interfaces or not workloads:
        raise PlatformGovernanceConfigError("domains, interfaces, and workloads must each be non-empty")
    active_policy = policy or PlatformGovernancePolicy()

    findings: List[str] = []
    critical_block = False

    governed_domains = 0
    for dom in domains:
        dom_ok = True
        if not dom.lineage_complete:
            dom_ok = False
            findings.append(f"domain:{dom.domain_id}: incomplete data lineage")
        if not dom.metadata_catalogued:
            dom_ok = False
            findings.append(f"domain:{dom.domain_id}: uncatalogued metadata")
        if not dom.rbac_enforced:
            dom_ok = False
            critical_block = True
            findings.append(f"domain:{dom.domain_id}: missing RBAC/security control")
        if active_policy.require_bi_certification and not dom.bi_certified:
            dom_ok = False
            findings.append(f"domain:{dom.domain_id}: BI product uncertified against authoritative source")
        if dom_ok:
            governed_domains += 1

    p2p_count = 0
    for iface in interfaces:
        avail, p99 = _resolve_interface(iface, probe)
        if iface.pattern == "point_to_point" or not iface.reusable:
            p2p_count += 1
        if not iface.observability_enabled:
            findings.append(f"integration:{iface.interface_id}: observability disabled")
        if not iface.dr_tested:
            critical_block = True
            findings.append(f"integration:{iface.interface_id}: disaster recovery untested")
        if avail < active_policy.min_availability_pct:
            critical_block = True
            findings.append(
                f"integration:{iface.interface_id}: availability {avail}% < {active_policy.min_availability_pct}%"
            )
        if p99 > active_policy.max_p99_latency_ms:
            findings.append(
                f"integration:{iface.interface_id}: p99 {p99}ms > {active_policy.max_p99_latency_ms}ms"
            )

    p2p_ratio = round(p2p_count / len(interfaces), 4)
    if p2p_ratio > active_policy.max_point_to_point_ratio:
        findings.append(
            f"integration: point-to-point/non-reusable ratio {p2p_ratio:.2f} > "
            f"{active_policy.max_point_to_point_ratio:.2f}"
        )

    total_budget = round(sum(w.monthly_budget_nzd for w in workloads), 2)
    total_actual = round(sum(w.monthly_actual_nzd for w in workloads), 2)
    variance_pct = round(((total_actual - total_budget) / total_budget) * 100.0, 2)
    if variance_pct > active_policy.max_budget_overrun_pct:
        findings.append(f"finops: portfolio overrun {variance_pct}% > {active_policy.max_budget_overrun_pct}%")
    for w in workloads:
        if w.idle_waste_pct > active_policy.max_idle_waste_pct:
            findings.append(f"finops:{w.workload_id}: idle waste {w.idle_waste_pct}% > {active_policy.max_idle_waste_pct}%")

    governed_pct = round((governed_domains / len(domains)) * 100.0, 2)
    if critical_block or len(findings) >= 3:
        status = "BLOCKED"
    elif findings:
        status = "CONDITIONAL"
    else:
        status = "READY"

    payload: Dict[str, Any] = {
        "portfolio_id": pid,
        "status": status,
        "governed_domain_pct": governed_pct,
        "point_to_point_ratio": p2p_ratio,
        "total_budget_nzd": total_budget,
        "total_actual_nzd": total_actual,
        "budget_variance_pct": variance_pct,
        "findings": findings,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return PortfolioAuditReport(
        portfolio_id=pid,
        status=status,
        governed_domain_pct=governed_pct,
        point_to_point_ratio=p2p_ratio,
        total_budget_nzd=total_budget,
        total_actual_nzd=total_actual,
        budget_variance_pct=variance_pct,
        findings=findings,
        audit_digest=digest,
    )


def evaluate_data_platform_governance_suite() -> tuple[int, int, float, int]:
    """Compare naive un-governed pass-all baseline against deterministic portfolio auditing."""
    t0 = time.perf_counter()
    dom_ok = DataDomainAsset("grid-assets", "po-1", "stew-1", "lakehouse-gold", True, True, 2555, True, True)
    dom_no_rbac = DataDomainAsset("outage-events", "po-2", "stew-2", "scada-bus", True, True, 365, False, True)
    dom_no_lineage = DataDomainAsset("billing-bi", "po-3", "stew-3", "erp-core", False, True, 1825, True, False)
    if_ok = IntegrationInterface("if-api-1", "api", True, True, 99.98, 120.0, True)
    if_ev = IntegrationInterface("if-ev-2", "event", True, True, 99.95, 140.0, True)
    if_p2p = IntegrationInterface("if-legacy-1", "point_to_point", False, True, 99.92, 180.0, True)
    if_no_dr = IntegrationInterface("if-dr-fail", "cdc", True, True, 99.95, 160.0, False)
    if_low_slo = IntegrationInterface("if-slo-fail", "api", True, True, 99.10, 520.0, True)
    fin_ok = PlatformFinOpsSpend("wl-lakehouse", 50000.0, 48500.0, 5.0)
    fin_over = PlatformFinOpsSpend("wl-bi", 40000.0, 48000.0, 22.0)

    cases: List[tuple[str, List[DataDomainAsset], List[IntegrationInterface], List[PlatformFinOpsSpend], str]] = [
        ("pf-01", [dom_ok], [if_ok, if_ev], [fin_ok], "READY"),
        ("pf-02", [dom_ok], [if_ok, if_p2p], [fin_ok], "CONDITIONAL"),
        ("pf-03", [dom_no_rbac], [if_ok], [fin_ok], "BLOCKED"),
        ("pf-04", [dom_ok], [if_no_dr], [fin_ok], "BLOCKED"),
        ("pf-05", [dom_ok], [if_low_slo], [fin_ok], "BLOCKED"),
        ("pf-06", [dom_no_lineage], [if_ok], [fin_over], "BLOCKED"),
        ("pf-07", [dom_ok], [if_ok], [fin_over], "CONDITIONAL"),
        ("pf-08", [dom_ok], [if_ok, if_ev, if_p2p], [fin_ok], "CONDITIONAL"),
        ("pf-09", [dom_ok, dom_no_rbac], [if_ok, if_no_dr], [fin_over], "BLOCKED"),
        ("pf-10", [dom_ok, dom_ok], [if_ok, if_ev], [fin_ok, PlatformFinOpsSpend("wl-int", 20000.0, 19500.0, 3.0)], "READY"),
    ]
    naive_pass = 0
    verified_pass = 0
    for pid, doms, ifaces, wls, expected in cases:
        if expected == "READY":
            naive_pass += 1
        rep = audit_data_platform_portfolio(pid, doms, ifaces, wls)
        if rep.status == expected:
            verified_pass += 1
    return naive_pass, verified_pass, round((time.perf_counter() - t0) * 1000.0, 3), len(cases)
