"""Unit tests for BTHome v2 advertisement decoding, scanning, and RSSI/cadence monitoring."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
import pytest

from shelly_ctl.scanner import (
    BTHOME_SERVICE_UUID,
    BTHomeReading,
    compute_monitor_stats,
    decode_bthome_advertisement,
    monitor_device,
    scan_devices,
)


def _make_bthome_v2_payload(
    *,
    packet_id: int = 9,
    battery: int = 100,
    temp_centi: int = 2506,
    humidity_centi: int = 5055,
    illuminance_centi: int = 1346067,
) -> bytes:
    """Build an unencrypted BTHome v2 payload (0x40 header + standard sensor objects)."""
    return (
        bytes([0x40])
        + bytes([0x00, packet_id & 0xFF])
        + bytes([0x01, battery & 0xFF])
        + bytes([0x02]) + temp_centi.to_bytes(2, "little", signed=True)
        + bytes([0x03]) + humidity_centi.to_bytes(2, "little", signed=False)
        + bytes([0x05]) + illuminance_centi.to_bytes(3, "little", signed=False)
    )


def _make_ble_pair(
    address: str,
    name: str,
    rssi: int,
    service_data: dict[str, bytes],
) -> tuple[BLEDevice, AdvertisementData]:
    device = BLEDevice(address, name, None)
    adv = AdvertisementData(
        local_name=name,
        manufacturer_data={},
        service_data=service_data,
        service_uuids=list(service_data.keys()),
        tx_power=None,
        rssi=rssi,
        platform_data=(),
    )
    return device, adv


def test_decode_bthome_v2_unencrypted_payload() -> None:
    payload = _make_bthome_v2_payload(
        packet_id=42,
        battery=95,
        temp_centi=2235,
        humidity_centi=4820,
        illuminance_centi=31250,
    )
    device, adv = _make_ble_pair(
        "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
        "SBHT-103C",
        -61,
        {BTHOME_SERVICE_UUID: payload},
    )

    reading = decode_bthome_advertisement(device, adv, timestamp=100.0)
    assert reading is not None
    assert reading.uuid == "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
    assert reading.name == "SBHT-103C"
    assert reading.rssi == -61
    assert reading.encrypted is False
    assert reading.packet_id == 42
    assert reading.battery == 95
    assert reading.temperature == pytest.approx(22.35)
    assert reading.humidity == pytest.approx(48.20)
    assert reading.illuminance == pytest.approx(312.50)


def test_decode_bthome_coerces_pyobjc_style_subclasses() -> None:
    """macOS CoreBluetooth surfaces PyObjC str/int subclasses rejected by Cython habluetooth."""

    class _StrSubclass(str):
        pass

    class _IntSubclass(int):
        pass

    payload = _make_bthome_v2_payload(packet_id=7, battery=92, temp_centi=2140)
    device = BLEDevice(_StrSubclass("AA-BB-CC"), _StrSubclass("SBHT-103C"), None)
    adv = AdvertisementData(
        local_name=_StrSubclass("SBHT-103C"),
        manufacturer_data={_IntSubclass(0x0BA9): bytearray(b"\x01\x02")},
        service_data={_StrSubclass(BTHOME_SERVICE_UUID): bytearray(payload)},
        service_uuids=[_StrSubclass(BTHOME_SERVICE_UUID)],
        tx_power=_IntSubclass(-10),
        rssi=_IntSubclass(-63),
        platform_data=(),
    )

    reading = decode_bthome_advertisement(device, adv, timestamp=25.0)
    assert reading is not None
    assert type(reading.uuid) is str
    assert type(reading.name) is str
    assert type(reading.rssi) is int
    assert reading.uuid == "AA-BB-CC"
    assert reading.name == "SBHT-103C"
    assert reading.rssi == -63
    assert reading.battery == 92
    assert reading.temperature == pytest.approx(21.40)


def test_decode_bthome_accepts_short_fcd2_key() -> None:
    payload = _make_bthome_v2_payload(packet_id=1, battery=88, temp_centi=1950)
    device, adv = _make_ble_pair(
        "11111111-2222-3333-4444-555555555555",
        "SBHT-103C",
        -72,
        {"fcd2": payload},
    )
    reading = decode_bthome_advertisement(device, adv, timestamp=50.0)
    assert reading is not None
    assert reading.battery == 88
    assert reading.temperature == pytest.approx(19.50)


def test_decode_bthome_encrypted_and_non_bthome() -> None:
    # Encrypted BTHome v2 header byte has bit 0 set (0x41)
    enc_payload = bytes([0x41, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0A, 0x0B])
    dev, adv = _make_ble_pair("ENC-UUID", "SBHT-103C", -68, {BTHOME_SERVICE_UUID: enc_payload})
    reading = decode_bthome_advertisement(dev, adv, timestamp=10.0)
    assert reading is not None
    assert reading.encrypted is True
    assert reading.temperature is None

    # Non-BTHome service UUID should be ignored
    other_dev, other_adv = _make_ble_pair(
        "OTHER-UUID",
        "Random Speaker",
        -50,
        {"0000180f-0000-1000-8000-00805f9b34fb": b"\x64"},
    )
    assert decode_bthome_advertisement(other_dev, other_adv) is None


def test_compute_monitor_stats_empty_single_and_bursts() -> None:
    empty = compute_monitor_stats("UUID-1", [], duration=10.0)
    assert empty.packet_count == 0
    assert empty.rssi_avg is None
    assert empty.interval_avg is None

    now = datetime.now(timezone.utc)
    one = compute_monitor_stats(
        "UUID-1",
        [BTHomeReading("UUID-1", "SBHT-103C", -65, 10.0, now, temperature=21.0, packet_id=1)],
        duration=10.0,
    )
    assert one.packet_count == 1
    assert one.unique_packet_count == 1
    assert one.rssi_min == -65
    assert one.rssi_avg == -65.0
    assert one.rssi_max == -65
    assert one.interval_avg is None

    # 4 packets: packet_id 1 (t=10.0, t=10.5), packet_id 2 (t=20.0), packet_id 3 (t=30.0)
    readings = [
        BTHomeReading("UUID-1", "SBHT-103C", -60, 10.0, now, temperature=21.0, packet_id=1),
        BTHomeReading("UUID-1", "SBHT-103C", -64, 10.5, now, temperature=21.0, packet_id=1),
        BTHomeReading("UUID-1", "SBHT-103C", -70, 20.0, now, temperature=21.2, packet_id=2),
        BTHomeReading("UUID-1", "SBHT-103C", -66, 30.0, now, temperature=21.3, packet_id=3),
    ]
    stats = compute_monitor_stats("UUID-1", readings, duration=30.0)
    assert stats.packet_count == 4
    assert stats.unique_packet_count == 3
    assert stats.rssi_min == -70
    assert stats.rssi_max == -60
    assert stats.rssi_avg == pytest.approx(-65.0)
    assert stats.interval_min == pytest.approx(0.5)
    assert stats.interval_max == pytest.approx(10.0)
    assert stats.interval_avg == pytest.approx((0.5 + 9.5 + 10.0) / 3.0)
    assert stats.unique_interval_avg == pytest.approx(10.0)
    assert stats.latest_reading is not None
    assert stats.latest_reading.temperature == pytest.approx(21.3)


class FakeBleakScanner:
    """Fake BleakScanner that invokes detection_callback with scripted advertisements."""

    def __init__(
        self,
        events: list[tuple[BLEDevice, AdvertisementData]],
        detection_callback: Callable[[BLEDevice, AdvertisementData], None],
    ) -> None:
        self._events = events
        self._callback = detection_callback

    async def __aenter__(self) -> FakeBleakScanner:
        for dev, adv in self._events:
            self._callback(dev, adv)
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


async def test_scan_devices_aggregates_and_sorts_by_rssi() -> None:
    events = [
        _make_ble_pair(
            "WEAK-UUID",
            "SBHT-103C",
            -82,
            {BTHOME_SERVICE_UUID: _make_bthome_v2_payload(packet_id=1, temp_centi=2000)},
        ),
        _make_ble_pair(
            "STRONG-UUID",
            "SBHT-103C",
            -55,
            {BTHOME_SERVICE_UUID: _make_bthome_v2_payload(packet_id=5, temp_centi=2350)},
        ),
        _make_ble_pair(
            "STRONG-UUID",
            "SBHT-103C",
            -53,
            {BTHOME_SERVICE_UUID: _make_bthome_v2_payload(packet_id=6, temp_centi=2360)},
        ),
        _make_ble_pair(
            "IGNORED-UUID",
            "Not BTHome",
            -40,
            {"0000180a-0000-1000-8000-00805f9b34fb": b"\x00"},
        ),
    ]

    def factory(*, detection_callback: Callable[[BLEDevice, AdvertisementData], None]) -> FakeBleakScanner:
        return FakeBleakScanner(events, detection_callback)

    devices = await scan_devices(timeout=0.01, scanner_factory=factory)
    assert len(devices) == 2
    assert devices[0].uuid == "STRONG-UUID"
    assert devices[0].rssi == -53
    assert devices[0].packet_count == 2
    assert devices[0].temperature == pytest.approx(23.60)
    assert devices[1].uuid == "WEAK-UUID"
    assert devices[1].packet_count == 1


async def test_monitor_device_filters_target_uuid_case_insensitively() -> None:
    events = [
        _make_ble_pair(
            "aa11-bb22",
            "SBHT-103C",
            -60,
            {BTHOME_SERVICE_UUID: _make_bthome_v2_payload(packet_id=1, temp_centi=2200)},
        ),
        _make_ble_pair(
            "OTHER-UUID",
            "SBHT-103C",
            -45,
            {BTHOME_SERVICE_UUID: _make_bthome_v2_payload(packet_id=9, temp_centi=1800)},
        ),
        _make_ble_pair(
            "AA11-BB22",
            "SBHT-103C",
            -64,
            {BTHOME_SERVICE_UUID: _make_bthome_v2_payload(packet_id=2, temp_centi=2210)},
        ),
    ]

    def factory(*, detection_callback: Callable[[BLEDevice, AdvertisementData], None]) -> FakeBleakScanner:
        return FakeBleakScanner(events, detection_callback)

    seen_callbacks: list[BTHomeReading] = []
    stats = await monitor_device(
        "AA11-BB22",
        duration=0.01,
        on_packet=seen_callbacks.append,
        scanner_factory=factory,
    )
    assert stats.packet_count == 2
    assert stats.unique_packet_count == 2
    assert stats.rssi_min == -64
    assert stats.rssi_max == -60
    assert len(seen_callbacks) == 2


async def test_scan_devices_stop_after_and_on_update_callbacks() -> None:
    events = [
        _make_ble_pair(
            "DEV-1",
            "SBHT-103C",
            -60,
            {BTHOME_SERVICE_UUID: _make_bthome_v2_payload(packet_id=1, temp_centi=2100)},
        ),
        _make_ble_pair(
            "DEV-1",
            "SBHT-103C",
            -58,
            {BTHOME_SERVICE_UUID: _make_bthome_v2_payload(packet_id=2, temp_centi=2110)},
        ),
        _make_ble_pair(
            "DEV-2",
            "SBHT-103C",
            -70,
            {BTHOME_SERVICE_UUID: _make_bthome_v2_payload(packet_id=1, temp_centi=1900)},
        ),
        _make_ble_pair(
            "DEV-3",
            "SBHT-103C",
            -50,
            {BTHOME_SERVICE_UUID: _make_bthome_v2_payload(packet_id=1, temp_centi=2300)},
        ),
    ]

    def factory(*, detection_callback: Callable[[BLEDevice, AdvertisementData], None]) -> FakeBleakScanner:
        return FakeBleakScanner(events, detection_callback)

    # stop_after=2 should receive DEV-1 (discovered + updated) and DEV-2 (discovered), then stop before DEV-3
    seen_events: list[tuple[str, str, int]] = []

    def on_update(event: str, dev: Any, _reading: BTHomeReading) -> None:
        seen_events.append((event, dev.uuid, dev.packet_count))

    devices = await scan_devices(
        timeout=30.0,
        stop_after=2,
        on_update=on_update,
        scanner_factory=factory,
    )
    assert [d.uuid for d in devices] == ["DEV-1", "DEV-2"]
    assert seen_events == [
        ("discovered", "DEV-1", 1),
        ("updated", "DEV-1", 2),
        ("discovered", "DEV-2", 1),
    ]

    with pytest.raises(ValueError, match="stop_after"):
        await scan_devices(timeout=1.0, stop_after=0, scanner_factory=factory)


async def test_scan_devices_returns_partial_results_on_interrupt() -> None:
    events = [
        _make_ble_pair(
            "PARTIAL-UUID",
            "SBHT-103C",
            -65,
            {BTHOME_SERVICE_UUID: _make_bthome_v2_payload(packet_id=3, temp_centi=2200)},
        ),
    ]

    class InterruptingScanner(FakeBleakScanner):
        async def __aenter__(self) -> InterruptingScanner:
            await super().__aenter__()
            raise KeyboardInterrupt()

    def factory(*, detection_callback: Callable[[BLEDevice, AdvertisementData], None]) -> InterruptingScanner:
        return InterruptingScanner(events, detection_callback)

    devices = await scan_devices(timeout=30.0, scanner_factory=factory)
    assert len(devices) == 1
    assert devices[0].uuid == "PARTIAL-UUID"
    assert devices[0].ble_device is not None
    assert devices[0].ble_device.address == "PARTIAL-UUID"


def test_decode_extracts_corebluetooth_connectable_flag() -> None:
    class _FakeNSDictionary:
        """Minimal PyObjC NSDictionary stand-in (has .get() but is not a Python dict)."""

        def __init__(self, data: dict[str, Any]) -> None:
            self._data = data

        def get(self, key: str, default: Any = None) -> Any:
            return self._data.get(key, default)

    payload = _make_bthome_v2_payload(packet_id=10, battery=100, temp_centi=2200)
    dev = BLEDevice("CONN-UUID", "SBHT-103C", None)
    adv_conn = AdvertisementData(
        local_name="SBHT-103C",
        manufacturer_data={},
        service_data={BTHOME_SERVICE_UUID: payload},
        service_uuids=[BTHOME_SERVICE_UUID],
        tx_power=None,
        rssi=-55,
        platform_data=(object(), _FakeNSDictionary({"kCBAdvDataIsConnectable": 1}), -55),
    )
    reading_yes = decode_bthome_advertisement(dev, adv_conn, timestamp=1.0)
    assert reading_yes is not None
    assert reading_yes.connectable is True

    adv_non = AdvertisementData(
        local_name="SBHT-103C",
        manufacturer_data={},
        service_data={BTHOME_SERVICE_UUID: payload},
        service_uuids=[BTHOME_SERVICE_UUID],
        tx_power=None,
        rssi=-55,
        platform_data=(object(), {"kCBAdvDataIsConnectable": 0}, -55),
    )
    reading_no = decode_bthome_advertisement(dev, adv_non, timestamp=2.0)
    assert reading_no is not None
    assert reading_no.connectable is False


async def test_decode_detects_shelly_ble_pairing_mode_and_preserves_telemetry() -> None:
    normal_mfg = {0x0BA9: bytes.fromhex("0101000b0c000a64a243ed2cc0")}
    ble_mfg = {0x0BA9: bytes.fromhex("0111000b0c000a64a243ed2cc0")}

    dev = BLEDevice("BLE-UUID", "SBHT-103C", None)
    adv_normal = AdvertisementData(
        local_name="SBHT-103C",
        manufacturer_data=normal_mfg,
        service_data={BTHOME_SERVICE_UUID: _make_bthome_v2_payload(packet_id=226, battery=100, temp_centi=2250, humidity_centi=3400)},
        service_uuids=[],
        tx_power=None,
        rssi=-55,
        platform_data=(),
    )
    adv_ble_beacon = AdvertisementData(
        local_name="SBHT-103C",
        manufacturer_data=ble_mfg,
        service_data={BTHOME_SERVICE_UUID: bytes.fromhex("4000ec")},
        service_uuids=[],
        tx_power=None,
        rssi=-42,
        platform_data=(),
    )

    r_normal = decode_bthome_advertisement(dev, adv_normal, timestamp=1.0)
    assert r_normal is not None
    assert r_normal.ble_pairing_mode is False
    assert r_normal.ble_mac == "C0:2C:ED:43:A2:64"

    r_ble = decode_bthome_advertisement(dev, adv_ble_beacon, timestamp=2.0)
    assert r_ble is not None
    assert r_ble.ble_pairing_mode is True
    assert r_ble.ble_mac == "C0:2C:ED:43:A2:64"
    assert r_ble.packet_id == 0xEC
    assert r_ble.temperature is None

    # Aggregating normal telemetry followed by a 3-byte bLE beacon preserves temp/RH/battery/MAC
    def factory(*, detection_callback: Callable[[BLEDevice, AdvertisementData], None]) -> FakeBleakScanner:
        return FakeBleakScanner([(dev, adv_normal), (dev, adv_ble_beacon)], detection_callback)

    devices = await scan_devices(timeout=0.01, scanner_factory=factory)
    assert len(devices) == 1
    assert devices[0].ble_pairing_mode is True
    assert devices[0].ble_mac == "C0:2C:ED:43:A2:64"
    assert devices[0].temperature == pytest.approx(22.50)
    assert devices[0].humidity == pytest.approx(34.0)
    assert devices[0].battery == 100
    assert devices[0].rssi == -42


def test_decode_falls_back_to_bluez_mac_address_when_0x0ba9_absent() -> None:
    dev, adv = _make_ble_pair(
        "c0:2c:ed:43:a2:64",
        "BLU H&T",
        -68,
        {BTHOME_SERVICE_UUID: _make_bthome_v2_payload(packet_id=5, temp_centi=-1820)},
    )
    reading = decode_bthome_advertisement(dev, adv, timestamp=1.0)
    assert reading is not None
    assert reading.ble_mac == "C0:2C:ED:43:A2:64"
    assert reading.temperature == pytest.approx(-18.20)


async def test_scan_backfills_ble_mac_from_separate_0x0ba9_callback() -> None:
    dev = BLEDevice("SPLIT-UUID", "BLU H&T Display ZB", None)
    adv_bthome_only = AdvertisementData(
        local_name="BLU H&T Display ZB",
        manufacturer_data={},
        service_data={BTHOME_SERVICE_UUID: _make_bthome_v2_payload(packet_id=10, temp_centi=2110)},
        service_uuids=[],
        tx_power=None,
        rssi=-65,
        platform_data=(),
    )
    adv_mfg_only = AdvertisementData(
        local_name="BLU H&T Display ZB",
        manufacturer_data={0x0BA9: bytes.fromhex("0101000b0c000a64a243ed2cc0")},
        service_data={},
        service_uuids=[],
        tx_power=None,
        rssi=-65,
        platform_data=(),
    )

    def factory(*, detection_callback: Callable[[BLEDevice, AdvertisementData], None]) -> FakeBleakScanner:
        return FakeBleakScanner([(dev, adv_bthome_only), (dev, adv_mfg_only)], detection_callback)

    devices = await scan_devices(timeout=0.01, scanner_factory=factory)
    assert len(devices) == 1
    assert devices[0].ble_mac == "C0:2C:ED:43:A2:64"
    assert devices[0].ble_pairing_mode is False
    assert devices[0].temperature == pytest.approx(21.10)
