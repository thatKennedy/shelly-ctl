# BACKLOG.md

Deferred post-MVP enhancements for `shelly-ctl`.

- [ ] move data directory out of scr/ and into root
- [ ] re-evaluate remaining backlog in context of the home-server-ops sibling repo
- [x] **First-Cut CLI-First GUI (`shelly-ctl tui`)**: Textual TUI wrapping passive scan, GATT inspection (including coin-cell voltages), one-key time sync, schema-driven `SBHT-103C` settings toggles, and a live copyable equivalent CLI command bar.
- [ ] **TUI Iteration 2 — Live Monitor & RSSI Sparkline Tab**: Dedicated Monitor view inside `shelly-ctl tui` wrapping `monitor_device()` with a live packet stream, Textual `Sparkline` RSSI graph, min/avg/max cadence metrics, and JSON/CSV export.
- [ ] **TUI Iteration 3 — Editable Calibration Offsets & Reference Wizard**: Interactive inputs for `temp_offset` (`0.1 °C`) and `humidity_offset` (`1 %RH`) with a reference-hygrometer delta calculator (extends the Multi-Sensor Reference Calibration Wizard below).
- [ ] **TUI Iteration 4 — Setup Mode (`SEt`) Countdown & Auto-Retry**: Visual 3-minute countdown indicator after waking a device into `SEt` mode, plus optional retry-until-connectable flow while waiting for the button press.
- [ ] **TUI Iteration 5 — Persistent Device Registry & Startup Cache**: Load saved device aliases and last-seen UUIDs/readings at TUI startup so known devices are immediately selectable without waiting for a ~60s BTHome broadcast (builds on Local Device Alias Registry).
- [ ] **TUI Iteration 6 — Multi-Device Batch Operations & Profile Apply**: Multi-select discovered devices in the TUI to batch `sync-time` or apply saved declarative configuration profiles.
- [ ] **CLI: Extend Structured JSON Output (`--format json`) Across Remaining Commands**: Bring the versioned `output.py` JSON envelope and structured `stderr` error contract to `inspect`, `monitor`, `sync-time`, `set-units`, and `config` (for agents, scripts, and non-Python GUI wrappers).
- [ ] **Local Web UI & Native macOS Menu Bar App**: Next-tier GUI wrappers—either a local `FastAPI` + SSE / `NiceGUI` browser dashboard (`shelly-ctl ui`) or a native SwiftUI macOS menu-bar popover consuming the shared core library or JSON CLI contract.
- [ ] **Local Device Alias Registry**: Persistent local registry (`devices.toml` or SQLite) mapping friendly names (e.g., `office-ht`, `bedroom-ht`) to macOS CoreBluetooth UUIDs and BTHome MAC addresses.
- [ ] **Declarative Configuration Profiles (`export` / `apply`)**: Export a device's GATT configuration to TOML/JSON and idempotently apply profiles across one or more devices.
- [ ] **Multi-Sensor Reference Calibration Wizard**: Interactive workflow comparing readings against a reference hygrometer/thermometer to compute and write `temp_offset` (`0.1 °C`) and `humidity_offset` (`1 %RH`) GATT values.
- [ ] **Custom Dark/Bright Lux Thresholds**: Configure ambient light lux thresholds governing power-saver e-paper display updates (candidate GATT UUIDs verified on hardware under `DE8A5AAC-A99B-C315-0C80-60D4CBB51225`: `c1a32099-32e8-42d8-99bb-b90ce4abe841` and `c1a32099-32e8-42d8-99bb-b90ce4abe842`, `props=0x0e`).
- [ ] **Additional Discovered `SBHT-103C` GATT Characteristics (`inspect` / `config`)**: Add `Time sync enable` (`317c7868-5889-4572-b6ef-2c436ee5a92a`, `props=0x0e`) plus standard Device Information Service `180A` readouts (`2A29` Manufacturer Name, `2A23` System ID, `2A26` Firmware Revision) after verifying payload lengths live.
- [ ] **Wi-Fi Shelly Gen2/Gen3/Gen4 LAN Support**: Discover and manage Wi-Fi Shelly devices over LAN using mDNS (`zeroconf`) and HTTP JSON-RPC (`httpx`).
- [ ] **Background MQTT Bridge Daemon (`shelly-ctl bridge`)**: Long-running subcommand publishing decoded BTHome v2 telemetry to an MQTT broker using `paho-mqtt` for homelab / Home Assistant deployment.
  - or the sbht_103c.yaml file is passed along with another .yaml "contract" so the MQTT broker can be built