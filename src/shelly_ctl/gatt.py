"""GATT characteristic registry, little-endian codecs, and async BleakClient helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from importlib import resources
import logging
import struct
import sys
import time
from typing import Any

from bleak import BleakClient
from bleak.backends.device import BLEDevice
import yaml

from shelly_ctl.logging_config import log_event

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "sbht_103c"
DEFAULT_GATT_TIMEOUT = 65.0

_TYPE_BOUNDS: dict[str, tuple[int, int]] = {
    "uint8": (0, 255),
    "uint16": (0, 65535),
    "int16": (-32768, 32767),
    "uint32": (0, 4294967295),
}

_EXPECTED_STRUCT_FORMATS: dict[str, str] = {
    "uint8": "<B",
    "uint16": "<H",
    "int16": "<h",
    "uint32": "<I",
}


@dataclass(frozen=True)
class CharacteristicSpec:
    """Declarative specification for a single Shelly BLU GATT characteristic."""

    key: str
    name: str
    uuid: str
    data_type: str
    struct_format: str
    writable: bool
    scale: float = 1.0
    unit: str | None = None
    category: str = "config"
    values: dict[int, str] = field(default_factory=dict)
    description: str = ""

    @property
    def byte_size(self) -> int:
        return struct.calcsize(self.struct_format)

    @property
    def min_value(self) -> int:
        return _TYPE_BOUNDS[self.data_type][0]

    @property
    def max_value(self) -> int:
        return _TYPE_BOUNDS[self.data_type][1]


@dataclass(frozen=True)
class InspectResult:
    """Snapshot of all GATT characteristic reads from a device."""

    uuid: str
    values: dict[str, int]
    errors: dict[str, str] = field(default_factory=dict)


@lru_cache(maxsize=8)
def load_characteristics(model: str = DEFAULT_MODEL) -> dict[str, CharacteristicSpec]:
    """Load GATT characteristic specifications for a device model from YAML."""
    yaml_file = resources.files("shelly_ctl.data").joinpath(f"{model}.yaml")
    raw_doc = yaml.safe_load(yaml_file.read_text(encoding="utf-8"))
    if not isinstance(raw_doc, dict) or "characteristics" not in raw_doc:
        raise ValueError(f"Invalid GATT definition file for model '{model}'")

    specs: dict[str, CharacteristicSpec] = {}
    for key, entry in raw_doc["characteristics"].items():
        data_type = str(entry["type"])
        if data_type not in _TYPE_BOUNDS:
            raise ValueError(f"Unsupported GATT type '{data_type}' for '{key}'")

        struct_format = str(entry.get("struct_format", _EXPECTED_STRUCT_FORMATS[data_type]))
        if struct_format != _EXPECTED_STRUCT_FORMATS[data_type]:
            raise ValueError(
                f"Struct format '{struct_format}' does not match type '{data_type}' for '{key}'"
            )

        raw_values = entry.get("values") or {}
        parsed_values = {int(k): str(v) for k, v in raw_values.items()}

        specs[key] = CharacteristicSpec(
            key=key,
            name=str(entry["name"]),
            uuid=str(entry["uuid"]).lower(),
            data_type=data_type,
            struct_format=struct_format,
            writable=bool(entry.get("writable", False)),
            scale=float(entry.get("scale", 1)),
            unit=entry.get("unit"),
            category=str(entry.get("category", "config")),
            values=parsed_values,
            description=str(entry.get("description", "")),
        )

    return specs


def get_characteristic(key: str, model: str = DEFAULT_MODEL) -> CharacteristicSpec:
    """Look up a single characteristic specification by key."""
    specs = load_characteristics(model)
    if key not in specs:
        available = ", ".join(specs.keys())
        raise KeyError(f"Unknown characteristic '{key}'. Available: {available}")
    return specs[key]


def encode_value(spec: CharacteristicSpec, raw_value: int) -> bytes:
    """Encode an integer value into little-endian bytes for a characteristic."""
    if isinstance(raw_value, bool):
        value = int(raw_value)
    elif isinstance(raw_value, int):
        value = raw_value
    else:
        raise TypeError(
            f"Characteristic '{spec.key}' requires an integer value, got {type(raw_value).__name__}"
        )

    if value < spec.min_value or value > spec.max_value:
        raise ValueError(
            f"Value {value} out of range for '{spec.key}' ({spec.data_type}: "
            f"{spec.min_value}..{spec.max_value})"
        )

    if spec.values and value not in spec.values:
        allowed = ", ".join(f"{k}={v}" for k, v in sorted(spec.values.items()))
        raise ValueError(f"Invalid value {value} for '{spec.key}'. Allowed: {allowed}")

    return struct.pack(spec.struct_format, value)


def decode_value(spec: CharacteristicSpec, data: bytes | bytearray) -> int:
    """Decode little-endian GATT bytes into an integer raw value."""
    raw_bytes = bytes(data)
    if len(raw_bytes) != spec.byte_size:
        raise ValueError(
            f"Characteristic '{spec.key}' ({spec.data_type}) expects {spec.byte_size} byte(s), "
            f"received {len(raw_bytes)}"
        )
    return int(struct.unpack(spec.struct_format, raw_bytes)[0])


def scaled_value(spec: CharacteristicSpec, raw_value: int) -> int | float:
    """Apply the characteristic's scaling factor to a raw integer value."""
    if spec.scale == 1.0:
        return raw_value
    return round(raw_value * spec.scale, 4)


def format_value(spec: CharacteristicSpec, raw_value: int) -> str:
    """Render a decoded characteristic value as a human-readable string."""
    if raw_value in spec.values:
        return spec.values[raw_value]

    if spec.key == "unix_time":
        if raw_value == 0:
            return "Unset (0)"
        dt = datetime.fromtimestamp(raw_value, tz=timezone.utc)
        return f"{dt.strftime('%Y-%m-%d %H:%M:%S UTC')} ({raw_value})"

    if spec.key == "utc_offset":
        sign = "+" if raw_value >= 0 else "-"
        abs_mins = abs(raw_value)
        hours, mins = divmod(abs_mins, 60)
        return f"UTC{sign}{hours:02d}:{mins:02d} ({raw_value:+d} min)"

    if spec.key == "temp_offset":
        return f"{raw_value * spec.scale:+.1f} {spec.unit}"

    if spec.key == "humidity_offset":
        return f"{raw_value:+d} {spec.unit}"

    if spec.unit == "V":
        return f"{raw_value * spec.scale:.2f} V"

    value = scaled_value(spec, raw_value)
    return f"{value} {spec.unit}" if spec.unit else str(value)


def compute_time_sync_payload(
    now: datetime | None = None,
    *,
    clock_format: int | None = None,
) -> dict[str, int]:
    """Compute GATT time sync values (UNIX epoch, UTC offset mins, optional clock format)."""
    if now is None:
        current = datetime.now().astimezone()
    elif now.tzinfo is None:
        current = now.astimezone()
    else:
        current = now

    utc_offset_delta = current.utcoffset()
    offset_minutes = int(round(utc_offset_delta.total_seconds() / 60)) if utc_offset_delta else 0

    payload: dict[str, int] = {
        "unix_time": int(current.timestamp()),
        "utc_offset": offset_minutes,
    }
    if clock_format is not None:
        payload["clock_format"] = clock_format
    return payload


async def read_characteristic(
    client: Any,
    key: str,
    *,
    model: str = DEFAULT_MODEL,
) -> int:
    """Read and decode a single characteristic from a connected BleakClient."""
    spec = get_characteristic(key, model=model)
    raw = await client.read_gatt_char(spec.uuid)
    return decode_value(spec, raw)


async def write_characteristic(
    client: Any,
    key: str,
    value: int,
    *,
    model: str = DEFAULT_MODEL,
    response: bool = True,
) -> bytes:
    """Validate, encode, and write a single characteristic to a connected BleakClient."""
    spec = get_characteristic(key, model=model)
    if not spec.writable:
        raise PermissionError(f"Characteristic '{spec.key}' ({spec.name}) is read-only")
    payload = encode_value(spec, value)
    await client.write_gatt_char(spec.uuid, payload, response=response)
    return payload


async def _retrieve_corebluetooth_device(uuid: str) -> BLEDevice | None:
    """Retrieve a known macOS CoreBluetooth peripheral handle directly without scanning."""
    if sys.platform != "darwin":
        return None
    try:
        from Foundation import NSArray, NSUUID
        from bleak.backends.corebluetooth.CentralManagerDelegate import CentralManagerDelegate

        ns_uuid = NSUUID.alloc().initWithUUIDString_(uuid)
        if ns_uuid is None:
            return None

        manager = CentralManagerDelegate()
        await manager.wait_until_ready()
        peripherals = manager.central_manager.retrievePeripheralsWithIdentifiers_(
            NSArray.arrayWithObject_(ns_uuid)
        )
        if not peripherals:
            return None
        peripheral = peripherals[0]
        return BLEDevice(
            str(peripheral.identifier().UUIDString()),
            str(peripheral.name() or ""),
            (peripheral, manager),
        )
    except Exception as exc:  # noqa: BLE001 - fall back to Bleak's default UUID lookup
        log_event(
            logger,
            logging.DEBUG,
            "gatt.retrieve_fallback",
            f"CoreBluetooth peripheral retrieval unavailable for {uuid}: {exc}",
            data={"uuid": uuid, "error_type": type(exc).__name__},
        )
        return None


async def _resolve_client_target(
    uuid: str,
    *,
    ble_device: BLEDevice | None,
    client_factory: Callable[..., Any],
) -> tuple[Any, str]:
    """Choose the fastest BLE target handle (cached BLEDevice, CoreBluetooth retrieve, or UUID)."""
    if ble_device is not None:
        return ble_device, "cached_ble_device"
    if client_factory is BleakClient and sys.platform == "darwin":
        retrieved = await _retrieve_corebluetooth_device(uuid)
        if retrieved is not None:
            return retrieved, "corebluetooth_retrieve"
    return uuid, "uuid_scan"


async def inspect_device(
    uuid: str,
    *,
    timeout: float = DEFAULT_GATT_TIMEOUT,
    model: str = DEFAULT_MODEL,
    ble_device: BLEDevice | None = None,
    client_factory: Callable[..., Any] = BleakClient,
) -> InspectResult:
    """Connect to a device in setup mode and read all registered GATT characteristics."""
    specs = load_characteristics(model)
    values: dict[str, int] = {}
    errors: dict[str, str] = {}

    target, strategy = await _resolve_client_target(
        uuid, ble_device=ble_device, client_factory=client_factory
    )
    started = time.monotonic()

    log_event(
        logger,
        logging.INFO,
        "gatt.inspect.start",
        f"Connecting via GATT to inspect {uuid} (strategy={strategy})",
        data={"uuid": uuid, "timeout_s": timeout, "model": model, "strategy": strategy},
    )

    try:
        async with client_factory(target, timeout=timeout) as client:
            log_event(
                logger,
                logging.INFO,
                "gatt.connect.ok",
                f"Connected to {uuid} for inspect in {time.monotonic() - started:.2f}s",
                data={
                    "uuid": uuid,
                    "strategy": strategy,
                    "connect_elapsed_s": round(max(0.0, time.monotonic() - started), 3),
                },
            )
            for key, spec in specs.items():
                try:
                    raw = await client.read_gatt_char(spec.uuid)
                    values[key] = decode_value(spec, raw)
                except Exception as exc:  # noqa: BLE001 - capture per-characteristic read failures
                    errors[key] = str(exc)
                    log_event(
                        logger,
                        logging.WARNING,
                        "gatt.read_error",
                        f"Failed reading GATT characteristic '{key}' on {uuid}: {exc}",
                        data={"uuid": uuid, "key": key, "char_uuid": spec.uuid, "error": str(exc)},
                    )
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            "gatt.inspect.error",
            f"GATT inspect failed for {uuid}: {exc}",
            data={
                "uuid": uuid,
                "timeout_s": timeout,
                "model": model,
                "strategy": strategy,
                "elapsed_s": round(max(0.0, time.monotonic() - started), 3),
            },
            exc=exc,
        )
        raise

    log_event(
        logger,
        logging.INFO,
        "gatt.inspect.complete",
        f"Completed GATT inspect for {uuid} ({len(values)} read, {len(errors)} error(s))",
        data={
            "uuid": uuid,
            "read_count": len(values),
            "error_count": len(errors),
            "values": values,
            "errors": errors,
        },
    )
    return InspectResult(uuid=uuid, values=values, errors=errors)


async def write_settings(
    uuid: str,
    updates: Mapping[str, int],
    *,
    timeout: float = DEFAULT_GATT_TIMEOUT,
    model: str = DEFAULT_MODEL,
    ble_device: BLEDevice | None = None,
    client_factory: Callable[..., Any] = BleakClient,
) -> dict[str, int]:
    """Validate and write one or more GATT settings in a single BLE connection."""
    if not updates:
        raise ValueError("No settings provided to write")

    # Pre-validate and pre-encode all writes before initiating BLE connection.
    prepared: list[tuple[CharacteristicSpec, int, bytes]] = []
    for key, value in updates.items():
        spec = get_characteristic(key, model=model)
        if not spec.writable:
            raise PermissionError(f"Characteristic '{spec.key}' ({spec.name}) is read-only")
        payload = encode_value(spec, value)
        prepared.append((spec, int(value), payload))

    target, strategy = await _resolve_client_target(
        uuid, ble_device=ble_device, client_factory=client_factory
    )
    started = time.monotonic()

    log_event(
        logger,
        logging.INFO,
        "gatt.write.start",
        f"Writing {len(prepared)} GATT setting(s) to {uuid} (strategy={strategy})",
        data={
            "uuid": uuid,
            "timeout_s": timeout,
            "model": model,
            "strategy": strategy,
            "updates": {
                spec.key: {"value": value, "hex": payload.hex()}
                for spec, value, payload in prepared
            },
        },
    )

    written: dict[str, int] = {}
    try:
        async with client_factory(target, timeout=timeout) as client:
            log_event(
                logger,
                logging.INFO,
                "gatt.connect.ok",
                f"Connected to {uuid} for write in {time.monotonic() - started:.2f}s",
                data={
                    "uuid": uuid,
                    "strategy": strategy,
                    "connect_elapsed_s": round(max(0.0, time.monotonic() - started), 3),
                },
            )
            for spec, value, payload in prepared:
                await client.write_gatt_char(spec.uuid, payload, response=True)
                written[spec.key] = value
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            "gatt.write.error",
            f"GATT write failed for {uuid}: {exc}",
            data={
                "uuid": uuid,
                "timeout_s": timeout,
                "strategy": strategy,
                "elapsed_s": round(max(0.0, time.monotonic() - started), 3),
                "keys": [spec.key for spec, _, _ in prepared],
            },
            exc=exc,
        )
        raise

    log_event(
        logger,
        logging.INFO,
        "gatt.write.complete",
        f"Completed GATT write on {uuid} ({len(written)} setting(s))",
        data={"uuid": uuid, "written": written},
    )
    return written


async def sync_device_time(
    uuid: str,
    *,
    clock_format: int | None = None,
    now: datetime | None = None,
    timeout: float = DEFAULT_GATT_TIMEOUT,
    model: str = DEFAULT_MODEL,
    ble_device: BLEDevice | None = None,
    client_factory: Callable[..., Any] = BleakClient,
) -> dict[str, int]:
    """Write local UTC epoch, timezone offset in minutes, and optional clock format."""
    updates = compute_time_sync_payload(now=now, clock_format=clock_format)
    return await write_settings(
        uuid,
        updates,
        timeout=timeout,
        model=model,
        ble_device=ble_device,
        client_factory=client_factory,
    )
