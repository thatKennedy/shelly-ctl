"""Headless Textual Pilot tests for shelly-ctl TUI (no live Bluetooth required)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from bleak.exc import BleakError
from textual.widgets import Button, DataTable, Select, Static

from shelly_ctl.gatt import InspectResult
from shelly_ctl.scanner import BTHomeReading, ScannedDevice
from shelly_ctl.tui import SetupModeModal, ShellyTuiApp, build_cli_command

TEST_UUID = "11111111-2222-3333-4444-555555555501"


def _sample_device(
    uuid: str = TEST_UUID,
    *,
    rssi: int = -71,
    temp: float = 21.0,
    packet_count: int = 1,
) -> ScannedDevice:
    return ScannedDevice(
        uuid=uuid,
        name="SBHT-103C",
        rssi=rssi,
        temperature=temp,
        humidity=32.0,
        illuminance=None,
        battery=100,
        packet_id=144,
        last_seen=datetime(2026, 12, 13, 14, 4, 48, tzinfo=timezone.utc),
        packet_count=packet_count,
    )


def _sample_inspect(uuid: str = TEST_UUID) -> InspectResult:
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


def test_build_cli_command_variants() -> None:
    assert build_cli_command(None, scan_timeout=45.0) == "shelly-ctl scan --timeout 45 --first"
    assert build_cli_command(TEST_UUID) == f"shelly-ctl inspect {TEST_UUID}"
    assert (
        build_cli_command(TEST_UUID, {"invert_display": 1, "power_saver": 0})
        == f"shelly-ctl config {TEST_UUID} --invert --no-power-saver"
    )
    assert (
        build_cli_command(TEST_UUID, {"temp_units": 1, "clock_format": 1, "zigbee_enable": 0})
        == f"shelly-ctl set-units {TEST_UUID} f && "
        f"shelly-ctl sync-time {TEST_UUID} --format 12h && "
        f"shelly-ctl config {TEST_UUID} --no-zigbee"
    )


async def test_tui_live_scan_populates_table_and_cli_bar() -> None:
    dev = _sample_device()
    dev.ble_pairing_mode = True
    reading = BTHomeReading(
        uuid=dev.uuid,
        name=dev.name,
        rssi=dev.rssi,
        timestamp=1.0,
        seen_at=dev.last_seen,
        temperature=dev.temperature,
        humidity=dev.humidity,
        battery=dev.battery,
        packet_id=dev.packet_id,
        ble_pairing_mode=True,
    )

    async def fake_scan(timeout: float = 60.0, *, on_update: Any = None) -> list[ScannedDevice]:
        if on_update is not None:
            on_update("discovered", dev, reading)
        return [dev]

    app = ShellyTuiApp(autostart_scan=True, scan_fn=fake_scan)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        table = app.query_one("#devices-table", DataTable)
        assert table.row_count == 1
        assert app.selected_device is not None
        assert app.selected_device.uuid == TEST_UUID
        assert app.current_cli_command == f"shelly-ctl inspect {TEST_UUID}"

        summary = str(app.query_one("#device-summary", Static).render())
        assert TEST_UUID in summary
        assert "21.00 °C" in summary
        assert "bLE (GATT Ready)" in summary


async def test_tui_inspect_modal_cancel_confirm_and_apply_diff() -> None:
    inspect_calls: list[str] = []
    write_calls: list[tuple[str, dict[str, int]]] = []
    sync_calls: list[str] = []

    async def fake_inspect(uuid: str) -> InspectResult:
        inspect_calls.append(uuid)
        return _sample_inspect(uuid)

    async def fake_write(uuid: str, updates: dict[str, int]) -> dict[str, int]:
        write_calls.append((uuid, dict(updates)))
        return dict(updates)

    async def fake_sync(uuid: str) -> dict[str, int]:
        sync_calls.append(uuid)
        return {"unix_time": 1797167700, "utc_offset": -300}

    app = ShellyTuiApp(
        initial_uuid=TEST_UUID,
        autostart_scan=False,
        inspect_fn=fake_inspect,
        write_settings_fn=fake_write,
        sync_time_fn=fake_sync,
    )

    async with app.run_test(size=(100, 34)) as pilot:
        await pilot.pause()
        assert app.selected_device is not None
        assert app.selected_device.uuid == TEST_UUID

        # Press 'i' then cancel with Escape -> inspect_fn not called
        await pilot.press("i")
        await pilot.pause()
        assert isinstance(app.screen, SetupModeModal)
        await pilot.press("escape")
        await pilot.pause()
        assert inspect_calls == []

        # Press 'i' then confirm with Enter -> inspects device and populates controls
        await pilot.press("i")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert inspect_calls == [TEST_UUID]
        gatt_text = str(app.query_one("#gatt-telemetry", Static).render())
        assert "2.98 V" in gatt_text
        assert "2.96 V" in gatt_text
        assert "0.02 V" in gatt_text
        assert app.query_one("#setting-temp_units", Select).value == 0
        assert app.query_one("#setting-power_saver", Select).value == 1
        assert app.query_one("#btn-apply", Button).disabled is True

        # Modify two settings -> Apply enables and CLI command reflects exact diff
        app.query_one("#setting-invert_display", Select).value = 1
        app.query_one("#setting-power_saver", Select).value = 0
        await pilot.pause()

        assert app.query_one("#btn-apply", Button).disabled is False
        assert (
            app.current_cli_command
            == f"shelly-ctl config {TEST_UUID} --invert --no-power-saver"
        )

        # Apply changes ('a' + confirm Enter) -> writes only the two modified keys
        await pilot.press("a")
        await pilot.pause()
        assert isinstance(app.screen, SetupModeModal)
        await pilot.press("enter")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert write_calls == [(TEST_UUID, {"invert_display": 1, "power_saver": 0})]
        assert app.query_one("#btn-apply", Button).disabled is True
        assert app.current_cli_command == f"shelly-ctl inspect {TEST_UUID}"

        # Sync time ('t' + confirm Enter)
        await pilot.press("t")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert sync_calls == [TEST_UUID]


async def test_tui_handles_ble_errors_gracefully_and_copies_cli() -> None:
    copied: list[str] = []

    async def failing_scan(timeout: float = 60.0, *, on_update: Any = None) -> list[ScannedDevice]:
        raise BleakError("Bluetooth is unsupported")

    async def failing_inspect(uuid: str) -> InspectResult:
        raise BleakError("Peripheral not found")

    app = ShellyTuiApp(
        initial_uuid=TEST_UUID,
        autostart_scan=True,
        scan_fn=failing_scan,
        inspect_fn=failing_inspect,
    )
    app.copy_to_clipboard = copied.append  # type: ignore[method-assign]

    async with app.run_test(size=(90, 28)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        status_text = str(app.query_one("#status-bar", Static).render())
        assert "Scan error" in status_text

        # Inspect failure is also caught without crashing
        await pilot.press("i")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "Inspect error" in str(app.query_one("#status-bar", Static).render())

        # Copy CLI action works
        await pilot.press("c")
        await pilot.pause()
        assert copied == [f"shelly-ctl inspect {TEST_UUID}"]


async def test_tui_mirrors_activity_and_errors_to_structured_log(tmp_path: Any) -> None:
    from shelly_ctl.logging_config import configure_logging, read_recent_logs, shutdown_logging

    log_path = tmp_path / "tui-session.jsonl"
    configure_logging(interface="tui", command="tui", log_file=log_path, level="INFO")

    async def failing_scan(timeout: float = 60.0, *, on_update: Any = None) -> list[ScannedDevice]:
        raise BleakError("CoreBluetooth unavailable")

    app = ShellyTuiApp(
        initial_uuid=TEST_UUID,
        autostart_scan=True,
        scan_fn=failing_scan,
    )
    try:
        async with app.run_test(size=(90, 28)) as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("c")
            await pilot.pause()
    finally:
        shutdown_logging()

    entries = read_recent_logs(log_path, tail=50)
    assert all(e["interface"] == "tui" for e in entries)
    events = [e["event"] for e in entries]
    assert "session.start" in events
    assert "tui.preselect" in events
    assert "tui.ble_error" in events
    assert "tui.copy_cli" in events
    assert "session.end" in events

    ble_err = next(e for e in entries if e["event"] == "tui.ble_error")
    assert ble_err["error"]["type"] == "BleakError"
    assert "CoreBluetooth unavailable" in ble_err["error"]["message"]
    assert "BleakError" in ble_err["error"]["traceback"]


async def test_tui_displays_ble_mac_and_passive_only_notice_for_non_display_ht() -> None:
    freezer_dev = ScannedDevice(
        uuid="11111111-2222-3333-4444-555555555555",
        name="SBHT-003C",
        rssi=-76,
        temperature=-18.4,
        humidity=42.0,
        battery=100,
        packet_id=11,
        ble_mac="AA:BB:CC:DD:EE:FF",
        last_seen=datetime(2026, 12, 19, 20, 0, 0, tzinfo=timezone.utc),
        packet_count=2,
    )

    async def fake_scan(timeout: float = 60.0, *, on_update: Any = None) -> list[ScannedDevice]:
        if on_update:
            on_update(
                "discovered",
                freezer_dev,
                BTHomeReading(
                    uuid=freezer_dev.uuid,
                    name=freezer_dev.name,
                    rssi=freezer_dev.rssi,
                    timestamp=1.0,
                    seen_at=freezer_dev.last_seen,
                    temperature=freezer_dev.temperature,
                    humidity=freezer_dev.humidity,
                    battery=freezer_dev.battery,
                    packet_id=freezer_dev.packet_id,
                    ble_mac=freezer_dev.ble_mac,
                ),
            )
        return [freezer_dev]

    app = ShellyTuiApp(autostart_scan=True, scan_fn=fake_scan)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        summary_text = str(app.query_one("#device-summary", Static).render())
        assert "AA:BB:CC:DD:EE:FF" in summary_text

        gatt_text = str(app.query_one("#gatt-telemetry", Static).render())
        assert "Passive-only sensor" in gatt_text
        assert "SBHT-103C" in gatt_text
