"""CLI tests for shelly-ctl using Typer's CliRunner and mocked BLE layers."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
from typing import Any

from bleak.exc import BleakError
import pytest
from typer.testing import CliRunner

from shelly_ctl import cli
from shelly_ctl.gatt import InspectResult
from shelly_ctl.scanner import BTHomeReading, MonitorStats, ScannedDevice

runner = CliRunner()
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _strip_ansi(text: str) -> str:
    """Strip ANSI SGR/CSI escape codes for terminal-independent assertions on human CLI output."""
    return _ANSI_RE.sub("", text)


def test_version_and_help() -> None:
    res = runner.invoke(cli.app, ["--version"])
    assert res.exit_code == 0
    assert f"shelly-ctl {cli.__version__}" in _strip_ansi(res.stdout)

    help_res = runner.invoke(cli.app, ["--help"])
    assert help_res.exit_code == 0
    help_plain = _strip_ansi(help_res.stdout)
    for cmd in (
        "scan",
        "inspect",
        "sync-time",
        "set-units",
        "config",
        "monitor",
        "tui",
        "contract",
        "bridge",
        "logs",
    ):
        assert cmd in help_plain


def test_scan_command_auto_non_tty_emits_json(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_scan(
        timeout: float = 10.0,
        *,
        stop_after: int | None = None,
        on_update: Any = None,
    ) -> list[ScannedDevice]:
        captured["timeout"] = timeout
        captured["stop_after"] = stop_after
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
                last_seen=datetime(2026, 12, 13, 13, 0, 0, tzinfo=timezone.utc),
            )
        ]

    monkeypatch.setattr(cli, "scan_devices", fake_scan)
    monkeypatch.setattr(cli, "_stdout_is_tty", lambda: False)

    res = runner.invoke(cli.app, ["scan", "--timeout", "5"], env={"COLUMNS": "80"})
    assert res.exit_code == 0
    assert captured == {"timeout": 5.0, "stop_after": None}
    payload = json.loads(res.stdout)
    assert payload["schema_version"] == 1
    assert payload["command"] == "scan"
    assert payload["ok"] is True
    assert payload["stopped_early"] is False
    assert payload["device_count"] == 1
    assert payload["devices"][0]["uuid"] == "11111111-2222-3333-4444-555555555555"
    assert payload["devices"][0]["temperature_c"] == pytest.approx(22.45)

    async def fake_empty(
        timeout: float = 10.0,
        *,
        stop_after: int | None = None,
        on_update: Any = None,
    ) -> list[ScannedDevice]:
        return []

    monkeypatch.setattr(cli, "scan_devices", fake_empty)
    empty_res = runner.invoke(cli.app, ["scan"])
    assert empty_res.exit_code == 0
    empty_payload = json.loads(empty_res.stdout)
    assert empty_payload["ok"] is True
    assert empty_payload["device_count"] == 0
    assert empty_payload["devices"] == []


def test_scan_command_tty_responsive_cards_and_table(monkeypatch: pytest.MonkeyPatch) -> None:
    sample = ScannedDevice(
        uuid="11111111-2222-3333-4444-555555555555",
        name="SBHT-103C",
        rssi=-61,
        temperature=22.45,
        humidity=49.5,
        illuminance=None,
        battery=98,
        packet_id=7,
        packet_count=3,
    )

    async def fake_scan(
        timeout: float = 10.0,
        *,
        stop_after: int | None = None,
        on_update: Any = None,
    ) -> list[ScannedDevice]:
        return [sample]

    monkeypatch.setattr(cli, "scan_devices", fake_scan)
    monkeypatch.setattr(cli, "_stdout_is_tty", lambda: True)

    # Narrow TTY (80 cols) -> cards layout, UUID completely untruncated
    monkeypatch.setattr(cli, "_terminal_width", lambda: 80)
    narrow = runner.invoke(cli.app, ["scan"])
    assert narrow.exit_code == 0
    narrow_plain = _strip_ansi(narrow.stdout)
    assert "11111111-2222-3333-4444-555555555555" in narrow_plain
    assert "SBHT-103C" in narrow_plain
    assert "Temp: 22.45 °C" in narrow_plain
    assert "…" not in narrow_plain

    # Wide TTY (140 cols) -> table layout, UUID completely untruncated
    # Also verify under FORCE_COLOR=1 + TERM=dumb (GitHub Actions runner env) so Rich
    # honors explicit Console width rather than falling back to (80, 25).
    monkeypatch.setattr(cli, "_terminal_width", lambda: 140)
    wide = runner.invoke(
        cli.app,
        ["scan"],
        env={"FORCE_COLOR": "1", "TERM": "dumb"},
    )
    assert wide.exit_code == 0
    wide_plain = _strip_ansi(wide.stdout)
    assert "11111111-2222-3333-4444-555555555555" in wide_plain
    assert "CoreBluetooth UUID" in wide_plain
    assert "22.45 °C" in wide_plain
    assert "98%" in wide_plain

    # Empty state in human mode reports helpful guidance
    async def fake_empty(
        timeout: float = 10.0,
        *,
        stop_after: int | None = None,
        on_update: Any = None,
    ) -> list[ScannedDevice]:
        return []

    monkeypatch.setattr(cli, "scan_devices", fake_empty)
    empty_res = runner.invoke(cli.app, ["scan", "--format", "cards"])
    assert empty_res.exit_code == 0
    assert "No BTHome (0xFCD2) devices detected" in _strip_ansi(empty_res.output)


def test_scan_command_jsonl_tsv_uuids_and_early_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_stop: list[int | None] = []
    sample = ScannedDevice(
        uuid="11111111-2222-3333-4444-555555555555",
        name="SBHT-103C",
        rssi=-61,
        temperature=22.45,
        humidity=49.5,
        battery=98,
        packet_id=7,
        packet_count=1,
        last_seen=datetime(2026, 12, 13, 13, 0, 0, tzinfo=timezone.utc),
    )
    reading = BTHomeReading(
        uuid=sample.uuid,
        name=sample.name,
        rssi=sample.rssi,
        timestamp=1.0,
        seen_at=sample.last_seen,
        temperature=sample.temperature,
        humidity=sample.humidity,
        battery=sample.battery,
        packet_id=sample.packet_id,
    )

    async def fake_scan(
        timeout: float = 10.0,
        *,
        stop_after: int | None = None,
        on_update: Any = None,
    ) -> list[ScannedDevice]:
        seen_stop.append(stop_after)
        if on_update is not None:
            on_update("discovered", sample, reading)
        return [sample]

    monkeypatch.setattr(cli, "scan_devices", fake_scan)

    # Streaming JSONL with --first
    res_jsonl = runner.invoke(cli.app, ["scan", "--format", "jsonl", "--first"])
    assert res_jsonl.exit_code == 0
    assert seen_stop[-1] == 1
    lines = [json.loads(line) for line in res_jsonl.stdout.strip().splitlines()]
    assert len(lines) == 2
    assert lines[0]["event"] == "discovered"
    assert lines[0]["uuid"] == sample.uuid
    assert lines[1]["event"] == "complete"
    assert lines[1]["stopped_early"] is True
    assert lines[1]["device_count"] == 1

    # TSV output
    res_tsv = runner.invoke(cli.app, ["scan", "--format", "tsv", "--stop-after", "2"])
    assert res_tsv.exit_code == 0
    assert seen_stop[-1] == 2
    tsv_lines = res_tsv.stdout.strip().splitlines()
    assert len(tsv_lines) == 2
    assert tsv_lines[0].startswith("UUID\tNAME\t")
    assert tsv_lines[1].startswith(f"{sample.uuid}\tSBHT-103C\t22.45\t")

    # UUIDs output
    res_uuids = runner.invoke(cli.app, ["scan", "--format", "uuids"])
    assert res_uuids.exit_code == 0
    assert res_uuids.stdout.strip() == sample.uuid

    # Conflicting --first and --stop-after > 1 fails with exit code 2
    res_conflict = runner.invoke(cli.app, ["scan", "--format", "json", "--first", "--stop-after", "3"])
    assert res_conflict.exit_code == 2
    err_payload = json.loads(res_conflict.stderr if hasattr(res_conflict, "stderr") and res_conflict.stderr else res_conflict.output)
    assert err_payload["ok"] is False
    assert err_payload["error"]["type"] == "ValueError"


def test_scan_ble_error_emits_structured_json_in_json_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fail(
        timeout: float = 10.0,
        *,
        stop_after: int | None = None,
        on_update: Any = None,
    ) -> list[ScannedDevice]:
        raise BleakError("Bluetooth is unsupported")

    monkeypatch.setattr(cli, "scan_devices", fake_fail)

    res_json = runner.invoke(cli.app, ["scan", "--format", "json"])
    assert res_json.exit_code == 1
    err_raw = res_json.stderr if hasattr(res_json, "stderr") and res_json.stderr else res_json.output
    err = json.loads(err_raw)
    assert err["schema_version"] == 1
    assert err["command"] == "scan"
    assert err["ok"] is False
    assert err["error"]["type"] == "BleakError"
    assert "Bluetooth is unsupported" in err["error"]["message"]
    assert len(err["error"]["hints"]) >= 1

    res_human = runner.invoke(cli.app, ["scan", "--format", "cards"])
    assert res_human.exit_code == 1
    assert "Bluetooth Error" in res_human.output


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
    assert "bLE" in res.stdout
    assert "Celsius (°C)" in res.stdout
    assert "2.98 V" in res.stdout
    assert "2.96 V" in res.stdout
    assert "0.02 V" in res.stdout

    # Declining cancels cleanly
    cancel_res = runner.invoke(cli.app, ["inspect", "UUID-123"], input="n\n")
    assert cancel_res.exit_code == 0
    assert "Cancelled" in cancel_res.stdout


def test_sync_time_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from shelly_ctl.gatt import TimeSyncMode

    captured: dict[str, Any] = {}

    async def fake_sync(
        uuid: str,
        *,
        clock_format: int | None = None,
        tz_mode: TimeSyncMode = TimeSyncMode.AUTO,
        timeout: float = 30.0,
    ) -> dict[str, int]:
        captured["uuid"] = uuid
        captured["clock_format"] = clock_format
        captured["tz_mode"] = tz_mode
        result = {"unix_time": 1797167700, "utc_offset": 0 if tz_mode is TimeSyncMode.LOCAL_EPOCH else -300}
        if clock_format is not None:
            result["clock_format"] = clock_format
        return result

    monkeypatch.setattr(cli, "sync_device_time", fake_sync)

    res = runner.invoke(
        cli.app,
        ["sync-time", "UUID-123", "--format", "12h", "--tz-mode", "local-epoch", "--yes"],
    )
    assert res.exit_code == 0
    assert captured == {
        "uuid": "UUID-123",
        "clock_format": 1,
        "tz_mode": TimeSyncMode.LOCAL_EPOCH,
    }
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
    assert "bLE" in res.output


def test_tui_command_non_tty_guard_and_tty_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    # Non-TTY exits cleanly with code 2 and actionable guidance
    monkeypatch.setattr(cli, "_stdout_is_tty", lambda: False)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: False)
    non_tty = runner.invoke(cli.app, ["tui"])
    assert non_tty.exit_code == 2
    assert "interactive terminal" in non_tty.output
    assert "--format json" in non_tty.output

    # TTY launches ShellyTuiApp with parsed options
    from shelly_ctl import tui as tui_mod

    launched: dict[str, Any] = {}

    class FakeTuiApp:
        def __init__(
            self,
            *,
            initial_uuid: str | None = None,
            scan_timeout: float = 60.0,
            autostart_scan: bool = True,
        ) -> None:
            launched["initial_uuid"] = initial_uuid
            launched["scan_timeout"] = scan_timeout
            launched["autostart_scan"] = autostart_scan

        def run(self) -> None:
            launched["ran"] = True

    monkeypatch.setattr(cli, "_stdout_is_tty", lambda: True)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr(tui_mod, "ShellyTuiApp", FakeTuiApp)

    ok_res = runner.invoke(cli.app, ["tui", "--uuid", "UUID-123", "--timeout", "30", "--no-scan"])
    assert ok_res.exit_code == 0
    assert launched == {
        "initial_uuid": "UUID-123",
        "scan_timeout": 30.0,
        "autostart_scan": False,
        "ran": True,
    }


def test_bare_shelly_ctl_launches_tui_on_tty_and_prints_help_on_non_tty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shelly_ctl import tui as tui_mod

    launched: list[bool] = []

    class FakeTuiApp:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def run(self) -> None:
            launched.append(True)

    monkeypatch.setattr(tui_mod, "ShellyTuiApp", FakeTuiApp)

    # Non-TTY prints help and exits cleanly without launching TUI
    monkeypatch.setattr(cli, "_stdout_is_tty", lambda: False)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: False)
    non_tty = runner.invoke(cli.app, [])
    assert non_tty.exit_code == 0
    non_tty_plain = _strip_ansi(non_tty.stdout)
    assert "Usage:" in non_tty_plain
    assert "scan" in non_tty_plain
    assert launched == []

    # Interactive TTY launches the TUI directly
    monkeypatch.setattr(cli, "_stdout_is_tty", lambda: True)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    tty_res = runner.invoke(cli.app, [])
    assert tty_res.exit_code == 0
    assert launched == [True]


def test_standalone_tui_script_entrypoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from shelly_ctl import tui as tui_mod

    help_res = runner.invoke(tui_mod.tui_cli, ["--help"])
    assert help_res.exit_code == 0
    help_plain = _strip_ansi(help_res.stdout)
    assert "--uuid" in help_plain
    assert "--timeout" in help_plain
    assert "--no-scan" in help_plain

    # Non-TTY exits with code 2
    monkeypatch.setattr(tui_mod, "_is_interactive_tty", lambda: False)
    non_tty = runner.invoke(tui_mod.tui_cli, [])
    assert non_tty.exit_code == 2
    assert "interactive terminal" in _strip_ansi(non_tty.output)

    # TTY launches ShellyTuiApp with parsed arguments
    launched: dict[str, Any] = {}

    class FakeTuiApp:
        def __init__(
            self,
            *,
            initial_uuid: str | None = None,
            scan_timeout: float = 60.0,
            autostart_scan: bool = True,
        ) -> None:
            launched["initial_uuid"] = initial_uuid
            launched["scan_timeout"] = scan_timeout
            launched["autostart_scan"] = autostart_scan

        def run(self) -> None:
            launched["ran"] = True

    monkeypatch.setattr(tui_mod, "_is_interactive_tty", lambda: True)
    monkeypatch.setattr(tui_mod, "ShellyTuiApp", FakeTuiApp)
    tty_res = runner.invoke(tui_mod.tui_cli, ["--uuid", "UUID-XYZ", "--timeout", "45", "--no-scan"])
    assert tty_res.exit_code == 0
    assert launched == {
        "initial_uuid": "UUID-XYZ",
        "scan_timeout": 45.0,
        "autostart_scan": False,
        "ran": True,
    }


def test_cli_file_logging_and_logs_command(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shelly_ctl.logging_config import shutdown_logging

    log_path = tmp_path / "cli-run.jsonl"

    async def fake_scan(
        timeout: float = 10.0,
        *,
        stop_after: int | None = None,
        on_update: Any = None,
    ) -> list[ScannedDevice]:
        return []

    monkeypatch.setattr(cli, "scan_devices", fake_scan)
    monkeypatch.setattr(cli, "_stdout_is_tty", lambda: False)

    try:
        scan_res = runner.invoke(cli.app, ["--log-file", str(log_path), "scan", "--format", "json"])
        assert scan_res.exit_code == 0
        # stdout stays strictly valid JSON
        assert json.loads(scan_res.stdout)["ok"] is True
        assert log_path.is_file()

        # Inspect logs in JSON mode (auto non-TTY)
        logs_json = runner.invoke(cli.app, ["logs", "--log-file", str(log_path)])
        assert logs_json.exit_code == 0
        payload = json.loads(logs_json.stdout)
        assert payload["exists"] is True
        assert payload["count"] >= 1
        assert payload["entries"][0]["interface"] == "cli"
        assert payload["entries"][0]["command"] == "scan"
        assert payload["entries"][0]["event"] == "session.start"

        # Inspect logs in text mode and --path mode
        logs_text = runner.invoke(cli.app, ["logs", "--log-file", str(log_path), "--format", "text"])
        assert logs_text.exit_code == 0
        assert "session.start" in logs_text.stdout

        path_res = runner.invoke(cli.app, ["logs", "--log-file", str(log_path), "--path"])
        assert path_res.exit_code == 0
        assert path_res.stdout.strip() == str(log_path)

        # Invalid --log-level exits with code 2
        bad_lvl = runner.invoke(cli.app, ["--log-level", "VERBOSE", "scan"])
        assert bad_lvl.exit_code == 2
    finally:
        shutdown_logging()


def test_contract_cli_init_add_validate_remove(tmp_path: Any) -> None:
    contract_path = tmp_path / "contract.yaml"

    # init
    init_res = runner.invoke(
        cli.app,
        ["contract", "init", str(contract_path), "--topic-prefix", "home/sensors", "--no-publish-unregistered-seen"],
    )
    assert init_res.exit_code == 0
    assert contract_path.is_file()

    # Refuses to overwrite without --force
    dup_init = runner.invoke(cli.app, ["contract", "init", str(contract_path)])
    assert dup_init.exit_code == 1
    assert "already exists" in _strip_ansi(dup_init.output)

    # add-device
    add_res = runner.invoke(
        cli.app,
        [
            "contract",
            "add-device",
            str(contract_path),
            "--alias",
            "desk-ht",
            "--model",
            "SBHT-103C",
            "--mac",
            "aa:bb:cc:dd:ee:01",
            "--tag",
            "location=desk",
            "--tag",
            "role=ambient",
        ],
    )
    assert add_res.exit_code == 0
    assert "AA:BB:CC:DD:EE:01" in _strip_ansi(add_res.stdout)

    # validate (--json and text)
    val_json = runner.invoke(cli.app, ["contract", "validate", str(contract_path), "--json"])
    assert val_json.exit_code == 0
    payload = json.loads(val_json.stdout)
    assert payload["ok"] is True
    assert payload["device_count"] == 1
    assert payload["contract"]["mqtt"]["topic_prefix"] == "home/sensors"
    assert payload["contract"]["mqtt"]["retain"] is False
    assert payload["contract"]["bridge"]["publish_unregistered_seen"] is False
    assert payload["contract"]["devices"][0]["tags"] == {"location": "desk", "role": "ambient"}

    val_text = runner.invoke(cli.app, ["contract", "validate", str(contract_path)])
    assert val_text.exit_code == 0
    assert "Valid contract v1" in _strip_ansi(val_text.stdout)

    # Invalid tag format fails cleanly
    bad_tag = runner.invoke(
        cli.app,
        [
            "contract",
            "add-device",
            str(contract_path),
            "--alias",
            "freezer",
            "--model",
            "BLU-HT-ZB",
            "--mac",
            "AA:BB:CC:DD:EE:FF",
            "--tag",
            "not-key-value",
        ],
    )
    assert bad_tag.exit_code == 1
    assert "key=value" in _strip_ansi(bad_tag.output)

    # remove-device
    rm_res = runner.invoke(cli.app, ["contract", "remove-device", str(contract_path), "desk-ht"])
    assert rm_res.exit_code == 0
    assert "Removed device" in _strip_ansi(rm_res.stdout)

    rm_missing = runner.invoke(cli.app, ["contract", "remove-device", str(contract_path), "desk-ht"])
    assert rm_missing.exit_code == 1
    assert "not found" in _strip_ansi(rm_missing.output)

    # validate catches invalid contract
    bad_path = tmp_path / "bad.yaml"
    bad_path.write_text("schema_version: 99\n", encoding="utf-8")
    bad_val = runner.invoke(cli.app, ["contract", "validate", str(bad_path), "--json"])
    assert bad_val.exit_code == 1
    bad_payload = json.loads(bad_val.stdout)
    assert bad_payload["ok"] is False
    assert bad_payload["errors"]


def test_bridge_run_cli_validation_and_invocation(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = runner.invoke(cli.app, ["bridge", "run", "--contract", str(tmp_path / "nope.yaml")])
    assert missing.exit_code == 1
    assert "Contract file not found" in missing.output

    bad_path = tmp_path / "bad.yaml"
    bad_path.write_text("schema_version: 2\n", encoding="utf-8")
    bad_res = runner.invoke(cli.app, ["bridge", "run", "--contract", str(bad_path)])
    assert bad_res.exit_code == 1
    assert "Invalid bridge contract" in bad_res.output

    valid_path = tmp_path / "contract.yaml"
    init_res = runner.invoke(cli.app, ["contract", "init", str(valid_path), "--topic-prefix", "home/sensors"])
    assert init_res.exit_code == 0

    captured: dict[str, Any] = {}

    class FakeBridgeRuntime:
        def __init__(self, contract_path: Any, *, mqtt_config: Any, read_only: bool) -> None:
            from shelly_ctl.contract import load_contract

            captured["contract_path"] = contract_path
            captured["mqtt_config"] = mqtt_config
            captured["read_only"] = read_only
            self.contract = load_contract(contract_path)

        async def run(self, *, api_server: Any = None) -> None:
            captured["ran"] = True
            captured["api_server"] = api_server

    monkeypatch.setattr(cli, "BridgeRuntime", FakeBridgeRuntime)

    # Non-loopback bind without token fails closed before starting
    fail_closed = runner.invoke(
        cli.app,
        [
            "bridge",
            "run",
            "--contract",
            str(valid_path),
            "--api-bind",
            "0.0.0.0:8421",
        ],
    )
    assert fail_closed.exit_code == 1
    assert "Refusing to bind" in fail_closed.output

    ok_res = runner.invoke(
        cli.app,
        [
            "bridge",
            "run",
            "--contract",
            str(valid_path),
            "--mqtt-host",
            "192.0.2.10",
            "--mqtt-port",
            "1884",
            "--mqtt-username",
            "shelly_bridge",
            "--read-only",
            "--no-api",
        ],
    )
    assert ok_res.exit_code == 0
    assert captured["ran"] is True
    assert captured["read_only"] is True
    assert captured["api_server"] is None
    assert captured["mqtt_config"].host == "192.0.2.10"
    assert captured["mqtt_config"].port == 1884
    assert captured["mqtt_config"].username == "shelly_bridge"


def test_bridge_remote_cli_commands(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, Any]] = []

    class FakeClient:
        def __init__(self, base_url: str, *, token: str | None = None, timeout: float = 10.0) -> None:
            calls.append(("init", (base_url, token)))

        def get_health(self) -> tuple[int, dict[str, Any]]:
            return (
                200,
                {
                    "status": "ok",
                    "version": "0.2.0",
                    "uptime_s": 42,
                    "read_only": True,
                    "ble_scanning": True,
                    "mqtt_connected": True,
                    "mqtt_last_error": None,
                    "last_packet_utc": "2026-12-19T21:00:00Z",
                    "configured_devices": 2,
                    "unregistered_seen_count": 0,
                },
            )

        def get_seen(self) -> list[dict[str, Any]]:
            return [{"ble_mac": "AA:BB:CC:DD:EE:02", "name": "SBHT-203C", "rssi_dbm": -72}]

        def get_contract(self) -> dict[str, Any]:
            return {
                "schema_version": 1,
                "mqtt": {"topic_prefix": "home/sensors", "retain": False},
                "bridge": {"deduplicate_packet_id": True, "publish_unregistered_seen": False},
                "devices": [
                    {"alias": "desk-ht", "model": "SBHT-103C", "ble_mac": "AA:BB:CC:DD:EE:01"}
                ],
            }

        def add_device(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(("add_device", kwargs))
            return {"ok": True, "device": kwargs}

        def remove_device(self, alias: str) -> dict[str, Any]:
            calls.append(("remove_device", alias))
            return {"ok": True, "removed": alias}

        def apply_contract(self, contract: Any) -> dict[str, Any]:
            calls.append(("apply_contract", contract.mqtt.topic_prefix))
            return {"ok": True}

    monkeypatch.setattr(cli, "BridgeClient", FakeClient)
    monkeypatch.setattr(cli, "_stdout_is_tty", lambda: False)

    st = runner.invoke(cli.app, ["bridge", "status", "--url", "http://192.0.2.10:8421", "--token", "tok"])
    assert st.exit_code == 0
    assert json.loads(st.stdout)["status"] == "ok"

    seen = runner.invoke(cli.app, ["bridge", "seen", "--url", "http://192.0.2.10:8421"])
    assert seen.exit_code == 0
    assert json.loads(seen.stdout)["devices"][0]["ble_mac"] == "AA:BB:CC:DD:EE:02"

    add = runner.invoke(
        cli.app,
        [
            "bridge",
            "add",
            "--alias",
            "chest-freezer",
            "--model",
            "SBHT-203C",
            "--mac",
            "aa:bb:cc:dd:ee:02",
            "--tag",
            "role=freezer",
        ],
    )
    assert add.exit_code == 0
    assert any(c[0] == "add_device" and c[1]["ble_mac"] == "AA:BB:CC:DD:EE:02" for c in calls)

    rm = runner.invoke(cli.app, ["bridge", "remove", "chest-freezer"])
    assert rm.exit_code == 0
    assert ("remove_device", "chest-freezer") in calls

    exported_path = tmp_path / "exported.yaml"
    exp = runner.invoke(cli.app, ["bridge", "export", str(exported_path)])
    assert exp.exit_code == 0
    assert exported_path.is_file()

    app_res = runner.invoke(cli.app, ["bridge", "apply", str(exported_path)])
    assert app_res.exit_code == 0
    assert ("apply_contract", "home/sensors") in calls
