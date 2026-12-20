# AGENTS.md

Developer and agent guide for `shelly-ctl`, a macOS Python CLI for discovering, diagnosing, and configuring Shelly BLU devices—starting with the **Shelly BLU H&T Display ZB** (`SBHT-103C`, white colorway SKU EAN `3800238073121`).

## Architecture

The project uses a `src/` layout managed by `uv`:

- `src/shelly_ctl/data/sbht_103c.yaml` — Declarative GATT characteristic registry for `SBHT-103C` (UUIDs, integer types, little-endian `struct` formats, read/write permissions, scaling factors, enum labels). Loaded via `importlib.resources` so it works identically in editable installs and built wheels.
- `src/shelly_ctl/data/contract_schema_v1.json` — Bundled JSON Schema for versioned `contract.yaml` (`schema_version: 1`) bridge contracts.
- `src/shelly_ctl/bthome.py` — Pure-Python BTHome v2 (`0xFCD2`) payload decoder and Shelly `0x0BA9` manufacturer data parser (extracting hardware `ble_mac` from block `0x0a` and `bLE` pairing mode from block `0x01`, with zero C-extension/Rust deps so Intel `x86_64` macOS installs need no compiler).
- `src/shelly_ctl/contract.py` — Frozen `BridgeContract` dataclasses, strict `contract.yaml` v1 loader/validator/serializer, atomic `save_contract()`, and device CRUD helpers.
- `src/shelly_ctl/bridge.py` — Headless passive BLE-to-MQTT bridge engine (`BridgeRuntime`, `PahoMqttPublisher` with `CallbackAPIVersion.VERSION2` + LWT + `on_connect` online republish, `PacketDeduplicator` with `==` check & 120s TTL, Telegraf-safe `build_telemetry_payload()`, `SIGHUP` reload).
- `src/shelly_ctl/bridge_api.py` — Embedded pure-Python Starlette + Uvicorn HTTP Management API (`/v1/health` 200/503, `/v1/seen`, `/v1/contract`, `/v1/devices`, constant-time bearer auth, fail-closed non-loopback check, `--read-only` 403 guard, Uvicorn signal handler override).
- `src/shelly_ctl/bridge_client.py` — Zero-dependency stdlib `urllib.request` HTTP client for workstation remote `bridge` commands.
- `src/shelly_ctl/gatt.py` — Loads the YAML registry into frozen `CharacteristicSpec` dataclasses, implements validated little-endian `struct` encoders/decoders and value formatters, and provides async `BleakClient` read/write helpers (`inspect_device`, `sync_device_time`, `write_settings`).
- `src/shelly_ctl/scanner.py` — Passive BLE scanner for BTHome v2 (`0xFCD2` / `0000fcd2-0000-1000-8000-00805f9b34fb`) advertisements decoded via pure-Python `bthome.py`, plus RSSI and packet-cadence statistics computation (`scan_devices`, `monitor_device`, `compute_monitor_stats`). Supports `stop_after`, `on_update` hooks, hardware `ble_mac` extraction, and PyObjC-safe type coercion for CoreBluetooth.
- `src/shelly_ctl/logging_config.py` — Rotating structured JSONL file logger (`configure_logging`, `log_event`, `read_recent_logs`, `resolve_log_path`) shared by CLI, TUI, `scanner.py`, `gatt.py`, and `bridge.py`, writing to gitignored `.logs/shelly-ctl.jsonl` with zero `stdout`/`stderr` leakage.
- `src/shelly_ctl/output.py` — TTY- and width-aware format resolution (`ScanFormat`), non-truncating Rich table/card renderers, and machine-readable serializers (`json` versioned envelope, streaming `jsonl`, `tsv`, `uuids`, and structured JSON errors).
- `src/shelly_ctl/tui.py` — Interactive Textual TUI (`ShellyTuiApp`, `SetupModeModal`, `build_cli_command`) calling `scanner.py` and `gatt.py` in-process with dependency-injected async hooks for headless `Pilot` testing.
- `src/shelly_ctl/cli.py` — Single console script entrypoint (`shelly-ctl = "shelly_ctl.cli:app"`) that launches the TUI when run with no arguments in an interactive TTY (and prints help in non-TTY), plus Rich/JSON subcommands for `scan`, `inspect`, `sync-time`, `set-units`, `config`, `monitor`, `tui`, `contract`, `bridge`, and `logs`.
- `docs/devices.md` & `docs/bridge.md` — Supported device matrix (`SBHT-103C` + `SBHT-203C`), commissioning checklists, MQTT bridge / `/v1/*` HTTP API reference, and macOS `LaunchAgent` example.
- `tests/` — Unit tests covering pure-Python BTHome v2 & `0x0BA9` decoding, `contract.yaml` v1 validation & atomic persistence, GATT codecs, YAML schema integrity, monitor statistics, mocked async `BleakClient`/`BleakScanner` flows, and Typer CLI/TUI invocation.

## `uv` Workflow Commands

Always use `uv` for dependency management, running the CLI, and running tests:

```bash
# Sync dependencies and create/update .venv
uv sync

# Add runtime or dev dependencies
uv add <package>
uv add --dev <package>

# Launch the primary human interface (Textual TUI in interactive TTY)
uv run shelly-ctl
uv run shelly-ctl tui --uuid <COREBLUETOOTH-UUID> --no-scan

# Run CLI subcommands
uv run shelly-ctl --help
uv run shelly-ctl scan --timeout 10
uv run shelly-ctl scan --timeout 120 --first --format json
uv run shelly-ctl inspect <COREBLUETOOTH-UUID>
uv run shelly-ctl sync-time <COREBLUETOOTH-UUID> --format 24h
uv run shelly-ctl set-units <COREBLUETOOTH-UUID> c
uv run shelly-ctl config <COREBLUETOOTH-UUID> --no-invert --power-saver --zigbee
uv run shelly-ctl monitor <COREBLUETOOTH-UUID> --duration 30
uv run shelly-ctl contract init contract.yaml --topic-prefix home/sensors
uv run shelly-ctl contract validate contract.yaml
uv run shelly-ctl logs --tail 50

# Run the test suite
uv run pytest
```

## macOS CoreBluetooth Caveats

1. **Peripheral UUIDs vs. Hardware BLE MACs**: macOS CoreBluetooth does not expose hardware BLE MAC addresses via `BLEDevice.address`, assigning each peripheral a deterministic per-Mac UUID instead. Local GATT commands accept this CoreBluetooth UUID (matched case-insensitively), while `bthome.py`/`scanner.py` extracts the cross-Mac hardware `ble_mac` from Shelly `0x0BA9` manufacturer data block `0x0a` for `contract.yaml` and MQTT bridging.
2. **Connectable `bLE` Pairing Mode & Button Shortcuts (`SBHT-103C`-Only)**: Battery-powered Shelly BLU devices sleep between BTHome v2 broadcasts and reject GATT connections during normal operation and in `SEt` alone. GATT commands (`inspect`, `sync-time`, `set-units`, `config`) apply only to the Display ZB (`SBHT-103C`); non-display `BLU H&T ZB` sensors are passive BTHome-only. To connect to `SBHT-103C`, press its button **once** (`SEt`), then **4 times rapidly** while `SEt` is shown (`bLE`). In `bLE` mode, the sensor sets bit `0x10` in Shelly manufacturer data (`0x0BA9`, flags `0x11` vs `0x01`) and accepts GATT connections in <1s. See `docs/devices.md` for full button shortcuts and commissioning checklists for both devices.
3. **macOS Bluetooth Permissions**: The terminal application running `uv run shelly-ctl` must be granted Bluetooth access under **System Settings → Privacy & Security → Bluetooth**.
4. **Advertisement Bursts & `packet_id`**: Shelly BLU devices transmit short bursts of repeated frames per measurement event, sharing the same BTHome v2 `packet_id`. `scanner.py` decodes every frame statelessly via pure-Python `bthome.py` and separately tracks both total received packets and unique broadcasts (distinct `packet_id` transitions).
5. **Pure-Python BTHome v2 & Intel `x86_64` Zero-Compiler Compatibility**: `bthome.py` decodes unencrypted BTHome v2 natively using `struct` without `bthome-ble`/`habluetooth`/`cryptography` (which ship `arm64`-only macOS wheels), and `scanner.py` coerces CoreBluetooth PyObjC subclasses (`objc.pyobjc_unicode`, `NSNumber`) to exact Python builtins. All `[bridge]` extras (`paho-mqtt`, `starlette`, `uvicorn`) are pure-Python so Intel `x86_64` macOS hosts can install the GitHub Release wheel with `uv tool install --no-build` (and CI verifies binary wheels with `uv pip compile --only-binary :all:`).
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

Every CLI command and TUI session (`uv run shelly-ctl ...`) writes rotating, immediately-flushed JSONL records to **`.logs/shelly-ctl.jsonl`** (gitignored, inside the workspace so agents can read it directly without sandbox escalation).

- Inspect directly via `.logs/shelly-ctl.jsonl` or `uv run shelly-ctl logs --tail 50` (auto-emits JSON when non-TTY; supports `--session <id>`, `--level ERROR`, `--path`, `--format json|text`).
- Increase verbosity with `--log-level debug` (or `SHELLY_CTL_LOG_LEVEL=DEBUG`), redirect with `--log-file <path>` (`SHELLY_CTL_LOG_FILE`), or disable with `--no-log`.
- File logging is skipped automatically during `pytest` (`PYTEST_CURRENT_TEST`) unless a `log_file` is explicitly passed.

## Testing Expectations

- `uv run pytest` must pass cleanly **without live Bluetooth hardware** or network access.
- **CI-Parity Local Check**: Before committing or tagging a release, run tests under both ANSI color (`FORCE_COLOR=1 TERM=xterm-256color uv run --extra bridge --frozen pytest -v`) and dumb/no-color (`NO_COLOR=1 TERM=dumb uv run --extra bridge --frozen pytest -q`) so Rich/Typer ANSI token-splitting, dumb-terminal width quirks, and `[bridge]` optional-extra mismatches are caught locally before pushing.
- **Rich `Console` Width & ANSI Assertion Rules**: Whenever instantiating a Rich `Console` with an explicit `width`, always pass an explicit `height` too (`Console(width=..., height=...)`), because Rich returns `(80, 25)` on dumb terminals before honoring `width` alone. In `CliRunner` tests (`tests/test_cli.py`), strip ANSI codes via `_strip_ansi()` for human-output assertions while keeping machine-readable `json`/`jsonl`/`tsv`/`uuids` assertions raw to verify zero ANSI leakage.
- Keep BLE I/O mockable via dependency injection (`client_factory` in `gatt.py`, `scanner_factory` in `scanner.py`) rather than relying on global monkeypatching where avoidable.
- Any new GATT characteristic or device profile added to `src/shelly_ctl/data/` must include round-trip encode/decode tests (including negative values for signed types) and read-only guard tests if applicable.
- Any new CLI command or flag must include `typer.testing.CliRunner` tests covering both happy paths and validation/error exit codes.

## Public Open-Source Repository Guidelines

This repository is published publicly on GitHub at `https://github.com/thatKennedy/shelly-ctl`. Every agent session and contributor must uphold public open-source best practices:

- **No Personal Data or Secrets**: Never commit API keys, MQTT passwords, bearer tokens, personal email addresses, local user paths (`/Users/<name>`), private LAN IPs, real personal device BLE MACs/UUIDs, or references to private sibling infrastructure repos. Use RFC 5737 documentation IPs (`192.0.2.10` or `bridge.local`), synthetic MACs (`AA:BB:CC:DD:EE:01`), and generic placeholders (`<user>`) in all docs, examples, and tests.
- **Keep Runtime State Out of Git**: Never commit live `contract.yaml` deployment configs, `.logs/`, or build artifacts (`dist/`). Bundled files under `src/shelly_ctl/data/` must remain strictly generic, read-only schemas and hardware registries.
- **Preserve Zero-Compiler Binary Compatibility**: Before adding or upgrading any runtime or `[bridge]` dependency, verify Intel `x86_64` macOS Python 3.12 `--only-binary :all:` wheel resolution (`uv pip compile pyproject.toml --extra bridge --python-platform x86_64-apple-darwin --python-version 3.12 --only-binary :all:`).
- **Maintain Release Hygiene**: Follow Semantic Versioning, update `CHANGELOG.md` and `docs/` for user-facing changes, and ensure CI (`.github/workflows/ci.yml`) stays green across Python 3.11–3.13 on Linux and macOS (passing `--extra bridge --frozen` to `uv run` after syncing optional extras).

### Open-Source Git & Release Planning

Every plan that includes Git operations must explicitly account for the public open-source nature of this repository:

- **Pre-Commit Audit & Explain First**: Review `git status -s` and diffs before staging—checking for stray runtime files (`contract.yaml`, `.logs/`, `dist/`, `.env`), secrets, or personal data—because anything committed to a public repo persists in Git history even if removed later. Use clean Conventional Commits (`feat:`, `fix:`, `docs:`, `chore:`) with public-safe messages, and explain any unplanned fixes to the user before committing them.
- **Immutable Public History & Tags**: Never `git push --force` to `main` and **never overwrite or move a tag that has already been pushed to GitHub** (`git tag -f` is only permitted on *unpushed* local tags after confirming via `git ls-remote --tags origin` that the tag does not exist remotely). Once a release tag (e.g., `v0.2.0`) is public, ship follow-up fixes as a new SemVer patch tag (`v0.2.1`) so pinned `uv tool install ...@vX.Y.Z` consumers remain reproducible.
- **Explicit Push & Tag Verification**: Never push to a remote unless explicitly asked by the user. Plain `git push` or IDE "Publish" buttons do not push tags—plan release pushes explicitly with `git push origin main --follow-tags`, confirm `git ls-remote --tags origin` lists the tag, and verify GitHub Actions CI and Release workflows are green before updating downstream repos to pin the release.
