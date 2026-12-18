"""AI application monitoring, shared schema registry, security gating, and HITL escalation."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
import math
import re
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_SECRET_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{8,}|(?:api[_-]?key|token|secret|password)\s*[=:]\s*\S+)",
    re.IGNORECASE,
)
_SAFE_REF_PREFIXES = ("kv://", "sm://", "vault://", "env://")


class AppMonitoringError(RuntimeError):
    """Raised when application telemetry, schemas, or runtime probes fail validation."""


class DeploymentVerdict(str, Enum):
    COHERENT = "COHERENT"
    ESCALATE_HUMAN = "ESCALATE_HUMAN"
    BLOCKED = "BLOCKED"


def _check_finite(value: Any, name: str, minimum: float = 0.0, maximum: Optional[float] = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise AppMonitoringError(f"{name} must be a non-bool finite number")
    num = float(value)
    if num < minimum or (maximum is not None and num > maximum):
        bound = f"[{minimum}, {maximum}]" if maximum is not None else f">= {minimum}"
        raise AppMonitoringError(f"{name} must be {bound}, got {num}")
    return num


def _redact(text: str) -> str:
    return _SECRET_RE.sub("[REDACTED]", text)


@dataclass(frozen=True)
class SchemaFieldSpec:
    name: str
    field_type: str
    required: bool = True

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise AppMonitoringError("schema field name must be non-empty")
        if not self.field_type.strip():
            raise AppMonitoringError("schema field_type must be non-empty")


@dataclass(frozen=True)
class AppSchemaVersion:
    schema_id: str
    version: int
    fields: Tuple[SchemaFieldSpec, ...]

    def __post_init__(self) -> None:
        if not self.schema_id.strip():
            raise AppMonitoringError("schema_id must be non-empty")
        if isinstance(self.version, bool) or self.version < 1:
            raise AppMonitoringError("schema version must be >= 1")
        if not self.fields:
            raise AppMonitoringError("schema fields must not be empty")


@dataclass(frozen=True)
class DeployedAppTelemetry:
    app_id: str
    schema_id: str
    schema_version: int
    payload_fields: Mapping[str, str]
    coherence_score: float
    confidence_score: float
    p95_latency_ms: float
    error_rate_pct: float
    auth_enforced: bool = True
    config: Mapping[str, str] = field(default_factory=dict)
    human_approved: bool = False
    reviewer_id: str = ""

    def __post_init__(self) -> None:
        if not self.app_id.strip():
            raise AppMonitoringError("app_id must be non-empty")
        if not self.schema_id.strip():
            raise AppMonitoringError("schema_id must be non-empty")
        _check_finite(self.coherence_score, "coherence_score", 0.0, 1.0)
        _check_finite(self.confidence_score, "confidence_score", 0.0, 1.0)
        _check_finite(self.p95_latency_ms, "p95_latency_ms", 0.0)
        _check_finite(self.error_rate_pct, "error_rate_pct", 0.0, 100.0)


@dataclass(frozen=True)
class MonitoringPolicy:
    max_p95_latency_ms: float = 400.0
    max_error_rate_pct: float = 1.5
    min_coherence_score: float = 0.80
    hitl_confidence_threshold: float = 0.72
    require_auth: bool = True


@dataclass(frozen=True)
class AppEvaluationOutcome:
    app_id: str
    verdict: DeploymentVerdict
    findings: Tuple[str, ...]
    requires_human_review: bool


@dataclass(frozen=True)
class PlatformMonitorReport:
    apps_in: int
    coherent_count: int
    escalated_count: int
    blocked_count: int
    elapsed_ms: float
    outcomes: Tuple[AppEvaluationOutcome, ...]
    audit_digest: str


class SchemaRegistry:
    """In-memory versioned schema registry across deployed AI applications."""

    def __init__(self) -> None:
        self._schemas: Dict[Tuple[str, int], AppSchemaVersion] = {}

    def register(self, schema: AppSchemaVersion) -> None:
        self._schemas[(schema.schema_id, schema.version)] = schema

    def check_payload(self, schema_id: str, version: int, observed: Mapping[str, str]) -> List[str]:
        spec = self._schemas.get((schema_id, version))
        if spec is None:
            return [f"UNREGISTERED_SCHEMA: {schema_id}@v{version}"]
        findings: List[str] = []
        for field_spec in spec.fields:
            obs_type = observed.get(field_spec.name)
            if obs_type is None:
                if field_spec.required:
                    findings.append(f"MISSING_REQUIRED_FIELD: {field_spec.name}")
            elif obs_type != field_spec.field_type:
                findings.append(
                    f"SCHEMA_TYPE_DRIFT: {field_spec.name} expected {field_spec.field_type}, got {obs_type}"
                )
        return findings


class AiApplicationMonitor:
    """Monitors schema coherence, security hygiene, SLAs, and HITL gates across AI apps."""

    def __init__(
        self,
        registry: SchemaRegistry,
        policy: Optional[MonitoringPolicy] = None,
    ) -> None:
        self.registry = registry
        self.policy = policy or MonitoringPolicy()

    def evaluate_batch(
        self,
        apps: Sequence[DeployedAppTelemetry],
        runtime_probe: Optional[Callable[[str], Mapping[str, Any]]] = None,
    ) -> PlatformMonitorReport:
        if not apps:
            raise AppMonitoringError("apps batch must not be empty")

        t0 = time.perf_counter()
        outcomes: List[AppEvaluationOutcome] = []
        coherent = escalated = blocked = 0
        sensitive_keys = ("KEY", "SECRET", "TOKEN", "PASSWORD")

        for app in apps:
            if runtime_probe is not None:
                try:
                    probe_res = runtime_probe(app.app_id)
                except Exception as exc:
                    raise AppMonitoringError(
                        f"runtime probe failed for {app.app_id}: {_redact(str(exc))}"
                    ) from exc
                if not isinstance(probe_res, Mapping) or probe_res.get("ok") is False:
                    raise AppMonitoringError(f"runtime probe unhealthy for {app.app_id}")

            hard_findings: List[str] = self.registry.check_payload(
                app.schema_id, app.schema_version, app.payload_fields
            )
            if self.policy.require_auth and not app.auth_enforced:
                hard_findings.append("AUTH_DISABLED: deployed endpoint lacks required auth")

            for key, val in app.config.items():
                if any(tok in key.upper() for tok in sensitive_keys):
                    sval = str(val).strip()
                    if not sval.startswith(_SAFE_REF_PREFIXES) or "sk-" in sval.lower():
                        hard_findings.append(f"RAW_SECRET_EXPOSED: {key}=[REDACTED]")

            if app.p95_latency_ms > self.policy.max_p95_latency_ms:
                hard_findings.append(f"LATENCY_SLA_BREACH: {app.p95_latency_ms}ms > {self.policy.max_p95_latency_ms}ms")
            if app.error_rate_pct > self.policy.max_error_rate_pct:
                hard_findings.append(f"ERROR_RATE_BREACH: {app.error_rate_pct}% > {self.policy.max_error_rate_pct}%")
            if app.coherence_score < self.policy.min_coherence_score:
                hard_findings.append(f"COHERENCE_DRIFT: {app.coherence_score} < {self.policy.min_coherence_score}")

            if hard_findings:
                verdict = DeploymentVerdict.BLOCKED
                blocked += 1
                needs_hitl = False
                findings = tuple(hard_findings)
            elif app.confidence_score < self.policy.hitl_confidence_threshold and not (
                app.human_approved and app.reviewer_id.strip()
            ):
                verdict = DeploymentVerdict.ESCALATE_HUMAN
                escalated += 1
                needs_hitl = True
                findings = (f"HITL_REVIEW_REQUIRED: confidence {app.confidence_score} < {self.policy.hitl_confidence_threshold}",)
            else:
                verdict = DeploymentVerdict.COHERENT
                coherent += 1
                needs_hitl = False
                findings = ()

            outcomes.append(AppEvaluationOutcome(app.app_id, verdict, findings, needs_hitl))

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        digest = hashlib.sha256(
            json.dumps([(o.app_id, o.verdict.value, o.findings) for o in outcomes], sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        return PlatformMonitorReport(
            apps_in=len(apps),
            coherent_count=coherent,
            escalated_count=escalated,
            blocked_count=blocked,
            elapsed_ms=elapsed_ms,
            outcomes=tuple(outcomes),
            audit_digest=digest,
        )


def evaluate_ai_platform_suite() -> Dict[str, Any]:
    """Fixed 12-case evaluation comparing naive latency-only monitoring vs governed monitoring."""
    reg = SchemaRegistry()
    reg.register(AppSchemaVersion("street-qa", 1, (SchemaFieldSpec("query", "string"), SchemaFieldSpec("bbox", "array"))))
    monitor = AiApplicationMonitor(registry=reg, policy=MonitoringPolicy())
    good_fields = {"query": "string", "bbox": "array"}
    cases: List[Tuple[DeployedAppTelemetry, DeploymentVerdict]] = [
        (DeployedAppTelemetry("a1", "street-qa", 1, good_fields, 0.94, 0.91, 110.0, 0.2, True), DeploymentVerdict.COHERENT),
        (DeployedAppTelemetry("a2", "street-qa", 1, good_fields, 0.89, 0.84, 210.0, 0.5, True), DeploymentVerdict.COHERENT),
        (DeployedAppTelemetry("a3", "street-qa", 1, {**good_fields, "extra": "string"}, 0.91, 0.88, 190.0, 0.3, True), DeploymentVerdict.COHERENT),
        (DeployedAppTelemetry("a4", "street-qa", 1, good_fields, 0.86, 0.65, 180.0, 0.4, True, human_approved=True, reviewer_id="fde-1"), DeploymentVerdict.COHERENT),
        (DeployedAppTelemetry("a5", "street-qa", 1, good_fields, 0.88, 0.64, 150.0, 0.3, True), DeploymentVerdict.ESCALATE_HUMAN),
        (DeployedAppTelemetry("a6", "street-qa", 1, good_fields, 0.83, 0.55, 220.0, 0.6, True), DeploymentVerdict.ESCALATE_HUMAN),
        (DeployedAppTelemetry("a7", "street-qa", 1, {"query": "string"}, 0.90, 0.90, 120.0, 0.1, True), DeploymentVerdict.BLOCKED),
        (DeployedAppTelemetry("a8", "street-qa", 1, {"query": "string", "bbox": "int"}, 0.90, 0.90, 120.0, 0.1, True), DeploymentVerdict.BLOCKED),
        (DeployedAppTelemetry("a9", "unknown-schema", 1, good_fields, 0.90, 0.90, 120.0, 0.1, True), DeploymentVerdict.BLOCKED),
        (DeployedAppTelemetry("a10", "street-qa", 1, good_fields, 0.90, 0.90, 120.0, 0.1, False), DeploymentVerdict.BLOCKED),
        (DeployedAppTelemetry("a11", "street-qa", 1, good_fields, 0.90, 0.90, 120.0, 0.1, True, {"API_KEY": "sk-raw-12345678"}), DeploymentVerdict.BLOCKED),
        (DeployedAppTelemetry("a12", "street-qa", 1, good_fields, 0.70, 0.88, 120.0, 0.1, True), DeploymentVerdict.BLOCKED),
    ]
    report = monitor.evaluate_batch([app for app, _ in cases])
    # Naive baseline checks only latency & error rate without schema registry, security, coherence, or HITL.
    baseline_correct = sum(
        1 for (app, exp) in cases
        if (DeploymentVerdict.COHERENT if (app.p95_latency_ms <= 400.0 and app.error_rate_pct <= 1.5) else DeploymentVerdict.BLOCKED) == exp
    )
    governed_correct = sum(1 for (__, exp), out in zip(cases, report.outcomes) if out.verdict == exp)
    return {
        "total_cases": len(cases),
        "baseline_correct": baseline_correct,
        "governed_correct": governed_correct,
        "baseline_accuracy": round(baseline_correct / len(cases), 4),
        "governed_accuracy": round(governed_correct / len(cases), 4),
        "apps_conserved": report.apps_in == (report.coherent_count + report.escalated_count + report.blocked_count),
        "elapsed_ms": report.elapsed_ms,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Evaluate AI platform monitoring and schema registry suite")
    p.add_argument("--eval", action="store_true")
    if p.parse_args().eval:
        print(json.dumps(evaluate_ai_platform_suite(), indent=2))
        raise SystemExit(0)
    raise SystemExit(2)
