# Changelog

All notable changes to `shelly-ctl` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.2] - 2026-12-19

### Fixed
- Wrapped `BridgeRuntime.handle_advertisement` in a strict 2-parameter `_on_advertisement(device, advertisement_data)` callback inside `BridgeRuntime._run_ble_loop` (`src/shelly_ctl/bridge.py`) so `bleak`'s `BaseBleakScanner.register_detection_callback` no longer raises `TypeError: callback must be callable with 2 parameters` due to optional keyword-only test parameters (`now_mono`, `now_utc`).
- Added a regression test in `tests/test_bridge.py` verifying the scanner callback passes both `len(inspect.signature(cb).parameters) == 2` and real `BaseBleakScanner.register_detection_callback` validation.

### Documentation
- Replaced `uv tool install --only-binary :all:` (`--only-binary` is `uv pip`-only) with `uv tool install --python 3.12 --no-build` pointing at the GitHub Release wheel (`shelly_ctl-0.2.2-py3-none-any.whl`) in `README.md`, `docs/bridge.md`, and `AGENTS.md` so clean macOS bridge hosts install with zero source builds and no `git`/Xcode CLT requirement.

## [0.2.1] - 2026-12-19

### Fixed
- Preserve explicit Rich `Console` width under dumb/CI terminals (`Console(width=..., height=...)` in `src/shelly_ctl/cli.py`).
- Strip ANSI escape codes on human-rendered `CliRunner` assertions in `tests/test_cli.py` so CLI tests stay resilient under `FORCE_COLOR=1` and `TERM=xterm-256color` (while keeping machine-readable `json`/`jsonl`/`tsv`/`uuids` assertions raw).

### Changed
- Upgraded GitHub Actions CI & Release workflows to Node 24-native action releases (`actions/checkout@v7`, `astral-sh/setup-uv@v10.4.2`, `softprops/action-gh-release@v3`), added multi-mode terminal testing (`FORCE_COLOR=1 TERM=xterm-256color` and `NO_COLOR=1 TERM=dumb`), `workflow_dispatch`, and `.github/dependabot.yml`.

## [0.2.0] - 2026-12-19

### Added
- Pure-Python BTHome v2 (`0xFCD2`) payload decoder and Shelly `0x0BA9` manufacturer data parser (`src/shelly_ctl/bthome.py`), extracting cross-platform hardware `ble_mac` from block `0x0a` (with BlueZ MAC fallback and split `ADV`/`SCAN_RSP` per-UUID caching).
- Versioned `contract.yaml` (`schema_version: 1`) loader, strict validator, atomic persistence (`src/shelly_ctl/contract.py`), bundled JSON Schema (`src/shelly_ctl/data/contract_schema_v1.json`), and `shelly-ctl contract init|validate|add-device|remove-device` CLI commands.
- Headless passive BLE-to-MQTT bridge daemon (`src/shelly_ctl/bridge.py` + `shelly-ctl bridge run`) under optional `[bridge]` extras (`paho-mqtt`, `starlette`, `uvicorn`), featuring `CallbackAPIVersion.VERSION2`, LWT + `on_connect` `"online"` republish, `==` `packet_id` deduplication with 120s TTL, Telegraf-safe telemetry payloads (`seen_at_utc`, flat `tags`, omitted `None` numerics), and `SIGHUP` hot-reload.
- Embedded pure-Python HTTP Management API (`src/shelly_ctl/bridge_api.py`: `/v1/health` 200/503, `/v1/seen`, `/v1/contract`, `/v1/devices`) with fail-closed non-loopback bearer token enforcement, `--read-only` GitOps mode, `--no-api`, and Uvicorn signal-handler override.
- Zero-dependency stdlib workstation HTTP client (`src/shelly_ctl/bridge_client.py`) and remote CLI commands (`shelly-ctl bridge status|seen|add|remove|export|apply`).
- Hardware-verified support and documentation for both **Shelly BLU H&T Display ZB (`SBHT-103C`)** and **Shelly BLU H&T ZB (`SBHT-203C`)** in [`docs/devices.md`](docs/devices.md), plus [`docs/bridge.md`](docs/bridge.md) with macOS `LaunchAgent` and Gatus probe examples.

### Changed
- Removed `bthome-ble` (and transitive `arm64`-only `cryptography` and `habluetooth`) so `shelly-ctl[bridge]` installs with `--only-binary :all:` and zero C/Rust compilers on Intel `x86_64` macOS, Apple Silicon, and Linux.
- Consolidated `[project.scripts]` to a single global `shelly-ctl` command (bare `shelly-ctl` opens the Textual TUI in interactive terminals; `shelly-ctl tui` passes TUI flags).

## [0.1.0] - 2026-12-14

### Added
- Passive BTHome v2 BLE scanning (`scan`) with responsive TTY table/card renderers and machine-readable `json`, `jsonl`, `tsv`, and `uuids` outputs.
- Declarative `SBHT-103C` GATT registry (`src/shelly_ctl/data/sbht_103c.yaml`) supporting `inspect`, `sync-time`, `set-units`, and `config` (including automatic firmware `< 1.2.0` negative `utc_offset` workaround).
- Signal/cadence passive `monitor` command.
- Interactive Textual TUI (`shelly-ctl` / `shelly-ctl tui`) with setup-mode confirmation modal and copyable equivalent CLI bar.
- Rotating structured JSONL troubleshooting logs (`shelly-ctl logs`).
