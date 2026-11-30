"""OT telemetry validation, alarm suppression, and OEE analytics package."""

from telemetry_sentinel.connector import (
    BuildingGatewayConnector,
    DeviceType,
    GatewayConnectionState,
    IngestBatchResult,
    ProtocolType,
    RawDeviceReading,
)
from telemetry_sentinel.engine import AlarmSentinel, DataQualityValidator, compute_oee
from telemetry_sentinel.models import AlarmEvent, AlarmSeverity, QualityFlag, TagSpec, TelemetrySample
from telemetry_sentinel.monitor import (
    DiagnosticInsight,
    HealthStatus,
    PipelineReliabilityMonitor,
    PipelineRunReport,
    StageProfile,
)
from telemetry_sentinel.pipeline import (
    DeadLetterRecord,
    QualityManifest,
    ResilientPipelineExecutor,
    StagedPartitionBatch,
    TelemetryBatchPipeline,
)

__all__ = [
    "AlarmEvent",
    "AlarmSeverity",
    "AlarmSentinel",
    "BuildingGatewayConnector",
    "DataQualityValidator",
    "DeadLetterRecord",
    "DeviceType",
    "DiagnosticInsight",
    "GatewayConnectionState",
    "HealthStatus",
    "IngestBatchResult",
    "PipelineReliabilityMonitor",
    "PipelineRunReport",
    "ProtocolType",
    "QualityFlag",
    "QualityManifest",
    "RawDeviceReading",
    "ResilientPipelineExecutor",
    "StageProfile",
    "StagedPartitionBatch",
    "TagSpec",
    "TelemetryBatchPipeline",
    "TelemetrySample",
    "compute_oee",
]
