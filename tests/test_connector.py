"""Tests for Building Gateway & OEM Device Telemetry Connector Module."""
from datetime import datetime, timezone
import pytest

from telemetry_sentinel.connector import (
    BuildingGatewayConnector,
    DeviceType,
    GatewayConnectionState,
    ProtocolType,
    RawDeviceReading,
)


@pytest.fixture
def connector():
    return BuildingGatewayConnector(max_batch_devices=500)


# 1. The Normal Case
def test_normal_case_multi_device_gateway_batch_ingestion(connector):
    payload = {
        "gateway_id": "bldg-gw-01",
        "status": "ONLINE",
        "readings": [
            {
                "device_id": "ev-charger-101",
                "device_type": "EV_CHARGER",
                "protocol": "OEM_CLOUD_REST",
                "timestamp": "2026-11-30T10:00:00Z",
                "metrics": {
                    "charging_power_kw": 22.5,
                    "active_current_a": 32.0,
                    "voltage_v": 230.0,
                },
            },
            {
                "device_id": "battery-pack-02",
                "device_type": "BATTERY_STORAGE",
                "protocol": "GATEWAY_MODBUS_MQTT",
                "timestamp": "2026-11-30T10:00:00Z",
                "metrics": {
                    "soc_pct": 85.5,
                    "internal_temp_deg_f": 77.0,  # 77 deg F = 25.0 deg C
                },
            },
        ],
    }

    result = connector.ingest_batch(payload)

    assert result.connection_status == GatewayConnectionState.CONNECTED
    assert result.device_count == 2
    assert len(result.rejected_records) == 0
    assert len(result.accepted_samples) == 5

    # Verify unit conversions
    sample_power = next(s for s in result.accepted_samples if "charging_power_w" in s.tag_id)
    assert sample_power.tag_id == "bldg-gw-01.ev-charger-101.charging_power_w"
    assert sample_power.value == 22500.0

    sample_temp = next(s for s in result.accepted_samples if "internal_temp_deg_c" in s.tag_id)
    assert sample_temp.tag_id == "bldg-gw-01.battery-pack-02.internal_temp_deg_c"
    assert sample_temp.value == pytest.approx(25.0, abs=0.01)

    assert len(result.batch_checksum) == 64


# 2. Empty Input
def test_empty_input_handling(connector):
    # Empty dictionary with gateway_id only
    result_empty_readings = connector.ingest_batch({"gateway_id": "gw-empty", "readings": []})
    assert result_empty_readings.gateway_id == "gw-empty"
    assert len(result_empty_readings.accepted_samples) == 0
    assert len(result_empty_readings.rejected_records) == 0
    assert result_empty_readings.device_count == 0
    assert result_empty_readings.connection_status == GatewayConnectionState.CONNECTED


# 3. Malformed Input
def test_malformed_input_isolation(connector):
    # Non-dictionary payload
    res_nondict = connector.ingest_batch("malformed-string-payload")  # type: ignore
    assert res_nondict.connection_status == GatewayConnectionState.DEGRADED
    assert "must be a dictionary" in res_nondict.error_message

    # Missing device_id or unparseable timestamps
    payload = {
        "gateway_id": "gw-err-01",
        "readings": [
            {"device_id": None, "metrics": {"power": 10}},
            {"device_id": "dev-bad-ts", "timestamp": "not-a-timestamp", "metrics": {"voltage": 120}},
            {"device_id": "dev-empty-metrics", "metrics": {}},
        ],
    }

    res_err = connector.ingest_batch(payload)
    assert res_err.connection_status == GatewayConnectionState.DEGRADED
    assert len(res_err.accepted_samples) == 0
    assert len(res_err.rejected_records) == 3


# 4. Boundary Value
def test_boundary_device_capacity_and_timestamp_limits(connector):
    # Capacity limit boundary: exactly 500 allowed, 501 rejected
    limit = 500
    readings_limit = [
        {
            "device_id": f"dev-{i}",
            "timestamp": "2026-11-30T10:00:00Z",
            "metrics": {"metric_val": i},
        }
        for i in range(limit)
    ]
    res_at_limit = connector.ingest_batch({"gateway_id": "gw-cap", "readings": readings_limit})
    assert res_at_limit.connection_status == GatewayConnectionState.CONNECTED
    assert res_at_limit.device_count == 500

    readings_over = readings_limit + [{"device_id": "dev-501", "metrics": {"val": 1}}]
    res_over = connector.ingest_batch({"gateway_id": "gw-cap", "readings": readings_over})
    assert res_over.connection_status == GatewayConnectionState.DEGRADED
    assert "exceeds max limit" in res_over.error_message

    # Epoch integer timestamp boundary
    reading_epoch = {
        "device_id": "dev-epoch",
        "timestamp": 1764496800,  # Valid epoch second
        "metrics": {"kw": 5.0},
    }
    res_epoch = connector.ingest_batch({"gateway_id": "gw-ts", "readings": [reading_epoch]})
    assert len(res_epoch.accepted_samples) == 1
    assert res_epoch.accepted_samples[0].timestamp.tzinfo == timezone.utc


# 5. Dependent Failure: Gateway Communication Fault / Timeout
def test_dependent_failure_gateway_offline(connector):
    payload_offline = {
        "gateway_id": "gw-offline-01",
        "status": "OFFLINE",
        "readings": [{"device_id": "dev-1", "metrics": {"power": 50}}],
    }

    result = connector.ingest_batch(payload_offline)
    assert result.connection_status == GatewayConnectionState.OFFLINE
    assert len(result.accepted_samples) == 0
    assert "connection status is OFFLINE" in result.error_message


# 6. Invariant Property: Deterministic Tag ID, Finite Values, and UTC Normalization
def test_invariant_property_deterministic_normalization(connector):
    sample_device = RawDeviceReading(
        gateway_id="gw-inv",
        device_id="hvac-unit-3",
        device_type=DeviceType.HVAC_THERMOSTAT,
        protocol=ProtocolType.DIRECT_EDGE_SERIAL,
        timestamp=datetime.now(),  # naive datetime
        metrics={"supply_air_temp_deg_f": 68.0, "return_air_temp_deg_f": 72.5, "fan_power_kw": 1.2},
    )

    for _ in range(100):
        samples = connector.normalize_device_reading(sample_device)
        assert len(samples) == 3
        for s in samples:
            # Must strictly match format {gw}.{dev}.{metric}
            parts = s.tag_id.split(".")
            assert len(parts) == 3
            assert parts[0] == "gw-inv"
            assert parts[1] == "hvac-unit-3"
            # Numerical value must be finite float
            assert isinstance(s.value, float)
            assert not (s.value != s.value)  # not NaN
            # Timestamp must be timezone-aware
            assert s.timestamp.tzinfo is not None
