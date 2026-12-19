"""Pure-Python BTHome v2 advertisement parser and Shelly 0x0BA9 manufacturer decoder.

Implements the unencrypted BTHome v2 specification without C-extension or Rust
dependencies (avoiding arm64-only macOS wheels such as `cryptography` and
`habluetooth` on Intel x86_64 macOS hosts).
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import struct

BTHOME_V2_VERSION = 2
SHELLY_MANUFACTURER_ID = 0x0BA9

_MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}$")


@dataclass(frozen=True)
class BTHomePayload:
    """Decoded fields from a single BTHome v2 service data (0xFCD2) payload."""

    encrypted: bool = False
    trigger_based: bool = False
    packet_id: int | None = None
    battery: int | None = None
    temperature: float | None = None
    humidity: float | None = None
    illuminance: float | None = None
    pressure: float | None = None
    voltage: float | None = None
    button_event: int | None = None
    unknown_object_id: int | None = None


@dataclass(frozen=True)
class ShellyManufacturerData:
    """Decoded fields from Shelly's 0x0BA9 BLE manufacturer data block."""

    flags: int | None = None
    ble_pairing_mode: bool | None = None
    model_id: int | None = None
    ble_mac: str | None = None


# BTHome v2 object specification:
# object_id -> (field_name, byte_length, struct_format_or_special, scale)
# Special formats: "uint24" (3-byte unsigned little-endian), "int24" (3-byte signed LE).
_BTHOME_V2_OBJECTS: dict[int, tuple[str | None, int, str, float]] = {
    0x00: ("packet_id", 1, "<B", 1.0),
    0x01: ("battery", 1, "<B", 1.0),
    0x02: ("temperature", 2, "<h", 0.01),
    0x03: ("humidity", 2, "<H", 0.01),
    0x04: ("pressure", 3, "uint24", 0.01),
    0x05: ("illuminance", 3, "uint24", 0.01),
    0x06: (None, 2, "<H", 0.01),  # mass (kg)
    0x07: (None, 2, "<H", 0.01),  # mass (lb)
    0x08: (None, 2, "<h", 0.01),  # dewpoint
    0x09: (None, 1, "<B", 1.0),   # count (uint8)
    0x0A: (None, 3, "uint24", 0.001),  # energy
    0x0B: (None, 3, "uint24", 0.01),   # power
    0x0C: ("voltage", 2, "<H", 0.001),
    0x0D: (None, 2, "<H", 1.0),   # pm2.5
    0x0E: (None, 2, "<H", 1.0),   # pm10
    0x0F: (None, 1, "<B", 1.0),   # generic boolean
    0x10: (None, 1, "<B", 1.0),   # power binary
    0x11: (None, 1, "<B", 1.0),   # opening
    0x12: (None, 2, "<H", 1.0),   # co2
    0x13: (None, 2, "<H", 1.0),   # tvoc
    0x14: (None, 2, "<H", 0.01),  # moisture (uint16)
    0x15: (None, 1, "<B", 1.0),   # battery_low
    0x16: (None, 1, "<B", 1.0),   # battery_charging
    0x17: (None, 1, "<B", 1.0),   # carbon_monoxide
    0x18: (None, 1, "<B", 1.0),   # cold
    0x19: (None, 1, "<B", 1.0),   # connectivity
    0x1A: (None, 1, "<B", 1.0),   # door
    0x1B: (None, 1, "<B", 1.0),   # garage_door
    0x1C: (None, 1, "<B", 1.0),   # gas
    0x1D: (None, 1, "<B", 1.0),   # heat
    0x1E: (None, 1, "<B", 1.0),   # light
    0x1F: (None, 1, "<B", 1.0),   # lock
    0x20: (None, 1, "<B", 1.0),   # moisture binary
    0x21: (None, 1, "<B", 1.0),   # motion
    0x22: (None, 1, "<B", 1.0),   # moving
    0x23: (None, 1, "<B", 1.0),   # occupancy
    0x24: (None, 1, "<B", 1.0),   # plug
    0x25: (None, 1, "<B", 1.0),   # presence
    0x26: (None, 1, "<B", 1.0),   # problem
    0x27: (None, 1, "<B", 1.0),   # running
    0x28: (None, 1, "<B", 1.0),   # safety
    0x29: (None, 1, "<B", 1.0),   # smoke
    0x2A: (None, 1, "<B", 1.0),   # sound
    0x2B: (None, 1, "<B", 1.0),   # tamper
    0x2C: (None, 1, "<B", 1.0),   # vibration
    0x2D: (None, 1, "<B", 1.0),   # window
    0x2E: ("humidity", 1, "<B", 1.0),
    0x2F: (None, 1, "<B", 1.0),   # moisture (uint8)
    0x3A: ("button_event", 1, "<B", 1.0),
    0x3C: (None, 2, "<H", 1.0),   # dimmer event
    0x3D: (None, 2, "<H", 1.0),   # count (uint16)
    0x3E: (None, 4, "<I", 1.0),   # count (uint32)
    0x3F: (None, 2, "<h", 0.1),   # rotation
    0x40: (None, 2, "<H", 1.0),   # distance (mm)
    0x41: (None, 2, "<H", 0.1),   # distance (m)
    0x42: (None, 3, "uint24", 0.001),  # duration
    0x43: (None, 2, "<H", 0.001),  # current
    0x44: (None, 2, "<H", 0.01),   # speed
    0x45: ("temperature", 2, "<h", 0.1),
    0x46: (None, 1, "<B", 0.1),    # uv_index
    0x47: (None, 2, "<H", 0.1),    # volume (L)
    0x48: (None, 2, "<H", 1.0),    # volume (mL)
    0x49: (None, 2, "<H", 0.001),  # volume flow rate
    0x4A: ("voltage", 2, "<H", 0.1),
    0x4B: (None, 3, "uint24", 0.001),  # gas
    0x4C: (None, 4, "<I", 0.001),  # gas
    0x4D: (None, 4, "<I", 0.001),  # energy
    0x4E: (None, 4, "<I", 0.001),  # volume
    0x4F: (None, 4, "<I", 0.001),  # water
    0x50: (None, 4, "<I", 1.0),    # timestamp
    0x51: (None, 2, "<H", 0.001),  # acceleration
    0x52: (None, 2, "<H", 0.001),  # gyroscope
    0x57: ("temperature", 1, "<b", 1.0),
    0x58: ("temperature", 1, "<b", 0.35),
    0xF0: (None, 2, "<H", 1.0),    # device_type_id
    0xF1: (None, 4, "<I", 1.0),    # firmware_version (uint32)
    0xF2: (None, 3, "uint24", 1.0),  # firmware_version (uint24)
}


def _unpack_value(raw: bytes, fmt: str) -> int:
    if fmt == "uint24":
        return int.from_bytes(raw, "little", signed=False)
    if fmt == "int24":
        return int.from_bytes(raw, "little", signed=True)
    return int(struct.unpack(fmt, raw)[0])


def parse_bthome_v2(payload: bytes | bytearray) -> BTHomePayload | None:
    """Parse a raw BTHome v2 service data (0xFCD2) payload.

    Returns ``None`` if the payload is empty or not BTHome version 2.
    For encrypted frames (``device_info & 0x01``), bails immediately with
    ``encrypted=True`` so ciphertext is never misparsed as sensor data.
    On an unknown object ID or truncated object, stops parsing the rest of the
    frame while preserving all already-decoded fields.
    """
    data = bytes(payload)
    if not data:
        return None

    device_info = data[0]
    version = (device_info >> 5) & 0x07
    if version != BTHOME_V2_VERSION:
        return None

    encrypted = bool(device_info & 0x01)
    trigger_based = bool(device_info & 0x04)

    # Bail immediately on encrypted payloads: never interpret ciphertext bytes.
    if encrypted:
        return BTHomePayload(encrypted=True, trigger_based=trigger_based)

    packet_id: int | None = None
    battery: int | None = None
    temperature: float | None = None
    humidity: float | None = None
    illuminance: float | None = None
    pressure: float | None = None
    voltage: float | None = None
    button_event: int | None = None
    unknown_object_id: int | None = None

    pos = 1
    total = len(data)
    while pos < total:
        obj_id = data[pos]
        pos += 1

        spec = _BTHOME_V2_OBJECTS.get(obj_id)
        if spec is None:
            # BTHome v2 has no explicit per-object length prefix; stop safely
            # so already-decoded ascending object IDs stay intact.
            unknown_object_id = obj_id
            break

        field_name, byte_len, fmt, scale = spec
        if pos + byte_len > total:
            break

        raw_val = _unpack_value(data[pos : pos + byte_len], fmt)
        pos += byte_len

        if field_name is None:
            continue

        if field_name == "packet_id" and packet_id is None:
            packet_id = raw_val
        elif field_name == "battery" and battery is None:
            battery = raw_val
        elif field_name == "button_event" and button_event is None:
            button_event = raw_val
        elif field_name == "temperature" and temperature is None:
            temperature = round(raw_val * scale, 4)
        elif field_name == "humidity" and humidity is None:
            humidity = round(raw_val * scale, 4)
        elif field_name == "illuminance" and illuminance is None:
            illuminance = round(raw_val * scale, 4)
        elif field_name == "pressure" and pressure is None:
            pressure = round(raw_val * scale, 4)
        elif field_name == "voltage" and voltage is None:
            voltage = round(raw_val * scale, 4)

    return BTHomePayload(
        encrypted=False,
        trigger_based=trigger_based,
        packet_id=packet_id,
        battery=battery,
        temperature=temperature,
        humidity=humidity,
        illuminance=illuminance,
        pressure=pressure,
        voltage=voltage,
        button_event=button_event,
        unknown_object_id=unknown_object_id,
    )


def parse_shelly_manufacturer_data(payload: bytes | bytearray | None) -> ShellyManufacturerData:
    """Parse Shelly's 0x0BA9 manufacturer data blocks.

    Known fixed-length block types:
      - 0x01: 2-byte little-endian flags (bit 0x10 set -> active `bLE` pairing mode)
      - 0x0A: 6-byte little-endian hardware BLE MAC address
      - 0x0B: 2-byte little-endian model / device ID
    """
    if not payload:
        return ShellyManufacturerData()

    data = bytes(payload)
    flags: int | None = None
    ble_pairing_mode: bool | None = None
    model_id: int | None = None
    ble_mac: str | None = None

    pos = 0
    total = len(data)
    while pos < total:
        block_type = data[pos]
        pos += 1

        if block_type == 0x01:
            if pos + 2 <= total:
                flags = int.from_bytes(data[pos : pos + 2], "little", signed=False)
                ble_pairing_mode = bool(flags & 0x0010)
                pos += 2
            elif pos + 1 <= total:
                flags = data[pos]
                ble_pairing_mode = bool(flags & 0x10)
                pos += 1
            else:
                break
        elif block_type == 0x0A:
            if pos + 6 <= total:
                mac_bytes = data[pos : pos + 6][::-1]
                ble_mac = ":".join(f"{b:02X}" for b in mac_bytes)
                pos += 6
            else:
                break
        elif block_type == 0x0B:
            if pos + 2 <= total:
                model_id = int.from_bytes(data[pos : pos + 2], "little", signed=False)
                pos += 2
            else:
                break
        else:
            # Unknown Shelly manufacturer block type; stop safely without misaligning.
            break

    return ShellyManufacturerData(
        flags=flags,
        ble_pairing_mode=ble_pairing_mode,
        model_id=model_id,
        ble_mac=ble_mac,
    )


def extract_mac_from_address(address: str | None) -> str | None:
    """Return canonical uppercase XX:XX:XX:XX:XX:XX if `address` is a BLE MAC (e.g. Linux/BlueZ)."""
    if not address:
        return None
    cleaned = str(address).strip()
    if _MAC_RE.match(cleaned):
        return cleaned.upper()
    return None
