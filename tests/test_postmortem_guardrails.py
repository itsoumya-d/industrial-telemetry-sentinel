"""Tests for post-mortem guardrail compiler and synthetic check runner."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from telemetry_sentinel.postmortem_guardrails import (
    GuardrailPolicy,
    GuardrailProbeError,
    IncidentRecord,
    PostmortemGuardrailEngine,
    RootCauseCategory,
)


def test_1_normal_compliant_postmortem_guardrails_pass():
    engine = PostmortemGuardrailEngine(GuardrailPolicy(max_p99_ms=350.0, max_error_rate_pct=1.0))
    incidents = [
        IncidentRecord(
            "INC-101", "pricing-engine", RootCauseCategory.LATENCY_SLO_BREACH,
            210.0, 0.25, 50.0, 31.0,
            iam_roles=["roles/run.invoker"],
            env_vars={"STRIPE_KEY": "sm://projects/prod/secrets/stripe-key"},
            probe_url="https://pricing.internal/health",
        ),
        IncidentRecord(
            "INC-102", "agent-router", RootCauseCategory.FINOPS_BUDGET_OVERRUN,
            180.0, 0.1, 100.0, 64.5,
            iam_roles=["roles/pubsub.subscriber"],
            env_vars={"MODEL_TOKEN": "sm://projects/prod/secrets/model-tok"},
            probe_url="https://router.internal/health",
        ),
    ]
    report = engine.evaluate_batch(incidents, probe_fn=lambda url: {"ok": True, "url": url})
    assert report.incidents_in == 2
    assert report.passed_count == 2 and report.blocked_count == 0
    assert len(report.audit_digest) == 64


def test_2_empty_inputs_rejected():
    engine = PostmortemGuardrailEngine()
    with pytest.raises(ValueError, match="non-empty incidents list"):
        engine.evaluate_batch([])
    with pytest.raises(ValueError, match="incident_id"):
        IncidentRecord(" ", "checkout", RootCauseCategory.IAM_OVERPRIVILEGE, 100.0, 0.0, 10.0, 5.0)


def test_3_malformed_inputs_and_bool_numbers_rejected():
    with pytest.raises(ValueError, match="positive finite"):
        GuardrailPolicy(max_p99_ms=0.0)
    with pytest.raises(ValueError, match="between 0.0 and 100.0"):
        IncidentRecord("INC-bad", "catalog", RootCauseCategory.LATENCY_SLO_BREACH, 120.0, 105.0, 10.0, 5.0)
    with pytest.raises(ValueError, match="non-bool finite"):
        IncidentRecord("INC-bool", "catalog", RootCauseCategory.LATENCY_SLO_BREACH, True, 0.5, 10.0, 5.0)  # type: ignore[arg-type]


def test_4_boundary_thresholds_and_security_guardrails():
    engine = PostmortemGuardrailEngine(GuardrailPolicy(max_p99_ms=300.0, max_error_rate_pct=1.0))
    at_limit = IncidentRecord(
        "INC-b1", "edge-api", RootCauseCategory.LATENCY_SLO_BREACH,
        300.0, 1.0, 50.0, 50.0,
        iam_roles=["roles/run.viewer"], env_vars={"API_TOKEN": "sm://projects/p/secrets/tok"},
    )
    over_limit = IncidentRecord(
        "INC-b2", "edge-api", RootCauseCategory.SECRET_EXPOSURE,
        300.01, 0.5, 50.0, 55.0,
        iam_roles=["roles/owner"], env_vars={"OPENAI_API_KEY": "sk-plaintext-leak-99999"},
    )
    rep = engine.evaluate_batch([at_limit, over_limit])
    assert rep.passed_count == 1 and rep.blocked_count == 1
    joined = " ".join(rep.outcomes[1].violations)
    assert all(tag in joined for tag in ("LATENCY", "FINOPS", "IAM", "SECRET"))
    assert "sk-plaintext-leak-99999" not in joined


def test_5_dependency_probe_failure_raises_actionable_error():
    inc = IncidentRecord(
        "INC-probe", "checkout", RootCauseCategory.SYNTHETIC_CHECK_FAILURE,
        90.0, 0.1, 20.0, 5.0, probe_url="https://checkout.internal/readyz",
    )

    def broken_probe(_url: str):
        raise TimeoutError("synthetic probe timed out after 2000ms")

    with pytest.raises(GuardrailProbeError, match="Synthetic probe failed"):
        PostmortemGuardrailEngine().evaluate_batch([inc], probe_fn=broken_probe)


def test_6_property_conservation_and_deterministic_digest():
    items = [
        IncidentRecord(
            f"INC-{i}", f"svc-{i % 3}", RootCauseCategory.FINOPS_BUDGET_OVERRUN,
            100.0 + i * 60.0, 0.2, 40.0, 20.0 + i * 10.0,
            iam_roles=["roles/run.invoker"] if i % 2 == 0 else ["roles/editor"],
        )
        for i in range(6)
    ]
    engine = PostmortemGuardrailEngine(GuardrailPolicy(max_p99_ms=250.0, max_error_rate_pct=1.0))
    r1 = engine.evaluate_batch(items)
    r2 = engine.evaluate_batch(items)
    assert r1.incidents_in == len(items) == r1.passed_count + r1.blocked_count
    assert r1.audit_digest == r2.audit_digest


def test_7_cli_exit_codes_trusted_by_ci():
    env = dict(os.environ)
    src_path = str(Path(__file__).resolve().parent.parent / "src")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_path
    proc = subprocess.run(
        [sys.executable, "-m", "telemetry_sentinel.postmortem_guardrails"],
        capture_output=True, text=True, env=env, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["incidents_in"] == data["passed_count"] + data["blocked_count"] and data["passed_count"] >= 1
