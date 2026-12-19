"""Unit tests for the pure-Python BTHome v2 parser and Shelly 0x0BA9 decoder."""

from __future__ import annotations

import pytest

from shelly_ctl.bthome import (
    extract_mac_from_address,
    parse_bthome_v2,
    parse_shelly_manufacturer_data,
)


def test_parse_bthome_v2_all_common_sensor_ids() -> None:
    # Header 0x40 (v2, unencrypted), packet_id=42, battery=98, temp=-18.45 C (0x02),
    # humidity=54.32% (0x03), illuminance=1234.56 lx (0x05)
    payload = (
        bytes([0x40])
        + bytes([0x00, 42])
        + bytes([0x01, 98])
        + bytes([0x02]) + (-1845).to_bytes(2, "little", signed=True)
        + bytes([0x03]) + (5432).to_bytes(2, "little", signed=False)
        + bytes([0x05]) + (123456).to_bytes(3, "little", signed=False)
    )
    parsed = parse_bthome_v2(payload)
    assert parsed is not None
    assert parsed.encrypted is False
    assert parsed.trigger_based is False
    assert parsed.packet_id == 42
    assert parsed.battery == 98
    assert parsed.temperature == pytest.approx(-18.45)
    assert parsed.humidity == pytest.approx(54.32)
    assert parsed.illuminance == pytest.approx(1234.56)
    assert parsed.unknown_object_id is None


def test_parse_bthome_v2_shelly_compact_ids_and_button() -> None:
    # Shelly BLU H&T / Display ZB commonly emit 0x2E (uint8 humidity) + 0x45 (int16 * 0.1 temp)
    # and 0x3A (button event) in SEt bursts.
    payload = (
        bytes([0x44])  # v2, trigger-based=True, encrypted=False
        + bytes([0x00, 200])
        + bytes([0x01, 100])
        + bytes([0x2E, 41])
        + bytes([0x3A, 1])
        + bytes([0x45]) + (-195).to_bytes(2, "little", signed=True)
    )
    parsed = parse_bthome_v2(payload)
    assert parsed is not None
    assert parsed.encrypted is False
    assert parsed.trigger_based is True
    assert parsed.packet_id == 200
    assert parsed.battery == 100
    assert parsed.humidity == pytest.approx(41.0)
    assert parsed.button_event == 1
    assert parsed.temperature == pytest.approx(-19.5)


def test_parse_bthome_v2_bails_immediately_on_encrypted_frames() -> None:
    # Encrypted header (0x41) followed by bytes that *look* like valid 0x00/0x01/0x02 objects
    ciphertext = bytes([0x41, 0x00, 0x09, 0x01, 0x64, 0x02, 0x9C, 0x08])
    parsed = parse_bthome_v2(ciphertext)
    assert parsed is not None
    assert parsed.encrypted is True
    assert parsed.packet_id is None
    assert parsed.battery is None
    assert parsed.temperature is None
    assert parsed.humidity is None


def test_parse_bthome_v2_stops_cleanly_on_unknown_object_id_and_truncation() -> None:
    # Valid packet_id + battery + temperature, then unknown object ID 0xFE followed by junk
    payload = (
        bytes([0x40, 0x00, 12, 0x01, 87])
        + bytes([0x02]) + (2150).to_bytes(2, "little", signed=True)
        + bytes([0xFE, 0x03, 0xE8, 0x03])  # 0x03 after unknown 0xFE must NOT be parsed as humidity
    )
    parsed = parse_bthome_v2(payload)
    assert parsed is not None
    assert parsed.packet_id == 12
    assert parsed.battery == 87
    assert parsed.temperature == pytest.approx(21.50)
    assert parsed.humidity is None
    assert parsed.unknown_object_id == 0xFE

    # Truncated temperature (only 1 byte instead of 2) preserves earlier battery
    truncated = bytes([0x40, 0x01, 90, 0x02, 0x10])
    parsed_trunc = parse_bthome_v2(truncated)
    assert parsed_trunc is not None
    assert parsed_trunc.battery == 90
    assert parsed_trunc.temperature is None

    # Empty or wrong BTHome version (v1 = 0x20) returns None
    assert parse_bthome_v2(b"") is None
    assert parse_bthome_v2(bytes([0x20, 0x01, 0x64])) is None


def test_parse_shelly_manufacturer_data_real_sbht_103c_captures() -> None:
    # Verified live captures from SBHT-103C (C0:2C:ED:43:A2:64)
    normal = parse_shelly_manufacturer_data(bytes.fromhex("0101000b0c000a64a243ed2cc0"))
    assert normal.flags == 0x0001
    assert normal.ble_pairing_mode is False
    assert normal.model_id == 0x000C
    assert normal.ble_mac == "C0:2C:ED:43:A2:64"

    ble_mode = parse_shelly_manufacturer_data(bytes.fromhex("0111000b0c000a64a243ed2cc0"))
    assert ble_mode.flags == 0x0011
    assert ble_mode.ble_pairing_mode is True
    assert ble_mode.model_id == 0x000C
    assert ble_mode.ble_mac == "C0:2C:ED:43:A2:64"

    # Missing 0x0a block degrades gracefully to ble_mac=None
    no_mac = parse_shelly_manufacturer_data(bytes.fromhex("0101000b0c00"))
    assert no_mac.ble_pairing_mode is False
    assert no_mac.model_id == 0x000C
    assert no_mac.ble_mac is None

    # Empty / None payload
    assert parse_shelly_manufacturer_data(None).ble_mac is None
    assert parse_shelly_manufacturer_data(b"").ble_pairing_mode is None


def test_extract_mac_from_address() -> None:
    assert extract_mac_from_address("c0:2c:ed:43:a2:64") == "C0:2C:ED:43:A2:64"
    assert extract_mac_from_address("040FE5FB-C35F-4F1D-E6D3-773F3D078438") is None
    assert extract_mac_from_address(None) is None
