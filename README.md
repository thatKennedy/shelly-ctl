# shelly-ctl

[![CI](https://github.com/thatKennedy/shelly-ctl/actions/workflows/ci.yml/badge.svg)](https://github.com/thatKennedy/shelly-ctl/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A macOS/Linux Python CLI, Textual TUI, and passive BLE-to-MQTT bridge for discovering, monitoring, commissioning, and bridging **Shelly BLU** Bluetooth Low Energy devices—supporting the **Shelly BLU H&T Display ZB** (`SBHT-103C`, full GATT + passive BTHome v2) and **Shelly BLU H&T ZB** (`SBHT-203C`, no display, IP54, passive BTHome v2).

## Documentation

- [`docs/devices.md`](docs/devices.md) — Supported device matrix, physical button reference, and commissioning checklists
- [`docs/bridge.md`](docs/bridge.md) — Headless MQTT bridge, `/v1/*` HTTP API reference, Gatus health probe, and macOS `LaunchAgent` example
- [`CHANGELOG.md`](CHANGELOG.md) — Release history
- [`CONTRIBUTING.md`](CONTRIBUTING.md) — Development setup and contributor guidelines

## Features

- **Pure-Python Passive BTHome v2 Scanning (`0xFCD2`) & Hardware `ble_mac`**: Zero-compiler pure-Python BTHome v2 decoder extracting temperature, humidity, illuminance (lux), battery %, packet ID, RSSI, and Shelly `0x0BA9` hardware `ble_mac` (so CoreBluetooth UUIDs map cleanly across Macs and Linux).
- **GATT Diagnostics (`inspect`, `SBHT-103C`)**: Read all `SBHT-103C` configuration characteristics plus individual coin-cell voltages (`0.01 V` resolution) and cell voltage delta.
- **Clock & Timezone Sync (`sync-time`, `SBHT-103C`)**: Sync local system UTC epoch, local timezone UTC offset (minutes), and optional `12h`/`24h` clock format (auto-handling firmware `v1.1.x` negative-offset bugs).
- **Display & Radio Configuration (`set-units`, `config`, `SBHT-103C`)**: Toggle °C/°F units, inverted e-paper display, power-saver mode, and the Zigbee 3.0 radio.
- **Signal & Cadence Monitor (`monitor`)**: Passively track a specific device UUID to inspect packet counts, unique broadcasts, min/avg/max RSSI, and broadcast intervals.
- **Versioned Bridge Contract (`contract`)**: Initialize, validate, and atomically edit `contract.yaml` (`schema_version: 1`) files shared with MQTT telemetry pipelines.
- **Headless MQTT Bridge & HTTP Control Plane (`bridge`)**: Continuous passive BLE-to-MQTT daemon (`shelly-ctl[bridge]`) with LWT availability, `packet_id` deduplication, `SIGHUP` hot-reload, embedded `/v1/*` HTTP API (bearer auth, `--read-only`, `--no-api`), and zero-dependency workstation remote management (`bridge status|seen|add|remove|export|apply`). See [`docs/bridge.md`](docs/bridge.md).
- **Single-Command Interactive TUI (`shelly-ctl`)**: Running bare `shelly-ctl` in an interactive terminal launches the Textual TUI directly (or prints help when piped/non-TTY).

## Requirements

- **macOS** with Bluetooth enabled
- **Python 3.11+** and [`uv`](https://docs.astral.sh/uv/)
- **Bluetooth Permission**: Grant Bluetooth access to your terminal app under **System Settings → Privacy & Security → Bluetooth**.

## Installation

### End Users (`uv tool install`)

Install the single global `shelly-ctl` command directly from a tagged release:

```bash
# Workstation CLI + TUI (includes zero-dependency remote bridge client)
uv tool install "shelly-ctl @ git+https://github.com/thatKennedy/shelly-ctl@v0.2.2"

# Bridge server (pure-Python paho-mqtt, starlette, uvicorn; GitHub Release wheel + --no-build requires no git or compilers)
uv tool install --python 3.12 --no-build \
  "shelly-ctl[bridge] @ https://github.com/thatKennedy/shelly-ctl/releases/download/v0.2.2/shelly_ctl-0.2.2-py3-none-any.whl"
```

### Contributors (Local Development)

```bash
git clone https://github.com/thatKennedy/shelly-ctl.git
cd shelly-ctl
uv sync --extra bridge
uv run shelly-ctl --help
```

> **macOS / iCloud Drive Note**: Avoid cloning this repository inside an iCloud-synced folder (such as `~/Documents` or `~/Desktop` when Desktop & Documents Sync is enabled). iCloud Drive repeatedly applies the macOS `UF_HIDDEN` flag to dot-directories (`.venv`, `.git`) and their contents, which causes Python 3.12+ to silently skip editable `.pth` files (`ModuleNotFoundError: No module named 'shelly_ctl'`).
>
> - **Recommended**: Clone into a local, non-iCloud directory such as `~/Developer/shelly-ctl`.
> - **If staying inside `~/Documents`**: Point `uv` to a virtual environment outside iCloud via `export UV_PROJECT_ENVIRONMENT="$HOME/.local/share/venvs/shelly-ctl"`.

## Usage

### Interactive Terminal UI (`uv run shelly-ctl`) — Primary Human Interface

Launch the Textual TUI from the repository root (or simply `shelly-ctl` when installed via `uv tool install`) to scan live, inspect GATT and coin-cell telemetry, toggle `SBHT-103C` settings, and copy the equivalent CLI command:

```bash
# Primary entrypoint in an interactive terminal (auto-starts a 60s passive scan)
uv run shelly-ctl

# Preselect a known device UUID without waiting for a BTHome broadcast
uv run shelly-ctl tui --uuid <COREBLUETOOTH-UUID> --no-scan
```

Keybindings: `s` Scan/Stop · `i` Inspect GATT · `t` Sync Time · `a` Apply Settings · `c` Copy CLI command · `q` Quit. (`shelly-ctl tui` requires an interactive TTY; non-TTY invocations exit with code `2`, while bare `shelly-ctl` prints help in non-TTY scripts.)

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

### 8. Manage Bridge Contracts (`contract`)

Initialize, validate, and atomically edit versioned `contract.yaml` (`schema_version: 1`) files keyed by hardware `ble_mac`:

```bash
# Create a starter contract.yaml (retain defaults to false for state topics)
uv run shelly-ctl contract init contract.yaml --topic-prefix home/sensors

# Add devices keyed by hardware BLE MAC (from `shelly-ctl scan`)
uv run shelly-ctl contract add-device contract.yaml \
  --alias desk-ht --model SBHT-103C --mac AA:BB:CC:DD:EE:01 \
  --tag location=desk --tag role=ambient

# Validate a contract file (or emit JSON for CI / scripts)
uv run shelly-ctl contract validate contract.yaml
uv run shelly-ctl contract validate contract.yaml --json

# Remove a device entry atomically
uv run shelly-ctl contract remove-device contract.yaml desk-ht
```

### 9. Run & Manage the Headless MQTT Bridge (`bridge`)

Install the optional `[bridge]` extras (`uv sync --extra bridge` locally, or `uv tool install --python 3.12 --no-build "shelly-ctl[bridge] @ https://github.com/thatKennedy/shelly-ctl/releases/download/v0.2.2/shelly_ctl-0.2.2-py3-none-any.whl"` on a server):

```bash
# Run headless BLE-to-MQTT bridge with embedded HTTP API (GitOps --read-only optional)
SHELLY_MQTT_HOST=127.0.0.1 SHELLY_BRIDGE_TOKEN=secret \
  uv run shelly-ctl bridge run --contract contract.yaml --api-bind 0.0.0.0:8421 --read-only

# Manage or inspect a remote bridge from your laptop (uses stdlib HTTP—no [bridge] extra needed!)
uv run shelly-ctl bridge status --url http://bridge.local:8421 --token secret
uv run shelly-ctl bridge seen --url http://bridge.local:8421 --token secret
```

See [`docs/bridge.md`](docs/bridge.md) for the full `/v1/*` HTTP API specification, Gatus `/v1/health` probe config, and sample macOS `LaunchAgent` plist.

### 10. Inspect Troubleshooting Logs (`logs`)

Both interactive TUI sessions and direct `uv run shelly-ctl ...` commands automatically write structured JSONL logs (with per-session IDs, BLE/GATT events, and full tracebacks) to gitignored `.logs/shelly-ctl.jsonl`:

```bash
# View recent events (human text in TTY, JSON when piped/captured)
uv run shelly-ctl logs --tail 50

# Filter to errors or a specific session
uv run shelly-ctl logs --level ERROR
uv run shelly-ctl logs --session <SESSION-ID>

# Enable verbose packet-level debug logs for a TUI or CLI session
uv run shelly-ctl tui --log-level debug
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

See [`AGENTS.md`](AGENTS.md) for architecture details, byte-packing conventions, and macOS CoreBluetooth caveats, [`CONTRIBUTING.md`](CONTRIBUTING.md) for contributor guidelines, and [`BACKLOG.md`](BACKLOG.md) for planned features.

## License

MIT — see [`LICENSE`](LICENSE).
