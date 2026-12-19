"""Interactive Textual TUI wrapping shelly-ctl's BLE scanner and GATT helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
import inspect as pyinspect
import logging
from pathlib import Path
import sys
from typing import Annotated, Any

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from rich.console import Console
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Footer, Header, Label, RichLog, Select, Static
from textual.worker import Worker, WorkerState
import typer

from shelly_ctl.gatt import (
    DEFAULT_GATT_TIMEOUT,
    CharacteristicSpec,
    InspectResult,
    format_value,
    inspect_device,
    load_characteristics,
    sync_device_time,
    write_settings,
)
from shelly_ctl.logging_config import (
    LOG_ENV_FILE,
    LOG_ENV_LEVEL,
    configure_logging,
    get_current_session,
    log_event,
    normalize_log_level,
    shutdown_logging,
)
from shelly_ctl.output import fmt_float
from shelly_ctl.scanner import BTHomeReading, ScannedDevice, scan_devices

logger = logging.getLogger(__name__)


def build_cli_command(
    uuid: str | None,
    pending_changes: Mapping[str, int] | None = None,
    *,
    scan_timeout: float = 60.0,
) -> str:
    """Build the exact equivalent `shelly-ctl` CLI command for the current TUI state."""
    if not uuid:
        return f"shelly-ctl scan --timeout {scan_timeout:.0f} --first"

    if pending_changes:
        commands: list[str] = []
        if "temp_units" in pending_changes:
            unit = "c" if pending_changes["temp_units"] == 0 else "f"
            commands.append(f"shelly-ctl set-units {uuid} {unit}")

        if "clock_format" in pending_changes:
            fmt = "24h" if pending_changes["clock_format"] == 0 else "12h"
            commands.append(f"shelly-ctl sync-time {uuid} --format {fmt}")

        config_flags: list[str] = []
        if "invert_display" in pending_changes:
            config_flags.append("--invert" if pending_changes["invert_display"] else "--no-invert")
        if "power_saver" in pending_changes:
            config_flags.append(
                "--power-saver" if pending_changes["power_saver"] else "--no-power-saver"
            )
        if "zigbee_enable" in pending_changes:
            config_flags.append("--zigbee" if pending_changes["zigbee_enable"] else "--no-zigbee")
        if config_flags:
            commands.append(f"shelly-ctl config {uuid} {' '.join(config_flags)}")

        if commands:
            return " && ".join(commands)

    return f"shelly-ctl inspect {uuid}"


def _call_gatt_fn(
    fn: Callable[..., Awaitable[Any]],
    *args: Any,
    ble_device: BLEDevice | None = None,
) -> Awaitable[Any]:
    """Pass cached BLEDevice when supported by `fn`, preserving compatibility with test fakes."""
    if ble_device is not None:
        try:
            params = pyinspect.signature(fn).parameters
            if "ble_device" in params or any(
                p.kind is pyinspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                return fn(*args, ble_device=ble_device)
        except (TypeError, ValueError):
            pass
    return fn(*args)


def _is_non_display_ht_device(dev: ScannedDevice) -> bool:
    """Return True when a discovered device looks like a passive-only non-display BLU H&T."""
    upper = dev.name.upper()
    if "103C" in upper or "DISPLAY" in upper:
        return False
    return "SBHT-" in upper or "BLU H&T" in upper or "BLU HT" in upper


def _ble_error_hints(*, gatt: bool) -> list[str]:
    hints = [
        "Verify Bluetooth is enabled and your terminal has Bluetooth permission "
        "(System Settings -> Privacy & Security -> Bluetooth).",
    ]
    if gatt:
        hints.append(
            "Put the device in BLE pairing mode: press once (SEt), then 4 times rapidly (display shows 'bLE')."
        )
        hints.append("Confirm the CoreBluetooth UUID is still valid.")
    else:
        hints.append("Confirm the Shelly BLU device is powered on and within BLE range.")
    return hints


class SetupModeModal(ModalScreen[bool]):
    """Confirmation modal guiding the user to wake the Shelly BLU device into SEt mode."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("enter", "confirm", "Connect"),
    ]

    DEFAULT_CSS = """
    SetupModeModal {
        align: center middle;
    }
    #modal-dialog {
        width: 68;
        max-width: 92%;
        height: auto;
        border: thick $warning;
        background: $surface;
        padding: 1 2;
    }
    #modal-title {
        text-style: bold;
        color: $warning;
        margin-bottom: 1;
    }
    #modal-body {
        margin-bottom: 1;
    }
    #modal-buttons {
        height: auto;
        align-horizontal: right;
    }
    #modal-buttons Button {
        margin-left: 1;
    }
    """

    def __init__(self, uuid: str, action_label: str, detail: str = "") -> None:
        super().__init__()
        self._uuid = uuid
        self._action_label = action_label
        self._detail = detail

    def compose(self) -> ComposeResult:
        lines = [
            "Put the Shelly BLU device into [bold cyan]BLE Pairing Mode[/bold cyan]:",
            "  1. Press the button [bold]once[/bold] -> display shows [bold]SEt[/bold].",
            "  2. While [bold]SEt[/bold] is shown, press [bold]4 times rapidly[/bold] -> display shows [bold green]bLE[/bold green].",
            "[dim](Note: pressing 4x on the normal screen inverts display colors.)[/dim]",
            "",
            f"Action: [bold]{self._action_label}[/bold]",
            f"Target: [cyan]{self._uuid}[/cyan]",
        ]
        if self._detail:
            lines.append(f"Detail: {self._detail}")

        with Vertical(id="modal-dialog"):
            yield Static("Connectable Setup Mode Required", id="modal-title")
            yield Static("\n".join(lines), id="modal-body")
            with Horizontal(id="modal-buttons"):
                yield Button("Cancel", id="modal-cancel")
                yield Button("Connect", id="modal-connect", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#modal-connect", Button).focus()

    def action_cancel(self) -> None:
        self.dismiss(False)

    def action_confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#modal-cancel")
    def _on_cancel_pressed(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#modal-connect")
    def _on_connect_pressed(self) -> None:
        self.dismiss(True)


class ShellyTuiApp(App[None]):
    """CLI-first Textual TUI for discovering, inspecting, and configuring Shelly BLU devices."""

    TITLE = "shelly-ctl"
    SUB_TITLE = "Shelly BLU TUI (SBHT-103C)"

    BINDINGS = [
        Binding("s", "toggle_scan", "Scan/Stop"),
        Binding("i", "inspect_selected", "Inspect"),
        Binding("t", "sync_time_selected", "Sync Time"),
        Binding("a", "apply_changes", "Apply"),
        Binding("c", "copy_cli", "Copy CLI"),
        Binding("q", "quit", "Quit"),
    ]

    CSS = """
    Screen {
        layout: vertical;
    }
    #status-bar {
        height: 1;
        background: $boost;
        color: $text;
        padding: 0 1;
    }
    #main-split {
        height: 1fr;
        min-height: 12;
    }
    #left-pane {
        width: 44%;
        min-width: 34;
        border-right: solid $primary-darken-2;
        padding: 0 1;
    }
    #right-pane {
        width: 56%;
        padding: 0 1;
    }
    .section-title {
        text-style: bold;
        color: $accent;
        margin-top: 1;
    }
    #devices-table {
        height: 1fr;
        margin-bottom: 1;
    }
    #scan-controls {
        height: auto;
        margin-bottom: 1;
    }
    #device-summary {
        margin-bottom: 1;
    }
    #gatt-telemetry {
        margin-bottom: 1;
    }
    #settings-box {
        height: auto;
        margin-bottom: 1;
    }
    .setting-row {
        height: 3;
        align-vertical: middle;
    }
    .setting-label {
        width: 16;
        padding-top: 1;
    }
    .setting-select {
        width: 1fr;
    }
    #gatt-actions {
        height: auto;
        margin-bottom: 1;
    }
    #gatt-actions Button {
        margin-right: 1;
    }
    #activity-log {
        height: 6;
        border-top: solid $primary-darken-2;
        padding: 0 1;
    }
    #cli-bar {
        height: 3;
        border-top: solid $primary-darken-2;
        padding: 0 1;
        align-vertical: middle;
    }
    #cli-preview {
        width: 1fr;
        padding-top: 1;
    }
    #btn-copy-cli {
        min-width: 12;
    }
    """

    def __init__(
        self,
        *,
        initial_uuid: str | None = None,
        scan_timeout: float = 60.0,
        autostart_scan: bool = True,
        scan_fn: Callable[..., Awaitable[list[ScannedDevice]]] = scan_devices,
        inspect_fn: Callable[..., Awaitable[InspectResult]] = inspect_device,
        sync_time_fn: Callable[..., Awaitable[dict[str, int]]] = sync_device_time,
        write_settings_fn: Callable[..., Awaitable[dict[str, int]]] = write_settings,
    ) -> None:
        super().__init__()
        self._initial_uuid = initial_uuid.strip() if initial_uuid else None
        self._scan_timeout = scan_timeout
        self._autostart_scan = autostart_scan
        self._scan_fn = scan_fn
        self._inspect_fn = inspect_fn
        self._sync_time_fn = sync_time_fn
        self._write_settings_fn = write_settings_fn

        self._specs: dict[str, CharacteristicSpec] = load_characteristics()
        self._editable_specs: list[CharacteristicSpec] = [
            spec for spec in self._specs.values() if spec.writable and spec.values
        ]

        self._devices: dict[str, ScannedDevice] = {}
        self._row_order: list[str] = []
        self._selected_key: str | None = None
        self._inspected: dict[str, InspectResult] = {}
        self._pending_changes: dict[str, int] = {}
        self._scan_worker: Worker[Any] | None = None
        self._gatt_busy: bool = False

    @property
    def selected_device(self) -> ScannedDevice | None:
        if self._selected_key is None:
            return None
        return self._devices.get(self._selected_key)

    @property
    def current_cli_command(self) -> str:
        dev = self.selected_device
        return build_cli_command(
            dev.uuid if dev else None,
            self._pending_changes,
            scan_timeout=self._scan_timeout,
        )

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("Status: Idle", id="status-bar")
        with Horizontal(id="main-split"):
            with Vertical(id="left-pane"):
                yield Label("Discovered Devices", classes="section-title")
                yield DataTable(id="devices-table", cursor_type="row")
                with Horizontal(id="scan-controls"):
                    yield Button("Scan (s)", id="btn-scan", variant="primary")
            with VerticalScroll(id="right-pane"):
                yield Label("Device Telemetry", classes="section-title")
                yield Static("No device selected. Press [bold]s[/bold] to scan.", id="device-summary")
                yield Label("GATT & Coin-Cell State", classes="section-title")
                yield Static(
                    "Press [bold]Inspect (i)[/bold] in Setup Mode (SEt) to read GATT state.",
                    id="gatt-telemetry",
                )
                yield Label("Settings (SBHT-103C)", classes="section-title")
                with Vertical(id="settings-box"):
                    for spec in self._editable_specs:
                        options = [(label, val) for val, label in sorted(spec.values.items())]
                        with Horizontal(classes="setting-row"):
                            yield Label(spec.name, classes="setting-label")
                            yield Select(
                                options,
                                prompt="—",
                                allow_blank=True,
                                id=f"setting-{spec.key}",
                                classes="setting-select",
                            )
                with Horizontal(id="gatt-actions"):
                    yield Button("Inspect (i)", id="btn-inspect", disabled=True)
                    yield Button("Sync Time (t)", id="btn-sync-time", disabled=True)
                    yield Button("Apply (a)", id="btn-apply", variant="success", disabled=True)
        yield RichLog(id="activity-log", max_lines=120, markup=True, wrap=True)
        with Horizontal(id="cli-bar"):
            yield Static("", id="cli-preview")
            yield Button("Copy (c)", id="btn-copy-cli")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#devices-table", DataTable)
        table.add_columns("Name", "Temp", "RH", "Bat", "RSSI", "Pkts")

        session = get_current_session()
        if session is not None and session.enabled and session.path is not None:
            ts = datetime.now().strftime("%H:%M:%S")
            self.query_one("#activity-log", RichLog).write(
                f"[dim]{ts} Log: {session.path} (session {session.session_id})[/dim]"
            )

        if self._initial_uuid:
            seeded = ScannedDevice(
                uuid=self._initial_uuid,
                name="SBHT-103C (manual)",
                rssi=0,
                packet_count=0,
            )
            key = seeded.uuid.upper()
            self._devices[key] = seeded
            self._selected_key = key
            self._refresh_device_table()
            self._log(
                f"Preselected device [cyan]{seeded.uuid}[/cyan].",
                event="tui.preselect",
                data={"uuid": seeded.uuid},
            )

        self._refresh_detail_pane()
        self._refresh_cli_bar()

        if self._autostart_scan:
            self.action_toggle_scan()

    def _log(
        self,
        message: str,
        *,
        event: str = "tui.activity",
        level: int = logging.INFO,
        data: dict[str, Any] | None = None,
        exc: BaseException | None = None,
    ) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.query_one("#activity-log", RichLog).write(f"[dim]{ts}[/dim] {message}")
        try:
            plain = Text.from_markup(message).plain
        except Exception:  # noqa: BLE001 - fall back to raw message if markup is malformed
            plain = message
        log_event(logger, level, event, plain, data=data, exc=exc)

    def _set_status(self, text: str) -> None:
        self.query_one("#status-bar", Static).update(f"Status: {text}")

    def _is_scanning(self) -> bool:
        return self._scan_worker is not None and self._scan_worker.state in {
            WorkerState.PENDING,
            WorkerState.RUNNING,
        }

    def _update_scan_button(self) -> None:
        btn = self.query_one("#btn-scan", Button)
        if self._is_scanning():
            btn.label = "Stop Scan (s)"
            btn.variant = "warning"
        else:
            btn.label = "Scan (s)"
            btn.variant = "primary"

    def _refresh_device_table(self) -> None:
        table = self.query_one("#devices-table", DataTable)
        ordered = sorted(
            self._devices.values(),
            key=lambda d: (d.packet_count > 0, d.rssi),
            reverse=True,
        )
        self._row_order = [d.uuid.upper() for d in ordered]

        table.clear(columns=False)
        for dev in ordered:
            if dev.packet_count == 0:
                temp_s, rh_s, bat_s, rssi_s = "—", "—", "—", "—"
            elif dev.encrypted and dev.temperature is None and dev.humidity is None:
                temp_s, rh_s, bat_s, rssi_s = "enc", "—", "—", f"{dev.rssi}"
            else:
                temp_s = fmt_float(dev.temperature, "°C", 1)
                rh_s = fmt_float(dev.humidity, "%", 0)
                bat_s = f"{dev.battery}%" if dev.battery is not None else "—"
                rssi_s = f"{dev.rssi}"
            name_cell = Text(dev.name)
            if dev.ble_pairing_mode:
                name_cell.append(" [bLE]", style="bold green")
            table.add_row(name_cell, temp_s, rh_s, bat_s, rssi_s, str(dev.packet_count), key=dev.uuid.upper())

        if self._row_order:
            if self._selected_key not in self._devices:
                self._selected_key = self._row_order[0]
            row_idx = self._row_order.index(self._selected_key)
            table.move_cursor(row=row_idx)

    def _refresh_detail_pane(self, *, sync_controls: bool = True) -> None:
        dev = self.selected_device
        summary = self.query_one("#device-summary", Static)
        gatt_box = self.query_one("#gatt-telemetry", Static)
        inspect_btn = self.query_one("#btn-inspect", Button)
        sync_btn = self.query_one("#btn-sync-time", Button)

        if dev is None:
            summary.update("No device selected. Press [bold]s[/bold] to scan.")
            gatt_box.update("Select a device, then press [bold]Inspect (i)[/bold] in Setup Mode (SEt).")
            inspect_btn.disabled = True
            sync_btn.disabled = True
            self._sync_setting_controls(None, reset_values=True)
            self._recompute_pending_changes()
            return

        inspect_btn.disabled = self._gatt_busy
        sync_btn.disabled = self._gatt_busy

        text = Text()
        text.append(dev.name, style="bold")
        if dev.ble_pairing_mode:
            text.append("  [bLE Ready]", style="bold green")
        text.append("  ")
        text.append(dev.uuid, style="cyan")
        if dev.ble_mac:
            text.append("  MAC: ", style="dim")
            text.append(dev.ble_mac, style="magenta")
        text.append("\n")
        if dev.packet_count == 0:
            text.append("No passive BTHome packets yet (preselected by UUID).", style="dim")
        elif dev.encrypted and dev.temperature is None and dev.humidity is None:
            text.append("Encrypted BTHome payload", style="yellow")
            text.append(f"  RSSI: {dev.rssi} dBm  Pkts: {dev.packet_count}")
        else:
            parts = [
                f"Temp: {fmt_float(dev.temperature, ' °C', 2)}",
                f"RH: {fmt_float(dev.humidity, ' %', 1)}",
            ]
            if dev.illuminance is not None:
                parts.append(f"Lux: {fmt_float(dev.illuminance, ' lx', 1)}")
            parts.append(f"Bat: {f'{dev.battery}%' if dev.battery is not None else '—'}")
            parts.append(f"RSSI: {dev.rssi} dBm")
            if dev.ble_pairing_mode is True:
                parts.append("Mode: bLE (GATT Ready)")
            elif dev.connectable is not None:
                parts.append(f"Connectable: {'Yes' if dev.connectable else 'No'}")
            pkt_part = f"Pkts: {dev.packet_count}"
            if dev.packet_id is not None:
                pkt_part += f" (id={dev.packet_id})"
            parts.append(pkt_part)
            text.append("  ".join(parts))
        summary.update(text)

        inspected = self._inspected.get(dev.uuid.upper())
        if inspected is None:
            if _is_non_display_ht_device(dev):
                gatt_box.update(
                    "[yellow]Passive-only sensor detected.[/yellow] GATT commands "
                    "(Inspect / Sync Time / Settings) apply to [bold]SBHT-103C (Display ZB)[/bold] only."
                )
            else:
                gatt_box.update(
                    "Not inspected yet. Put device in [bold]bLE[/bold] mode (1x SEt -> 4x bLE) and press [bold]Inspect (i)[/bold]."
                )
        else:
            lines: list[str] = []
            c1 = inspected.values.get("battery_cell_1")
            c2 = inspected.values.get("battery_cell_2")
            if c1 is not None or c2 is not None:
                c1_s = format_value(self._specs["battery_cell_1"], c1) if c1 is not None else "—"
                c2_s = format_value(self._specs["battery_cell_2"], c2) if c2 is not None else "—"
                delta_s = f" (Δ {abs(c1 - c2) * 0.01:.2f} V)" if c1 is not None and c2 is not None else ""
                lines.append(f"[bold]Cells:[/bold] Cell 1 {c1_s} · Cell 2 {c2_s}{delta_s}")

            for key in ("unix_time", "utc_offset", "temp_offset", "humidity_offset"):
                if key in inspected.values:
                    spec = self._specs[key]
                    lines.append(f"[bold]{spec.name}:[/bold] {format_value(spec, inspected.values[key])}")

            if inspected.diagnostics:
                diag_parts = [f"{k}={v}" for k, v in inspected.diagnostics.items()]
                lines.append(f"[dim]Diagnostics: {', '.join(diag_parts)}[/dim]")

            if inspected.errors:
                err_keys = ", ".join(inspected.errors.keys())
                lines.append(f"[yellow]Partial read errors: {err_keys}[/yellow]")

            gatt_box.update("\n".join(lines) if lines else "GATT inspected (no telemetry values returned).")

        self._sync_setting_controls(inspected, reset_values=sync_controls)
        self._recompute_pending_changes()

    def _sync_setting_controls(
        self,
        inspected: InspectResult | None,
        *,
        reset_values: bool = True,
    ) -> None:
        disabled = self.selected_device is None or self._gatt_busy
        for spec in self._editable_specs:
            select = self.query_one(f"#setting-{spec.key}", Select)
            select.disabled = disabled
            if not reset_values:
                continue
            target_value: Any = Select.NULL
            if inspected is not None and spec.key in inspected.values:
                raw_val = inspected.values[spec.key]
                if raw_val in spec.values:
                    target_value = raw_val
            with select.prevent(Select.Changed):
                select.value = target_value

    def _recompute_pending_changes(self) -> None:
        dev = self.selected_device
        pending: dict[str, int] = {}
        if dev is not None:
            inspected = self._inspected.get(dev.uuid.upper())
            baseline = inspected.values if inspected is not None else {}
            for spec in self._editable_specs:
                select = self.query_one(f"#setting-{spec.key}", Select)
                if not select.is_blank() and isinstance(select.value, int):
                    if baseline.get(spec.key) != select.value:
                        pending[spec.key] = select.value

        self._pending_changes = pending
        apply_btn = self.query_one("#btn-apply", Button)
        apply_btn.disabled = dev is None or self._gatt_busy or not pending
        apply_btn.label = f"Apply ({len(pending)}) (a)" if pending else "Apply (a)"
        self._refresh_cli_bar()

    def _refresh_cli_bar(self) -> None:
        cmd = self.current_cli_command
        preview = Text()
        preview.append("CLI: ", style="bold dim")
        preview.append(cmd, style="green")
        self.query_one("#cli-preview", Static).update(preview)

    @on(DataTable.RowHighlighted, "#devices-table")
    def _on_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.row_key is None or event.row_key.value is None:
            return
        key = str(event.row_key.value)
        if key != self._selected_key and key in self._devices:
            self._selected_key = key
            self._refresh_detail_pane()

    @on(Select.Changed)
    def _on_setting_changed(self, _event: Select.Changed) -> None:
        self._recompute_pending_changes()

    @on(Button.Pressed, "#btn-scan")
    def _on_scan_button(self) -> None:
        self.action_toggle_scan()

    @on(Button.Pressed, "#btn-inspect")
    def _on_inspect_button(self) -> None:
        self.action_inspect_selected()

    @on(Button.Pressed, "#btn-sync-time")
    def _on_sync_time_button(self) -> None:
        self.action_sync_time_selected()

    @on(Button.Pressed, "#btn-apply")
    def _on_apply_button(self) -> None:
        self.action_apply_changes()

    @on(Button.Pressed, "#btn-copy-cli")
    def _on_copy_cli_button(self) -> None:
        self.action_copy_cli()

    def action_copy_cli(self) -> None:
        cmd = self.current_cli_command
        self.copy_to_clipboard(cmd)
        self._log(
            f"Copied CLI command: [green]{cmd}[/green]",
            event="tui.copy_cli",
            data={"command": cmd},
        )

    def action_toggle_scan(self) -> None:
        if self._is_scanning() and self._scan_worker is not None:
            self._scan_worker.cancel()
            self._log("Stopping active BLE scan...", event="tui.scan.stop")
            self._set_status("Idle (scan stopped)")
            self._update_scan_button()
            return

        self._scan_worker = self._run_scan_worker()
        self._update_scan_button()

    @on(Worker.StateChanged)
    def _on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        if event.state is WorkerState.ERROR and event.worker.error is not None:
            exc = event.worker.error
            self._log(
                f"[bold red]Unexpected worker error ({type(exc).__name__}):[/bold red] {exc}",
                event="tui.worker_error",
                level=logging.ERROR,
                data={"worker": event.worker.name, "group": event.worker.group},
                exc=exc,
            )
            self._set_status("Worker error")

    @work(exclusive=True, group="scan")
    async def _run_scan_worker(self) -> None:
        self._set_status(f"Scanning for Shelly BLU devices (up to {self._scan_timeout:.0f}s)...")
        self._log(f"Started passive BTHome scan ({self._scan_timeout:.0f}s timeout).")

        def _on_update(event: str, dev: ScannedDevice, _reading: BTHomeReading) -> None:
            key = dev.uuid.upper()
            prev = self._devices.get(key)
            was_ble = bool(prev.ble_pairing_mode) if prev is not None else False
            self._devices[key] = dev
            newly_selected = self._selected_key is None
            if newly_selected:
                self._selected_key = key
            self._refresh_device_table()
            self._refresh_detail_pane(sync_controls=newly_selected)
            self._set_status(
                f"Scanning (up to {self._scan_timeout:.0f}s · {len(self._devices)} found)"
            )
            if event == "discovered":
                self._log(f"Discovered [bold]{dev.name}[/bold] ([cyan]{dev.uuid}[/cyan], {dev.rssi} dBm).")
            if dev.ble_pairing_mode and not was_ble:
                self._log(
                    f"[green]{dev.name} ({dev.uuid}) is in bLE pairing mode (ready for GATT).[/green]",
                    event="tui.ble_mode",
                    data={"uuid": dev.uuid},
                )

        try:
            devices = await self._scan_fn(timeout=self._scan_timeout, on_update=_on_update)
            newly_selected = False
            for dev in devices:
                key = dev.uuid.upper()
                self._devices[key] = dev
                if self._selected_key is None:
                    self._selected_key = key
                    newly_selected = True
            self._refresh_device_table()
            self._refresh_detail_pane(sync_controls=newly_selected)
            self._log(f"Scan complete ({len(self._devices)} device(s) known).")
            self._set_status(f"Idle ({len(self._devices)} device(s))")
        except asyncio.CancelledError:
            self._set_status(f"Idle ({len(self._devices)} device(s))")
            raise
        except (BleakError, TimeoutError, OSError) as exc:
            self._log_ble_error("Scan", exc, gatt=False)
            self._set_status("Scan error")
        finally:
            self._scan_worker = None
            self._update_scan_button()

    def _log_ble_error(self, action: str, exc: Exception, *, gatt: bool) -> None:
        self._log(
            f"[bold red]{action} failed ({type(exc).__name__}):[/bold red] {exc}",
            event="tui.ble_error",
            level=logging.ERROR,
            data={"action": action, "gatt": gatt, "error_type": type(exc).__name__},
            exc=exc,
        )
        for hint in _ble_error_hints(gatt=gatt):
            ts = datetime.now().strftime("%H:%M:%S")
            self.query_one("#activity-log", RichLog).write(f"[dim]{ts}[/dim]   [dim]- {hint}[/dim]")

    def action_inspect_selected(self) -> None:
        dev = self.selected_device
        if dev is None or self._gatt_busy:
            return
        self.push_screen(
            SetupModeModal(dev.uuid, "Inspect GATT characteristics & coin-cell voltages"),
            callback=lambda confirmed: self._start_inspect(dev.uuid) if confirmed else None,
        )

    def _start_inspect(self, uuid: str) -> None:
        self._run_inspect_worker(uuid)

    async def _stop_scan_before_gatt(self) -> None:
        """Stop any active BLE scan before opening a GATT connection on macOS CoreBluetooth."""
        worker = self._scan_worker
        if worker is None or worker.state not in {WorkerState.PENDING, WorkerState.RUNNING}:
            return
        self._log("Pausing active BLE scan for GATT connection...", event="tui.scan.pause_for_gatt")
        worker.cancel()
        try:
            await worker.wait()
        except Exception:  # noqa: BLE001 - WorkerCancelled / CancelledError expected on cancel
            pass
        self._update_scan_button()

    @work(exclusive=True, group="gatt")
    async def _run_inspect_worker(self, uuid: str) -> None:
        await self._stop_scan_before_gatt()
        self._gatt_busy = True
        self._refresh_detail_pane(sync_controls=False)
        dev = self._devices.get(uuid.upper())
        ble_dev = dev.ble_device if dev is not None else None
        self._set_status(
            f"Connecting via GATT for inspect on {uuid} (ensure bLE mode, up to {DEFAULT_GATT_TIMEOUT:.0f}s)..."
        )
        self._log(f"Inspecting GATT state on [cyan]{uuid}[/cyan]...")
        succeeded = False
        try:
            result = await _call_gatt_fn(self._inspect_fn, uuid, ble_device=ble_dev)
            self._inspected[uuid.upper()] = result
            succeeded = True
            self._log(
                f"[green]Inspected {uuid}[/green] ({len(result.values)} characteristic(s) read)."
            )
            self._set_status("Idle (GATT inspected)")
        except (BleakError, TimeoutError, OSError, ValueError) as exc:
            self._log_ble_error("Inspect", exc, gatt=True)
            self._set_status("Inspect error")
        finally:
            self._gatt_busy = False
            self._refresh_detail_pane(sync_controls=succeeded)

    def action_sync_time_selected(self) -> None:
        dev = self.selected_device
        if dev is None or self._gatt_busy:
            return
        self.push_screen(
            SetupModeModal(dev.uuid, "Sync local UTC time & timezone offset"),
            callback=lambda confirmed: self._start_sync_time(dev.uuid) if confirmed else None,
        )

    def _start_sync_time(self, uuid: str) -> None:
        self._run_sync_time_worker(uuid)

    @work(exclusive=True, group="gatt")
    async def _run_sync_time_worker(self, uuid: str) -> None:
        await self._stop_scan_before_gatt()
        self._gatt_busy = True
        self._refresh_detail_pane(sync_controls=False)
        dev = self._devices.get(uuid.upper())
        ble_dev = dev.ble_device if dev is not None else None
        self._set_status(
            f"Connecting via GATT for time sync on {uuid} (ensure bLE mode, up to {DEFAULT_GATT_TIMEOUT:.0f}s)..."
        )
        self._log(f"Syncing local time to [cyan]{uuid}[/cyan]...")
        try:
            written = await _call_gatt_fn(self._sync_time_fn, uuid, ble_device=ble_dev)
            existing = self._inspected.get(uuid.upper())
            if existing is not None:
                merged = dict(existing.values)
                merged.update(written)
                self._inspected[uuid.upper()] = InspectResult(
                    uuid=existing.uuid,
                    values=merged,
                    errors=existing.errors,
                )
            summary = ", ".join(
                f"{self._specs[k].name}={format_value(self._specs[k], v)}"
                for k, v in written.items()
                if k in self._specs
            )
            local_off = datetime.now().astimezone().utcoffset()
            local_off_min = int(round(local_off.total_seconds() / 60)) if local_off else 0
            note = ""
            if written.get("utc_offset") == 0 and local_off_min < 0:
                note = " [dim](v1.1.x local-epoch workaround applied)[/dim]"
            self._log(f"[green]Time synced on {uuid}:[/green] {summary}{note}")
            self._set_status("Idle (time synced)")
        except (BleakError, TimeoutError, OSError, PermissionError, ValueError) as exc:
            self._log_ble_error("Sync Time", exc, gatt=True)
            self._set_status("Sync Time error")
        finally:
            self._gatt_busy = False
            self._refresh_detail_pane(sync_controls=False)

    def action_apply_changes(self) -> None:
        dev = self.selected_device
        if dev is None or self._gatt_busy or not self._pending_changes:
            return
        updates = dict(self._pending_changes)
        summary = ", ".join(
            f"{self._specs[k].name}={format_value(self._specs[k], v)}"
            for k, v in updates.items()
        )
        self.push_screen(
            SetupModeModal(dev.uuid, f"Write {len(updates)} GATT setting(s)", detail=summary),
            callback=lambda confirmed: self._start_apply_changes(dev.uuid, updates) if confirmed else None,
        )

    def _start_apply_changes(self, uuid: str, updates: dict[str, int]) -> None:
        self._run_apply_worker(uuid, updates)

    @work(exclusive=True, group="gatt")
    async def _run_apply_worker(self, uuid: str, updates: dict[str, int]) -> None:
        await self._stop_scan_before_gatt()
        self._gatt_busy = True
        self._refresh_detail_pane(sync_controls=False)
        dev = self._devices.get(uuid.upper())
        ble_dev = dev.ble_device if dev is not None else None
        self._set_status(
            f"Connecting via GATT for write on {uuid} (ensure bLE mode, up to {DEFAULT_GATT_TIMEOUT:.0f}s)..."
        )
        self._log(f"Writing settings to [cyan]{uuid}[/cyan]...")
        succeeded = False
        try:
            written = await _call_gatt_fn(self._write_settings_fn, uuid, updates, ble_device=ble_dev)
            existing = self._inspected.get(uuid.upper())
            merged = dict(existing.values) if existing is not None else {}
            merged.update(written)
            self._inspected[uuid.upper()] = InspectResult(
                uuid=uuid,
                values=merged,
                errors=existing.errors if existing is not None else {},
            )
            succeeded = True
            summary = ", ".join(
                f"{self._specs[k].name}={format_value(self._specs[k], v)}"
                for k, v in written.items()
                if k in self._specs
            )
            self._log(f"[green]Updated {uuid}:[/green] {summary}")
            self._set_status("Idle (settings applied)")
        except (BleakError, TimeoutError, OSError, PermissionError, ValueError) as exc:
            self._log_ble_error("Apply Settings", exc, gatt=True)
            self._set_status("Apply error")
        finally:
            self._gatt_busy = False
            self._refresh_detail_pane(sync_controls=succeeded)


def _is_interactive_tty() -> bool:
    """Return True when both stdin and stdout are attached to an interactive terminal."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def launch_tui(
    *,
    uuid: str | None = None,
    timeout: float = 60.0,
    no_scan: bool = False,
    is_tty: bool | None = None,
    log_file: Path | str | None = None,
    log_level: str | None = None,
    no_log: bool = False,
) -> None:
    """Validate interactive TTY, configure logging, and launch the Textual TUI."""
    if log_level is not None:
        try:
            normalize_log_level(log_level)
        except ValueError as exc:
            Console(stderr=True).print(f"[bold red]{exc}[/bold red]")
            raise typer.Exit(code=2) from exc

    interactive = _is_interactive_tty() if is_tty is None else is_tty
    if not interactive:
        Console(stderr=True).print(
            "[bold red]`shelly-ctl tui` requires an interactive terminal (TTY).[/bold red] "
            "For non-interactive or scripted use, run `shelly-ctl scan --format json`."
        )
        raise typer.Exit(code=2)

    configure_logging(
        interface="tui",
        command="tui",
        log_file=log_file,
        level=log_level,
        enabled=not no_log,
        metadata={
            "initial_uuid": uuid,
            "scan_timeout": timeout,
            "autostart_scan": not no_scan,
        },
    )
    tui_app = ShellyTuiApp(
        initial_uuid=uuid,
        scan_timeout=timeout,
        autostart_scan=not no_scan,
    )
    try:
        tui_app.run()
    finally:
        shutdown_logging()


tui_cli = typer.Typer(
    name="tui",
    help="Launch the interactive Shelly BLU Textual TUI.",
    add_completion=False,
)


@tui_cli.callback(invoke_without_command=True)
def _tui_entry(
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
    """Launch the interactive Textual TUI for discovering and configuring Shelly BLU devices."""
    launch_tui(
        uuid=uuid,
        timeout=timeout,
        no_scan=no_scan,
        log_file=log_file,
        log_level=log_level,
        no_log=no_log,
    )


def main() -> None:
    """Console script entrypoint for `uv run tui`."""
    tui_cli()
