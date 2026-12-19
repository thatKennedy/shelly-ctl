"""Unit tests for responsive scan renderers and machine-readable serializers."""

from __future__ import annotations

from datetime import datetime, timezone
import json

from bleak.exc import BleakError
import pytest
from rich.console import Console

from shelly_ctl.output import (
    SCHEMA_VERSION,
    ScanFormat,
    render_scan_cards,
    render_scan_table,
    resolve_scan_format,
    serialize_error_json,
    serialize_scan_complete_jsonl,
    serialize_scan_event_jsonl,
    serialize_scan_json,
    serialize_scan_tsv,
    serialize_scan_uuids,
)
from shelly_ctl.scanner import BTHomeReading, ScannedDevice

FULL_UUID = "040FE5FB-C35F-4F1D-E6D3-773F3D07A1B2"


def _sample_device(
    *,
    illuminance: float | None = None,
    encrypted: bool = False,
    ble_mac: str | None = "C0:2C:ED:43:A2:64",
) -> ScannedDevice:
    return ScannedDevice(
        uuid=FULL_UUID,
        name="SBHT-103C",
        rssi=-79,
        temperature=None if encrypted else 21.4,
        humidity=None if encrypted else 31.2,
        illuminance=illuminance,
        battery=None if encrypted else 100,
        packet_id=19,
        encrypted=encrypted,
        ble_mac=ble_mac,
        last_seen=datetime(2026, 12, 13, 13, 46, 10, tzinfo=timezone.utc),
        packet_count=4,
    )


def test_resolve_scan_format_matrix() -> None:
    assert resolve_scan_format(ScanFormat.AUTO, is_tty=False, width=140) is ScanFormat.JSON
    assert resolve_scan_format(ScanFormat.AUTO, is_tty=False, width=80) is ScanFormat.JSON
    assert resolve_scan_format(ScanFormat.AUTO, is_tty=True, width=80) is ScanFormat.CARDS
    assert resolve_scan_format(ScanFormat.AUTO, is_tty=True, width=109) is ScanFormat.CARDS
    assert resolve_scan_format(ScanFormat.AUTO, is_tty=True, width=110) is ScanFormat.TABLE
    assert resolve_scan_format(ScanFormat.AUTO, is_tty=True, width=140) is ScanFormat.TABLE

    # Explicit overrides always win regardless of TTY or width
    assert resolve_scan_format(ScanFormat.TABLE, is_tty=False, width=80) is ScanFormat.TABLE
    assert resolve_scan_format(ScanFormat.CARDS, is_tty=True, width=160) is ScanFormat.CARDS
    assert resolve_scan_format(ScanFormat.TSV, is_tty=True, width=120) is ScanFormat.TSV
    assert resolve_scan_format(ScanFormat.UUIDS, is_tty=True, width=120) is ScanFormat.UUIDS
    assert resolve_scan_format(ScanFormat.JSONL, is_tty=True, width=120) is ScanFormat.JSONL


def test_render_scan_cards_and_table_preserve_uuid_at_80_columns() -> None:
    dev = _sample_device(illuminance=None)

    cards_console = Console(width=80, record=True, force_terminal=False)
    cards_console.print(render_scan_cards([dev], title="Discovered 1 Shelly BLU / BTHome device"))
    cards_text = cards_console.export_text()
    assert FULL_UUID in cards_text
    assert "SBHT-103C" in cards_text
    assert "21.40 °C" in cards_text
    assert "31.2 %" in cards_text
    assert "100%" in cards_text
    assert "-79 dBm" in cards_text
    assert "4 (id=19)" in cards_text
    assert "Lux:" not in cards_text
    assert "…" not in cards_text

    table_console_80 = Console(width=80, record=True, force_terminal=False)
    table_console_80.print(render_scan_table([dev]))
    assert FULL_UUID in table_console_80.export_text()


def test_render_scan_table_dynamically_toggles_lux_column() -> None:
    no_lux = Console(width=120, record=True, force_terminal=False)
    no_lux.print(render_scan_table([_sample_device(illuminance=None)]))
    no_lux_text = no_lux.export_text()
    assert FULL_UUID in no_lux_text
    assert "Lux" not in no_lux_text

    with_lux = Console(width=120, record=True, force_terminal=False)
    with_lux.print(render_scan_table([_sample_device(illuminance=245.5)]))
    with_lux_text = with_lux.export_text()
    assert FULL_UUID in with_lux_text
    assert "Lux" in with_lux_text
    assert "245.5 lx" in with_lux_text


def test_render_scan_cards_handles_encrypted_and_markup_chars() -> None:
    dev = _sample_device(encrypted=True)
    dev.name = "SBHT-[test]"
    c = Console(width=80, record=True, force_terminal=False)
    c.print(render_scan_cards([dev]))
    text = c.export_text()
    assert "SBHT-[test]" in text
    assert FULL_UUID in text
    assert "encrypted" in text


def test_render_and_serialize_ble_pairing_mode_badge() -> None:
    dev = _sample_device()
    dev.ble_pairing_mode = True

    c_cards = Console(width=80, record=True, force_terminal=False)
    c_cards.print(render_scan_cards([dev]))
    assert "[bLE]" in c_cards.export_text()

    c_table = Console(width=120, record=True, force_terminal=False)
    c_table.print(render_scan_table([dev]))
    assert "[bLE]" in c_table.export_text()

    data = json.loads(serialize_scan_json([dev], timeout_s=10.0, elapsed_s=1.0, stopped_early=False))
    assert data["devices"][0]["ble_pairing_mode"] is True


def test_serialize_scan_json_and_jsonl() -> None:
    dev = _sample_device(illuminance=120.0)
    raw_json = serialize_scan_json([dev], timeout_s=120.0, elapsed_s=12.3456, stopped_early=True)
    data = json.loads(raw_json)
    assert data["schema_version"] == SCHEMA_VERSION
    assert data["command"] == "scan"
    assert data["ok"] is True
    assert data["timeout_s"] == 120.0
    assert data["elapsed_s"] == 12.346
    assert data["stopped_early"] is True
    assert data["device_count"] == 1
    assert len(data["devices"]) == 1
    entry = data["devices"][0]
    assert entry["uuid"] == FULL_UUID
    assert entry["ble_mac"] == "C0:2C:ED:43:A2:64"
    assert entry["rssi_dbm"] == -79
    assert entry["temperature_c"] == pytest.approx(21.4)
    assert entry["humidity_pct"] == pytest.approx(31.2)
    assert entry["illuminance_lx"] == pytest.approx(120.0)
    assert entry["battery_pct"] == 100
    assert entry["packet_id"] == 19
    assert entry["packet_count"] == 4
    assert entry["encrypted"] is False
    assert entry["last_seen_utc"] == "2026-12-13T13:46:10+00:00"

    reading = BTHomeReading(
        uuid=FULL_UUID,
        name="SBHT-103C",
        rssi=-79,
        timestamp=10.0,
        seen_at=datetime(2026, 12, 13, 13, 46, 10, tzinfo=timezone.utc),
        temperature=21.4,
        humidity=31.2,
        illuminance=120.0,
        battery=100,
        packet_id=19,
    )
    event_line = serialize_scan_event_jsonl("discovered", dev, reading)
    assert "\n" not in event_line
    ev = json.loads(event_line)
    assert ev["event"] == "discovered"
    assert ev["uuid"] == FULL_UUID
    assert ev["ble_mac"] == "C0:2C:ED:43:A2:64"
    assert ev["temperature_c"] == pytest.approx(21.4)

    done_line = serialize_scan_complete_jsonl(elapsed_s=12.3, stopped_early=True, device_count=1)
    assert "\n" not in done_line
    done = json.loads(done_line)
    assert done == {
        "schema_version": SCHEMA_VERSION,
        "event": "complete",
        "ok": True,
        "elapsed_s": 12.3,
        "stopped_early": True,
        "device_count": 1,
    }


def test_serialize_tsv_uuids_and_error_json() -> None:
    dev = _sample_device(illuminance=None)
    dev.name = "SBHT\t103C\nRoom"
    tsv = serialize_scan_tsv([dev])
    lines = tsv.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("UUID\tNAME\tTEMP_C\t")
    assert lines[0].endswith("\tBLE_MAC")
    cols = lines[1].split("\t")
    assert len(cols) == 12
    assert cols[0] == FULL_UUID
    assert cols[1] == "SBHT 103C Room"
    assert cols[2] == "21.40"
    assert cols[4] == ""  # illuminance is None
    assert cols[9] == "false"
    assert cols[11] == "C0:2C:ED:43:A2:64"

    assert serialize_scan_uuids([dev]) == FULL_UUID
    assert serialize_scan_uuids([]) == ""

    err_json = serialize_error_json(
        BleakError("Bluetooth is unsupported"),
        command="scan",
        hints=["Check Bluetooth permission."],
    )
    err = json.loads(err_json)
    assert err == {
        "schema_version": SCHEMA_VERSION,
        "command": "scan",
        "ok": False,
        "error": {
            "type": "BleakError",
            "message": "Bluetooth is unsupported",
            "hints": ["Check Bluetooth permission."],
        },
    }
