"""Output formatting and machine-readable serializers for shelly-ctl."""

from __future__ import annotations

from datetime import timezone
from enum import Enum
import json
from typing import Any

from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from shelly_ctl.scanner import BTHomeReading, ScannedDevice

SCHEMA_VERSION = 1
WIDE_TABLE_MIN_WIDTH = 110


class ScanFormat(str, Enum):
    """Supported output formats for `shelly-ctl scan`."""

    AUTO = "auto"
    TABLE = "table"
    CARDS = "cards"
    JSON = "json"
    JSONL = "jsonl"
    TSV = "tsv"
    UUIDS = "uuids"


def resolve_scan_format(
    requested: ScanFormat,
    *,
    is_tty: bool,
    width: int,
) -> ScanFormat:
    """Resolve `auto` into a concrete format based on TTY presence and terminal width."""
    if requested is not ScanFormat.AUTO:
        return requested
    if not is_tty:
        return ScanFormat.JSON
    if width >= WIDE_TABLE_MIN_WIDTH:
        return ScanFormat.TABLE
    return ScanFormat.CARDS


def fmt_float(value: float | None, suffix: str, precision: int = 1) -> str:
    """Format an optional float with unit suffix, or em-dash when absent."""
    if value is None:
        return "—"
    return f"{value:.{precision}f}{suffix}"


def _utc_isoformat(dt: Any) -> str:
    """Serialize a datetime to an ISO-8601 UTC string."""
    return dt.astimezone(timezone.utc).isoformat()


def scanned_device_to_dict(dev: ScannedDevice) -> dict[str, Any]:
    """Convert a ScannedDevice into a stable JSON-serializable dictionary."""
    return {
        "uuid": dev.uuid,
        "ble_mac": dev.ble_mac,
        "name": dev.name,
        "rssi_dbm": dev.rssi,
        "temperature_c": dev.temperature,
        "humidity_pct": dev.humidity,
        "illuminance_lx": dev.illuminance,
        "battery_pct": dev.battery,
        "packet_id": dev.packet_id,
        "packet_count": dev.packet_count,
        "encrypted": dev.encrypted,
        "connectable": dev.connectable,
        "ble_pairing_mode": dev.ble_pairing_mode,
        "last_seen_utc": _utc_isoformat(dev.last_seen),
    }


def serialize_scan_json(
    devices: list[ScannedDevice],
    *,
    timeout_s: float,
    elapsed_s: float,
    stopped_early: bool,
) -> str:
    """Serialize scan results into the versioned JSON envelope."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "command": "scan",
        "ok": True,
        "timeout_s": round(timeout_s, 3),
        "elapsed_s": round(elapsed_s, 3),
        "stopped_early": stopped_early,
        "device_count": len(devices),
        "devices": [scanned_device_to_dict(d) for d in devices],
    }
    return json.dumps(payload, indent=2)


def serialize_scan_event_jsonl(
    event: str,
    dev: ScannedDevice,
    reading: BTHomeReading,
) -> str:
    """Serialize a single live discovery/update event as one compact NDJSON line."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "event": event,
        "uuid": dev.uuid,
        "ble_mac": reading.ble_mac or dev.ble_mac,
        "name": dev.name,
        "rssi_dbm": reading.rssi,
        "temperature_c": reading.temperature,
        "humidity_pct": reading.humidity,
        "illuminance_lx": reading.illuminance,
        "battery_pct": reading.battery,
        "packet_id": reading.packet_id,
        "packet_count": dev.packet_count,
        "encrypted": reading.encrypted,
        "connectable": reading.connectable,
        "ble_pairing_mode": reading.ble_pairing_mode,
        "seen_at_utc": _utc_isoformat(reading.seen_at),
    }
    return json.dumps(payload, separators=(",", ":"))


def serialize_scan_complete_jsonl(
    *,
    elapsed_s: float,
    stopped_early: bool,
    device_count: int,
) -> str:
    """Serialize the terminal summary line for a streaming JSONL scan."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "event": "complete",
        "ok": True,
        "elapsed_s": round(elapsed_s, 3),
        "stopped_early": stopped_early,
        "device_count": device_count,
    }
    return json.dumps(payload, separators=(",", ":"))


def _tsv_cell(value: Any) -> str:
    """Escape tabs/newlines and represent None as empty string for TSV output."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).replace("\t", " ").replace("\r", " ").replace("\n", " ")


def serialize_scan_tsv(devices: list[ScannedDevice]) -> str:
    """Serialize scan results as untruncated, ANSI-free tab-separated values."""
    header = "\t".join(
        [
            "UUID",
            "NAME",
            "TEMP_C",
            "HUMIDITY_PCT",
            "ILLUMINANCE_LX",
            "BATTERY_PCT",
            "RSSI_DBM",
            "PACKET_ID",
            "PACKETS",
            "ENCRYPTED",
            "LAST_SEEN_UTC",
            "BLE_MAC",
        ]
    )
    lines = [header]
    for dev in devices:
        lines.append(
            "\t".join(
                [
                    _tsv_cell(dev.uuid),
                    _tsv_cell(dev.name),
                    _tsv_cell(f"{dev.temperature:.2f}" if dev.temperature is not None else None),
                    _tsv_cell(f"{dev.humidity:.1f}" if dev.humidity is not None else None),
                    _tsv_cell(f"{dev.illuminance:.1f}" if dev.illuminance is not None else None),
                    _tsv_cell(dev.battery),
                    _tsv_cell(dev.rssi),
                    _tsv_cell(dev.packet_id),
                    _tsv_cell(dev.packet_count),
                    _tsv_cell(dev.encrypted),
                    _tsv_cell(_utc_isoformat(dev.last_seen)),
                    _tsv_cell(dev.ble_mac),
                ]
            )
        )
    return "\n".join(lines)


def serialize_scan_uuids(devices: list[ScannedDevice]) -> str:
    """Serialize discovered CoreBluetooth UUIDs, one per line."""
    return "\n".join(dev.uuid for dev in devices)


def serialize_error_json(
    exc: Exception,
    *,
    command: str,
    hints: list[str],
) -> str:
    """Serialize a BLE or CLI runtime error into a structured JSON envelope."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "command": command,
        "ok": False,
        "error": {
            "type": type(exc).__name__,
            "message": str(exc),
            "hints": hints,
        },
    }
    return json.dumps(payload, indent=2)


def render_scan_table(devices: list[ScannedDevice]) -> Table:
    """Render discovered devices as a Rich table without truncating CoreBluetooth UUIDs."""
    show_lux = any(dev.illuminance is not None for dev in devices)

    table = Table(title="Discovered Shelly BLU / BTHome Devices", show_lines=False)
    table.add_column(
        "CoreBluetooth UUID",
        style="cyan",
        no_wrap=True,
        min_width=36,
        overflow="ignore",
    )
    table.add_column("Name", style="bold", no_wrap=True)
    table.add_column("Temp", justify="right", no_wrap=True)
    table.add_column("RH", justify="right", no_wrap=True)
    if show_lux:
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
            temp_str = fmt_float(dev.temperature, " °C", precision=2)
            hum_str = fmt_float(dev.humidity, " %", precision=1)
            lux_str = fmt_float(dev.illuminance, " lx", precision=1)
            bat_str = f"{dev.battery}%" if dev.battery is not None else "—"

        name_cell = Text(dev.name, style="bold")
        if dev.ble_pairing_mode:
            name_cell.append(" [bLE]", style="bold green")

        row: list[RenderableType] = [
            dev.uuid,
            name_cell,
            temp_str,
            hum_str,
        ]
        if show_lux:
            row.append(lux_str)
        row.extend(
            [
                bat_str,
                f"{dev.rssi} dBm",
                str(dev.packet_count),
            ]
        )
        table.add_row(*row)
    return table


def render_scan_cards(
    devices: list[ScannedDevice],
    *,
    title: str | None = None,
) -> Group:
    """Render discovered devices in a compact 2-line card layout safe for 80-col terminals."""
    renderables: list[RenderableType] = []
    if title:
        renderables.append(Text(title, style="bold"))
        renderables.append(Text(""))

    for idx, dev in enumerate(devices):
        header = Text(no_wrap=True, overflow="ignore")
        header.append(dev.name, style="bold")
        if dev.ble_pairing_mode:
            header.append(" [bLE]", style="bold green")
        header.append("  ")
        header.append(dev.uuid, style="cyan")
        if dev.ble_mac:
            header.append("  MAC: ", style="dim")
            header.append(dev.ble_mac, style="magenta")
        renderables.append(header)

        metrics = Text("  ")
        if dev.encrypted and dev.temperature is None and dev.humidity is None:
            metrics.append("encrypted", style="yellow")
            metrics.append("  ")
        else:
            metrics.append("Temp: ", style="dim")
            metrics.append(fmt_float(dev.temperature, " °C", precision=2))
            metrics.append("  RH: ", style="dim")
            metrics.append(fmt_float(dev.humidity, " %", precision=1))
            if dev.illuminance is not None:
                metrics.append("  Lux: ", style="dim")
                metrics.append(fmt_float(dev.illuminance, " lx", precision=1))
            metrics.append("  Bat: ", style="dim")
            metrics.append(f"{dev.battery}%" if dev.battery is not None else "—")
            metrics.append("  ")

        metrics.append("RSSI: ", style="dim")
        metrics.append(f"{dev.rssi} dBm")
        metrics.append("  Pkts: ", style="dim")
        pkt_text = str(dev.packet_count)
        if dev.packet_id is not None:
            pkt_text += f" (id={dev.packet_id})"
        metrics.append(pkt_text)
        renderables.append(metrics)

        if idx < len(devices) - 1:
            renderables.append(Text(""))

    return Group(*renderables)
