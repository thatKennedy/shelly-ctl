# shelly-ctl

A macOS Python CLI for discovering, monitoring, diagnosing, and configuring **Shelly BLU** Bluetooth Low Energy devices—starting with the **Shelly BLU H&T Display ZB** (`SBHT-103C`, including the White colorway SKU EAN `3800238073121`).

## Features

- **Passive BTHome v2 Scanning (`0xFCD2`)**: Discover nearby Shelly BLU devices and decode temperature, humidity, illuminance (lux), battery percentage, packet ID, and RSSI.
- **GATT Diagnostics (`inspect`)**: Read all `SBHT-103C` configuration characteristics plus individual coin-cell voltages (`0.01 V` resolution) and cell voltage delta.
- **Clock & Timezone Sync (`sync-time`)**: Sync local system UTC epoch, local timezone UTC offset (minutes), and optional `12h`/`24h` clock format.
- **Display & Radio Configuration (`set-units`, `config`)**: Toggle °C/°F units, inverted e-paper display, power-saver mode, and the Zigbee 3.0 radio.
- **Signal & Cadence Monitor (`monitor`)**: Passively track a specific device UUID to inspect packet counts, unique broadcasts, min/avg/max RSSI, and broadcast intervals.
- **Interactive Terminal UI (`tui`)**: Keyboard- and mouse-driven Textual TUI wrapping passive scanning, GATT inspection, time sync, schema-driven `SBHT-103C` settings toggles, and a live copyable equivalent CLI command bar.

## Requirements

- **macOS** with Bluetooth enabled
- **Python 3.11+** and [`uv`](https://docs.astral.sh/uv/)
- **Bluetooth Permission**: Grant Bluetooth access to your terminal app under **System Settings → Privacy & Security → Bluetooth**.

## Setup

```bash
uv sync
```

Verify the installation:

```bash
uv run shelly-ctl --help
```

> **macOS / iCloud Drive Note**: Avoid cloning this repository inside an iCloud-synced folder (such as `~/Documents` or `~/Desktop` when Desktop & Documents Sync is enabled). iCloud Drive repeatedly applies the macOS `UF_HIDDEN` flag to dot-directories (`.venv`, `.git`) and their contents, which causes Python 3.12+ to silently skip editable `.pth` files (`ModuleNotFoundError: No module named 'shelly_ctl'`).
>
> - **Recommended**: Clone into a local, non-iCloud directory such as `~/Developer/shelly-ctl`.
> - **If staying inside `~/Documents`**: Point `uv` to a virtual environment outside iCloud via `export UV_PROJECT_ENVIRONMENT="$HOME/.local/share/venvs/shelly-ctl"`.

## Usage

### Interactive Terminal UI (`uv run tui`) — Primary Human Interface

Launch the Textual TUI from the repository root to scan live, inspect GATT and coin-cell telemetry, toggle `SBHT-103C` settings, and copy the equivalent CLI command:

```bash
# Primary entrypoint (auto-starts a 60s passive scan)
uv run tui

# Or run bare `shelly-ctl` in an interactive terminal
uv run shelly-ctl

# Preselect a known device UUID without waiting for a BTHome broadcast
uv run tui --uuid <COREBLUETOOTH-UUID> --no-scan
```

Keybindings: `s` Scan/Stop · `i` Inspect GATT · `t` Sync Time · `a` Apply Settings · `c` Copy CLI command · `q` Quit. (`uv run tui` and `shelly-ctl tui` require an interactive TTY; non-TTY invocations exit with code `2`.)

---

## CLI Subcommands (Scripting, Pipelines & Agents)

### 1. Discover Devices (`scan`)

macOS CoreBluetooth exposes deterministic per-Mac peripheral UUIDs instead of hardware BLE MAC addresses. Run `scan` first to find your device's CoreBluetooth UUID:

```bash
# Interactive terminal: auto-selects wide table (>=110 cols) or 80-col cards with live progress
uv run shelly-ctl scan --timeout 60

# Stop as soon as the first Shelly BLU device broadcasts (saves waiting on ~60s intervals)
uv run shelly-ctl scan --timeout 120 --first

# Machine-readable output for scripts, jq, and AI agents (also auto-selected when stdout is not a TTY)
uv run shelly-ctl scan --timeout 120 --first --format json
uv run shelly-ctl scan --timeout 120 --format jsonl        # live NDJSON event stream
uv run shelly-ctl scan --timeout 120 --format tsv          # tab-separated values
uv run shelly-ctl scan --timeout 120 --first --format uuids # one full UUID per line
```

`scan` supports `--format` / `-f` (`auto`, `table`, `cards`, `json`, `jsonl`, `tsv`, `uuids`), `--stop-after <N>` / `-n`, `--first`, and graceful `Ctrl+C` early completion. In `json` and `jsonl` modes, Bluetooth errors emit a structured JSON error payload to `stderr` (exit code `1`).

### 2. Enter Connectable BLE Mode (for GATT Commands)

Battery-powered Shelly BLU devices sleep between BTHome v2 broadcasts and reject GATT connections during normal operation (and in `SEt` alone). Before running `inspect`, `sync-time`, `set-units`, or `config`:

1. Press the physical button on the `SBHT-103C` **once** so the e-paper display shows **`SEt`**.
2. While **`SEt`** is shown, press the button **4 times rapidly** so the display shows **`bLE`** (active BLE GATT pairing mode).

*(Note: pressing 4 times rapidly on the normal temp/humidity display inverts the e-paper colors.)*

By default, GATT commands prompt you to confirm `bLE` mode before connecting. Pass `-y` / `--yes` to skip the prompt in scripts.

### 3. Inspect Device Settings & Coin-Cell Voltages (`inspect`)

```bash
uv run shelly-ctl inspect <COREBLUETOOTH-UUID>
```

Displays temperature unit, UNIX time, UTC offset, clock format, display inversion, power saver, temperature/humidity offsets, Zigbee radio state, and individual coin-cell voltages.

### 4. Synchronize Local Time & Timezone (`sync-time`)

```bash
# Sync UTC epoch and local timezone offset (handles DST & v1.1.x firmware automatically)
uv run shelly-ctl sync-time <COREBLUETOOTH-UUID>

# Also set clock display format (12h or 24h) or force timezone mode
uv run shelly-ctl sync-time <COREBLUETOOTH-UUID> --format 24h
uv run shelly-ctl sync-time <COREBLUETOOTH-UUID> --tz-mode local-epoch
```

> **Firmware `v1.1.x` Note**: On `SBHT-103C` firmware `< 1.2.0` (e.g. `v1.1.9`), the firmware interprets negative `int16` `utc_offset` values as unsigned `uint16` (shifting a 12-hour clock forward by +16 minutes and the date by +45 days). By default (`--tz-mode auto`), `shelly-ctl` reads firmware revision (`2A26`) over the same BLE connection and automatically bakes negative offsets into `unix_time` with `utc_offset = 0`.

### 5. Set Temperature Units (`set-units`)

```bash
uv run shelly-ctl set-units <COREBLUETOOTH-UUID> c   # Celsius
uv run shelly-ctl set-units <COREBLUETOOTH-UUID> f   # Fahrenheit
```

### 6. Configure Display & Radio Flags (`config`)

Pass one or more flags to write in a single GATT connection:

```bash
uv run shelly-ctl config <COREBLUETOOTH-UUID> --no-invert --power-saver --zigbee
```

Available flags:
- `--invert` / `--no-invert` — E-paper display polarity
- `--power-saver` / `--no-power-saver` — Power-saver e-paper update mode
- `--zigbee` / `--no-zigbee` — Zigbee 3.0 radio enable

### 7. Monitor RSSI & Broadcast Cadence (`monitor`)

Passively listen to BTHome v2 broadcasts from a specific CoreBluetooth UUID (press `Ctrl+C` anytime to stop early and view summary stats):

```bash
uv run shelly-ctl monitor <COREBLUETOOTH-UUID> --duration 30
```

### 8. Inspect Troubleshooting Logs (`logs`)

Both `uv run tui` and direct `uv run shelly-ctl ...` commands automatically write structured JSONL logs (with per-session IDs, BLE/GATT events, and full tracebacks) to gitignored `.logs/shelly-ctl.jsonl`:

```bash
# View recent events (human text in TTY, JSON when piped/captured)
uv run shelly-ctl logs --tail 50

# Filter to errors or a specific session
uv run shelly-ctl logs --level ERROR
uv run shelly-ctl logs --session <SESSION-ID>

# Enable verbose packet-level debug logs for a TUI or CLI session
uv run tui --log-level debug
uv run shelly-ctl --log-level debug scan --timeout 60 --first
```

Pass `--log-file <path>` (or `SHELLY_CTL_LOG_FILE`) to redirect logs, or `--no-log` to disable file logging for a run.

## Physical Button Reference (`SBHT-103C`)

The single physical button on the **Shelly BLU H&T Display ZB** changes behavior depending on whether the display is in normal view or in **`SEt`** (Setup Mode):

### On the Normal Display
| Button Action | Behavior | Notes |
| :--- | :--- | :--- |
| **1× press** | Enter Setup Mode (`SEt`) | Stays active ~3 min; press 1× again to exit. |
| **2× rapid presses** | Toggle **Clock ↔ Date** display | Switches the clock segment between time and date (`MM.DD` in °F / `DD.MM` in °C). Hardware-only (not exposed over GATT). |
| **3× rapid presses** | Toggle **°C ↔ °F** | Also configurable over GATT (`set-units` / TUI). |
| **4× rapid presses** | **Invert display colors** | Switches light ↔ dark e-paper polarity. Also configurable over GATT (`config --invert/--no-invert` / TUI). |

### While `SEt` Is Displayed (after pressing 1×)
| Button Action | Behavior | Notes |
| :--- | :--- | :--- |
| **1× press** | Exit `SEt` mode | Returns to the normal temp/humidity display. |
| **4× rapid presses** | Enter **BLE GATT Mode (`bLE`)** | Required for `shelly-ctl` GATT operations (`inspect`, `sync-time`, `set-units`, `config`, TUI). |
| **5× rapid presses** | Enter **Zigbee pairing mode** | Displays `zig` / `ZbP` for Zigbee coordinator inclusion. |

### Press-and-Hold Actions
| Button Action | Behavior |
| :--- | :--- |
| **Hold 5s** | Toggle Bluetooth radio on/off |
| **Hold 10s** | Toggle Zigbee radio on/off |
| **Hold 30s** | Factory reset |

> **Tip**: If the display shows a date like `12.14` after syncing or toggling `Clock Format`, press the button **2× rapidly** on the normal screen to switch the segment back to the clock (`12h` / `24h` via `clock_format` only applies to the clock view).

## GATT Characteristic Reference

All `SBHT-103C` GATT UUIDs, little-endian `struct` formats, scaling factors, and access permissions are defined declaratively in [`src/shelly_ctl/data/sbht_103c.yaml`](src/shelly_ctl/data/sbht_103c.yaml).

## Development & Testing

Run the unit test suite (fully mocked—no live Bluetooth hardware required):

```bash
uv run pytest
```

See [`AGENTS.md`](AGENTS.md) for architecture details, byte-packing conventions, and macOS CoreBluetooth caveats, and [`BACKLOG.md`](BACKLOG.md) for planned post-MVP features.
