"""Building Gateway & OEM Device Telemetry Connector Module."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
import math
from typing import Any, Dict, List, Optional, Tuple

from telemetry_sentinel.models import TelemetrySample


class DeviceType(str, Enum):
    EV_CHARGER = "EV_CHARGER"
    BATTERY_STORAGE = "BATTERY_STORAGE"
    HVAC_THERMOSTAT = "HVAC_THERMOSTAT"
    BUILDING_GATEWAY = "BUILDING_GATEWAY"
    SOLAR_INVERTER = "SOLAR_INVERTER"


class ProtocolType(str, Enum):
    OEM_CLOUD_REST = "OEM_CLOUD_REST"
    GATEWAY_MODBUS_MQTT = "GATEWAY_MODBUS_MQTT"
    DIRECT_EDGE_SERIAL = "DIRECT_EDGE_SERIAL"


class GatewayConnectionState(str, Enum):
    CONNECTED = "CONNECTED"
    DEGRADED = "DEGRADED"
    OFFLINE = "OFFLINE"


@dataclass
class RawDeviceReading:
    gateway_id: str
    device_id: str
    device_type: DeviceType
    protocol: ProtocolType
    timestamp: datetime
    metrics: Dict[str, float | int]
    health_status: str = "ONLINE"


@dataclass
class IngestBatchResult:
    gateway_id: str
    accepted_samples: List[TelemetrySample]
    rejected_records: List[Dict[str, Any]]
    device_count: int
    connection_status: GatewayConnectionState
    batch_checksum: str
    error_message: Optional[str] = None


class BuildingGatewayConnector:
    """Connects and normalizes building gateway and OEM device telemetry payloads."""

    def __init__(self, max_batch_devices: int = 500):
        self.max_batch_devices = max_batch_devices

    def _parse_timestamp(self, ts_raw: Any) -> datetime:
        """Parses an ISO timestamp string or integer epoch into UTC datetime."""
        if isinstance(ts_raw, datetime):
            if ts_raw.tzinfo is None:
                return ts_raw.replace(tzinfo=timezone.utc)
            return ts_raw.astimezone(timezone.utc)
        if isinstance(ts_raw, (int, float)):
            # Epoch milliseconds or seconds
            epoch_sec = ts_raw / 1000.0 if ts_raw > 1e11 else float(ts_raw)
            return datetime.fromtimestamp(epoch_sec, tz=timezone.utc)
        if isinstance(ts_raw, str):
            clean_str = ts_raw.replace("Z", "+00:00")
            dt = datetime.fromisoformat(clean_str)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        raise ValueError(f"Unsupported timestamp format: {type(ts_raw)}")

    def normalize_device_reading(self, reading: RawDeviceReading) -> List[TelemetrySample]:
        """Normalizes a raw device reading into canonical TelemetrySample instances."""
        ts = self._parse_timestamp(reading.timestamp)
        samples: List[TelemetrySample] = []
        for metric_name, val in reading.metrics.items():
            if not isinstance(val, (int, float)) or math.isnan(val) or math.isinf(val):
                continue

            num_val = float(val)
            # Automatic unit normalizations
            if metric_name.endswith("_kw"):
                # Normalize kW to W
                norm_metric = metric_name[:-3] + "_w"
                num_val = num_val * 1000.0
            elif metric_name.endswith("_deg_f"):
                # Convert Fahrenheit to Celsius
                norm_metric = metric_name[:-6] + "_deg_c"
                num_val = (num_val - 32.0) * (5.0 / 9.0)
            elif metric_name in ("soc_pct", "battery_level_pct"):
                # Clamp percentage 0..100
                norm_metric = metric_name
                num_val = max(0.0, min(100.0, num_val))
            else:
                norm_metric = metric_name

            tag_id = f"{reading.gateway_id}.{reading.device_id}.{norm_metric}"
            samples.append(
                TelemetrySample(
                    tag_id=tag_id,
                    timestamp=ts,
                    value=round(num_val, 4),
                )
            )
        return samples

    def validate_payload(self, payload: Any) -> Tuple[bool, List[str]]:
        """Validates payload structure, checking required keys and limits."""
        errors: List[str] = []
        if not isinstance(payload, dict):
            return False, ["Payload must be a dictionary"]

        if not payload.get("gateway_id") or not isinstance(payload.get("gateway_id"), str):
            errors.append("Missing or invalid 'gateway_id'")

        readings = payload.get("readings")
        if readings is not None and not isinstance(readings, list):
            errors.append("'readings' must be a list of device records")
        elif isinstance(readings, list) and len(readings) > self.max_batch_devices:
            errors.append(f"Batch device count {len(readings)} exceeds max limit {self.max_batch_devices}")

        return len(errors) == 0, errors

    def ingest_batch(self, payload: Dict[str, Any]) -> IngestBatchResult:
        """Ingests a gateway telemetry batch, extracting and validating samples."""
        valid, errors = self.validate_payload(payload)
        if not valid:
            gw_id = payload.get("gateway_id", "unknown") if isinstance(payload, dict) else "unknown"
            return IngestBatchResult(
                gateway_id=gw_id,
                accepted_samples=[],
                rejected_records=[{"error": err} for err in errors],
                device_count=0,
                connection_status=GatewayConnectionState.DEGRADED,
                batch_checksum="",
                error_message="; ".join(errors),
            )

        gateway_id = payload["gateway_id"]
        gateway_status_raw = str(payload.get("status", "ONLINE")).upper()
        if gateway_status_raw in ("OFFLINE", "UNREACHABLE", "TIMEOUT"):
            return IngestBatchResult(
                gateway_id=gateway_id,
                accepted_samples=[],
                rejected_records=[],
                device_count=0,
                connection_status=GatewayConnectionState.OFFLINE,
                batch_checksum="",
                error_message=f"Gateway {gateway_id} connection status is {gateway_status_raw}",
            )

        raw_readings = payload.get("readings", [])
        accepted_samples: List[TelemetrySample] = []
        rejected_records: List[Dict[str, Any]] = []
        seen_devices = set()

        for idx, item in enumerate(raw_readings):
            if not isinstance(item, dict):
                rejected_records.append({"index": idx, "reason": "Reading must be a dictionary", "record": item})
                continue

            device_id = item.get("device_id")
            if not device_id or not isinstance(device_id, str):
                rejected_records.append({"index": idx, "reason": "Missing device_id", "record": item})
                continue

            seen_devices.add(device_id)

            # Device type & protocol resolution
            dev_type_str = str(item.get("device_type", "BUILDING_GATEWAY")).upper()
            try:
                device_type = DeviceType(dev_type_str)
            except ValueError:
                device_type = DeviceType.BUILDING_GATEWAY

            proto_str = str(item.get("protocol", "GATEWAY_MODBUS_MQTT")).upper()
            try:
                protocol = ProtocolType(proto_str)
            except ValueError:
                protocol = ProtocolType.GATEWAY_MODBUS_MQTT

            # Timestamp parsing
            try:
                ts = self._parse_timestamp(item.get("timestamp", datetime.now(timezone.utc)))
            except Exception as e:
                rejected_records.append({"device_id": device_id, "reason": f"Invalid timestamp: {e}", "record": item})
                continue

            # Metrics dictionary
            metrics = item.get("metrics")
            if not isinstance(metrics, dict) or not metrics:
                rejected_records.append({"device_id": device_id, "reason": "Missing or empty metrics dictionary", "record": item})
                continue

            raw_reading = RawDeviceReading(
                gateway_id=gateway_id,
                device_id=device_id,
                device_type=device_type,
                protocol=protocol,
                timestamp=ts,
                metrics=metrics,
                health_status=str(item.get("health_status", "ONLINE")),
            )

            device_samples = self.normalize_device_reading(raw_reading)
            if not device_samples:
                rejected_records.append({"device_id": device_id, "reason": "No valid numeric metrics extracted", "record": item})
            else:
                accepted_samples.extend(device_samples)

        # Compute deterministic checksum over accepted samples
        hasher = hashlib.sha256()
        hasher.update(gateway_id.encode("utf-8"))
        for s in accepted_samples:
            hasher.update(f"{s.tag_id}:{s.timestamp.isoformat()}:{s.value}".encode("utf-8"))
        batch_checksum = hasher.hexdigest()

        conn_status = GatewayConnectionState.CONNECTED
        if len(rejected_records) > 0 and len(accepted_samples) > 0:
            conn_status = GatewayConnectionState.DEGRADED
        elif len(rejected_records) > 0 and len(accepted_samples) == 0:
            conn_status = GatewayConnectionState.DEGRADED

        return IngestBatchResult(
            gateway_id=gateway_id,
            accepted_samples=accepted_samples,
            rejected_records=rejected_records,
            device_count=len(seen_devices),
            connection_status=conn_status,
            batch_checksum=batch_checksum,
        )
