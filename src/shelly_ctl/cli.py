"""Typer CLI entrypoint for shelly-ctl."""

from __future__ import annotations

import asyncio
from datetime import datetime
from enum import Enum
import json
import logging
from pathlib import Path
import shutil
import sys
import time
from typing import Annotated

from bleak.exc import BleakError
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
import typer

from shelly_ctl import __version__
from shelly_ctl.bridge import BridgeRuntime, MqttConnectionConfig
from shelly_ctl.bridge_api import (
    DEFAULT_API_BIND,
    ApiServerConfig,
    create_uvicorn_server,
    parse_api_bind,
)
from shelly_ctl.bridge_client import (
    DEFAULT_BRIDGE_URL,
    DEFAULT_HTTP_TIMEOUT,
    BridgeClient,
    BridgeClientError,
)
from shelly_ctl.contract import (
    DEFAULT_TOPIC_PREFIX,
    BridgeBehaviorConfig,
    BridgeContract,
    ContractValidationError,
    DeviceEntry,
    MqttContractConfig,
    contract_to_dict,
    dump_contract_yaml,
    load_contract,
    normalize_mac,
    parse_contract,
    save_contract,
    with_device_added,
    with_device_removed,
)
from shelly_ctl.gatt import (
    DEFAULT_GATT_TIMEOUT,
    TimeSyncMode,
    compute_time_sync_payload,
    format_value,
    get_characteristic,
    inspect_device,
    load_characteristics,
    sync_device_time,
    write_settings,
)
from shelly_ctl.logging_config import (
    LOG_ENV_FILE,
    LOG_ENV_LEVEL,
    configure_logging,
    log_event,
    normalize_log_level,
    read_recent_logs,
    resolve_log_path,
)
from shelly_ctl.output import (
    ScanFormat,
    fmt_float,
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
from shelly_ctl.scanner import (
    BTHomeReading,
    MonitorStats,
    ScannedDevice,
    monitor_device,
    scan_devices,
)

app = typer.Typer(
    name="shelly-ctl",
    help="Discover, diagnose, and configure Shelly BLU devices (SBHT-103C) from macOS.",
    invoke_without_command=True,
)

console = Console()
err_console = Console(stderr=True)
logger = logging.getLogger(__name__)


class ClockFormatOption(str, Enum):
    """CLI values for --format on sync-time."""

    H12 = "12h"
    H24 = "24h"


class LogsFormatOption(str, Enum):
    """Output formats for `shelly-ctl logs`."""

    AUTO = "auto"
    TEXT = "text"
    JSON = "json"


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"shelly-ctl {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    ctx: typer.Context,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            callback=_version_callback,
            is_eager=True,
            help="Show version and exit.",
        ),
    ] = False,
    log_file: Annotated[
        Path | None,
        typer.Option(
            "--log-file",
            envvar=LOG_ENV_FILE,
            help="Path to structured JSONL troubleshooting log (defaults to .logs/shelly-ctl.jsonl).",
        ),
    ] = None,
    log_level: Annotated[
        str | None,
        typer.Option(
            "--log-level",
            envvar=LOG_ENV_LEVEL,
            help="File logging level: DEBUG, INFO, WARNING, or ERROR.",
        ),
    ] = None,
    no_log: Annotated[
        bool,
        typer.Option(
            "--no-log",
            help="Disable writing troubleshooting logs for this run.",
        ),
    ] = False,
) -> None:
    """Discover, diagnose, and configure Shelly BLU devices from macOS."""
    if log_level is not None:
        try:
            normalize_log_level(log_level)
        except ValueError as exc:
            err_console.print(f"[bold red]{exc}[/bold red]")
            raise typer.Exit(code=2) from exc

    ctx.obj = {
        "log_file": log_file,
        "log_level": log_level,
        "no_log": no_log,
    }

    if ctx.invoked_subcommand is None:
        if _stdout_is_tty() and _stdin_is_tty():
            from shelly_ctl.tui import launch_tui

            launch_tui(
                is_tty=True,
                log_file=log_file,
                log_level=log_level,
                no_log=no_log,
            )
            return

        typer.echo(ctx.get_help())
        raise typer.Exit(code=0)

    if ctx.invoked_subcommand not in {"tui", "logs"}:
        configure_logging(
            interface="cli",
            command=ctx.invoked_subcommand,
            log_file=log_file,
            level=log_level,
            enabled=not no_log,
        )


def _prompt_setup_mode(uuid: str, *, skip_prompt: bool) -> None:
    """Remind the user to wake the Shelly BLU device into connectable setup mode."""
    if skip_prompt:
        return
    console.print(
        Panel(
            "Put the Shelly BLU device into [bold cyan]BLE Pairing Mode[/bold cyan]:\n"
            "  1. Press the button [bold]once[/bold] -> e-paper displays [bold]SEt[/bold].\n"
            "  2. While [bold]SEt[/bold] is shown, press [bold]4 times rapidly[/bold] -> "
            "e-paper displays [bold green]bLE[/bold green].\n"
            "[dim](Note: pressing 4x on the normal screen inverts display colors.)[/dim]\n"
            f"Target UUID: [bold]{uuid}[/bold]",
            title="Connectable BLE Mode Required",
            border_style="yellow",
        )
    )
    if not typer.confirm("Ready to connect via GATT?", default=True):
        console.print("[yellow]Cancelled.[/yellow]")
        raise typer.Exit(code=0)


def _stdout_is_tty() -> bool:
    """Return True when stdout is attached to an interactive terminal."""
    return sys.stdout.isatty()


def _stdin_is_tty() -> bool:
    """Return True when stdin is attached to an interactive terminal."""
    return sys.stdin.isatty()


def _terminal_width() -> int:
    """Return current terminal width, honoring COLUMNS and live terminal size."""
    return shutil.get_terminal_size(fallback=(80, 24)).columns


def _handle_ble_error(
    exc: Exception,
    *,
    gatt: bool,
    json_output: bool = False,
    command: str = "",
) -> None:
    """Print an actionable error message for BLE/CoreBluetooth failures and exit."""
    hints = [
        "Verify Bluetooth is enabled on macOS and your terminal app has Bluetooth permission "
        "(System Settings -> Privacy & Security -> Bluetooth).",
    ]
    if gatt:
        hints.extend(
            [
                "Confirm the device is in BLE Pairing Mode: press once (SEt), then 4 times rapidly (screen shows 'bLE').",
                "Verify the CoreBluetooth UUID matches the current output of `shelly-ctl scan`.",
            ]
        )
    else:
        hints.append("Ensure the Shelly BLU device is powered on and within BLE range.")

    log_event(
        logger,
        logging.ERROR,
        "cli.ble_error",
        f"Bluetooth error during {command or 'cli'}: {exc}",
        data={"gatt": gatt, "command": command or "cli", "error_type": type(exc).__name__},
        exc=exc,
    )

    if json_output:
        sys.stderr.write(serialize_error_json(exc, command=command or "cli", hints=hints) + "\n")
        sys.stderr.flush()
        raise typer.Exit(code=1)

    bullet_hints = "\n".join(f"- {hint}" for hint in hints)
    err_console.print(
        Panel(
            f"[bold red]{type(exc).__name__}:[/bold red] {exc}\n\n{bullet_hints}",
            title="Bluetooth Error",
            border_style="red",
        )
    )
    raise typer.Exit(code=1)


def _render_monitor_summary(stats: MonitorStats) -> Table:
    table = Table(title="Monitor Summary", show_header=True)
    table.add_column("Metric", style="bold")
    table.add_column("Value")

    table.add_row("CoreBluetooth UUID", stats.uuid)
    table.add_row("Device Name", stats.name or "—")
    table.add_row("Elapsed Duration", f"{stats.duration:.1f} s")
    table.add_row("Packets Received", str(stats.packet_count))
    table.add_row("Unique Broadcasts", str(stats.unique_packet_count))

    if stats.rssi_min is not None and stats.rssi_avg is not None and stats.rssi_max is not None:
        table.add_row(
            "RSSI (min / avg / max)",
            f"{stats.rssi_min} / {stats.rssi_avg:.1f} / {stats.rssi_max} dBm",
        )
    else:
        table.add_row("RSSI (min / avg / max)", "—")

    if (
        stats.interval_min is not None
        and stats.interval_avg is not None
        and stats.interval_max is not None
    ):
        table.add_row(
            "Packet Interval (min / avg / max)",
            f"{stats.interval_min:.2f} / {stats.interval_avg:.2f} / {stats.interval_max:.2f} s",
        )
    else:
        table.add_row("Packet Interval (min / avg / max)", "— (need >= 2 packets)")

    if stats.unique_interval_avg is not None:
        table.add_row("Unique Broadcast Interval (avg)", f"{stats.unique_interval_avg:.2f} s")

    if stats.latest_reading is not None:
        latest = stats.latest_reading
        if latest.encrypted and latest.temperature is None and latest.humidity is None:
            table.add_row("Latest Reading", "[yellow]Encrypted BTHome payload[/yellow]")
        else:
            parts: list[str] = []
            if latest.temperature is not None:
                parts.append(f"{latest.temperature:.2f} °C")
            if latest.humidity is not None:
                parts.append(f"{latest.humidity:.1f} %")
            if latest.illuminance is not None:
                parts.append(f"{latest.illuminance:.1f} lx")
            if latest.battery is not None:
                parts.append(f"Bat {latest.battery}%")
            table.add_row("Latest Reading", ", ".join(parts) if parts else "—")

    return table


@app.command()
def scan(
    timeout: Annotated[
        float,
        typer.Option("--timeout", "-t", min=0.5, help="Maximum scan duration in seconds."),
    ] = 10.0,
    output_format: Annotated[
        ScanFormat,
        typer.Option(
            "--format",
            "-f",
            case_sensitive=False,
            help="Output format: auto (TTY cards/table, non-TTY json), table, cards, json, jsonl, tsv, uuids.",
        ),
    ] = ScanFormat.AUTO,
    stop_after: Annotated[
        int | None,
        typer.Option(
            "--stop-after",
            "-n",
            min=1,
            help="Stop scanning early once this many unique devices are discovered.",
        ),
    ] = None,
    first: Annotated[
        bool,
        typer.Option(
            "--first",
            help="Stop scanning as soon as the first BTHome device is discovered (shorthand for --stop-after 1).",
        ),
    ] = False,
) -> None:
    """Scan passively for Shelly BLU / BTHome v2 advertisements."""
    term_width = _terminal_width()
    effective_format = resolve_scan_format(
        output_format,
        is_tty=_stdout_is_tty(),
        width=term_width,
    )
    json_mode = effective_format in {ScanFormat.JSON, ScanFormat.JSONL}

    if first and stop_after is not None and stop_after != 1:
        msg = "Cannot combine --first with --stop-after > 1."
        if json_mode:
            sys.stderr.write(
                serialize_error_json(
                    ValueError(msg),
                    command="scan",
                    hints=["Pass either --first or --stop-after <N>."],
                )
                + "\n"
            )
            sys.stderr.flush()
        else:
            err_console.print(f"[bold red]{msg}[/bold red]")
        raise typer.Exit(code=2)

    effective_stop = 1 if first else stop_after
    started = time.monotonic()

    try:
        if effective_format is ScanFormat.JSONL:
            def _emit_jsonl(event: str, dev: ScannedDevice, reading: BTHomeReading) -> None:
                sys.stdout.write(serialize_scan_event_jsonl(event, dev, reading) + "\n")
                sys.stdout.flush()

            devices = asyncio.run(
                scan_devices(timeout=timeout, stop_after=effective_stop, on_update=_emit_jsonl)
            )
        elif effective_format in {ScanFormat.TABLE, ScanFormat.CARDS} and err_console.is_terminal:
            live_devices: dict[str, ScannedDevice] = {}

            def _build_live_view() -> Group:
                ordered = sorted(live_devices.values(), key=lambda d: d.rssi, reverse=True)
                stop_hint = f", stop after {effective_stop}" if effective_stop else ""
                status_line = Text(
                    f"Scanning for Shelly BLU advertisements (up to {timeout:.0f}s{stop_hint}, "
                    f"{len(ordered)} found, Ctrl+C to finish early)...",
                    style="bold cyan",
                )
                if not ordered:
                    return Group(status_line)
                body = (
                    render_scan_table(ordered)
                    if effective_format is ScanFormat.TABLE
                    else render_scan_cards(ordered)
                )
                return Group(status_line, Text(""), body)

            with Live(
                _build_live_view(),
                console=err_console,
                transient=True,
                refresh_per_second=4,
            ) as live:
                def _on_live_update(
                    _event: str, dev: ScannedDevice, _reading: BTHomeReading
                ) -> None:
                    live_devices[dev.uuid.upper()] = dev
                    live.update(_build_live_view())

                devices = asyncio.run(
                    scan_devices(
                        timeout=timeout,
                        stop_after=effective_stop,
                        on_update=_on_live_update,
                    )
                )
        else:
            devices = asyncio.run(
                scan_devices(timeout=timeout, stop_after=effective_stop)
            )
    except (BleakError, TimeoutError, OSError) as exc:
        _handle_ble_error(exc, gatt=False, json_output=json_mode, command="scan")
        return

    elapsed = max(0.0, time.monotonic() - started)
    stopped_early = effective_stop is not None and len(devices) >= effective_stop

    if effective_format is ScanFormat.JSON:
        sys.stdout.write(
            serialize_scan_json(
                devices,
                timeout_s=timeout,
                elapsed_s=elapsed,
                stopped_early=stopped_early,
            )
            + "\n"
        )
        sys.stdout.flush()
        return

    if effective_format is ScanFormat.JSONL:
        sys.stdout.write(
            serialize_scan_complete_jsonl(
                elapsed_s=elapsed,
                stopped_early=stopped_early,
                device_count=len(devices),
            )
            + "\n"
        )
        sys.stdout.flush()
        return

    if effective_format is ScanFormat.TSV:
        sys.stdout.write(serialize_scan_tsv(devices) + "\n")
        sys.stdout.flush()
        return

    if effective_format is ScanFormat.UUIDS:
        if devices:
            sys.stdout.write(serialize_scan_uuids(devices) + "\n")
            sys.stdout.flush()
        return

    if not devices:
        err_console.print(
            "[yellow]No BTHome (0xFCD2) devices detected.[/yellow] "
            "Try increasing `--timeout` or pressing the device button once to trigger an advertisement."
        )
        return

    term_lines = shutil.get_terminal_size((term_width, 25)).lines
    out_console = Console(width=term_width, height=term_lines)
    if effective_format is ScanFormat.TABLE:
        out_console.print(render_scan_table(devices))
    else:
        plural = "device" if len(devices) == 1 else "devices"
        out_console.print(
            render_scan_cards(
                devices,
                title=f"Discovered {len(devices)} Shelly BLU / BTHome {plural}",
            )
        )

    if err_console.is_terminal:
        err_console.print(f"[dim]Next: shelly-ctl inspect {devices[0].uuid}[/dim]")


@app.command()
def inspect(
    uuid: Annotated[str, typer.Argument(help="macOS CoreBluetooth peripheral UUID.")],
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip interactive setup-mode confirmation prompt."),
    ] = False,
    timeout: Annotated[
        float,
        typer.Option("--timeout", "-t", min=1.0, help="GATT connection timeout in seconds."),
    ] = DEFAULT_GATT_TIMEOUT,
) -> None:
    """Connect via GATT and display all current settings and coin-cell voltages."""
    _prompt_setup_mode(uuid, skip_prompt=yes)

    try:
        with console.status(f"[bold cyan]Connecting to {uuid} and reading GATT state...[/bold cyan]"):
            result = asyncio.run(inspect_device(uuid, timeout=timeout))
    except (BleakError, TimeoutError, OSError) as exc:
        _handle_ble_error(exc, gatt=True)
        return

    specs = load_characteristics()

    config_table = Table(title=f"Device Configuration — {uuid}")
    config_table.add_column("Setting", style="bold")
    config_table.add_column("Value")
    config_table.add_column("Raw", justify="right", style="dim")

    battery_table = Table(title="Battery Telemetry")
    battery_table.add_column("Cell", style="bold")
    battery_table.add_column("Voltage", justify="right")
    battery_table.add_column("Raw (0.01V)", justify="right", style="dim")

    for key, spec in specs.items():
        if key in result.values:
            raw_val = result.values[key]
            formatted = format_value(spec, raw_val)
            raw_display = str(raw_val)
        elif key in result.errors:
            formatted = f"[red]Read error: {result.errors[key]}[/red]"
            raw_display = "—"
        else:
            formatted = "—"
            raw_display = "—"

        if spec.category == "battery":
            battery_table.add_row(spec.name, formatted, raw_display)
        else:
            config_table.add_row(spec.name, formatted, raw_display)

    if result.diagnostics:
        for diag_key, diag_val in result.diagnostics.items():
            label = diag_key.replace("_", " ").title()
            config_table.add_row(label, diag_val, "")

    if "battery_cell_1" in result.values and "battery_cell_2" in result.values:
        delta_v = abs(result.values["battery_cell_1"] - result.values["battery_cell_2"]) * 0.01
        battery_table.add_row("Cell Delta", f"{delta_v:.2f} V", "")

    console.print(config_table)
    console.print(battery_table)


@app.command("sync-time")
def sync_time(
    uuid: Annotated[str, typer.Argument(help="macOS CoreBluetooth peripheral UUID.")],
    clock_format: Annotated[
        ClockFormatOption | None,
        typer.Option("--format", "-f", case_sensitive=False, help="Optional clock format (12h or 24h)."),
    ] = None,
    tz_mode: Annotated[
        TimeSyncMode,
        typer.Option(
            "--tz-mode",
            case_sensitive=False,
            help=(
                "Timezone encoding mode: auto (uses local-epoch workaround on firmware <1.2.0 "
                "with negative UTC offsets), standard, or local-epoch."
            ),
        ),
    ] = TimeSyncMode.AUTO,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip interactive setup-mode confirmation prompt."),
    ] = False,
    timeout: Annotated[
        float,
        typer.Option("--timeout", "-t", min=1.0, help="GATT connection timeout in seconds."),
    ] = DEFAULT_GATT_TIMEOUT,
) -> None:
    """Sync local UTC epoch, timezone offset, and optional clock format to the device."""
    fmt_raw: int | None = None
    if clock_format is ClockFormatOption.H24:
        fmt_raw = 0
    elif clock_format is ClockFormatOption.H12:
        fmt_raw = 1

    preview_now = datetime.now().astimezone()
    preview = compute_time_sync_payload(
        now=preview_now,
        clock_format=fmt_raw,
        local_epoch=tz_mode is TimeSyncMode.LOCAL_EPOCH,
    )
    console.print(
        f"Local clock preview: [bold]{preview_now.strftime('%Y-%m-%d %H:%M:%S %Z')}[/bold] "
        f"(epoch={preview['unix_time']}, offset={preview['utc_offset']:+d} min, tz_mode={tz_mode.value})"
    )

    _prompt_setup_mode(uuid, skip_prompt=yes)

    try:
        with console.status(f"[bold cyan]Syncing time to {uuid}...[/bold cyan]"):
            written = asyncio.run(
                sync_device_time(
                    uuid,
                    clock_format=fmt_raw,
                    tz_mode=tz_mode,
                    timeout=timeout,
                )
            )
    except (BleakError, TimeoutError, OSError) as exc:
        _handle_ble_error(exc, gatt=True)
        return

    table = Table(title=f"Time Synchronized — {uuid}")
    table.add_column("Characteristic", style="bold")
    table.add_column("Written Value")
    for key, raw_val in written.items():
        spec = get_characteristic(key)
        table.add_row(spec.name, format_value(spec, raw_val))
    console.print(table)


@app.command("set-units")
def set_units(
    uuid: Annotated[str, typer.Argument(help="macOS CoreBluetooth peripheral UUID.")],
    unit: Annotated[str, typer.Argument(help="Temperature unit: 'c' (Celsius) or 'f' (Fahrenheit).")],
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip interactive setup-mode confirmation prompt."),
    ] = False,
    timeout: Annotated[
        float,
        typer.Option("--timeout", "-t", min=1.0, help="GATT connection timeout in seconds."),
    ] = DEFAULT_GATT_TIMEOUT,
) -> None:
    """Set temperature display unit ('c' = Celsius, 'f' = Fahrenheit)."""
    normalized = unit.strip().lower()
    if normalized == "c":
        raw_val = 0
    elif normalized == "f":
        raw_val = 1
    else:
        err_console.print(
            f"[bold red]Invalid unit '{unit}'.[/bold red] Expected 'c' (Celsius) or 'f' (Fahrenheit)."
        )
        raise typer.Exit(code=2)

    _prompt_setup_mode(uuid, skip_prompt=yes)

    try:
        with console.status(f"[bold cyan]Updating temperature units on {uuid}...[/bold cyan]"):
            asyncio.run(write_settings(uuid, {"temp_units": raw_val}, timeout=timeout))
    except (BleakError, TimeoutError, OSError) as exc:
        _handle_ble_error(exc, gatt=True)
        return

    spec = get_characteristic("temp_units")
    console.print(
        f"[green]Updated {spec.name} on {uuid}:[/green] [bold]{format_value(spec, raw_val)}[/bold]"
    )


@app.command()
def config(
    uuid: Annotated[str, typer.Argument(help="macOS CoreBluetooth peripheral UUID.")],
    invert: Annotated[
        bool | None,
        typer.Option("--invert/--no-invert", help="Enable or disable inverted e-paper display."),
    ] = None,
    power_saver: Annotated[
        bool | None,
        typer.Option("--power-saver/--no-power-saver", help="Enable or disable power-saver mode."),
    ] = None,
    zigbee: Annotated[
        bool | None,
        typer.Option("--zigbee/--no-zigbee", help="Enable or disable Zigbee 3.0 radio."),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip interactive setup-mode confirmation prompt."),
    ] = False,
    timeout: Annotated[
        float,
        typer.Option("--timeout", "-t", min=1.0, help="GATT connection timeout in seconds."),
    ] = DEFAULT_GATT_TIMEOUT,
) -> None:
    """Write display and radio boolean configuration flags to the device."""
    updates: dict[str, int] = {}
    if invert is not None:
        updates["invert_display"] = int(invert)
    if power_saver is not None:
        updates["power_saver"] = int(power_saver)
    if zigbee is not None:
        updates["zigbee_enable"] = int(zigbee)

    if not updates:
        err_console.print(
            "[bold red]No configuration flags specified.[/bold red] "
            "Pass at least one of: --invert/--no-invert, --power-saver/--no-power-saver, --zigbee/--no-zigbee."
        )
        raise typer.Exit(code=2)

    _prompt_setup_mode(uuid, skip_prompt=yes)

    try:
        with console.status(f"[bold cyan]Writing configuration flags to {uuid}...[/bold cyan]"):
            written = asyncio.run(write_settings(uuid, updates, timeout=timeout))
    except (BleakError, TimeoutError, OSError) as exc:
        _handle_ble_error(exc, gatt=True)
        return

    table = Table(title=f"Configuration Updated — {uuid}")
    table.add_column("Setting", style="bold")
    table.add_column("New Value")
    for key, raw_val in written.items():
        spec = get_characteristic(key)
        table.add_row(spec.name, format_value(spec, raw_val))
    console.print(table)


@app.command()
def monitor(
    uuid: Annotated[str, typer.Argument(help="macOS CoreBluetooth peripheral UUID to monitor.")],
    duration: Annotated[
        float,
        typer.Option("--duration", "-d", min=1.0, help="Monitoring duration in seconds."),
    ] = 30.0,
) -> None:
    """Passively monitor BTHome advertisements from a specific UUID and report RSSI/cadence stats."""
    console.print(
        f"[bold cyan]Monitoring BTHome advertisements from {uuid}[/bold cyan] "
        f"for {duration:.0f}s (press Ctrl+C to stop early)..."
    )

    packet_counter = 0

    def _on_packet(reading: BTHomeReading) -> None:
        nonlocal packet_counter
        packet_counter += 1
        ts = reading.seen_at.astimezone().strftime("%H:%M:%S")
        pkt_id = f"id={reading.packet_id}" if reading.packet_id is not None else "id=—"
        if reading.encrypted and reading.temperature is None and reading.humidity is None:
            details = "[yellow]encrypted[/yellow]"
        else:
            details = (
                f"T={fmt_float(reading.temperature, '°C', 2)} "
                f"RH={fmt_float(reading.humidity, '%', 1)} "
                f"Lux={fmt_float(reading.illuminance, 'lx', 1)} "
                f"Bat={f'{reading.battery}%' if reading.battery is not None else '—'}"
            )
        console.print(
            f"  [dim]{ts}[/dim] #{packet_counter:<3d} {pkt_id:<6s} "
            f"RSSI={reading.rssi:>4d} dBm  {details}"
        )

    try:
        stats = asyncio.run(monitor_device(uuid, duration=duration, on_packet=_on_packet))
    except (BleakError, TimeoutError, OSError) as exc:
        _handle_ble_error(exc, gatt=False)
        return

    console.print()
    console.print(_render_monitor_summary(stats))


@app.command()
def tui(
    ctx: typer.Context,
    uuid: Annotated[
        str | None,
        typer.Option(
            "--uuid",
            "-u",
            help="Optional CoreBluetooth UUID to preselect on startup.",
        ),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option(
            "--timeout",
            "-t",
            min=1.0,
            help="Default BLE scan duration in seconds.",
        ),
    ] = 60.0,
    no_scan: Annotated[
        bool,
        typer.Option(
            "--no-scan",
            help="Open the TUI without auto-starting a BLE scan on launch.",
        ),
    ] = False,
    log_file: Annotated[
        Path | None,
        typer.Option(
            "--log-file",
            help="Override troubleshooting log file path.",
        ),
    ] = None,
    log_level: Annotated[
        str | None,
        typer.Option(
            "--log-level",
            help="File logging level: DEBUG, INFO, WARNING, or ERROR.",
        ),
    ] = None,
    no_log: Annotated[
        bool,
        typer.Option(
            "--no-log",
            help="Disable writing troubleshooting logs for this run.",
        ),
    ] = False,
) -> None:
    """Launch the interactive Textual TUI for discovering and configuring Shelly BLU devices."""
    parent_cfg = ctx.obj if isinstance(ctx.obj, dict) else {}
    effective_log_file = log_file or parent_cfg.get("log_file")
    effective_log_level = log_level or parent_cfg.get("log_level")
    effective_no_log = no_log or bool(parent_cfg.get("no_log", False))

    from shelly_ctl.tui import launch_tui

    launch_tui(
        uuid=uuid,
        timeout=timeout,
        no_scan=no_scan,
        is_tty=_stdout_is_tty() and _stdin_is_tty(),
        log_file=effective_log_file,
        log_level=effective_log_level,
        no_log=effective_no_log,
    )


@app.command()
def logs(
    ctx: typer.Context,
    tail: Annotated[
        int,
        typer.Option("--tail", "-n", min=1, help="Maximum number of recent log entries to show."),
    ] = 50,
    session: Annotated[
        str | None,
        typer.Option("--session", "-s", help="Filter entries by session ID (or prefix)."),
    ] = None,
    level: Annotated[
        str | None,
        typer.Option("--level", "-l", help="Minimum log level: DEBUG, INFO, WARNING, or ERROR."),
    ] = None,
    output_format: Annotated[
        LogsFormatOption,
        typer.Option(
            "--format",
            "-f",
            case_sensitive=False,
            help="Output format: auto (TTY text, non-TTY json), text, or json.",
        ),
    ] = LogsFormatOption.AUTO,
    show_path: Annotated[
        bool,
        typer.Option("--path", help="Print the resolved troubleshooting log file path and exit."),
    ] = False,
    log_file: Annotated[
        Path | None,
        typer.Option("--log-file", help="Path to JSONL troubleshooting log file to inspect."),
    ] = None,
) -> None:
    """Inspect recent structured troubleshooting logs from CLI and TUI sessions."""
    parent_cfg = ctx.obj if isinstance(ctx.obj, dict) else {}
    target_path = resolve_log_path(log_file or parent_cfg.get("log_file"))

    if show_path:
        sys.stdout.write(f"{target_path}\n")
        sys.stdout.flush()
        return

    if level is not None:
        try:
            normalize_log_level(level)
        except ValueError as exc:
            err_console.print(f"[bold red]{exc}[/bold red]")
            raise typer.Exit(code=2) from exc

    effective_format = (
        LogsFormatOption.TEXT
        if output_format is LogsFormatOption.AUTO and _stdout_is_tty()
        else (LogsFormatOption.JSON if output_format is LogsFormatOption.AUTO else output_format)
    )

    entries = read_recent_logs(target_path, tail=tail, session_id=session, level=level)

    if effective_format is LogsFormatOption.JSON:
        payload = {
            "log_path": str(target_path),
            "exists": target_path.is_file(),
            "count": len(entries),
            "entries": entries,
        }
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
        sys.stdout.flush()
        return

    if not target_path.is_file():
        err_console.print(f"[yellow]No log file found yet at {target_path}.[/yellow]")
        return

    if not entries:
        err_console.print(f"[yellow]No matching log entries in {target_path}.[/yellow]")
        return

    for entry in entries:
        ts = str(entry.get("ts", ""))
        lvl = str(entry.get("level", "INFO"))
        sid = str(entry.get("session_id", ""))
        iface = str(entry.get("interface", ""))
        event = str(entry.get("event", ""))
        msg = str(entry.get("message", ""))
        line = Text()
        line.append(f"{ts} ", style="dim")
        lvl_style = "bold red" if lvl in {"ERROR", "CRITICAL"} else ("yellow" if lvl == "WARNING" else "cyan")
        line.append(f"{lvl:<7s} ", style=lvl_style)
        line.append(f"[{sid}:{iface}] ", style="dim")
        line.append(f"{event}: ", style="bold")
        line.append(msg)
        console.print(line)
        err = entry.get("error")
        if isinstance(err, dict) and err.get("traceback"):
            console.print(Text(str(err["traceback"]).rstrip(), style="red"))


contract_app = typer.Typer(
    name="contract",
    help="Initialize, validate, and manage versioned `contract.yaml` (v1) bridge files.",
    no_args_is_help=True,
)
app.add_typer(contract_app, name="contract")


def _parse_tag_options(tag_items: list[str] | None) -> dict[str, str]:
    tags: dict[str, str] = {}
    for raw in tag_items or []:
        if "=" not in raw:
            raise ValueError(f"Tag '{raw}' must use key=value format")
        key, value = raw.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"Tag '{raw}' has an empty key")
        tags[key] = value
    return tags


@contract_app.command("init")
def contract_init(
    path: Annotated[
        Path,
        typer.Argument(help="Destination path for the new contract.yaml file."),
    ] = Path("contract.yaml"),
    topic_prefix: Annotated[
        str,
        typer.Option("--topic-prefix", help="MQTT topic prefix (e.g. 'shelly/blu' or 'home/sensors')."),
    ] = DEFAULT_TOPIC_PREFIX,
    retain: Annotated[
        bool,
        typer.Option(
            "--retain/--no-retain",
            help="Whether to set MQTT retain on {prefix}/{alias}/state telemetry topics (bridge LWT status is always retained).",
        ),
    ] = False,
    publish_unregistered_seen: Annotated[
        bool,
        typer.Option(
            "--publish-unregistered-seen/--no-publish-unregistered-seen",
            help="Whether to publish unregistered sensors to {prefix}/bridge/seen.",
        ),
    ] = True,
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Overwrite an existing contract file."),
    ] = False,
) -> None:
    """Create a starter schema_version 1 `contract.yaml` file."""
    if path.exists() and not force:
        err_console.print(
            f"[bold red]File already exists:[/bold red] {path} (pass --force to overwrite)."
        )
        raise typer.Exit(code=1)

    contract = BridgeContract(
        mqtt=MqttContractConfig(topic_prefix=topic_prefix, retain=retain),
        bridge=BridgeBehaviorConfig(publish_unregistered_seen=publish_unregistered_seen),
        devices=(),
    )
    try:
        saved = save_contract(contract, path)
    except ContractValidationError as exc:
        err_console.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[bold green]Wrote contract v{contract.schema_version}[/bold green] to [cyan]{saved}[/cyan] "
        f"(prefix={contract.mqtt.topic_prefix!r}, retain={contract.mqtt.retain})."
    )


@contract_app.command("validate")
def contract_validate(
    path: Annotated[
        Path,
        typer.Argument(help="Path to the contract.yaml file to validate."),
    ],
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Emit validation result as JSON."),
    ] = False,
) -> None:
    """Validate a `contract.yaml` file against schema_version 1."""
    if not path.is_file():
        if as_json:
            sys.stdout.write(
                json.dumps({"ok": False, "path": str(path), "errors": [f"File not found: {path}"]}, indent=2)
                + "\n"
            )
            sys.stdout.flush()
        else:
            err_console.print(f"[bold red]File not found:[/bold red] {path}")
        raise typer.Exit(code=1)

    try:
        contract = load_contract(path)
    except ContractValidationError as exc:
        if as_json:
            sys.stdout.write(
                json.dumps({"ok": False, "path": str(path), "errors": exc.errors}, indent=2) + "\n"
            )
            sys.stdout.flush()
        else:
            err_console.print(f"[bold red]Contract validation failed ({path}):[/bold red]")
            for err_msg in exc.errors:
                err_console.print(f"  - {err_msg}")
        raise typer.Exit(code=1) from exc

    if as_json:
        sys.stdout.write(
            json.dumps(
                {
                    "ok": True,
                    "path": str(path),
                    "schema_version": contract.schema_version,
                    "device_count": len(contract.devices),
                    "contract": contract_to_dict(contract),
                },
                indent=2,
            )
            + "\n"
        )
        sys.stdout.flush()
        return

    console.print(
        f"[bold green]Valid contract v{contract.schema_version}:[/bold green] [cyan]{path}[/cyan] "
        f"({len(contract.devices)} device(s), prefix={contract.mqtt.topic_prefix!r}, "
        f"retain={contract.mqtt.retain})."
    )


@contract_app.command("add-device")
def contract_add_device(
    path: Annotated[
        Path,
        typer.Argument(help="Path to contract.yaml to update."),
    ],
    alias: Annotated[
        str,
        typer.Option("--alias", "-a", help="Unique logical device alias (e.g. 'desk-ht', 'chest-freezer')."),
    ],
    model: Annotated[
        str,
        typer.Option("--model", "-m", help="Device model identifier (e.g. 'SBHT-103C')."),
    ],
    mac: Annotated[
        str,
        typer.Option("--mac", help="Hardware BLE MAC address (XX:XX:XX:XX:XX:XX)."),
    ],
    tag: Annotated[
        list[str] | None,
        typer.Option("--tag", "-t", help="Flat string tag as key=value (repeatable)."),
    ] = None,
    replace: Annotated[
        bool,
        typer.Option("--replace", help="Replace an existing device entry with the same alias."),
    ] = False,
) -> None:
    """Validate and atomically add (or replace) a device entry in `contract.yaml`."""
    if not path.is_file():
        err_console.print(f"[bold red]File not found:[/bold red] {path}")
        raise typer.Exit(code=1)

    try:
        parsed_tags = _parse_tag_options(tag)
        normalized_mac = normalize_mac(mac)
        contract = load_contract(path)
        entry = DeviceEntry(alias=alias, model=model, ble_mac=normalized_mac, tags=parsed_tags)
        updated = with_device_added(contract, entry, replace=replace)
        save_contract(updated, path)
    except (ValueError, ContractValidationError) as exc:
        err_console.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[bold green]Saved device[/bold green] [bold]{entry.alias}[/bold] "
        f"([magenta]{entry.ble_mac}[/magenta], model={entry.model}) -> [cyan]{path}[/cyan]."
    )


@contract_app.command("remove-device")
def contract_remove_device(
    path: Annotated[
        Path,
        typer.Argument(help="Path to contract.yaml to update."),
    ],
    alias: Annotated[
        str,
        typer.Argument(help="Device alias to remove."),
    ],
) -> None:
    """Remove a device entry by alias and atomically save `contract.yaml`."""
    if not path.is_file():
        err_console.print(f"[bold red]File not found:[/bold red] {path}")
        raise typer.Exit(code=1)

    try:
        contract = load_contract(path)
        updated = with_device_removed(contract, alias)
        save_contract(updated, path)
    except (KeyError, ContractValidationError) as exc:
        err_console.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[bold green]Removed device[/bold green] [bold]{alias}[/bold] from [cyan]{path}[/cyan]."
    )


bridge_app = typer.Typer(
    name="bridge",
    help="Run and manage the Shelly BLU passive BLE-to-MQTT bridge.",
    no_args_is_help=True,
)
app.add_typer(bridge_app, name="bridge")


@bridge_app.command("run")
def bridge_run(
    contract: Annotated[
        Path,
        typer.Option(
            "--contract",
            "-c",
            envvar="SHELLY_BRIDGE_CONTRACT",
            help="Path to the schema_version 1 contract.yaml file.",
        ),
    ],
    mqtt_host: Annotated[
        str,
        typer.Option("--mqtt-host", envvar="SHELLY_MQTT_HOST", help="MQTT broker hostname or IP."),
    ] = "127.0.0.1",
    mqtt_port: Annotated[
        int,
        typer.Option("--mqtt-port", envvar="SHELLY_MQTT_PORT", min=1, max=65535, help="MQTT broker port."),
    ] = 1883,
    mqtt_username: Annotated[
        str | None,
        typer.Option("--mqtt-username", envvar="SHELLY_MQTT_USERNAME", help="Optional MQTT username."),
    ] = None,
    mqtt_password: Annotated[
        str | None,
        typer.Option("--mqtt-password", envvar="SHELLY_MQTT_PASSWORD", help="Optional MQTT password."),
    ] = None,
    mqtt_tls: Annotated[
        bool,
        typer.Option("--mqtt-tls/--no-mqtt-tls", envvar="SHELLY_MQTT_TLS", help="Enable TLS for MQTT connection."),
    ] = False,
    mqtt_ca_certs: Annotated[
        str | None,
        typer.Option("--mqtt-ca-certs", envvar="SHELLY_MQTT_CA_CERTS", help="Optional CA certificate bundle path for MQTT TLS."),
    ] = None,
    mqtt_client_id: Annotated[
        str | None,
        typer.Option("--mqtt-client-id", envvar="SHELLY_MQTT_CLIENT_ID", help="Optional explicit MQTT client ID."),
    ] = None,
    read_only: Annotated[
        bool,
        typer.Option(
            "--read-only",
            help="Run in GitOps read-only mode (contract mutations over HTTP API are rejected with 403).",
        ),
    ] = False,
    api_bind: Annotated[
        str,
        typer.Option(
            "--api-bind",
            envvar="SHELLY_BRIDGE_API_BIND",
            help="HTTP management API bind address (host:port). Non-loopback requires --api-token / SHELLY_BRIDGE_TOKEN.",
        ),
    ] = DEFAULT_API_BIND,
    api_token: Annotated[
        str | None,
        typer.Option(
            "--api-token",
            envvar="SHELLY_BRIDGE_TOKEN",
            help="Bearer token protecting the HTTP management API.",
        ),
    ] = None,
    no_api: Annotated[
        bool,
        typer.Option(
            "--no-api",
            help="Disable the embedded HTTP management API completely (use SIGHUP for reloads).",
        ),
    ] = False,
) -> None:
    """Run the headless passive BLE-to-MQTT bridge daemon."""
    if not contract.is_file():
        err_console.print(f"[bold red]Contract file not found:[/bold red] {contract}")
        raise typer.Exit(code=1)

    mqtt_cfg = MqttConnectionConfig(
        host=mqtt_host,
        port=mqtt_port,
        username=mqtt_username,
        password=mqtt_password,
        tls=mqtt_tls,
        tls_ca_certs=mqtt_ca_certs,
        client_id=mqtt_client_id,
    )

    try:
        runtime = BridgeRuntime(
            contract,
            mqtt_config=mqtt_cfg,
            read_only=read_only,
        )
        api_server = None
        if not no_api:
            api_host, api_port = parse_api_bind(api_bind)
            api_cfg = ApiServerConfig(host=api_host, port=api_port, token=api_token)
            api_server = create_uvicorn_server(runtime, api_cfg)
    except (ContractValidationError, ValueError, RuntimeError) as exc:
        err_console.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    api_desc = "disabled" if no_api else api_bind
    err_console.print(
        f"[bold green]Starting shelly-ctl bridge[/bold green] "
        f"(contract=[cyan]{contract}[/cyan], devices={len(runtime.contract.devices)}, "
        f"mqtt={mqtt_host}:{mqtt_port}, prefix={runtime.contract.mqtt.topic_prefix!r}, "
        f"retain={runtime.contract.mqtt.retain}, api={api_desc}, read_only={read_only})"
    )

    try:
        asyncio.run(runtime.run(api_server=api_server))
    except KeyboardInterrupt:
        pass
    except Exception as exc:  # noqa: BLE001
        log_event(logger, logging.ERROR, "bridge.fatal", f"Bridge exited with error: {exc}", exc=exc)
        err_console.print(f"[bold red]Bridge error:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc


def _make_bridge_client(url: str, token: str | None, timeout: float) -> BridgeClient:
    try:
        return BridgeClient(url, token=token, timeout=timeout)
    except ValueError as exc:
        err_console.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(code=2) from exc


@bridge_app.command("status")
def bridge_status(
    url: Annotated[
        str,
        typer.Option("--url", envvar="SHELLY_BRIDGE_URL", help="Remote bridge base URL."),
    ] = DEFAULT_BRIDGE_URL,
    token: Annotated[
        str | None,
        typer.Option("--token", envvar="SHELLY_BRIDGE_TOKEN", help="Bearer token for bridge HTTP API."),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option("--timeout", min=0.5, help="HTTP timeout in seconds."),
    ] = DEFAULT_HTTP_TIMEOUT,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Emit raw /v1/health JSON payload."),
    ] = False,
) -> None:
    """Query remote bridge health (`GET /v1/health`), exiting 0 when ok and 1 when degraded/unreachable."""
    client = _make_bridge_client(url, token, timeout)
    try:
        status_code, health = client.get_health()
    except BridgeClientError as exc:
        err_console.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    if as_json or not _stdout_is_tty():
        sys.stdout.write(json.dumps(health, indent=2) + "\n")
        sys.stdout.flush()
    else:
        status_str = str(health.get("status", "unknown"))
        style = "bold green" if status_code == 200 else "bold yellow"
        table = Table(title=f"Bridge Health ({url})", show_header=False)
        table.add_column("Field", style="bold")
        table.add_column("Value")
        table.add_row("Status", f"[{style}]{status_str} (HTTP {status_code})[/{style}]")
        table.add_row("Version", str(health.get("version", "—")))
        table.add_row("Uptime", f"{health.get('uptime_s', 0)} s")
        table.add_row("Mode", "read-only" if health.get("read_only") else "read-write")
        table.add_row("BLE Scanning", "yes" if health.get("ble_scanning") else "[red]no[/red]")
        table.add_row("MQTT Connected", "yes" if health.get("mqtt_connected") else "[red]no[/red]")
        if health.get("mqtt_last_error"):
            table.add_row("MQTT Last Error", f"[red]{health['mqtt_last_error']}[/red]")
        table.add_row("Last Packet (UTC)", str(health.get("last_packet_utc") or "—"))
        table.add_row("Configured Devices", str(health.get("configured_devices", 0)))
        table.add_row("Unregistered Seen", str(health.get("unregistered_seen_count", 0)))
        console.print(table)

    if status_code != 200:
        raise typer.Exit(code=1)


@bridge_app.command("seen")
def bridge_seen(
    url: Annotated[
        str,
        typer.Option("--url", envvar="SHELLY_BRIDGE_URL", help="Remote bridge base URL."),
    ] = DEFAULT_BRIDGE_URL,
    token: Annotated[
        str | None,
        typer.Option("--token", envvar="SHELLY_BRIDGE_TOKEN", help="Bearer token for bridge HTTP API."),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option("--timeout", min=0.5, help="HTTP timeout in seconds."),
    ] = DEFAULT_HTTP_TIMEOUT,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Emit raw JSON list."),
    ] = False,
) -> None:
    """List unregistered Shelly BLU devices recently heard by the remote bridge (`GET /v1/seen`)."""
    client = _make_bridge_client(url, token, timeout)
    try:
        devices = client.get_seen()
    except BridgeClientError as exc:
        err_console.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    if as_json or not _stdout_is_tty():
        sys.stdout.write(json.dumps({"ok": True, "devices": devices}, indent=2) + "\n")
        sys.stdout.flush()
        return

    if not devices:
        console.print("[dim]No unregistered Shelly BLU devices heard by the bridge yet.[/dim]")
        return

    table = Table(title=f"Unregistered Sensors Seen by Bridge ({url})")
    table.add_column("BLE MAC", style="magenta", no_wrap=True)
    table.add_column("Name", style="bold")
    table.add_column("RSSI", justify="right")
    table.add_column("Pkts", justify="right")
    table.add_column("Encrypted", justify="center")
    table.add_column("Last Seen (UTC)", style="dim")
    for dev in devices:
        table.add_row(
            str(dev.get("ble_mac") or "—"),
            str(dev.get("name") or "—"),
            f"{dev.get('rssi_dbm')} dBm",
            str(dev.get("packet_count", 0)),
            "yes" if dev.get("encrypted") else "no",
            str(dev.get("last_seen_utc") or "—"),
        )
    console.print(table)


@bridge_app.command("add")
def bridge_add(
    alias: Annotated[
        str,
        typer.Option("--alias", "-a", help="Unique logical device alias."),
    ],
    model: Annotated[
        str,
        typer.Option("--model", "-m", help="Device model identifier (e.g. SBHT-103C, SBHT-203C)."),
    ],
    mac: Annotated[
        str,
        typer.Option("--mac", help="Hardware BLE MAC address (XX:XX:XX:XX:XX:XX)."),
    ],
    tag: Annotated[
        list[str] | None,
        typer.Option("--tag", "-t", help="Flat string tag as key=value (repeatable)."),
    ] = None,
    replace: Annotated[
        bool,
        typer.Option("--replace", help="Replace an existing device entry with the same alias."),
    ] = False,
    url: Annotated[
        str,
        typer.Option("--url", envvar="SHELLY_BRIDGE_URL", help="Remote bridge base URL."),
    ] = DEFAULT_BRIDGE_URL,
    token: Annotated[
        str | None,
        typer.Option("--token", envvar="SHELLY_BRIDGE_TOKEN", help="Bearer token for bridge HTTP API."),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option("--timeout", min=0.5, help="HTTP timeout in seconds."),
    ] = DEFAULT_HTTP_TIMEOUT,
) -> None:
    """Register (or replace) a device on a remote bridge (`POST /v1/devices`)."""
    client = _make_bridge_client(url, token, timeout)
    try:
        parsed_tags = _parse_tag_options(tag)
        normalized_mac = normalize_mac(mac)
        result = client.add_device(
            alias=alias,
            model=model,
            ble_mac=normalized_mac,
            tags=parsed_tags,
            replace=replace,
        )
    except (ValueError, BridgeClientError) as exc:
        err_console.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    saved_dev = result.get("device", {})
    console.print(
        f"[bold green]Registered device[/bold green] [bold]{saved_dev.get('alias', alias)}[/bold] "
        f"([magenta]{saved_dev.get('ble_mac', normalized_mac)}[/magenta]) on [cyan]{url}[/cyan]."
    )


@bridge_app.command("remove")
def bridge_remove(
    alias: Annotated[
        str,
        typer.Argument(help="Device alias to remove from the remote bridge."),
    ],
    url: Annotated[
        str,
        typer.Option("--url", envvar="SHELLY_BRIDGE_URL", help="Remote bridge base URL."),
    ] = DEFAULT_BRIDGE_URL,
    token: Annotated[
        str | None,
        typer.Option("--token", envvar="SHELLY_BRIDGE_TOKEN", help="Bearer token for bridge HTTP API."),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option("--timeout", min=0.5, help="HTTP timeout in seconds."),
    ] = DEFAULT_HTTP_TIMEOUT,
) -> None:
    """Remove a device by alias from a remote bridge (`DELETE /v1/devices/{alias}`)."""
    client = _make_bridge_client(url, token, timeout)
    try:
        client.remove_device(alias)
    except BridgeClientError as exc:
        err_console.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    console.print(f"[bold green]Removed device[/bold green] [bold]{alias}[/bold] from [cyan]{url}[/cyan].")


@bridge_app.command("export")
def bridge_export(
    output_path: Annotated[
        Path | None,
        typer.Argument(help="Optional destination file path; prints YAML to stdout when omitted."),
    ] = None,
    url: Annotated[
        str,
        typer.Option("--url", envvar="SHELLY_BRIDGE_URL", help="Remote bridge base URL."),
    ] = DEFAULT_BRIDGE_URL,
    token: Annotated[
        str | None,
        typer.Option("--token", envvar="SHELLY_BRIDGE_TOKEN", help="Bearer token for bridge HTTP API."),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option("--timeout", min=0.5, help="HTTP timeout in seconds."),
    ] = DEFAULT_HTTP_TIMEOUT,
) -> None:
    """Download the active `contract.yaml` from a remote bridge (`GET /v1/contract`)."""
    client = _make_bridge_client(url, token, timeout)
    try:
        raw = client.get_contract()
        contract = parse_contract(raw)
    except (BridgeClientError, ContractValidationError) as exc:
        err_console.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    if output_path is not None:
        saved = save_contract(contract, output_path)
        console.print(
            f"[bold green]Exported contract v{contract.schema_version}[/bold green] "
            f"({len(contract.devices)} device(s)) to [cyan]{saved}[/cyan]."
        )
        return

    sys.stdout.write(dump_contract_yaml(contract))
    sys.stdout.flush()


@bridge_app.command("apply")
def bridge_apply(
    contract_path: Annotated[
        Path,
        typer.Argument(help="Local contract.yaml file to validate and push to the remote bridge."),
    ],
    url: Annotated[
        str,
        typer.Option("--url", envvar="SHELLY_BRIDGE_URL", help="Remote bridge base URL."),
    ] = DEFAULT_BRIDGE_URL,
    token: Annotated[
        str | None,
        typer.Option("--token", envvar="SHELLY_BRIDGE_TOKEN", help="Bearer token for bridge HTTP API."),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option("--timeout", min=0.5, help="HTTP timeout in seconds."),
    ] = DEFAULT_HTTP_TIMEOUT,
) -> None:
    """Validate a local `contract.yaml` and atomically apply it to a remote bridge (`PUT /v1/contract`)."""
    if not contract_path.is_file():
        err_console.print(f"[bold red]Contract file not found:[/bold red] {contract_path}")
        raise typer.Exit(code=1)

    client = _make_bridge_client(url, token, timeout)
    try:
        contract = load_contract(contract_path)
        client.apply_contract(contract)
    except (ContractValidationError, BridgeClientError) as exc:
        err_console.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[bold green]Applied contract v{contract.schema_version}[/bold green] "
        f"({len(contract.devices)} device(s)) to [cyan]{url}[/cyan]."
    )
