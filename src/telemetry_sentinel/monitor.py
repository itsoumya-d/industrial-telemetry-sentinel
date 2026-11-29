"""Pipeline reliability monitoring, SLA drift tracking, and automated troubleshooting diagnostics."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Dict, List, Optional

from telemetry_sentinel.pipeline import QualityManifest


class HealthStatus(str, Enum):
    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    CRITICAL = "CRITICAL"


@dataclass
class StageProfile:
    """Execution metrics for an individual pipeline execution stage."""
    stage_name: str
    duration_seconds: float
    records_in: int
    records_out: int
    error_count: int = 0

    def __post_init__(self) -> None:
        if self.duration_seconds < 0:
            raise ValueError(f"Stage duration must be non-negative, got {self.duration_seconds}")
        if self.records_in < 0 or self.records_out < 0 or self.error_count < 0:
            raise ValueError("Record counts and error counts must be non-negative")


@dataclass
class DiagnosticInsight:
    """Diagnostic finding and troubleshooting remediation."""
    category: str  # FRESHNESS_SLA | COMPLETENESS | THROUGHPUT | STAGE_FAILURE
    severity: str  # INFO | WARNING | CRITICAL
    message: str
    remediation: str


@dataclass
class PipelineRunReport:
    """Consolidated health, performance, and diagnostic report for a pipeline run."""
    run_id: str
    status: HealthStatus
    health_score: float  # 0.0 to 100.0
    duration_seconds: float
    throughput_rps: float
    manifest: QualityManifest
    diagnostics: List[DiagnosticInsight] = field(default_factory=list)
    stages: List[StageProfile] = field(default_factory=list)
    evaluated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class PipelineReliabilityMonitor:
    """Monitors telemetry pipelines, scores reliability, and diagnoses degradation causes."""

    def __init__(
        self,
        freshness_sla_seconds: float = 300.0,
        min_completeness_pct: float = 95.0,
        baseline_throughput_rps: float = 50.0,
    ) -> None:
        if freshness_sla_seconds <= 0:
            raise ValueError("freshness_sla_seconds must be positive")
        if not (0.0 <= min_completeness_pct <= 100.0):
            raise ValueError("min_completeness_pct must be between 0.0 and 100.0")
        if baseline_throughput_rps <= 0:
            raise ValueError("baseline_throughput_rps must be positive")

        self.freshness_sla_seconds = freshness_sla_seconds
        self.min_completeness_pct = min_completeness_pct
        self.baseline_throughput_rps = baseline_throughput_rps

    def diagnose(
        self, manifest: QualityManifest, duration_seconds: float, stages: Optional[List[StageProfile]] = None
    ) -> List[DiagnosticInsight]:
        """Performs root-cause checks and generates troubleshooting remediation recommendations."""
        insights: List[DiagnosticInsight] = []

        # 1. Freshness SLA checks
        if manifest.freshness_lag_seconds > self.freshness_sla_seconds * 2:
            insights.append(
                DiagnosticInsight(
                    category="FRESHNESS_SLA",
                    severity="CRITICAL",
                    message=f"Freshness lag ({manifest.freshness_lag_seconds:.1f}s) breached 2x SLA limit ({self.freshness_sla_seconds:.1f}s)",
                    remediation="Check upstream ingestion connectors and increase partition consumer parallelism.",
                )
            )
        elif manifest.freshness_lag_seconds > self.freshness_sla_seconds:
            insights.append(
                DiagnosticInsight(
                    category="FRESHNESS_SLA",
                    severity="WARNING",
                    message=f"Freshness lag ({manifest.freshness_lag_seconds:.1f}s) exceeded SLA threshold ({self.freshness_sla_seconds:.1f}s)",
                    remediation="Investigate batch scheduling queue delays or upstream network latency.",
                )
            )

        # 2. Data completeness and dead-letter queue (DLQ) checks
        if manifest.completeness_pct < 80.0:
            insights.append(
                DiagnosticInsight(
                    category="COMPLETENESS",
                    severity="CRITICAL",
                    message=f"Completeness dropped to {manifest.completeness_pct:.1f}% ({manifest.dlq_count} rejected DLQ records)",
                    remediation="Audit dead-letter payloads for sensor flatlines, firmware timestamp regressions, or calibration shifts.",
                )
            )
        elif manifest.completeness_pct < self.min_completeness_pct:
            insights.append(
                DiagnosticInsight(
                    category="COMPLETENESS",
                    severity="WARNING",
                    message=f"Completeness ({manifest.completeness_pct:.1f}%) below minimum target ({self.min_completeness_pct:.1f}%)",
                    remediation="Review rejected telemetry samples in dead-letter storage for schema or sensor drift.",
                )
            )

        # 3. Throughput and execution performance
        throughput = (manifest.total_processed / duration_seconds) if duration_seconds > 0 else 0.0
        if manifest.total_processed > 0 and throughput < (self.baseline_throughput_rps * 0.5):
            insights.append(
                DiagnosticInsight(
                    category="THROUGHPUT",
                    severity="WARNING",
                    message=f"Pipeline throughput ({throughput:.1f} rps) degraded below 50% baseline ({self.baseline_throughput_rps:.1f} rps)",
                    remediation="Profile transformation stages, database write contention, or partition staging I/O.",
                )
            )

        # 4. Stage-level error checks
        if stages:
            for st in stages:
                if st.error_count > 0:
                    insights.append(
                        DiagnosticInsight(
                            category="STAGE_FAILURE",
                            severity="CRITICAL" if st.records_out == 0 else "WARNING",
                            message=f"Stage '{st.stage_name}' logged {st.error_count} processing errors",
                            remediation=f"Inspect stage '{st.stage_name}' worker logs, database connection pools, or schema deserialization.",
                        )
                    )

        return insights

    def evaluate_run(
        self,
        run_id: str,
        manifest: QualityManifest,
        duration_seconds: float,
        stages: Optional[List[StageProfile]] = None,
    ) -> PipelineRunReport:
        """Evaluates pipeline run health score (0-100), operational status, and diagnostics."""
        if not run_id or not run_id.strip():
            raise ValueError("run_id cannot be empty")
        if duration_seconds < 0:
            raise ValueError(f"duration_seconds must be non-negative, got {duration_seconds}")

        diagnostics = self.diagnose(manifest, duration_seconds, stages)

        # Compute composite health score (0.0 to 100.0)
        # Weighting: 50% completeness, 30% SLA timeliness, 20% stage stability
        completeness_contrib = (manifest.completeness_pct / 100.0) * 50.0

        if manifest.freshness_lag_seconds <= self.freshness_sla_seconds:
            freshness_contrib = 30.0
        else:
            overage_ratio = (manifest.freshness_lag_seconds - self.freshness_sla_seconds) / self.freshness_sla_seconds
            freshness_contrib = max(0.0, 30.0 * (1.0 - min(1.0, overage_ratio)))

        total_stage_errors = sum(s.error_count for s in stages) if stages else 0
        stage_contrib = max(0.0, 20.0 - (total_stage_errors * 5.0))

        score = max(0.0, min(100.0, completeness_contrib + freshness_contrib + stage_contrib))

        if score >= 85.0 and not any(d.severity == "CRITICAL" for d in diagnostics):
            status = HealthStatus.HEALTHY
        elif score >= 60.0 and not any(d.severity == "CRITICAL" for d in diagnostics):
            status = HealthStatus.DEGRADED
        else:
            status = HealthStatus.CRITICAL

        throughput_rps = (manifest.total_processed / duration_seconds) if duration_seconds > 0 else 0.0

        return PipelineRunReport(
            run_id=run_id.strip(),
            status=status,
            health_score=round(score, 2),
            duration_seconds=round(duration_seconds, 3),
            throughput_rps=round(throughput_rps, 2),
            manifest=manifest,
            diagnostics=diagnostics,
            stages=stages or [],
        )

    @staticmethod
    def aggregate_sla_compliance(reports: List[PipelineRunReport]) -> Dict[str, float]:
        """Calculates aggregate SLA adherence and average health metrics across multiple runs."""
        if not reports:
            return {"run_count": 0.0, "healthy_pct": 100.0, "avg_health_score": 100.0, "avg_throughput_rps": 0.0}

        total = len(reports)
        healthy_count = sum(1 for r in reports if r.status == HealthStatus.HEALTHY)
        avg_score = sum(r.health_score for r in reports) / total
        avg_throughput = sum(r.throughput_rps for r in reports) / total

        return {
            "run_count": float(total),
            "healthy_pct": round((healthy_count / total) * 100.0, 2),
            "avg_health_score": round(avg_score, 2),
            "avg_throughput_rps": round(avg_throughput, 2),
        }
