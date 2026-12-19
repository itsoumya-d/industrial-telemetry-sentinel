"""Tests for enterprise data platform governance, integration consolidation, and FinOps auditing."""

from __future__ import annotations

import math

import pytest

from telemetry_sentinel import (
    DataDomainAsset,
    IntegrationInterface,
    PlatformFinOpsSpend,
    PlatformGovernanceConfigError,
    PlatformGovernancePolicy,
    PlatformTelemetryProbeError,
    audit_data_platform_portfolio,
    evaluate_data_platform_governance_suite,
)


def _domain_ok(domain_id: str = "grid-telemetry") -> DataDomainAsset:
    return DataDomainAsset(
        domain_id=domain_id,
        product_owner="po-data",
        data_steward="steward-ot",
        authoritative_source="gold_lakehouse",
        lineage_complete=True,
        metadata_catalogued=True,
        retention_days=2555,
        rbac_enforced=True,
        bi_certified=True,
    )


def _iface_ok(interface_id: str = "int-api-1", pattern: str = "api") -> IntegrationInterface:
    return IntegrationInterface(
        interface_id=interface_id,
        pattern=pattern,
        reusable=True,
        observability_enabled=True,
        availability_pct=99.97,
        p99_latency_ms=145.0,
        dr_tested=True,
    )


def test_ready_portfolio_produces_deterministic_digest() -> None:
    report1 = audit_data_platform_portfolio(
        "ddt-portfolio-01",
        [_domain_ok()],
        [_iface_ok("api-1", "api"), _iface_ok("ev-2", "event")],
        [PlatformFinOpsSpend("wl-core", 50000.0, 49000.0, 4.0)],
    )
    report2 = audit_data_platform_portfolio(
        "ddt-portfolio-01",
        [_domain_ok()],
        [_iface_ok("api-1", "api"), _iface_ok("ev-2", "event")],
        [PlatformFinOpsSpend("wl-core", 50000.0, 49000.0, 4.0)],
    )
    assert report1.status == "READY"
    assert report1.governed_domain_pct == 100.0
    assert report1.point_to_point_ratio == 0.0
    assert report1.budget_variance_pct == -2.0
    assert report1.findings == []
    assert len(report1.audit_digest) == 64
    assert report1.audit_digest == report2.audit_digest


def test_blocks_missing_rbac_dr_and_low_slo_or_finops_overrun() -> None:
    bad_dom = DataDomainAsset("billing", "po", "stew", "erp", False, False, 365, False, False)
    bad_if = IntegrationInterface("p2p-1", "point_to_point", False, False, 99.1, 490.0, False)
    bad_fin = PlatformFinOpsSpend("wl-bi", 30000.0, 42000.0, 30.0)
    rep = audit_data_platform_portfolio("ddt-bad", [bad_dom], [bad_if], [bad_fin])
    assert rep.status == "BLOCKED"
    assert rep.governed_domain_pct == 0.0
    assert rep.point_to_point_ratio == 1.0
    assert bad_fin.variance_pct == 40.0
    assert len(rep.findings) == 11


def test_probe_override_and_probe_failures() -> None:
    class _HealthyProbe:
        def fetch_interface_health(self, interface_id: str) -> tuple[float, float]:
            return (99.99, 110.0)

    class _BadTupleProbe:
        def fetch_interface_health(self, interface_id: str) -> tuple[float]:  # type: ignore[override]
            return (99.5,)

    class _BadRangeProbe:
        def fetch_interface_health(self, interface_id: str) -> tuple[float, float]:
            return (101.5, 100.0)

    ok = audit_data_platform_portfolio(
        "ddt-probe",
        [_domain_ok()],
        [_iface_ok()],
        [PlatformFinOpsSpend("wl-1", 10000.0, 9000.0)],
        probe=_HealthyProbe(),
    )
    assert ok.status == "READY"

    with pytest.raises(PlatformTelemetryProbeError, match="2-tuple|must return"):
        audit_data_platform_portfolio(
            "ddt-probe", [_domain_ok()], [_iface_ok()], [PlatformFinOpsSpend("wl-1", 10000.0, 9000.0)],
            probe=_BadTupleProbe(),  # type: ignore[arg-type]
        )

    with pytest.raises(PlatformTelemetryProbeError, match="finite bounds"):
        audit_data_platform_portfolio(
            "ddt-probe", [_domain_ok()], [_iface_ok()], [PlatformFinOpsSpend("wl-1", 10000.0, 9000.0)],
            probe=_BadRangeProbe(),
        )


def test_validation_errors() -> None:
    with pytest.raises(PlatformGovernanceConfigError, match="domain_id"):
        DataDomainAsset(" ", "po", "stew", "src", True, True, 30, True)
    with pytest.raises(PlatformGovernanceConfigError, match="boolean"):
        DataDomainAsset("d1", "po", "stew", "src", "yes", True, 30, True)  # type: ignore[arg-type]
    with pytest.raises(PlatformGovernanceConfigError, match="retention_days"):
        DataDomainAsset("d1", "po", "stew", "src", True, True, 0, True)

    with pytest.raises(PlatformGovernanceConfigError, match="unsupported integration pattern"):
        IntegrationInterface("i1", "ftp_manual", False, False, 99.0, 100.0)
    with pytest.raises(PlatformGovernanceConfigError, match="availability_pct"):
        IntegrationInterface("i1", "api", True, True, 105.0, 100.0)

    with pytest.raises(PlatformGovernanceConfigError, match="monthly_budget_nzd"):
        PlatformFinOpsSpend("w1", 0.0, 100.0)
    with pytest.raises(PlatformGovernanceConfigError, match="idle_waste_pct"):
        PlatformFinOpsSpend("w1", 1000.0, 900.0, 120.0)
    with pytest.raises(PlatformGovernanceConfigError, match="finite number"):
        PlatformFinOpsSpend("w1", 1000.0, math.nan)

    with pytest.raises(PlatformGovernanceConfigError, match="min_availability_pct"):
        PlatformGovernancePolicy(min_availability_pct=101.0)
    with pytest.raises(PlatformGovernanceConfigError, match="max_point_to_point_ratio"):
        PlatformGovernancePolicy(max_point_to_point_ratio=1.5)
    with pytest.raises(PlatformGovernanceConfigError, match="max_idle_waste_pct"):
        PlatformGovernancePolicy(max_idle_waste_pct=101.0)

    with pytest.raises(PlatformGovernanceConfigError, match="non-empty"):
        audit_data_platform_portfolio("p1", [], [_iface_ok()], [PlatformFinOpsSpend("w1", 1000.0, 900.0)])


def test_governance_10_case_benchmark() -> None:
    naive_pass, verified_pass, elapsed_ms, total = evaluate_data_platform_governance_suite()
    assert total == 10
    assert naive_pass == 2
    assert verified_pass == 10
    assert elapsed_ms < 200.0
