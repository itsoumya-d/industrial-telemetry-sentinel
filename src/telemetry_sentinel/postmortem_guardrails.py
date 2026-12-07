"""Post-mortem incident guardrail compiler and synthetic check evaluator."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
import hashlib
import json
import math
import time
from typing import Any, Callable, Dict, List, Optional


class RootCauseCategory(str, Enum):
    LATENCY_SLO_BREACH = "LATENCY_SLO_BREACH"
    FINOPS_BUDGET_OVERRUN = "FINOPS_BUDGET_OVERRUN"
    IAM_OVERPRIVILEGE = "IAM_OVERPRIVILEGE"
    SECRET_EXPOSURE = "SECRET_EXPOSURE"
    SYNTHETIC_CHECK_FAILURE = "SYNTHETIC_CHECK_FAILURE"


class GuardrailProbeError(RuntimeError):
    """Raised when a synthetic probe dependency fails or returns malformed data."""


def _check_finite_num(value: Any, name: str, minimum: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{name} must be a non-bool finite number")
    num = float(value)
    if num < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {num}")
    return num


@dataclass(frozen=True)
class GuardrailPolicy:
    max_p99_ms: float = 350.0
    max_error_rate_pct: float = 1.0
    forbidden_iam_roles: tuple[str, ...] = ("roles/owner", "roles/editor", "administratoraccess", "*")
    secret_ref_prefix: str = "sm://"

    def __post_init__(self) -> None:
        if isinstance(self.max_p99_ms, bool) or not math.isfinite(self.max_p99_ms) or self.max_p99_ms <= 0:
            raise ValueError("max_p99_ms must be a positive finite number")
        if _check_finite_num(self.max_error_rate_pct, "max_error_rate_pct", 0.0) > 100.0:
            raise ValueError("max_error_rate_pct must be between 0.0 and 100.0")


@dataclass(frozen=True)
class IncidentRecord:
    incident_id: str
    service_name: str
    root_cause: RootCauseCategory
    latency_p99_ms: float
    error_rate_pct: float
    token_budget_usd: float
    spent_usd: float
    iam_roles: List[str] = field(default_factory=list)
    env_vars: Dict[str, str] = field(default_factory=dict)
    probe_url: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.incident_id, str) or not self.incident_id.strip():
            raise ValueError("incident_id must be a non-empty string")
        if not isinstance(self.service_name, str) or not self.service_name.strip():
            raise ValueError("service_name must be a non-empty string")
        if not isinstance(self.root_cause, RootCauseCategory):
            raise ValueError("root_cause must be a valid RootCauseCategory")
        _check_finite_num(self.latency_p99_ms, "latency_p99_ms", 0.0)
        if _check_finite_num(self.error_rate_pct, "error_rate_pct", 0.0) > 100.0:
            raise ValueError("error_rate_pct must be between 0.0 and 100.0")
        _check_finite_num(self.token_budget_usd, "token_budget_usd", 0.0)
        _check_finite_num(self.spent_usd, "spent_usd", 0.0)


@dataclass(frozen=True)
class IncidentGuardrailOutcome:
    incident_id: str
    service_name: str
    passed: bool
    violations: List[str]


@dataclass(frozen=True)
class GuardrailBatchReport:
    incidents_in: int
    passed_count: int
    blocked_count: int
    elapsed_ms: float
    audit_digest: str
    outcomes: List[IncidentGuardrailOutcome]


class PostmortemGuardrailEngine:
    """Turns blameless post-mortem root causes into repeatable synthetic & guardrail checks."""

    def __init__(self, policy: Optional[GuardrailPolicy] = None) -> None:
        self.policy = policy or GuardrailPolicy()

    def evaluate_batch(
        self,
        incidents: List[IncidentRecord],
        probe_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
    ) -> GuardrailBatchReport:
        if not isinstance(incidents, list) or not incidents:
            raise ValueError("evaluate_batch requires a non-empty incidents list")

        t0 = time.perf_counter()
        outcomes: List[IncidentGuardrailOutcome] = []
        passed_count = 0
        blocked_count = 0
        sensitive_tokens = ("KEY", "SECRET", "TOKEN", "PASSWORD")

        for inc in incidents:
            violations: List[str] = []
            if inc.latency_p99_ms > self.policy.max_p99_ms:
                violations.append(f"LATENCY_SLO: p99 {inc.latency_p99_ms}ms > {self.policy.max_p99_ms}ms")
            if inc.error_rate_pct > self.policy.max_error_rate_pct:
                violations.append(f"ERROR_BUDGET: error {inc.error_rate_pct}% > {self.policy.max_error_rate_pct}%")
            if inc.spent_usd > inc.token_budget_usd:
                violations.append(f"FINOPS_BUDGET: spend ${inc.spent_usd:.2f} > budget ${inc.token_budget_usd:.2f}")
            for role in inc.iam_roles:
                norm_role = role.strip().lower()
                if norm_role in self.policy.forbidden_iam_roles or norm_role.endswith("*"):
                    violations.append(f"IAM_LEAST_PRIVILEGE: forbidden role '{role}'")
            for env_key, env_val in inc.env_vars.items():
                if any(tok in env_key.upper() for tok in sensitive_tokens) and not str(env_val).startswith(self.policy.secret_ref_prefix):
                    violations.append(f"SECRET_HYGIENE: '{env_key}' must reference '{self.policy.secret_ref_prefix}'")
            if inc.probe_url is not None:
                if probe_fn is None:
                    raise GuardrailProbeError(f"Synthetic probe required for {inc.probe_url}")
                try:
                    probe_res = probe_fn(inc.probe_url)
                except Exception as exc:
                    raise GuardrailProbeError(f"Synthetic probe failed for {inc.service_name}: {exc}") from exc
                if not isinstance(probe_res, dict) or "ok" not in probe_res:
                    raise GuardrailProbeError(f"Malformed synthetic probe response for {inc.probe_url}")
                if not bool(probe_res["ok"]):
                    violations.append(f"SYNTHETIC_PROBE: ok=False for {inc.probe_url}")

            ok = len(violations) == 0
            passed_count += 1 if ok else 0
            blocked_count += 0 if ok else 1
            outcomes.append(IncidentGuardrailOutcome(inc.incident_id, inc.service_name, ok, violations))

        digest = hashlib.sha256(json.dumps([asdict(o) for o in outcomes], sort_keys=True).encode("utf-8")).hexdigest()
        return GuardrailBatchReport(
            incidents_in=len(incidents),
            passed_count=passed_count,
            blocked_count=blocked_count,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            audit_digest=digest,
            outcomes=outcomes,
        )


def main() -> int:
    sample = [
        IncidentRecord(
            incident_id="INC-DEFAULT-1",
            service_name="catalog-api",
            root_cause=RootCauseCategory.LATENCY_SLO_BREACH,
            latency_p99_ms=145.0,
            error_rate_pct=0.1,
            token_budget_usd=40.0,
            spent_usd=18.0,
            iam_roles=["roles/run.invoker"],
            env_vars={"API_KEY": "sm://projects/prod/secrets/catalog-key"},
            probe_url="https://catalog.internal/readyz",
        )
    ]
    report = PostmortemGuardrailEngine().evaluate_batch(sample, probe_fn=lambda url: {"ok": True, "url": url})
    print(json.dumps(asdict(report), indent=2, sort_keys=True))
    return 0 if report.blocked_count == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
