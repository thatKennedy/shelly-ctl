"""Unit tests for the headless BLE-to-MQTT bridge daemon (zero live BLE/broker)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timezone
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData, BaseBleakScanner
import pytest

from shelly_ctl.bridge import (
    BridgeRuntime,
    MqttConnectionConfig,
    PacketDeduplicator,
    PahoMqttPublisher,
    build_telemetry_payload,
    format_rfc3339_utc,
)
from shelly_ctl.contract import (
    BridgeBehaviorConfig,
    BridgeContract,
    DeviceEntry,
    MqttContractConfig,
    save_contract,
)
from shelly_ctl.scanner import BTHOME_SERVICE_UUID, BTHomeReading


def _bthome_payload(
    *,
    packet_id: int = 10,
    battery: int = 100,
    temp_centi: int = -1840,
    humidity_centi: int = 4200,
    illuminance_centi: int | None = None,
) -> bytes:
    out = (
        bytes([0x40, 0x00, packet_id & 0xFF, 0x01, battery & 0xFF])
        + bytes([0x02]) + temp_centi.to_bytes(2, "little", signed=True)
        + bytes([0x03]) + humidity_centi.to_bytes(2, "little", signed=False)
    )
    if illuminance_centi is not None:
        out += bytes([0x05]) + illuminance_centi.to_bytes(3, "little", signed=False)
    return out


def _shelly_mfg(mac_colon: str, *, ble_mode: bool = False) -> dict[int, bytes]:
    mac_le = bytes(int(part, 16) for part in mac_colon.split(":"))[::-1]
    flags = bytes([0x11, 0x00]) if ble_mode else bytes([0x01, 0x00])
    return {0x0BA9: bytes([0x01]) + flags + bytes([0x0B, 0x0C, 0x00, 0x0A]) + mac_le}


def _make_adv(
    uuid: str,
    name: str,
    *,
    rssi: int = -68,
    service_data: dict[str, bytes] | None = None,
    manufacturer_data: dict[int, bytes] | None = None,
) -> tuple[BLEDevice, AdvertisementData]:
    dev = BLEDevice(uuid, name, None)
    adv = AdvertisementData(
        local_name=name,
        manufacturer_data=manufacturer_data or {},
        service_data=service_data or {},
        service_uuids=list((service_data or {}).keys()),
        tx_power=None,
        rssi=rssi,
        platform_data=(),
    )
    return dev, adv


class FakeMqttTransport:
    """In-memory MqttTransport for deterministic BridgeRuntime tests."""

    def __init__(self, *, connected: bool = True) -> None:
        self._connected = connected
        self._last_error: str | None = None
        self.published: list[tuple[str, str, int, bool]] = []
        self.status_topics: list[str] = []
        self.connect_calls = 0
        self.disconnect_calls = 0

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def connect(self) -> None:
        self.connect_calls += 1

    def publish(self, topic: str, payload: str, *, qos: int = 1, retain: bool = False) -> bool:
        if not self._connected:
            return False
        self.published.append((topic, payload, qos, retain))
        return True

    def update_status_topic(self, status_topic: str) -> None:
        self.status_topics.append(status_topic)

    def disconnect(self) -> None:
        self.disconnect_calls += 1
        self._connected = False


def test_build_telemetry_payload_omits_null_numerics_and_formats_rfc3339() -> None:
    entry = DeviceEntry(
        alias="chest-freezer",
        model="SBHT-203C",
        ble_mac="AA:BB:CC:DD:EE:02",
        tags={"location": "basement", "role": "freezer"},
    )
    reading = BTHomeReading(
        uuid="11111111-2222-3333-4444-555555555502",
        name="SBHT-203C",
        rssi=-72,
        timestamp=100.0,
        seen_at=datetime(2026, 12, 19, 20, 15, 2, 123456, tzinfo=timezone.utc),
        temperature=-18.4,
        humidity=35.0,
        illuminance=None,  # Non-display SBHT-203C has no lux sensor
        battery=100,
        packet_id=23,
        ble_mac="AA:BB:CC:DD:EE:02",
    )

    payload = build_telemetry_payload(entry, reading)
    assert payload == {
        "schema_version": 1,
        "alias": "chest-freezer",
        "model": "SBHT-203C",
        "ble_mac": "AA:BB:CC:DD:EE:02",
        "tags": {"location": "basement", "role": "freezer"},
        "temperature_c": -18.4,
        "humidity_pct": 35.0,
        "battery_pct": 100,
        "rssi_dbm": -72,
        "packet_id": 23,
        "seen_at_utc": "2026-12-19T20:15:02Z",
    }
    assert "illuminance_lx" not in payload
    assert isinstance(payload["temperature_c"], float)
    assert isinstance(payload["humidity_pct"], float)
    assert isinstance(payload["battery_pct"], int)
    assert format_rfc3339_utc(reading.seen_at) == "2026-12-19T20:15:02Z"


def test_packet_deduplicator_handles_bursts_wraparound_and_ttl_expiry() -> None:
    dedup = PacketDeduplicator(ttl_seconds=120.0)
    mac = "AA:BB:CC:DD:EE:02"

    # Initial packet passes; repeated burst with same packet_id within 120s is suppressed
    assert dedup.is_duplicate(mac, 255, now=10.0) is False
    assert dedup.is_duplicate(mac, 255, now=10.5) is True
    assert dedup.is_duplicate(mac, 255, now=129.9) is True

    # Wraparound 255 -> 0 MUST pass (== check, not <=)
    assert dedup.is_duplicate(mac, 0, now=70.0) is False
    assert dedup.is_duplicate(mac, 0, now=70.2) is True

    # Reboot / battery swap resetting packet_id back to 0 after >= 120s MUST pass
    assert dedup.is_duplicate(mac, 0, now=190.1) is False

    # Missing packet_id is never suppressed
    assert dedup.is_duplicate(mac, None, now=191.0) is False
    assert dedup.is_duplicate(mac, None, now=191.1) is False


def test_paho_publisher_sets_lwt_before_connect_and_republishes_online_on_reconnect() -> None:
    events: list[tuple[str, Any]] = []

    class FakePahoClient:
        def __init__(self, client_id: str = "") -> None:
            self.client_id = client_id
            self.on_connect: Any = None
            self.on_disconnect: Any = None
            self.on_connect_fail: Any = None

        def username_pw_set(self, username: str, password: str | None = None) -> None:
            events.append(("auth", (username, password)))

        def reconnect_delay_set(self, min_delay: int = 1, max_delay: int = 120) -> None:
            events.append(("reconnect_delay", (min_delay, max_delay)))

        def will_set(self, topic: str, payload: str, qos: int = 0, retain: bool = False) -> None:
            events.append(("will_set", (topic, payload, qos, retain)))

        def connect_async(self, host: str, port: int, keepalive: int = 60) -> None:
            events.append(("connect_async", (host, port, keepalive)))

        def loop_start(self) -> None:
            events.append(("loop_start", None))

        def loop_stop(self) -> None:
            events.append(("loop_stop", None))

        def publish(self, topic: str, payload: str, qos: int = 0, retain: bool = False) -> Any:
            events.append(("publish", (topic, payload, qos, retain)))
            return type("Info", (), {"rc": 0, "wait_for_publish": lambda self, timeout=None: None})()

        def disconnect(self) -> None:
            events.append(("disconnect", None))

    holder: dict[str, FakePahoClient] = {}

    def make_client(client_id: str = "") -> FakePahoClient:
        c = FakePahoClient(client_id=client_id)
        holder["client"] = c
        return c

    pub = PahoMqttPublisher(
        MqttConnectionConfig(host="192.0.2.10", port=1883, username="shelly_bridge", password="secret"),
        status_topic="home/sensors/bridge/status",
        client_factory=make_client,
    )
    pub.connect()

    # Verify LWT was registered BEFORE connect_async
    names = [e[0] for e in events]
    assert names.index("will_set") < names.index("connect_async")
    assert ("will_set", ("home/sensors/bridge/status", "offline", 1, True)) in events

    client = holder["client"]
    # Initial connect publishes retained "online"
    client.on_connect(client, None, None, 0, None)
    assert pub.connected is True
    assert pub.last_error is None
    assert ("publish", ("home/sensors/bridge/status", "online", 1, True)) in events

    # Simulate Mosquitto restart (unexpected disconnect -> reconnect)
    client.on_disconnect(client, None, None, 7, None)
    assert pub.connected is False
    assert pub.last_error is not None and "7" in pub.last_error

    client.on_connect(client, None, None, 0, None)
    assert pub.connected is True
    assert pub.last_error is None
    online_publishes = [
        e for e in events if e == ("publish", ("home/sensors/bridge/status", "online", 1, True))
    ]
    assert len(online_publishes) == 2

    # Clean shutdown publishes retained "offline" before disconnect
    pub.disconnect()
    assert ("publish", ("home/sensors/bridge/status", "offline", 1, True)) in events
    assert events[-1][0] == "loop_stop"


def test_paho_publisher_real_version2_client_instantiation() -> None:
    """Verify real paho-mqtt 2.x CallbackAPIVersion.VERSION2 wiring without connecting."""
    pub = PahoMqttPublisher(
        MqttConnectionConfig(host="127.0.0.1", port=1883),
        status_topic="shelly/blu/bridge/status",
    )
    assert pub.connected is False
    assert pub.last_error is None


def test_bridge_runtime_publishing_dedupe_split_scan_rsp_and_unregistered_isolation(
    tmp_path: Path,
) -> None:
    contract_path = tmp_path / "contract.yaml"
    contract = BridgeContract(
        mqtt=MqttContractConfig(topic_prefix="home/sensors", qos=1, retain=False),
        bridge=BridgeBehaviorConfig(deduplicate_packet_id=True, publish_unregistered_seen=True),
        devices=(
            DeviceEntry(
                alias="desk-ht",
                model="SBHT-103C",
                ble_mac="AA:BB:CC:DD:EE:01",
                tags={"location": "desk", "role": "ambient"},
            ),
            DeviceEntry(
                alias="chest-freezer",
                model="SBHT-203C",
                ble_mac="AA:BB:CC:DD:EE:02",
                tags={"location": "basement", "role": "freezer"},
            ),
        ),
    )
    save_contract(contract, contract_path)

    mqtt = FakeMqttTransport(connected=True)
    runtime = BridgeRuntime(contract_path, mqtt_transport=mqtt, read_only=True)
    now_utc = datetime(2026, 12, 19, 21, 0, 0, tzinfo=timezone.utc)

    # 1. Registered SBHT-203C publishes to home/sensors/chest-freezer/state with retain=False
    dev1, adv1 = _make_adv(
        "FREEZER-UUID",
        "SBHT-203C",
        rssi=-72,
        service_data={BTHOME_SERVICE_UUID: _bthome_payload(packet_id=23, temp_centi=-1840, humidity_centi=3500)},
        manufacturer_data=_shelly_mfg("AA:BB:CC:DD:EE:02"),
    )
    assert runtime.handle_advertisement(dev1, adv1, now_mono=10.0, now_utc=now_utc) is True
    assert len(mqtt.published) == 1
    topic, raw_json, qos, retain = mqtt.published[0]
    assert topic == "home/sensors/chest-freezer/state"
    assert qos == 1
    assert retain is False
    body = json.loads(raw_json)
    assert body["alias"] == "chest-freezer"
    assert body["temperature_c"] == pytest.approx(-18.4)
    assert "illuminance_lx" not in body
    assert body["seen_at_utc"] == "2026-12-19T21:00:00Z"

    # 2. Duplicate burst packet with same packet_id=23 is suppressed
    assert runtime.handle_advertisement(dev1, adv1, now_mono=10.4, now_utc=now_utc) is False
    assert len(mqtt.published) == 1

    # 3. Beacon-only bLE frame (4000ec) with no sensor measurements is not published as telemetry
    dev_ble, adv_ble = _make_adv(
        "DESK-UUID",
        "SBHT-103C",
        service_data={BTHOME_SERVICE_UUID: bytes.fromhex("4000ec")},
        manufacturer_data=_shelly_mfg("AA:BB:CC:DD:EE:01", ble_mode=True),
    )
    assert runtime.handle_advertisement(dev_ble, adv_ble, now_mono=11.0, now_utc=now_utc) is False

    # 4. Split CoreBluetooth callback: DESK-UUID now has cached ble_mac even if next ADV omits 0x0BA9
    dev_desk_adv, adv_desk_only = _make_adv(
        "DESK-UUID",
        "BLU H&T Display ZB",
        rssi=-65,
        service_data={BTHOME_SERVICE_UUID: _bthome_payload(packet_id=44, temp_centi=2110, humidity_centi=3200)},
        manufacturer_data={},
    )
    assert runtime.handle_advertisement(dev_desk_adv, adv_desk_only, now_mono=12.0, now_utc=now_utc) is True
    assert mqtt.published[-1][0] == "home/sensors/desk-ht/state"

    # 5. Unregistered sensor publishes ONLY to home/sensors/bridge/seen (never /+/state)
    dev_unknown, adv_unknown = _make_adv(
        "STRANGER-UUID",
        "SBHT-203C",
        rssi=-80,
        service_data={BTHOME_SERVICE_UUID: _bthome_payload(packet_id=1, temp_centi=1900)},
        manufacturer_data=_shelly_mfg("11:22:33:44:55:66"),
    )
    assert runtime.handle_advertisement(dev_unknown, adv_unknown, now_mono=13.0, now_utc=now_utc) is False
    assert mqtt.published[-1][0] == "home/sensors/bridge/seen"
    assert mqtt.published[-1][3] is True  # retained snapshot
    seen_data = json.loads(mqtt.published[-1][1])
    assert seen_data["devices"][0]["ble_mac"] == "11:22:33:44:55:66"

    # 6. Encrypted frame is ignored and never published as state
    dev_enc, adv_enc = _make_adv(
        "ENC-UUID",
        "SBHT-203C",
        service_data={BTHOME_SERVICE_UUID: bytes([0x41, 0x00, 0x01, 0x02, 0x03])},
        manufacturer_data=_shelly_mfg("AA:BB:CC:DD:EE:02"),
    )
    count_before = len(mqtt.published)
    assert runtime.handle_advertisement(dev_enc, adv_enc, now_mono=14.0, now_utc=now_utc) is False
    assert len(mqtt.published) == count_before

    # 7. Health snapshot matches locked /v1/health contract
    health = runtime.health_snapshot().to_dict()
    assert health["status"] == "degraded"  # ble_scanning=False before run()
    assert health["read_only"] is True
    assert health["ble_scanning"] is False
    assert health["mqtt_connected"] is True
    assert health["configured_devices"] == 2
    assert health["unregistered_seen_count"] == 1
    assert health["last_packet_utc"] == "2026-12-19T21:00:00Z"


def test_bridge_reload_from_disk_hot_reloads_and_survives_invalid_yaml(tmp_path: Path) -> None:
    contract_path = tmp_path / "contract.yaml"
    initial = BridgeContract(
        mqtt=MqttContractConfig(topic_prefix="home/sensors", retain=False),
        bridge=BridgeBehaviorConfig(publish_unregistered_seen=False),
        devices=(),
    )
    save_contract(initial, contract_path)

    mqtt = FakeMqttTransport(connected=True)
    runtime = BridgeRuntime(contract_path, mqtt_transport=mqtt)

    # Hear unregistered device first (publish_unregistered_seen=False -> no MQTT seen publish)
    dev, adv = _make_adv(
        "FREEZER-UUID",
        "SBHT-203C",
        service_data={BTHOME_SERVICE_UUID: _bthome_payload(packet_id=5, temp_centi=-1900)},
        manufacturer_data=_shelly_mfg("AA:BB:CC:DD:EE:02"),
    )
    runtime.handle_advertisement(dev, adv, now_mono=1.0)
    assert mqtt.published == []
    assert len(runtime.seen_snapshot()) == 1

    # Corrupt contract.yaml on disk -> reload returns False and keeps previous contract
    contract_path.write_text("schema_version: 999\n", encoding="utf-8")
    assert runtime.reload_from_disk() is False
    assert runtime.contract.mqtt.topic_prefix == "home/sensors"

    # Write valid updated contract adding chest-freezer and changing prefix -> hot-reloads cleanly
    updated = BridgeContract(
        mqtt=MqttContractConfig(topic_prefix="home/env", retain=False),
        bridge=BridgeBehaviorConfig(publish_unregistered_seen=False),
        devices=(
            DeviceEntry(alias="chest-freezer", model="SBHT-203C", ble_mac="AA:BB:CC:DD:EE:02"),
        ),
    )
    save_contract(updated, contract_path)
    assert runtime.reload_from_disk() is True
    assert len(runtime.contract.devices) == 1
    assert runtime.seen_snapshot() == []  # pruned newly-registered MAC
    assert "home/env/bridge/status" in mqtt.status_topics


async def test_bridge_runtime_async_run_lifecycle(tmp_path: Path) -> None:
    contract_path = tmp_path / "contract.yaml"
    save_contract(
        BridgeContract(
            mqtt=MqttContractConfig(topic_prefix="home/sensors", retain=False),
            devices=(
                DeviceEntry(alias="desk-ht", model="SBHT-103C", ble_mac="AA:BB:CC:DD:EE:01"),
            ),
        ),
        contract_path,
    )

    mqtt = FakeMqttTransport(connected=True)
    stop_event = asyncio.Event()
    observed_healthy: list[bool] = []

    class ScriptedScanner:
        def __init__(self, *, detection_callback: Callable[[BLEDevice, AdvertisementData], None]) -> None:
            self._cb = detection_callback

        async def __aenter__(self) -> ScriptedScanner:
            dev, adv = _make_adv(
                "DESK-UUID",
                "SBHT-103C",
                service_data={BTHOME_SERVICE_UUID: _bthome_payload(packet_id=7, temp_centi=2150)},
                manufacturer_data=_shelly_mfg("AA:BB:CC:DD:EE:01"),
            )
            self._cb(dev, adv)
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

    runtime = BridgeRuntime(
        contract_path,
        mqtt_transport=mqtt,
        scanner_factory=ScriptedScanner,
    )

    async def stopper() -> None:
        await asyncio.sleep(0.02)
        observed_healthy.append(runtime.health_snapshot().is_healthy)
        stop_event.set()

    await asyncio.gather(
        runtime.run(stop_event=stop_event, install_signals=False),
        stopper(),
    )

    assert observed_healthy == [True]
    assert mqtt.connect_calls == 1
    assert mqtt.disconnect_calls == 1
    assert len(mqtt.published) == 1
    assert mqtt.published[0][0] == "home/sensors/desk-ht/state"


async def test_ble_loop_callback_matches_bleak_two_param_contract(tmp_path: Path) -> None:
    """BridgeRuntime._run_ble_loop must pass a strict 2-parameter callback to BleakScanner."""
    contract_path = tmp_path / "contract.yaml"
    save_contract(
        BridgeContract(
            mqtt=MqttContractConfig(topic_prefix="home/sensors", retain=False),
            devices=(
                DeviceEntry(alias="desk-ht", model="SBHT-103C", ble_mac="AA:BB:CC:DD:EE:01"),
            ),
        ),
        contract_path,
    )

    mqtt = FakeMqttTransport(connected=True)
    stop_event = asyncio.Event()
    captured_callbacks: list[Callable[..., Any]] = []

    class ValidatingScanner:
        def __init__(self, *, detection_callback: Callable[[BLEDevice, AdvertisementData], None]) -> None:
            captured_callbacks.append(detection_callback)
            self._cb = detection_callback

        async def __aenter__(self) -> ValidatingScanner:
            dev, adv = _make_adv(
                "DESK-UUID",
                "SBHT-103C",
                service_data={BTHOME_SERVICE_UUID: _bthome_payload(packet_id=9, temp_centi=2200)},
                manufacturer_data=_shelly_mfg("AA:BB:CC:DD:EE:01"),
            )
            self._cb(dev, adv)
            stop_event.set()
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

    runtime = BridgeRuntime(
        contract_path,
        mqtt_transport=mqtt,
        scanner_factory=ValidatingScanner,
    )

    # Confirm raw handle_advertisement (which exposes keyword-only test params) fails bleak's check
    stub_scanner = SimpleNamespace(_ad_callbacks={})
    with pytest.raises(TypeError, match="2 parameters"):
        BaseBleakScanner.register_detection_callback(stub_scanner, runtime.handle_advertisement)  # type: ignore[arg-type]

    await runtime.run(stop_event=stop_event, install_signals=False)

    assert len(captured_callbacks) == 1
    cb = captured_callbacks[0]
    assert len(inspect.signature(cb).parameters) == 2

    # Must pass real bleak BaseBleakScanner.register_detection_callback validation
    unregister = BaseBleakScanner.register_detection_callback(stub_scanner, cb)  # type: ignore[arg-type]
    assert len(stub_scanner._ad_callbacks) == 1
    unregister()
    assert len(stub_scanner._ad_callbacks) == 0

    assert len(mqtt.published) == 1
    assert mqtt.published[0][0] == "home/sensors/desk-ht/state"
