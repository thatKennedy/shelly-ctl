"""GATT characteristic registry, little-endian codecs, and async BleakClient helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from functools import lru_cache
from importlib import resources
import logging
import re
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
DEFAULT_GATT_TIMEOUT = 30.0
DEFAULT_POST_WRITE_SETTLE_SECONDS = 1.0

DIAGNOSTIC_GATT_UUIDS: dict[str, str] = {
    "firmware_revision": "00002a26-0000-1000-8000-00805f9b34fb",
    "time_sync_enable": "317c7868-5889-4572-b6ef-2c436ee5a92a",
}

_FW_SEMVER_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


class TimeSyncMode(str, Enum):
    """Strategy for writing timezone offsets during `sync-time`."""

    AUTO = "auto"
    STANDARD = "standard"
    LOCAL_EPOCH = "local-epoch"


def parse_firmware_version(revision: str | None) -> tuple[int, int, int] | None:
    """Extract (major, minor, patch) from a Shelly firmware revision string."""
    if not revision:
        return None
    match = _FW_SEMVER_RE.search(revision)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def needs_unsigned_offset_workaround(
    firmware_revision: str | None,
    offset_minutes: int,
) -> bool:
    """Return True if firmware interprets negative int16 utc_offset as unsigned uint16.

    Verified on SBHT-103C firmware 251118/v1.1.9@a05b3137: negative utc_offset (-300 min)
    is added as uint16 (65236 min = 45d 7h 16m), shifting 12h displays by +16 minutes.
    """
    if offset_minutes >= 0:
        return False
    version = parse_firmware_version(firmware_revision)
    return version is not None and version < (1, 2, 0)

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
    raw_hex: dict[str, str] = field(default_factory=dict)
    diagnostics: dict[str, str] = field(default_factory=dict)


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
    local_epoch: bool = False,
) -> dict[str, int]:
    """Compute GATT time sync values (UNIX epoch, UTC offset mins, optional clock format).

    When `local_epoch=True`, the local UTC offset is baked directly into `unix_time` and
    `utc_offset` is set to `0` to work around firmware v1.1.x treating negative `utc_offset`
    values as unsigned 16-bit integers.
    """
    if now is None:
        current = datetime.now().astimezone()
    elif now.tzinfo is None:
        current = now.astimezone()
    else:
        current = now

    utc_offset_delta = current.utcoffset()
    offset_minutes = int(round(utc_offset_delta.total_seconds() / 60)) if utc_offset_delta else 0
    utc_epoch = int(current.timestamp())

    if local_epoch:
        payload: dict[str, int] = {
            "unix_time": utc_epoch + offset_minutes * 60,
            "utc_offset": 0,
        }
    else:
        payload = {
            "unix_time": utc_epoch,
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
    raw_hex: dict[str, str] = {}
    diagnostics: dict[str, str] = {}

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
                raw_bytes: bytes | None = None
                try:
                    raw_bytes = bytes(await client.read_gatt_char(spec.uuid))
                    raw_hex[key] = raw_bytes.hex()
                    values[key] = decode_value(spec, raw_bytes)
                except Exception as exc:  # noqa: BLE001 - capture per-characteristic read failures
                    errors[key] = str(exc)
                    err_data: dict[str, Any] = {
                        "uuid": uuid,
                        "key": key,
                        "char_uuid": spec.uuid,
                        "error": str(exc),
                    }
                    if raw_bytes is not None:
                        err_data["raw_hex"] = raw_bytes.hex()
                        err_data["byte_len"] = len(raw_bytes)
                    log_event(
                        logger,
                        logging.WARNING,
                        "gatt.read_error",
                        f"Failed reading GATT characteristic '{key}' on {uuid}: {exc}",
                        data=err_data,
                    )

            # Best-effort read of firmware revision and time_sync_enable for diagnostics.
            for diag_key, diag_uuid in DIAGNOSTIC_GATT_UUIDS.items():
                try:
                    diag_raw = bytes(await client.read_gatt_char(diag_uuid))
                except Exception:  # noqa: BLE001 - optional diagnostic characteristics
                    continue
                if diag_key == "firmware_revision":
                    decoded_text = diag_raw.decode("utf-8", errors="replace").strip("\x00 ")
                    diagnostics[diag_key] = decoded_text or diag_raw.hex()
                elif len(diag_raw) == 1:
                    diagnostics[diag_key] = f"{diag_raw[0]} (0x{diag_raw.hex()})"
                else:
                    diagnostics[diag_key] = f"0x{diag_raw.hex()} ({len(diag_raw)}B)"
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
            "raw_hex": raw_hex,
            "diagnostics": diagnostics,
            "errors": errors,
        },
    )
    return InspectResult(
        uuid=uuid,
        values=values,
        errors=errors,
        raw_hex=raw_hex,
        diagnostics=diagnostics,
    )


def _prepare_updates(
    updates: Mapping[str, int],
    *,
    model: str = DEFAULT_MODEL,
) -> list[tuple[CharacteristicSpec, int, bytes]]:
    """Pre-validate and pre-encode GATT setting writes before opening a BLE connection."""
    if not updates:
        raise ValueError("No settings provided to write")
    prepared: list[tuple[CharacteristicSpec, int, bytes]] = []
    for key, value in updates.items():
        spec = get_characteristic(key, model=model)
        if not spec.writable:
            raise PermissionError(f"Characteristic '{spec.key}' ({spec.name}) is read-only")
        payload = encode_value(spec, value)
        prepared.append((spec, int(value), payload))
    return prepared


async def _write_and_verify_on_client(
    client: Any,
    uuid: str,
    prepared: list[tuple[CharacteristicSpec, int, bytes]],
    *,
    verify: bool,
    effective_settle: float,
) -> tuple[dict[str, int], dict[str, dict[str, Any]]]:
    """Perform before-read, GATT write, post-write settle, and read-back verification."""
    written: dict[str, int] = {}
    before_snapshots: dict[str, tuple[str | None, int | None, int | None]] = {}
    verification: dict[str, dict[str, Any]] = {}

    if verify:
        for spec, _value, _payload in prepared:
            try:
                before_raw = bytes(await client.read_gatt_char(spec.uuid))
                try:
                    before_val: int | None = decode_value(spec, before_raw)
                except ValueError:
                    before_val = None
                before_snapshots[spec.key] = (before_raw.hex(), len(before_raw), before_val)
            except Exception:  # noqa: BLE001 - before-read is diagnostic best-effort
                before_snapshots[spec.key] = (None, None, None)

    for spec, value, payload in prepared:
        await client.write_gatt_char(spec.uuid, payload, response=True)
        written[spec.key] = value

    if effective_settle > 0:
        await asyncio.sleep(effective_settle)

    if verify:
        for spec, value, payload in prepared:
            before_hex, before_len, before_val = before_snapshots.get(
                spec.key, (None, None, None)
            )
            after_hex: str | None = None
            after_len: int | None = None
            after_val: int | None = None
            read_error: str | None = None
            try:
                after_raw = bytes(await client.read_gatt_char(spec.uuid))
                after_hex = after_raw.hex()
                after_len = len(after_raw)
                try:
                    after_val = decode_value(spec, after_raw)
                except ValueError as exc:
                    read_error = str(exc)
            except Exception as exc:  # noqa: BLE001 - capture post-write read-back failures
                read_error = str(exc)

            clock_delta_s: int | None = None
            if spec.key == "unix_time" and after_val is not None:
                clock_delta_s = after_val - value
                matched = abs(clock_delta_s) <= 5
            else:
                matched = after_val == value

            entry: dict[str, Any] = {
                "before_hex": before_hex,
                "before_len": before_len,
                "before_value": before_val,
                "written_hex": payload.hex(),
                "written_value": value,
                "after_hex": after_hex,
                "after_len": after_len,
                "after_value": after_val,
                "matched": matched,
                "settle_s": effective_settle,
            }
            if clock_delta_s is not None:
                entry["clock_delta_s"] = clock_delta_s
            if read_error is not None:
                entry["read_error"] = read_error
            verification[spec.key] = entry

            if matched:
                log_event(
                    logger,
                    logging.INFO,
                    "gatt.write.verify",
                    f"Verified '{spec.key}' on {uuid}: {after_hex} ({after_val})",
                    data={"uuid": uuid, "key": spec.key, **entry},
                )
            else:
                log_event(
                    logger,
                    logging.WARNING,
                    "gatt.write.mismatch",
                    f"Read-back mismatch for '{spec.key}' on {uuid}: "
                    f"wrote {payload.hex()} ({value}), read back {after_hex} ({after_val})",
                    data={"uuid": uuid, "key": spec.key, **entry},
                )

    return written, verification


async def write_settings(
    uuid: str,
    updates: Mapping[str, int],
    *,
    timeout: float = DEFAULT_GATT_TIMEOUT,
    model: str = DEFAULT_MODEL,
    ble_device: BLEDevice | None = None,
    verify: bool = True,
    settle_seconds: float | None = None,
    client_factory: Callable[..., Any] = BleakClient,
) -> dict[str, int]:
    """Validate and write one or more GATT settings in a single BLE connection."""
    prepared = _prepare_updates(updates, model=model)

    target, strategy = await _resolve_client_target(
        uuid, ble_device=ble_device, client_factory=client_factory
    )
    effective_settle = (
        DEFAULT_POST_WRITE_SETTLE_SECONDS
        if (settle_seconds is None and client_factory is BleakClient)
        else max(0.0, float(settle_seconds or 0.0))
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
            "settle_s": effective_settle,
            "updates": {
                spec.key: {"value": value, "hex": payload.hex()}
                for spec, value, payload in prepared
            },
        },
    )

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
            written, verification = await _write_and_verify_on_client(
                client,
                uuid,
                prepared,
                verify=verify,
                effective_settle=effective_settle,
            )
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
        data={"uuid": uuid, "written": written, "verification": verification},
    )
    return written


async def sync_device_time(
    uuid: str,
    *,
    clock_format: int | None = None,
    now: datetime | None = None,
    tz_mode: TimeSyncMode = TimeSyncMode.AUTO,
    timeout: float = DEFAULT_GATT_TIMEOUT,
    model: str = DEFAULT_MODEL,
    ble_device: BLEDevice | None = None,
    verify: bool = True,
    settle_seconds: float | None = None,
    client_factory: Callable[..., Any] = BleakClient,
) -> dict[str, int]:
    """Write local UTC epoch, timezone offset in minutes, and optional clock format.

    In `TimeSyncMode.AUTO`, checks firmware revision (`2A26`) over the same BLE connection
    when the local UTC offset is negative and applies the `local-epoch` workaround for
    firmware `< 1.2.0` (which misinterprets negative `int16` `utc_offset` as `uint16`).
    """
    standard_updates = compute_time_sync_payload(now=now, clock_format=clock_format, local_epoch=False)
    if tz_mode is TimeSyncMode.LOCAL_EPOCH:
        updates = compute_time_sync_payload(now=now, clock_format=clock_format, local_epoch=True)
        return await write_settings(
            uuid,
            updates,
            timeout=timeout,
            model=model,
            ble_device=ble_device,
            verify=verify,
            settle_seconds=settle_seconds,
            client_factory=client_factory,
        )

    if tz_mode is TimeSyncMode.STANDARD or standard_updates["utc_offset"] >= 0:
        return await write_settings(
            uuid,
            standard_updates,
            timeout=timeout,
            model=model,
            ble_device=ble_device,
            verify=verify,
            settle_seconds=settle_seconds,
            client_factory=client_factory,
        )

    # Pre-validate clock_format/keys before opening BLE connection.
    _prepare_updates(standard_updates, model=model)

    target, strategy = await _resolve_client_target(
        uuid, ble_device=ble_device, client_factory=client_factory
    )
    effective_settle = (
        DEFAULT_POST_WRITE_SETTLE_SECONDS
        if (settle_seconds is None and client_factory is BleakClient)
        else max(0.0, float(settle_seconds or 0.0))
    )
    started = time.monotonic()

    try:
        async with client_factory(target, timeout=timeout) as client:
            log_event(
                logger,
                logging.INFO,
                "gatt.connect.ok",
                f"Connected to {uuid} for time sync in {time.monotonic() - started:.2f}s",
                data={
                    "uuid": uuid,
                    "strategy": strategy,
                    "connect_elapsed_s": round(max(0.0, time.monotonic() - started), 3),
                },
            )

            fw_rev: str | None = None
            try:
                fw_raw = bytes(await client.read_gatt_char(DIAGNOSTIC_GATT_UUIDS["firmware_revision"]))
                fw_rev = fw_raw.decode("utf-8", errors="replace").strip("\x00 ") or None
            except Exception:  # noqa: BLE001 - optional firmware detection
                fw_rev = None

            use_local = needs_unsigned_offset_workaround(fw_rev, standard_updates["utc_offset"])
            updates = compute_time_sync_payload(
                now=now,
                clock_format=clock_format,
                local_epoch=use_local,
            )
            prepared = _prepare_updates(updates, model=model)

            if use_local:
                log_event(
                    logger,
                    logging.INFO,
                    "gatt.time_sync.workaround",
                    f"Applied local-epoch workaround for firmware '{fw_rev}' "
                    f"(baked {standard_updates['utc_offset']:+d} min into unix_time, utc_offset=0)",
                    data={
                        "uuid": uuid,
                        "firmware_revision": fw_rev,
                        "original_utc_offset": standard_updates["utc_offset"],
                        "effective_utc_offset": 0,
                        "local_epoch": updates["unix_time"],
                    },
                )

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
                    "settle_s": effective_settle,
                    "tz_mode": "local-epoch" if use_local else "standard",
                    "firmware_revision": fw_rev,
                    "updates": {
                        spec.key: {"value": value, "hex": payload.hex()}
                        for spec, value, payload in prepared
                    },
                },
            )

            written, verification = await _write_and_verify_on_client(
                client,
                uuid,
                prepared,
                verify=verify,
                effective_settle=effective_settle,
            )
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            "gatt.write.error",
            f"GATT time sync failed for {uuid}: {exc}",
            data={
                "uuid": uuid,
                "timeout_s": timeout,
                "strategy": strategy,
                "elapsed_s": round(max(0.0, time.monotonic() - started), 3),
                "keys": list(standard_updates.keys()),
            },
            exc=exc,
        )
        raise

    log_event(
        logger,
        logging.INFO,
        "gatt.write.complete",
        f"Completed GATT time sync on {uuid} ({len(written)} setting(s))",
        data={"uuid": uuid, "written": written, "verification": verification},
    )
    return written
