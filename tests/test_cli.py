"""CLI tests for shelly-ctl using Typer's CliRunner and mocked BLE layers."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from bleak.exc import BleakError
import pytest
from typer.testing import CliRunner

from shelly_ctl import cli
from shelly_ctl.gatt import InspectResult
from shelly_ctl.scanner import BTHomeReading, MonitorStats, ScannedDevice

runner = CliRunner()


def test_version_and_help() -> None:
    res = runner.invoke(cli.app, ["--version"])
    assert res.exit_code == 0
    assert "shelly-ctl 0.1.0" in res.stdout

    help_res = runner.invoke(cli.app, ["--help"])
    assert help_res.exit_code == 0
    for cmd in ("scan", "inspect", "sync-time", "set-units", "config", "monitor"):
        assert cmd in help_res.stdout


def test_scan_command_renders_table_and_empty_state(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_scan(timeout: float = 10.0) -> list[ScannedDevice]:
        assert timeout == 5.0
        return [
            ScannedDevice(
                uuid="11111111-2222-3333-4444-555555555555",
                name="SBHT-103C",
                rssi=-61,
                temperature=22.45,
                humidity=49.5,
                illuminance=120.0,
                battery=98,
                packet_id=7,
                packet_count=3,
            )
        ]

    monkeypatch.setattr(cli, "scan_devices", fake_scan)
    res = runner.invoke(cli.app, ["scan", "--timeout", "5"], env={"COLUMNS": "140"})
    assert res.exit_code == 0
    assert "11111111-2222-3333-4444-555555555555" in res.stdout
    assert "SBHT-103C" in res.stdout
    assert "22.45 °C" in res.stdout
    assert "98%" in res.stdout

    async def fake_empty(timeout: float = 10.0) -> list[ScannedDevice]:
        return []

    monkeypatch.setattr(cli, "scan_devices", fake_empty)
    empty_res = runner.invoke(cli.app, ["scan"])
    assert empty_res.exit_code == 0
    assert "No BTHome (0xFCD2) devices detected" in empty_res.stdout


def test_inspect_command_prompts_and_displays_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_inspect(uuid: str, *, timeout: float = 15.0) -> InspectResult:
        return InspectResult(
            uuid=uuid,
            values={
                "temp_units": 0,
                "unix_time": 1797167700,
                "utc_offset": -300,
                "clock_format": 0,
                "invert_display": 0,
                "power_saver": 1,
                "temp_offset": -5,
                "humidity_offset": 2,
                "zigbee_enable": 1,
                "battery_cell_1": 298,
                "battery_cell_2": 296,
            },
        )

    monkeypatch.setattr(cli, "inspect_device", fake_inspect)

    # Confirming the setup-mode prompt proceeds and prints tables
    res = runner.invoke(cli.app, ["inspect", "UUID-123"], input="y\n")
    assert res.exit_code == 0
    assert "SEt" in res.stdout
    assert "Celsius (°C)" in res.stdout
    assert "2.98 V" in res.stdout
    assert "2.96 V" in res.stdout
    assert "0.02 V" in res.stdout

    # Declining cancels cleanly
    cancel_res = runner.invoke(cli.app, ["inspect", "UUID-123"], input="n\n")
    assert cancel_res.exit_code == 0
    assert "Cancelled" in cancel_res.stdout


def test_sync_time_command(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_sync(
        uuid: str,
        *,
        clock_format: int | None = None,
        timeout: float = 15.0,
    ) -> dict[str, int]:
        captured["uuid"] = uuid
        captured["clock_format"] = clock_format
        result = {"unix_time": 1797167700, "utc_offset": -300}
        if clock_format is not None:
            result["clock_format"] = clock_format
        return result

    monkeypatch.setattr(cli, "sync_device_time", fake_sync)

    res = runner.invoke(cli.app, ["sync-time", "UUID-123", "--format", "12h", "--yes"])
    assert res.exit_code == 0
    assert captured == {"uuid": "UUID-123", "clock_format": 1}
    assert "12h" in res.stdout


def test_set_units_command_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, int]]] = []

    async def fake_write(uuid: str, updates: dict[str, int], *, timeout: float = 15.0) -> dict[str, int]:
        calls.append((uuid, dict(updates)))
        return dict(updates)

    monkeypatch.setattr(cli, "write_settings", fake_write)

    res_f = runner.invoke(cli.app, ["set-units", "UUID-123", "F", "--yes"])
    assert res_f.exit_code == 0
    assert calls == [("UUID-123", {"temp_units": 1})]
    assert "Fahrenheit" in res_f.stdout

    res_bad = runner.invoke(cli.app, ["set-units", "UUID-123", "k", "--yes"])
    assert res_bad.exit_code == 2


def test_config_command_flags_and_missing_flags_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, int]]] = []

    async def fake_write(uuid: str, updates: dict[str, int], *, timeout: float = 15.0) -> dict[str, int]:
        calls.append((uuid, dict(updates)))
        return dict(updates)

    monkeypatch.setattr(cli, "write_settings", fake_write)

    res_none = runner.invoke(cli.app, ["config", "UUID-123", "--yes"])
    assert res_none.exit_code == 2
    assert calls == []

    res_ok = runner.invoke(
        cli.app,
        ["config", "UUID-123", "--invert", "--no-power-saver", "--zigbee", "--yes"],
    )
    assert res_ok.exit_code == 0
    assert calls == [
        ("UUID-123", {"invert_display": 1, "power_saver": 0, "zigbee_enable": 1}),
    ]
    assert "Inverted" in res_ok.stdout


def test_monitor_command(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_monitor(
        uuid: str,
        duration: float = 30.0,
        *,
        on_packet: Any = None,
    ) -> MonitorStats:
        reading = BTHomeReading(
            uuid=uuid,
            name="SBHT-103C",
            rssi=-63,
            timestamp=10.0,
            seen_at=datetime(2026, 12, 13, 13, 0, 0, tzinfo=timezone.utc),
            temperature=21.5,
            humidity=45.0,
            illuminance=85.0,
            battery=99,
            packet_id=4,
        )
        if on_packet:
            on_packet(reading)
        return MonitorStats(
            uuid=uuid,
            name="SBHT-103C",
            duration=duration,
            packet_count=3,
            unique_packet_count=2,
            rssi_min=-67,
            rssi_avg=-64.0,
            rssi_max=-61,
            interval_min=1.0,
            interval_avg=5.5,
            interval_max=10.0,
            unique_interval_avg=10.0,
            latest_reading=reading,
        )

    monkeypatch.setattr(cli, "monitor_device", fake_monitor)
    res = runner.invoke(cli.app, ["monitor", "UUID-123", "--duration", "15"])
    assert res.exit_code == 0
    assert "Monitor Summary" in res.stdout
    assert "-67 / -64.0 / -61 dBm" in res.stdout
    assert "1.00 / 5.50 / 10.00 s" in res.stdout


def test_ble_error_exits_cleanly_with_code_1(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fail(uuid: str, *, timeout: float = 15.0) -> InspectResult:
        raise BleakError("Peripheral not found")

    monkeypatch.setattr(cli, "inspect_device", fake_fail)
    res = runner.invoke(cli.app, ["inspect", "UUID-MISSING", "--yes"])
    assert res.exit_code == 1
    assert "Bluetooth Error" in res.output
    assert "SEt" in res.output
