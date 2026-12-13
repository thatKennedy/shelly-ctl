"""Passive BTHome v2 (0xFCD2) BLE scanner and RSSI/packet-cadence monitor."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import time
from typing import Any

from bleak import BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from bthome_ble import BTHomeBluetoothDeviceData
from bthome_ble.parser import EncryptionScheme
from habluetooth import BluetoothServiceInfoBleak

from shelly_ctl.logging_config import log_event

logger = logging.getLogger(__name__)

BTHOME_SERVICE_UUID = "0000fcd2-0000-1000-8000-00805f9b34fb"
BTHOME_SHORT_UUID = "fcd2"
SHELLY_MANUFACTURER_ID = 0x0BA9


@dataclass(frozen=True)
class BTHomeReading:
    """Decoded single BTHome v2 advertisement payload."""

    uuid: str
    name: str
    rssi: int
    timestamp: float
    seen_at: datetime
    temperature: float | None = None
    humidity: float | None = None
    illuminance: float | None = None
    battery: int | None = None
    packet_id: int | None = None
    encrypted: bool = False
    connectable: bool | None = None
    ble_pairing_mode: bool | None = None
    raw_service_data: bytes = b""


@dataclass
class ScannedDevice:
    """Aggregated state for a discovered Shelly BLU / BTHome device."""

    uuid: str
    name: str
    rssi: int
    temperature: float | None = None
    humidity: float | None = None
    illuminance: float | None = None
    battery: int | None = None
    packet_id: int | None = None
    encrypted: bool = False
    connectable: bool | None = None
    ble_pairing_mode: bool | None = None
    last_seen: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    packet_count: int = 1
    ble_device: BLEDevice | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class MonitorStats:
    """Aggregated RSSI and broadcast-cadence statistics for a single device UUID."""

    uuid: str
    name: str | None
    duration: float
    packet_count: int
    unique_packet_count: int
    rssi_min: int | None
    rssi_avg: float | None
    rssi_max: int | None
    interval_min: float | None
    interval_avg: float | None
    interval_max: float | None
    unique_interval_avg: float | None
    latest_reading: BTHomeReading | None


def _normalize_service_data(service_data: dict[str, bytes]) -> dict[str, bytes]:
    """Normalize service data UUID keys so both short 'fcd2' and full 128-bit UUIDs match."""
    normalized: dict[str, bytes] = {}
    for key, val in service_data.items():
        lower = str(key).lower()
        if lower in {BTHOME_SHORT_UUID, f"0x{BTHOME_SHORT_UUID}"}:
            normalized[BTHOME_SERVICE_UUID] = bytes(val)
        else:
            normalized[lower] = bytes(val)
    return normalized


def _extract_is_connectable(advertisement_data: AdvertisementData) -> bool | None:
    """Extract CoreBluetooth's kCBAdvDataIsConnectable flag when available."""
    platform_data = getattr(advertisement_data, "platform_data", None)
    if not isinstance(platform_data, tuple) or len(platform_data) < 2:
        return None
    adv_dict = platform_data[1]
    if not hasattr(adv_dict, "get"):
        return None
    for key in ("kCBAdvDataIsConnectable", "kCBAdvertisementDataIsConnectable"):
        raw = adv_dict.get(key)
        if raw is not None:
            try:
                return bool(int(raw))
            except (TypeError, ValueError):
                return bool(raw)
    return None


def _extract_ble_pairing_mode(manufacturer_data: dict[int, bytes]) -> bool | None:
    """Detect SBHT-103C `bLE` GATT pairing mode from Shelly 0x0BA9 manufacturer data.

    Shelly's 0x0BA9 payload begins with block type 0x01 followed by a flags byte:
    0x01 in normal / SEt mode, and 0x11 (bit 4 set) in active `bLE` pairing mode.
    """
    payload = manufacturer_data.get(SHELLY_MANUFACTURER_ID)
    if payload is None or len(payload) < 2 or payload[0] != 0x01:
        return None
    return bool(payload[1] & 0x10)


def _extract_numeric(
    entity_values: dict[Any, Any],
    prefix: str,
) -> float | None:
    """Extract a numeric value by exact key match or prefix fallback from SensorUpdate."""
    for key, sensor_val in entity_values.items():
        key_name = getattr(key, "key", str(key))
        if key_name == prefix and isinstance(sensor_val.native_value, (int, float)):
            return float(sensor_val.native_value)
    for key, sensor_val in entity_values.items():
        key_name = getattr(key, "key", str(key))
        if key_name.startswith(f"{prefix}_") and isinstance(sensor_val.native_value, (int, float)):
            return float(sensor_val.native_value)
    return None


def decode_bthome_advertisement(
    device: BLEDevice,
    advertisement_data: AdvertisementData,
    *,
    timestamp: float | None = None,
    seen_at: datetime | None = None,
) -> BTHomeReading | None:
    """Decode a Bleak BLEDevice + AdvertisementData into a BTHomeReading, or None if not BTHome."""
    service_data = _normalize_service_data(advertisement_data.service_data or {})
    if BTHOME_SERVICE_UUID not in service_data:
        return None

    now_mono = time.monotonic() if timestamp is None else timestamp
    now_utc = datetime.now(timezone.utc) if seen_at is None else seen_at

    # Coerce to exact built-in Python types: macOS CoreBluetooth (PyObjC) can surface
    # str/int subclasses (e.g. objc.pyobjc_unicode) that Cython-compiled habluetooth rejects.
    display_name = str(advertisement_data.local_name or device.name or "Unknown BTHome")
    address = str(device.address)
    rssi = int(advertisement_data.rssi)
    tx_power = int(advertisement_data.tx_power) if advertisement_data.tx_power is not None else None
    manufacturer_data = {
        int(company_id): bytes(payload)
        for company_id, payload in (advertisement_data.manufacturer_data or {}).items()
    }
    service_uuids = [str(u).lower() for u in (advertisement_data.service_uuids or [])]
    if BTHOME_SERVICE_UUID not in service_uuids:
        service_uuids.append(BTHOME_SERVICE_UUID)

    connectable = _extract_is_connectable(advertisement_data)
    ble_pairing_mode = _extract_ble_pairing_mode(manufacturer_data)

    service_info = BluetoothServiceInfoBleak(
        name=display_name,
        address=address,
        rssi=rssi,
        manufacturer_data=manufacturer_data,
        service_data=service_data,
        service_uuids=service_uuids,
        source="local",
        device=device,
        advertisement=advertisement_data,
        connectable=bool(connectable),
        time=float(now_mono),
        tx_power=tx_power,
    )

    parser = BTHomeBluetoothDeviceData()
    if not parser.supported(service_info):
        return None

    update = parser.update(service_info)
    encrypted = parser.encryption_scheme != EncryptionScheme.NONE

    temperature = _extract_numeric(update.entity_values, "temperature")
    humidity = _extract_numeric(update.entity_values, "humidity")
    illuminance = _extract_numeric(update.entity_values, "illuminance")
    battery_raw = _extract_numeric(update.entity_values, "battery")
    packet_id_raw = _extract_numeric(update.entity_values, "packet_id")

    battery = int(round(battery_raw)) if battery_raw is not None else None
    packet_id = int(packet_id_raw) if packet_id_raw is not None else None
    if packet_id is None and parser.packet_id is not None:
        packet_id = int(parser.packet_id)

    return BTHomeReading(
        uuid=address,
        name=display_name,
        rssi=rssi,
        timestamp=now_mono,
        seen_at=now_utc,
        temperature=temperature,
        humidity=humidity,
        illuminance=illuminance,
        battery=battery,
        packet_id=packet_id,
        encrypted=encrypted,
        connectable=connectable,
        ble_pairing_mode=ble_pairing_mode,
        raw_service_data=service_data[BTHOME_SERVICE_UUID],
    )


def compute_monitor_stats(
    uuid: str,
    readings: list[BTHomeReading],
    duration: float,
) -> MonitorStats:
    """Compute RSSI and broadcast-interval summary statistics from captured readings."""
    if not readings:
        return MonitorStats(
            uuid=uuid,
            name=None,
            duration=duration,
            packet_count=0,
            unique_packet_count=0,
            rssi_min=None,
            rssi_avg=None,
            rssi_max=None,
            interval_min=None,
            interval_avg=None,
            interval_max=None,
            unique_interval_avg=None,
            latest_reading=None,
        )

    ordered = sorted(readings, key=lambda r: r.timestamp)
    rssi_values = [r.rssi for r in ordered]

    intervals = [
        ordered[i].timestamp - ordered[i - 1].timestamp
        for i in range(1, len(ordered))
    ]

    # Track distinct BTHome broadcasts using packet_id changes when available.
    unique_timestamps: list[float] = []
    last_packet_id: int | None = None
    for reading in ordered:
        if reading.packet_id is None:
            unique_timestamps.append(reading.timestamp)
        elif not unique_timestamps or reading.packet_id != last_packet_id:
            unique_timestamps.append(reading.timestamp)
            last_packet_id = reading.packet_id

    unique_intervals = [
        unique_timestamps[i] - unique_timestamps[i - 1]
        for i in range(1, len(unique_timestamps))
    ]

    latest = ordered[-1]
    return MonitorStats(
        uuid=latest.uuid,
        name=latest.name,
        duration=duration,
        packet_count=len(ordered),
        unique_packet_count=len(unique_timestamps),
        rssi_min=min(rssi_values),
        rssi_avg=sum(rssi_values) / len(rssi_values),
        rssi_max=max(rssi_values),
        interval_min=min(intervals) if intervals else None,
        interval_avg=(sum(intervals) / len(intervals)) if intervals else None,
        interval_max=max(intervals) if intervals else None,
        unique_interval_avg=(
            sum(unique_intervals) / len(unique_intervals) if unique_intervals else None
        ),
        latest_reading=latest,
    )


async def scan_devices(
    timeout: float = 10.0,
    *,
    stop_after: int | None = None,
    on_update: Callable[[str, ScannedDevice, BTHomeReading], None] | None = None,
    scanner_factory: Callable[..., Any] = BleakScanner,
) -> list[ScannedDevice]:
    """Passively scan for Shelly BLU / BTHome v2 advertisements for up to `timeout` seconds."""
    if timeout <= 0:
        raise ValueError("Scan timeout must be greater than 0")
    if stop_after is not None and stop_after < 1:
        raise ValueError("stop_after must be at least 1")

    discovered: dict[str, ScannedDevice] = {}
    stop_event = asyncio.Event()
    started = time.monotonic()
    interrupted = False

    log_event(
        logger,
        logging.INFO,
        "scan.start",
        f"Starting passive BTHome scan (timeout={timeout}s, stop_after={stop_after})",
        data={"timeout_s": timeout, "stop_after": stop_after},
    )

    def _on_detection(device: BLEDevice, advertisement_data: AdvertisementData) -> None:
        if stop_event.is_set():
            return

        try:
            reading = decode_bthome_advertisement(device, advertisement_data)
        except Exception as exc:  # noqa: BLE001 - capture CoreBluetooth/PyObjC decode failures
            log_event(
                logger,
                logging.ERROR,
                "bthome.decode_error",
                f"Failed to decode BLE advertisement from {getattr(device, 'address', 'unknown')}",
                data={
                    "address": str(getattr(device, "address", "")),
                    "name": str(getattr(device, "name", "")),
                },
                exc=exc,
            )
            return

        if reading is None:
            return

        key = reading.uuid.upper()
        existing = discovered.get(key)
        if existing is None:
            event = "discovered"
            scanned = ScannedDevice(
                uuid=reading.uuid,
                name=reading.name,
                rssi=reading.rssi,
                temperature=reading.temperature,
                humidity=reading.humidity,
                illuminance=reading.illuminance,
                battery=reading.battery,
                packet_id=reading.packet_id,
                encrypted=reading.encrypted,
                connectable=reading.connectable,
                ble_pairing_mode=reading.ble_pairing_mode,
                last_seen=reading.seen_at,
                packet_count=1,
                ble_device=device,
            )
            discovered[key] = scanned
            log_event(
                logger,
                logging.INFO,
                "bthome.discovered",
                f"Discovered {scanned.name} ({scanned.uuid}, {scanned.rssi} dBm)",
                data={
                    "uuid": scanned.uuid,
                    "name": scanned.name,
                    "rssi": scanned.rssi,
                    "temperature_c": scanned.temperature,
                    "humidity_pct": scanned.humidity,
                    "illuminance_lx": scanned.illuminance,
                    "battery_pct": scanned.battery,
                    "packet_id": scanned.packet_id,
                    "encrypted": scanned.encrypted,
                    "connectable": scanned.connectable,
                    "ble_pairing_mode": scanned.ble_pairing_mode,
                },
            )
        else:
            event = "updated"
            existing.rssi = reading.rssi
            existing.last_seen = reading.seen_at
            existing.packet_count += 1
            existing.ble_device = device
            if reading.connectable is not None:
                existing.connectable = reading.connectable
            if reading.ble_pairing_mode is not None:
                existing.ble_pairing_mode = reading.ble_pairing_mode
            if reading.name and reading.name != "Unknown BTHome":
                existing.name = reading.name
            if reading.temperature is not None:
                existing.temperature = reading.temperature
            if reading.humidity is not None:
                existing.humidity = reading.humidity
            if reading.illuminance is not None:
                existing.illuminance = reading.illuminance
            if reading.battery is not None:
                existing.battery = reading.battery
            if reading.packet_id is not None:
                existing.packet_id = reading.packet_id
            existing.encrypted = existing.encrypted or reading.encrypted
            scanned = existing
            log_event(
                logger,
                logging.DEBUG,
                "bthome.updated",
                f"Updated {scanned.name} ({scanned.uuid}, pkt #{scanned.packet_count})",
                data={
                    "uuid": scanned.uuid,
                    "rssi": reading.rssi,
                    "packet_id": reading.packet_id,
                    "packet_count": scanned.packet_count,
                    "connectable": scanned.connectable,
                    "ble_pairing_mode": scanned.ble_pairing_mode,
                    "raw_hex": reading.raw_service_data.hex(),
                },
            )

        if on_update is not None:
            on_update(event, scanned, reading)

        if stop_after is not None and len(discovered) >= stop_after:
            stop_event.set()

    try:
        async with scanner_factory(detection_callback=_on_detection):
            if not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=timeout)
                except asyncio.TimeoutError:
                    pass
    except (asyncio.CancelledError, KeyboardInterrupt):
        interrupted = True
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            "scan.error",
            f"Passive scan failed: {exc}",
            data={"timeout_s": timeout, "discovered_so_far": len(discovered)},
            exc=exc,
        )
        raise

    results = sorted(discovered.values(), key=lambda d: d.rssi, reverse=True)
    log_event(
        logger,
        logging.INFO,
        "scan.end",
        f"Passive scan finished ({len(results)} device(s))",
        data={
            "device_count": len(results),
            "elapsed_s": round(max(0.0, time.monotonic() - started), 3),
            "interrupted": interrupted,
            "stopped_early": stop_after is not None and len(results) >= stop_after,
        },
    )
    return results


async def monitor_device(
    uuid: str,
    duration: float = 30.0,
    *,
    on_packet: Callable[[BTHomeReading], None] | None = None,
    scanner_factory: Callable[..., Any] = BleakScanner,
) -> MonitorStats:
    """Passively monitor BTHome v2 advertisements from a specific CoreBluetooth UUID."""
    if duration <= 0:
        raise ValueError("Monitor duration must be greater than 0")

    target = uuid.strip().upper()
    readings: list[BTHomeReading] = []
    started = time.monotonic()
    interrupted = False

    log_event(
        logger,
        logging.INFO,
        "monitor.start",
        f"Monitoring BTHome advertisements from {uuid} ({duration}s)",
        data={"uuid": uuid, "duration_s": duration},
    )

    def _on_detection(device: BLEDevice, advertisement_data: AdvertisementData) -> None:
        if str(device.address).strip().upper() != target:
            return
        try:
            reading = decode_bthome_advertisement(device, advertisement_data)
        except Exception as exc:  # noqa: BLE001 - capture CoreBluetooth/PyObjC decode failures
            log_event(
                logger,
                logging.ERROR,
                "bthome.decode_error",
                f"Failed to decode monitored advertisement from {uuid}",
                data={"uuid": uuid},
                exc=exc,
            )
            return
        if reading is None:
            return
        readings.append(reading)
        log_event(
            logger,
            logging.DEBUG,
            "monitor.packet",
            f"Received packet #{len(readings)} from {uuid}",
            data={
                "uuid": uuid,
                "rssi": reading.rssi,
                "packet_id": reading.packet_id,
                "temperature_c": reading.temperature,
                "humidity_pct": reading.humidity,
                "battery_pct": reading.battery,
            },
        )
        if on_packet is not None:
            on_packet(reading)

    try:
        async with scanner_factory(detection_callback=_on_detection):
            await asyncio.sleep(duration)
    except (asyncio.CancelledError, KeyboardInterrupt):
        interrupted = True
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            "monitor.error",
            f"Monitor failed for {uuid}: {exc}",
            data={"uuid": uuid, "packets_so_far": len(readings)},
            exc=exc,
        )
        raise

    elapsed = max(0.0, time.monotonic() - started)
    stats = compute_monitor_stats(uuid=uuid, readings=readings, duration=elapsed)
    log_event(
        logger,
        logging.INFO,
        "monitor.end",
        f"Monitor finished for {uuid} ({stats.packet_count} packet(s))",
        data={
            "uuid": uuid,
            "elapsed_s": round(elapsed, 3),
            "packet_count": stats.packet_count,
            "unique_packet_count": stats.unique_packet_count,
            "rssi_avg": stats.rssi_avg,
            "interrupted": interrupted,
        },
    )
    return stats
