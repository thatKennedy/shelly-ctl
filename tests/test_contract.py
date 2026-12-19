"""Unit tests for `contract.yaml` (schema_version 1) validation and atomic persistence."""

from __future__ import annotations

from pathlib import Path

import pytest

from shelly_ctl.contract import (
    CONTRACT_SCHEMA_VERSION,
    BridgeBehaviorConfig,
    BridgeContract,
    ContractValidationError,
    DeviceEntry,
    MqttContractConfig,
    contract_to_dict,
    load_contract,
    load_contract_schema,
    normalize_mac,
    parse_contract,
    save_contract,
    with_device_added,
    with_device_removed,
)


def test_contract_schema_resource_loads() -> None:
    schema = load_contract_schema()
    assert schema["properties"]["schema_version"]["const"] == CONTRACT_SCHEMA_VERSION
    assert schema["properties"]["mqtt"]["properties"]["retain"]["default"] is False


def test_normalize_mac_accepts_colons_and_dashes() -> None:
    assert normalize_mac("aa:bb:cc:dd:ee:01") == "AA:BB:CC:DD:EE:01"
    assert normalize_mac("aa-bb-cc-dd-ee-01") == "AA:BB:CC:DD:EE:01"
    with pytest.raises(ValueError, match="Invalid BLE MAC"):
        normalize_mac("11111111-2222-3333-4444-555555555501")
    with pytest.raises(ValueError, match="Invalid BLE MAC"):
        normalize_mac("GG:00:11:22:33:44")


def test_contract_round_trip_atomic_save_and_lookup(tmp_path: Path) -> None:
    contract = BridgeContract(
        mqtt=MqttContractConfig(topic_prefix="home/sensors", qos=1, retain=False),
        bridge=BridgeBehaviorConfig(deduplicate_packet_id=True, publish_unregistered_seen=False),
        devices=(
            DeviceEntry(
                alias="desk-ht",
                model="SBHT-103C",
                ble_mac="AA:BB:CC:DD:EE:01",
                tags={"location": "desk", "role": "ambient"},
            ),
            DeviceEntry(
                alias="chest-freezer",
                model="BLU-HT-ZB",
                ble_mac="AA:BB:CC:DD:EE:FF",
                tags={"location": "basement", "role": "freezer"},
            ),
        ),
    )

    path = tmp_path / "nested" / "contract.yaml"
    saved = save_contract(contract, path)
    assert saved == path
    assert path.is_file()
    # Ensure no lingering temp files after atomic replace
    assert list(path.parent.iterdir()) == [path]

    reloaded = load_contract(path)
    assert reloaded == contract
    assert reloaded.state_topic_for("desk-ht") == "home/sensors/desk-ht/state"
    assert reloaded.bridge_status_topic() == "home/sensors/bridge/status"
    assert reloaded.bridge_seen_topic() == "home/sensors/bridge/seen"
    assert reloaded.device_by_mac("aa-bb-cc-dd-ee-01") == contract.devices[0]
    assert reloaded.device_by_alias("chest-freezer") == contract.devices[1]
    assert reloaded.device_by_mac("invalid") is None


def test_parse_contract_rejects_invalid_fields() -> None:
    # Wrong schema version, unknown key, MQTT wildcard in prefix, non-string tag, reserved alias
    bad_raw = {
        "schema_version": 2,
        "extra_root": True,
        "mqtt": {
            "topic_prefix": "/home/+/sensors/",
            "state_topic_template": "{prefix}/static",
            "qos": 3,
            "retain": "no",
        },
        "bridge": {
            "deduplicate_packet_id": "yes",
        },
        "devices": [
            {
                "alias": "bridge",
                "model": "SBHT-103C",
                "ble_mac": "not-a-mac",
                "tags": {"floor": 2},
            }
        ],
    }
    with pytest.raises(ContractValidationError) as exc_info:
        parse_contract(bad_raw)

    joined = "\n".join(exc_info.value.errors)
    assert "Unknown top-level key(s): extra_root" in joined
    assert "schema_version must be 1" in joined
    assert "topic_prefix" in joined
    assert "state_topic_template must contain '{alias}'" in joined
    assert "mqtt.qos must be 0, 1, or 2" in joined
    assert "mqtt.retain must be a boolean" in joined
    assert "bridge.deduplicate_packet_id must be a boolean" in joined
    assert "alias 'bridge' is reserved" in joined
    assert "Invalid BLE MAC" in joined
    assert "tags.floor must be a string" in joined


def test_parse_contract_rejects_duplicate_alias_and_mac() -> None:
    raw = {
        "schema_version": 1,
        "devices": [
            {"alias": "desk-ht", "model": "SBHT-103C", "ble_mac": "aa:bb:cc:dd:ee:01"},
            {"alias": "desk-ht", "model": "SBHT-103C", "ble_mac": "AA:BB:CC:DD:EE:01"},
        ],
    }
    with pytest.raises(ContractValidationError) as exc_info:
        parse_contract(raw)
    joined = "\n".join(exc_info.value.errors)
    assert "Duplicate device alias 'desk-ht'" in joined
    assert "Duplicate device ble_mac 'AA:BB:CC:DD:EE:01'" in joined


def test_with_device_added_and_removed() -> None:
    base = BridgeContract()
    d1 = DeviceEntry(alias="desk-ht", model="SBHT-103C", ble_mac="AA:BB:CC:DD:EE:01")
    c1 = with_device_added(base, d1)
    assert len(c1.devices) == 1
    assert contract_to_dict(c1)["devices"][0]["ble_mac"] == "AA:BB:CC:DD:EE:01"

    # Adding duplicate alias fails unless replace=True
    with pytest.raises(ContractValidationError, match="Duplicate device alias"):
        with_device_added(c1, d1)

    d1_updated = DeviceEntry(
        alias="desk-ht",
        model="SBHT-103C",
        ble_mac="AA:BB:CC:DD:EE:01",
        tags={"location": "desk"},
    )
    c2 = with_device_added(c1, d1_updated, replace=True)
    assert c2.devices == (d1_updated,)

    c3 = with_device_removed(c2, "desk-ht")
    assert c3.devices == ()

    with pytest.raises(KeyError, match="not found"):
        with_device_removed(c3, "missing")
