"""Unit tests for GATT registry, byte-packing codecs, and mocked BleakClient operations."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import struct
from typing import Any

import pytest

from shelly_ctl.gatt import (
    compute_time_sync_payload,
    decode_value,
    encode_value,
    format_value,
    get_characteristic,
    inspect_device,
    load_characteristics,
    read_characteristic,
    sync_device_time,
    write_characteristic,
    write_settings,
)

EXPECTED_UUIDS: dict[str, str] = {
    "temp_units": "8645a7a9-6bb6-41fa-a120-4034629c2519",
    "unix_time": "d56a3410-115e-41d1-945b-3a7f189966a1",
    "utc_offset": "08b83239-6f5e-4412-892d-81e59224716e",
    "clock_format": "a9e33a3f-0396-41e5-a7c4-30511ffba2ad",
    "invert_display": "611723f5-53dd-4289-888a-7523db56bb59",
    "power_saver": "ca9d7a88-2ad3-4940-9b8b-75558d08a3b0",
    "temp_offset": "0de178e5-a95d-4988-b042-7145d540a000",
    "humidity_offset": "0de178e5-a95d-4988-b042-7145d540a002",
    "zigbee_enable": "68348d04-f62c-435d-b075-cc54b9f049cc",
    "battery_cell_1": "8f8e2438-535d-478d-af0f-c3692c3c1bb1",
    "battery_cell_2": "8f8e2438-535d-478d-af0f-c3692c3c1bb2",
}


class FakeBleakClient:
    """In-memory async mock of bleak.BleakClient for GATT tests."""

    def __init__(
        self,
        address: str,
        *,
        timeout: float = 15.0,
        store: dict[str, bytes] | None = None,
        failing_reads: set[str] | None = None,
    ) -> None:
        self.address = address
        self.timeout = timeout
        self.store: dict[str, bytes] = dict(store or {})
        self.failing_reads: set[str] = set(failing_reads or set())
        self.writes: list[tuple[str, bytes, bool]] = []
        self.connected = False

    async def __aenter__(self) -> FakeBleakClient:
        self.connected = True
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.connected = False

    async def read_gatt_char(self, uuid: str) -> bytearray:
        key = uuid.lower()
        if key in self.failing_reads:
            raise RuntimeError(f"Simulated read failure for {key}")
        return bytearray(self.store[key])

    async def write_gatt_char(self, uuid: str, data: bytes, response: bool = True) -> None:
        key = uuid.lower()
        payload = bytes(data)
        self.store[key] = payload
        self.writes.append((key, payload, response))


def test_yaml_registry_contains_all_sbht_103c_characteristics() -> None:
    specs = load_characteristics("sbht_103c")
    assert set(specs.keys()) == set(EXPECTED_UUIDS.keys())
    for key, expected_uuid in EXPECTED_UUIDS.items():
        assert specs[key].uuid == expected_uuid

    assert specs["battery_cell_1"].writable is False
    assert specs["battery_cell_2"].writable is False
    for key in EXPECTED_UUIDS:
        if not key.startswith("battery_"):
            assert specs[key].writable is True


@pytest.mark.parametrize(
    ("key", "raw_value", "expected_bytes"),
    [
        ("temp_units", 0, b"\x00"),
        ("temp_units", 1, b"\x01"),
        ("clock_format", 0, b"\x00"),
        ("clock_format", 1, b"\x01"),
        ("invert_display", 1, b"\x01"),
        ("power_saver", 0, b"\x00"),
        ("zigbee_enable", 1, b"\x01"),
        ("unix_time", 1797167700, struct.pack("<I", 1797167700)),
        ("utc_offset", -300, struct.pack("<h", -300)),
        ("utc_offset", 0, b"\x00\x00"),
        ("utc_offset", 330, struct.pack("<h", 330)),
        ("temp_offset", -15, struct.pack("<h", -15)),
        ("temp_offset", 25, struct.pack("<h", 25)),
        ("humidity_offset", -4, struct.pack("<h", -4)),
        ("battery_cell_1", 298, struct.pack("<H", 298)),
        ("battery_cell_2", 304, struct.pack("<H", 304)),
    ],
)
def test_encode_decode_roundtrip(key: str, raw_value: int, expected_bytes: bytes) -> None:
    spec = get_characteristic(key)
    encoded = encode_value(spec, raw_value)
    assert encoded == expected_bytes
    assert decode_value(spec, encoded) == raw_value


def test_encode_validation_errors() -> None:
    with pytest.raises(ValueError, match="Allowed"):
        encode_value(get_characteristic("temp_units"), 2)

    with pytest.raises(ValueError, match="out of range"):
        encode_value(get_characteristic("unix_time"), -1)

    with pytest.raises(ValueError, match="out of range"):
        encode_value(get_characteristic("utc_offset"), 40000)

    with pytest.raises(TypeError, match="integer"):
        encode_value(get_characteristic("temp_offset"), 1.5)  # type: ignore[arg-type]


def test_decode_wrong_byte_length_raises() -> None:
    spec = get_characteristic("unix_time")
    with pytest.raises(ValueError, match="expects 4 byte"):
        decode_value(spec, b"\x01\x02")


def test_format_values() -> None:
    assert format_value(get_characteristic("temp_units"), 0) == "Celsius (°C)"
    assert format_value(get_characteristic("temp_units"), 1) == "Fahrenheit (°F)"
    assert format_value(get_characteristic("clock_format"), 0) == "24h"
    assert format_value(get_characteristic("clock_format"), 1) == "12h"
    assert format_value(get_characteristic("utc_offset"), -300) == "UTC-05:00 (-300 min)"
    assert format_value(get_characteristic("utc_offset"), 330) == "UTC+05:30 (+330 min)"
    assert format_value(get_characteristic("temp_offset"), -15) == "-1.5 °C"
    assert format_value(get_characteristic("humidity_offset"), 3) == "+3 %RH"
    assert format_value(get_characteristic("battery_cell_1"), 298) == "2.98 V"
    assert format_value(get_characteristic("unix_time"), 0) == "Unset (0)"
    assert "UTC" in format_value(get_characteristic("unix_time"), 1797167700)


def test_compute_time_sync_payload() -> None:
    est = timezone(timedelta(hours=-5))
    dt = datetime(2026, 12, 13, 8, 30, 0, tzinfo=est)
    payload = compute_time_sync_payload(now=dt, clock_format=1)
    assert payload == {
        "unix_time": int(dt.timestamp()),
        "utc_offset": -300,
        "clock_format": 1,
    }

    ist = timezone(timedelta(hours=5, minutes=30))
    dt_ist = datetime(2026, 12, 13, 19, 0, 0, tzinfo=ist)
    payload_no_fmt = compute_time_sync_payload(now=dt_ist)
    assert payload_no_fmt == {
        "unix_time": int(dt_ist.timestamp()),
        "utc_offset": 330,
    }


async def test_read_and_write_characteristic_and_readonly_guard() -> None:
    client = FakeBleakClient(
        "AAA-BBB",
        store={
            EXPECTED_UUIDS["temp_units"]: b"\x01",
            EXPECTED_UUIDS["battery_cell_1"]: struct.pack("<H", 301),
        },
    )
    assert await read_characteristic(client, "temp_units") == 1
    assert await read_characteristic(client, "battery_cell_1") == 301

    written = await write_characteristic(client, "temp_units", 0)
    assert written == b"\x00"
    assert client.store[EXPECTED_UUIDS["temp_units"]] == b"\x00"

    with pytest.raises(PermissionError, match="read-only"):
        await write_characteristic(client, "battery_cell_1", 300)


async def test_inspect_device_reads_all_and_handles_partial_errors() -> None:
    store = {
        EXPECTED_UUIDS["temp_units"]: struct.pack("<B", 1),
        EXPECTED_UUIDS["unix_time"]: struct.pack("<I", 1797167700),
        EXPECTED_UUIDS["utc_offset"]: struct.pack("<h", -300),
        EXPECTED_UUIDS["clock_format"]: struct.pack("<B", 1),
        EXPECTED_UUIDS["invert_display"]: struct.pack("<B", 0),
        EXPECTED_UUIDS["power_saver"]: struct.pack("<B", 1),
        EXPECTED_UUIDS["temp_offset"]: struct.pack("<h", -5),
        EXPECTED_UUIDS["humidity_offset"]: struct.pack("<h", 2),
        EXPECTED_UUIDS["zigbee_enable"]: struct.pack("<B", 1),
        EXPECTED_UUIDS["battery_cell_1"]: struct.pack("<H", 298),
        EXPECTED_UUIDS["battery_cell_2"]: struct.pack("<H", 295),
    }

    def factory(uuid: str, *, timeout: float = 15.0) -> FakeBleakClient:
        return FakeBleakClient(
            uuid,
            timeout=timeout,
            store=store,
            failing_reads={EXPECTED_UUIDS["humidity_offset"]},
        )

    result = await inspect_device("1111-2222", client_factory=factory)
    assert result.uuid == "1111-2222"
    assert result.values["temp_units"] == 1
    assert result.values["utc_offset"] == -300
    assert result.values["temp_offset"] == -5
    assert result.values["battery_cell_1"] == 298
    assert result.values["battery_cell_2"] == 295
    assert "humidity_offset" in result.errors
    assert "Simulated read failure" in result.errors["humidity_offset"]


async def test_sync_device_time_and_write_settings() -> None:
    created: list[FakeBleakClient] = []

    def factory(uuid: str, *, timeout: float = 15.0) -> FakeBleakClient:
        client = FakeBleakClient(uuid, timeout=timeout)
        created.append(client)
        return client

    est = timezone(timedelta(hours=-5))
    fixed_dt = datetime(2026, 12, 13, 10, 0, 0, tzinfo=est)
    written = await sync_device_time(
        "1111-2222",
        clock_format=0,
        now=fixed_dt,
        client_factory=factory,
    )
    assert written == {
        "unix_time": int(fixed_dt.timestamp()),
        "utc_offset": -300,
        "clock_format": 0,
    }
    assert len(created) == 1
    assert created[0].writes == [
        (EXPECTED_UUIDS["unix_time"], struct.pack("<I", int(fixed_dt.timestamp())), True),
        (EXPECTED_UUIDS["utc_offset"], struct.pack("<h", -300), True),
        (EXPECTED_UUIDS["clock_format"], b"\x00", True),
    ]

    # Pre-validation rejects read-only writes before connecting.
    with pytest.raises(PermissionError, match="read-only"):
        await write_settings("1111-2222", {"battery_cell_2": 300}, client_factory=factory)
    assert len(created) == 1


async def test_gatt_forwards_cached_ble_device_when_provided() -> None:
    from bleak.backends.device import BLEDevice

    seen_targets: list[Any] = []
    cached = BLEDevice("CACHED-UUID", "SBHT-103C", ("peripheral", "manager"))

    def factory(target: Any, *, timeout: float = 65.0) -> FakeBleakClient:
        seen_targets.append(target)
        addr = target.address if isinstance(target, BLEDevice) else str(target)
        return FakeBleakClient(addr, timeout=timeout, store={EXPECTED_UUIDS["temp_units"]: b"\x00"})

    await inspect_device("CACHED-UUID", ble_device=cached, client_factory=factory)
    await write_settings("CACHED-UUID", {"invert_display": 1}, ble_device=cached, client_factory=factory)
    await sync_device_time("CACHED-UUID", ble_device=cached, client_factory=factory)
    await write_settings("STRING-UUID", {"invert_display": 0}, client_factory=factory)

    assert seen_targets[:3] == [cached, cached, cached]
    assert seen_targets[3] == "STRING-UUID"
