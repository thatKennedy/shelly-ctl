"""Typer CLI entrypoint for shelly-ctl."""

from __future__ import annotations

import asyncio
from datetime import datetime
from enum import Enum
from typing import Annotated

from bleak.exc import BleakError
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
import typer

from shelly_ctl import __version__
from shelly_ctl.gatt import (
    compute_time_sync_payload,
    format_value,
    get_characteristic,
    inspect_device,
    load_characteristics,
    sync_device_time,
    write_settings,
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
    no_args_is_help=True,
)

console = Console()
err_console = Console(stderr=True)


class ClockFormatOption(str, Enum):
    """CLI values for --format on sync-time."""

    H12 = "12h"
    H24 = "24h"


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"shelly-ctl {__version__}")
        raise typer.Exit()


@app.callback()
def main(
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
) -> None:
    """Discover, diagnose, and configure Shelly BLU devices from macOS."""


def _prompt_setup_mode(uuid: str, *, skip_prompt: bool) -> None:
    """Remind the user to wake the Shelly BLU device into connectable setup mode."""
    if skip_prompt:
        return
    console.print(
        Panel(
            "Press the button on the Shelly BLU device [bold]once[/bold] to enter "
            "[bold cyan]Setup Mode[/bold cyan] (e-paper displays [bold]SEt[/bold], "
            "connectable for ~3 minutes).\n"
            f"Target UUID: [bold]{uuid}[/bold]",
            title="Connectable Setup Mode Required",
            border_style="yellow",
        )
    )
    if not typer.confirm("Ready to connect via GATT?", default=True):
        console.print("[yellow]Cancelled.[/yellow]")
        raise typer.Exit(code=0)


def _handle_ble_error(exc: Exception, *, gatt: bool) -> None:
    """Print an actionable error message for BLE/CoreBluetooth failures and exit."""
    hints = [
        "- Verify Bluetooth is enabled on macOS and your terminal app has Bluetooth permission "
        "(System Settings -> Privacy & Security -> Bluetooth).",
    ]
    if gatt:
        hints.extend(
            [
                "- Confirm the device is awake in Setup Mode (single button press; screen shows 'SEt').",
                "- Verify the CoreBluetooth UUID matches the current output of `shelly-ctl scan`.",
            ]
        )
    else:
        hints.append("- Ensure the Shelly BLU device is powered on and within BLE range.")

    err_console.print(
        Panel(
            f"[bold red]{type(exc).__name__}:[/bold red] {exc}\n\n" + "\n".join(hints),
            title="Bluetooth Error",
            border_style="red",
        )
    )
    raise typer.Exit(code=1)


def _fmt_float(value: float | None, suffix: str, precision: int = 1) -> str:
    if value is None:
        return "—"
    return f"{value:.{precision}f}{suffix}"


def _render_scan_table(devices: list[ScannedDevice]) -> Table:
    table = Table(title="Discovered Shelly BLU / BTHome Devices", show_lines=False)
    table.add_column("CoreBluetooth UUID", style="cyan", no_wrap=True)
    table.add_column("Name", style="bold", no_wrap=True)
    table.add_column("Temp", justify="right", no_wrap=True)
    table.add_column("RH", justify="right", no_wrap=True)
    table.add_column("Lux", justify="right", no_wrap=True)
    table.add_column("Bat", justify="right", no_wrap=True)
    table.add_column("RSSI", justify="right", no_wrap=True)
    table.add_column("Pkts", justify="right", no_wrap=True)

    for dev in devices:
        if dev.encrypted and dev.temperature is None and dev.humidity is None:
            temp_str = "[yellow]encrypted[/yellow]"
            hum_str = "—"
            lux_str = "—"
            bat_str = "—"
        else:
            temp_str = _fmt_float(dev.temperature, " °C", precision=2)
            hum_str = _fmt_float(dev.humidity, " %", precision=1)
            lux_str = _fmt_float(dev.illuminance, " lx", precision=1)
            bat_str = f"{dev.battery}%" if dev.battery is not None else "—"

        table.add_row(
            dev.uuid,
            dev.name,
            temp_str,
            hum_str,
            lux_str,
            bat_str,
            f"{dev.rssi} dBm",
            str(dev.packet_count),
        )
    return table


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
        typer.Option("--timeout", "-t", min=0.5, help="Scan duration in seconds."),
    ] = 10.0,
) -> None:
    """Scan passively for Shelly BLU / BTHome v2 advertisements."""
    try:
        with console.status(
            f"[bold cyan]Scanning for Shelly BLU BTHome advertisements ({timeout:.0f}s)...[/bold cyan]"
        ):
            devices = asyncio.run(scan_devices(timeout=timeout))
    except (BleakError, TimeoutError, OSError) as exc:
        _handle_ble_error(exc, gatt=False)
        return

    if not devices:
        console.print(
            "[yellow]No BTHome (0xFCD2) devices detected.[/yellow] "
            "Try increasing `--timeout` or pressing the device button once to trigger an advertisement."
        )
        return

    console.print(_render_scan_table(devices))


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
    ] = 15.0,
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
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip interactive setup-mode confirmation prompt."),
    ] = False,
    timeout: Annotated[
        float,
        typer.Option("--timeout", "-t", min=1.0, help="GATT connection timeout in seconds."),
    ] = 15.0,
) -> None:
    """Sync local UTC epoch, timezone offset, and optional clock format to the device."""
    fmt_raw: int | None = None
    if clock_format is ClockFormatOption.H24:
        fmt_raw = 0
    elif clock_format is ClockFormatOption.H12:
        fmt_raw = 1

    preview_now = datetime.now().astimezone()
    preview = compute_time_sync_payload(now=preview_now, clock_format=fmt_raw)
    console.print(
        f"Local clock preview: [bold]{preview_now.strftime('%Y-%m-%d %H:%M:%S %Z')}[/bold] "
        f"(epoch={preview['unix_time']}, offset={preview['utc_offset']:+d} min)"
    )

    _prompt_setup_mode(uuid, skip_prompt=yes)

    try:
        with console.status(f"[bold cyan]Syncing time to {uuid}...[/bold cyan]"):
            written = asyncio.run(
                sync_device_time(uuid, clock_format=fmt_raw, timeout=timeout)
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
    ] = 15.0,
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
    ] = 15.0,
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
                f"T={_fmt_float(reading.temperature, '°C', 2)} "
                f"RH={_fmt_float(reading.humidity, '%', 1)} "
                f"Lux={_fmt_float(reading.illuminance, 'lx', 1)} "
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
