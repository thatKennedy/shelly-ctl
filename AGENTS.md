# AGENTS.md

Developer and agent guide for `shelly-ctl`, a macOS Python CLI for discovering, diagnosing, and configuring Shelly BLU devices—starting with the **Shelly BLU H&T Display ZB** (`SBHT-103C`, white colorway SKU EAN `3800238073121`).

## Architecture

The project uses a `src/` layout managed by `uv`:

- `src/shelly_ctl/data/sbht_103c.yaml` — Declarative GATT characteristic registry for `SBHT-103C` (UUIDs, integer types, little-endian `struct` formats, read/write permissions, scaling factors, enum labels). Loaded via `importlib.resources` so it works identically in editable installs and built wheels.
- `src/shelly_ctl/gatt.py` — Loads the YAML registry into frozen `CharacteristicSpec` dataclasses, implements validated little-endian `struct` encoders/decoders and value formatters, and provides async `BleakClient` read/write helpers (`inspect_device`, `sync_device_time`, `write_settings`).
- `src/shelly_ctl/scanner.py` — Passive BLE scanner for BTHome v2 (`0xFCD2` / `0000fcd2-0000-1000-8000-00805f9b34fb`) advertisements decoded with `bthome-ble` + `habluetooth.BluetoothServiceInfoBleak`, plus RSSI and packet-cadence statistics computation (`scan_devices`, `monitor_device`, `compute_monitor_stats`). Supports `stop_after`, `on_update` hooks, and PyObjC-safe type coercion for CoreBluetooth.
- `src/shelly_ctl/logging_config.py` — Rotating structured JSONL file logger (`configure_logging`, `log_event`, `read_recent_logs`, `resolve_log_path`) shared by CLI, TUI, `scanner.py`, and `gatt.py`, writing to gitignored `.logs/shelly-ctl.jsonl` with zero `stdout`/`stderr` leakage.
- `src/shelly_ctl/output.py` — TTY- and width-aware format resolution (`ScanFormat`), non-truncating Rich table/card renderers, and machine-readable serializers (`json` versioned envelope, streaming `jsonl`, `tsv`, `uuids`, and structured JSON errors).
- `src/shelly_ctl/tui.py` — Interactive Textual TUI (`ShellyTuiApp`, `SetupModeModal`, `build_cli_command`, plus standalone `tui = "shelly_ctl.tui:main"` console script) calling `scanner.py` and `gatt.py` in-process with dependency-injected async hooks for headless `Pilot` testing.
- `src/shelly_ctl/cli.py` — Typer CLI application (`shelly-ctl = "shelly_ctl.cli:app"`) that launches the TUI when run with no arguments in an interactive TTY (and prints help in non-TTY), plus Rich/JSON subcommands for `scan`, `inspect`, `sync-time`, `set-units`, `config`, `monitor`, `tui`, and `logs`.
- `tests/` — Unit tests covering GATT codecs, YAML schema integrity, BTHome v2 decoding, monitor statistics, mocked async `BleakClient`/`BleakScanner` flows, and Typer CLI invocation.

## `uv` Workflow Commands

Always use `uv` for dependency management, running the CLI, and running tests:

```bash
# Sync dependencies and create/update .venv
uv sync

# Add runtime or dev dependencies
uv add <package>
uv add --dev <package>

# Launch the primary human interface (Textual TUI)
uv run tui
uv run tui --uuid <COREBLUETOOTH-UUID> --no-scan

# Run the CLI
uv run shelly-ctl --help
uv run shelly-ctl scan --timeout 10
uv run shelly-ctl scan --timeout 120 --first --format json
uv run shelly-ctl inspect <COREBLUETOOTH-UUID>
uv run shelly-ctl sync-time <COREBLUETOOTH-UUID> --format 24h
uv run shelly-ctl set-units <COREBLUETOOTH-UUID> c
uv run shelly-ctl config <COREBLUETOOTH-UUID> --no-invert --power-saver --zigbee
uv run shelly-ctl monitor <COREBLUETOOTH-UUID> --duration 30
uv run shelly-ctl tui --timeout 60
uv run shelly-ctl logs --tail 50

# Run the test suite
uv run pytest
```

## macOS CoreBluetooth Caveats

1. **Peripheral UUIDs vs. MAC Addresses**: macOS CoreBluetooth does not expose hardware BLE MAC addresses to user-space apps. Instead, it assigns each peripheral a deterministic per-Mac UUID (e.g., `XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX`). All `shelly-ctl` commands accept this CoreBluetooth UUID (matched case-insensitively) obtained from `shelly-ctl scan`.
2. **Connectable `bLE` Pairing Mode & Button Shortcuts**: Battery-powered Shelly BLU devices sleep between BTHome v2 broadcasts and reject GATT connections during normal operation and in `SEt` alone. To connect (`inspect`, `sync-time`, `set-units`, `config`), press the physical button on the `SBHT-103C` **once** so the display shows `SEt`, then press **4 times rapidly** while `SEt` is shown so the display shows **`bLE`**. In `bLE` mode, the sensor sets bit `0x10` in Shelly manufacturer data (`0x0BA9`, flags `0x11` vs `0x01`) and accepts GATT connections in <1s. On the normal screen (outside `SEt`), `2×` rapid presses toggles the clock segment between **Time** and **Date** (hardware-only, not exposed over GATT—`clock_format` strictly accepts `0=24h` / `1=12h`), `3×` toggles °C/°F, and `4×` inverts e-paper colors. By default, GATT commands prompt the user to confirm `bLE` before connecting (pass `-y` / `--yes` to skip for scripts).
3. **macOS Bluetooth Permissions**: The terminal application running `uv run shelly-ctl` must be granted Bluetooth access under **System Settings → Privacy & Security → Bluetooth**.
4. **Advertisement Bursts & `packet_id`**: Shelly BLU devices transmit short bursts of repeated frames per measurement event, sharing the same BTHome v2 `packet_id`. `scanner.py` uses a fresh `BTHomeBluetoothDeviceData` instance per advertisement to decode every frame and separately tracks both total received packets and unique broadcasts (distinct `packet_id` transitions).
5. **`bthome-ble` Service Info Requirement & PyObjC Type Coercion**: `bthome-ble` 3.x reads `service_info.time` during `_parse_bthome()`, so `scanner.py` constructs `habluetooth.BluetoothServiceInfoBleak` (which provides `time: float`) rather than the minimal `BluetoothServiceInfo`. Because macOS CoreBluetooth (PyObjC) can pass `str`/`int` subclasses (`objc.pyobjc_unicode`, `NSNumber`) that Cython-compiled `habluetooth` rejects, `decode_bthome_advertisement()` coerces all primitive fields to exact Python `str`/`int`/`bytes`/`float` types.
6. **macOS iCloud Drive & `UF_HIDDEN` `.pth` Caveat**: On Python 3.12+ on macOS, `site.py` skips `.pth` files that carry the `UF_HIDDEN` flag. If a repository lives inside an iCloud-synced folder (`~/Documents` or `~/Desktop`), iCloud Drive periodically re-applies `UF_HIDDEN` to `.venv` and `.git`, breaking editable installs (`ModuleNotFoundError: No module named 'shelly_ctl'`). Keep the repo in a non-iCloud directory such as `~/Developer/shelly-ctl` (or set `UV_PROJECT_ENVIRONMENT` to a path outside iCloud).

## Byte-Packing Conventions

All multi-byte GATT characteristics on `SBHT-103C` are **little-endian**:

| Type | `struct` Format | Bytes | Range | Examples |
| :--- | :--- | :---: | :--- | :--- |
| `uint8` | `<B` | 1 | `0..255` | `temp_units`, `clock_format`, `invert_display`, `power_saver`, `zigbee_enable` |
| `uint16` | `<H` | 2 | `0..65535` | `battery_cell_1`, `battery_cell_2` (`0.01 V` per LSB, read-only) |
| `int16` | `<h` | 2 | `-32768..32767` | `utc_offset` (minutes, e.g., `-300` for UTC-05:00), `temp_offset` (`0.1 °C`), `humidity_offset` (`1 %RH`) |
| `uint32` | `<I` | 4 | `0..4294967295` | `unix_time` (UTC epoch seconds) |

Rules:
- Never hardcode GATT UUIDs in Python modules—define them in `src/shelly_ctl/data/sbht_103c.yaml` and access via `load_characteristics()` / `get_characteristic()`.
- Validate integer type, bit-width bounds, enum membership, and `writable` flags **before** opening a BLE connection.
- Writes to read-only characteristics (`battery_cell_1`, `battery_cell_2`) must always raise `PermissionError`.
- **Firmware `v1.1.x` Negative `utc_offset` Quirk**: On `SBHT-103C` firmware `< 1.2.0` (verified on `251118/v1.1.9@a05b3137`), negative `int16` `utc_offset` values are treated by the display firmware as unsigned `uint16` (`65536 + offset`, shifting a 12h clock by +16 min and date by +45 days). `sync_device_time()` defaults to `TimeSyncMode.AUTO`, reading `2A26` over the same BLE connection and baking negative offsets into `unix_time` with `utc_offset = 0` when firmware `< 1.2.0`.

## Troubleshooting Logs

Every CLI command (`uv run shelly-ctl ...`) and TUI session (`uv run tui`) writes rotating, immediately-flushed JSONL records to **`.logs/shelly-ctl.jsonl`** (gitignored, inside the workspace so agents can read it directly without sandbox escalation).

- Inspect directly via `.logs/shelly-ctl.jsonl` or `uv run shelly-ctl logs --tail 50` (auto-emits JSON when non-TTY; supports `--session <id>`, `--level ERROR`, `--path`, `--format json|text`).
- Increase verbosity with `--log-level debug` (or `SHELLY_CTL_LOG_LEVEL=DEBUG`), redirect with `--log-file <path>` (`SHELLY_CTL_LOG_FILE`), or disable with `--no-log`.
- File logging is skipped automatically during `pytest` (`PYTEST_CURRENT_TEST`) unless a `log_file` is explicitly passed.

## Testing Expectations

- `uv run pytest` must pass cleanly **without live Bluetooth hardware** or network access.
- Keep BLE I/O mockable via dependency injection (`client_factory` in `gatt.py`, `scanner_factory` in `scanner.py`) rather than relying on global monkeypatching where avoidable.
- Any new GATT characteristic or device profile added to `src/shelly_ctl/data/` must include round-trip encode/decode tests (including negative values for signed types) and read-only guard tests if applicable.
- Any new CLI command or flag must include `typer.testing.CliRunner` tests covering both happy paths and validation/error exit codes.
