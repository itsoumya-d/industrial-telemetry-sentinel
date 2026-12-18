"""Tests for deployed AI application monitoring, schema registry, security, and HITL escalation."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from telemetry_sentinel import (
    AiApplicationMonitor,
    AppEvaluationOutcome,
    AppMonitoringError,
    AppSchemaVersion,
    DeployedAppTelemetry,
    DeploymentVerdict,
    MonitoringPolicy,
    PlatformMonitorReport,
    SchemaFieldSpec,
    SchemaRegistry,
    evaluate_ai_platform_suite,
)


def _registry() -> SchemaRegistry:
    reg = SchemaRegistry()
    reg.register(
        AppSchemaVersion(
            schema_id="geospatial-qa",
            version=1,
            fields=(
                SchemaFieldSpec("query", "string", required=True),
                SchemaFieldSpec("tile_bbox", "array", required=True),
                SchemaFieldSpec("confidence", "number", required=True),
            ),
        )
    )
    return reg


def _app(**overrides: object) -> DeployedAppTelemetry:
    base: dict[str, object] = {
        "app_id": "street-qa-v1",
        "schema_id": "geospatial-qa",
        "schema_version": 1,
        "payload_fields": {"query": "string", "tile_bbox": "array", "confidence": "number"},
        "coherence_score": 0.92,
        "confidence_score": 0.89,
        "p95_latency_ms": 140.0,
        "error_rate_pct": 0.2,
        "auth_enforced": True,
        "config": {"API_KEY_REF": "kv://ai-platform/secrets/street-qa"},
        "human_approved": False,
        "reviewer_id": "",
    }
    base.update(overrides)
    return DeployedAppTelemetry(**base)  # type: ignore[arg-type]


def test_normal_coherent_app_and_hitl_approved_flow() -> None:
    """Healthy schema-compliant apps pass COHERENT; low-confidence apps pass after human sign-off."""
    monitor = AiApplicationMonitor(registry=_registry(), policy=MonitoringPolicy())
    healthy = _app()
    reviewed = _app(
        app_id="street-qa-borderline",
        confidence_score=0.65,
        human_approved=True,
        reviewer_id="fde-oncall-01",
    )
    report = monitor.evaluate_batch([healthy, reviewed])
    assert isinstance(report, PlatformMonitorReport)
    assert report.apps_in == 2
    assert report.coherent_count == 2
    assert report.escalated_count == 0
    assert report.blocked_count == 0
    assert all(o.verdict == DeploymentVerdict.COHERENT for o in report.outcomes)


def test_empty_input_raises_clear_error() -> None:
    """Empty application batches or empty schema definitions raise clear validation errors."""
    monitor = AiApplicationMonitor(registry=_registry())
    with pytest.raises(AppMonitoringError, match="empty"):
        monitor.evaluate_batch([])
    with pytest.raises(AppMonitoringError, match="fields"):
        SchemaRegistry().register(AppSchemaVersion(schema_id="empty", version=1, fields=()))


def test_malformed_inputs_and_types_rejected() -> None:
    """Boolean numbers, NaN metrics, and invalid scores fail loudly during validation."""
    with pytest.raises(AppMonitoringError, match="coherence_score"):
        _app(coherence_score=1.2)
    with pytest.raises(AppMonitoringError, match="confidence_score"):
        _app(confidence_score=float("nan"))
    with pytest.raises(AppMonitoringError, match="p95_latency_ms"):
        _app(p95_latency_ms=True)  # type: ignore[arg-type]


def test_boundary_coherence_confidence_hitl_and_schema_drift() -> None:
    """Exact threshold boundaries, HITL escalation, security checks, and schema drift behave deterministically."""
    monitor = AiApplicationMonitor(registry=_registry(), policy=MonitoringPolicy(hitl_confidence_threshold=0.72))

    # Exact threshold passes as COHERENT
    at_boundary = _app(app_id="at-bound", coherence_score=0.80, confidence_score=0.72, p95_latency_ms=400.0)
    # Just below confidence threshold without human approval escalates to human
    needs_hitl = _app(app_id="needs-hitl", confidence_score=0.719)
    # Schema type drift + unauthenticated + leaked secret blocks hard
    drifted_insecure = _app(
        app_id="drifted-leaky",
        payload_fields={"query": "string", "tile_bbox": "string", "confidence": "number"},
        auth_enforced=False,
        config={"OPENAI_API_KEY": "sk-proj-RAW_SECRET_DO_NOT_LEAK_999"},
    )
    report = monitor.evaluate_batch([at_boundary, needs_hitl, drifted_insecure])
    by_id = {o.app_id: o for o in report.outcomes}

    assert by_id["at-bound"].verdict == DeploymentVerdict.COHERENT
    assert by_id["needs-hitl"].verdict == DeploymentVerdict.ESCALATE_HUMAN
    assert by_id["needs-hitl"].requires_human_review is True
    assert by_id["drifted-leaky"].verdict == DeploymentVerdict.BLOCKED
    assert "sk-proj-RAW_SECRET_DO_NOT_LEAK_999" not in " ".join(by_id["drifted-leaky"].findings)
    assert "SCHEMA_TYPE_DRIFT" in " ".join(by_id["drifted-leaky"].findings)
    assert "AUTH_DISABLED" in " ".join(by_id["drifted-leaky"].findings)


def test_runtime_probe_failure_redacts_secrets_and_fails_clearly() -> None:
    """Failing runtime probes raise AppMonitoringError with leaked credentials redacted."""
    monitor = AiApplicationMonitor(registry=_registry())

    def _failing_probe(_app_id: str) -> dict[str, object]:
        raise TimeoutError("telemetry collector timeout bearer_token=sk-live-secret-abcdef12345")

    with pytest.raises(AppMonitoringError) as exc_info:
        monitor.evaluate_batch([_app()], runtime_probe=_failing_probe)
    msg = str(exc_info.value)
    assert "probe failed" in msg.lower()
    assert "sk-live-secret-abcdef12345" not in msg
    assert "[REDACTED]" in msg

    def _bad_probe(_app_id: str) -> dict[str, object]:
        return {"ok": False}

    with pytest.raises(AppMonitoringError, match="unhealthy"):
        monitor.evaluate_batch([_app()], runtime_probe=_bad_probe)


def test_invariant_conservation_and_eval_cli_improvement() -> None:
    """Verdict counts strictly conserve apps_in and CLI --eval proves governed accuracy lift."""
    summary = evaluate_ai_platform_suite()
    assert summary["total_cases"] == 12
    assert summary["governed_accuracy"] > summary["baseline_accuracy"]
    assert summary["governed_correct"] == 12

    env = dict(os.environ)
    env["PYTHONPATH"] = "src"
    proc = subprocess.run(
        [sys.executable, "-m", "telemetry_sentinel.ai_platform_monitor", "--eval"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    assert parsed["governed_correct"] == 12 and parsed["baseline_correct"] < 12
    assert parsed["apps_conserved"] is True
