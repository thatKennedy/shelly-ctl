# BACKLOG.md

Planned roadmap and post-MVP enhancements for `shelly-ctl`.

## Hardware Profiles & Device Support
- [ ] **`SBHT-203C` GATT Profile (`src/shelly_ctl/data/sbht_203c.yaml`)**: Probe live GATT services on the non-display **Shelly BLU H&T ZB (`SBHT-203C`)** and—if useful diagnostic or configuration characteristics are exposed (e.g., firmware revision `2A26`, Zigbee/BLE radio toggle, temperature/humidity calibration offsets)—add a declarative `sbht_203c.yaml` registry with round-trip codec and read-only guard tests.
- [ ] **Declarative Shelly BLU Model Catalog (`src/shelly_ctl/data/models.yaml`)**: When expanding beyond H&T sensors (e.g., BLU Door/Window, BLU Motion, BLU Button), add a declarative catalog mapping Shelly `0x0BA9` block `0x0b` `model_id` bytes (such as `0x000C` → `SBHT-103C`) to model codes, friendly names, and optional GATT profiles—replacing the name-based `_is_non_display_ht_device()` heuristic in `src/shelly_ctl/tui.py`.
- [ ] **Custom Dark/Bright Lux Thresholds (`SBHT-103C`)**: Configure ambient light lux thresholds governing power-saver e-paper display updates (candidate GATT UUIDs verified on hardware under `DE8A5AAC-A99B-C315-0C80-60D4CBB51225`: `c1a32099-32e8-42d8-99bb-b90ce4abe841` and `c1a32099-32e8-42d8-99bb-b90ce4abe842`, `props=0x0e`).
- [ ] **Additional Discovered `SBHT-103C` GATT Characteristics (`inspect` / `config`)**: Add `Time sync enable` (`317c7868-5889-4572-b6ef-2c436ee5a92a`, `props=0x0e`) plus standard Device Information Service `180A` readouts (`2A29` Manufacturer Name, `2A23` System ID, `2A26` Firmware Revision).
- [ ] **Optional BTHome v2 Encryption Support**: Optional extra for AES-CCM decryption of encrypted Shelly BLU BTHome v2 broadcasts using per-device bindkeys.
- [ ] **Wi-Fi Shelly Gen2/Gen3/Gen4 LAN Support**: Discover and manage Wi-Fi Shelly devices over LAN using mDNS (`zeroconf`) and HTTP JSON-RPC.

## TUI Enhancements
- [ ] **TUI Iteration 2 — Live Monitor & RSSI Sparkline Tab**: Dedicated Monitor view inside `shelly-ctl tui` wrapping `monitor_device()` with a live packet stream, Textual `Sparkline` RSSI graph, min/avg/max cadence metrics, and JSON/CSV export.
- [ ] **TUI Iteration 3 — Editable Calibration Offsets & Reference Wizard**: Interactive inputs for `temp_offset` (`0.1 °C`) and `humidity_offset` (`1 %RH`) with a reference-hygrometer delta calculator.
- [ ] **TUI Iteration 4 — Setup Mode (`SEt`) Countdown & Auto-Retry**: Visual 3-minute countdown indicator after waking a device into `SEt`/`bLE` mode, plus optional retry-until-connectable flow.
- [ ] **TUI Iteration 5 — Persistent Device Registry & Startup Cache**: Load saved device aliases and last-seen UUIDs/readings at TUI startup so known devices are immediately selectable without waiting for a ~60s BTHome broadcast.
- [ ] **TUI Iteration 6 — Multi-Device Batch Operations & Profile Apply**: Multi-select discovered devices in the TUI to batch `sync-time` or apply saved declarative configuration profiles.
- [ ] **TUI Remote Bridge Tab**: Optional TUI panel talking to a remote `shelly-ctl bridge` over `/v1/health` and `/v1/seen` via `bridge_client.py` so commissioning and server RSSI checks live in one interface.

## CLI & Bridge Enhancements
- [ ] **CLI: Extend Structured JSON Output (`--format json`) Across Remaining Commands**: Bring the versioned `output.py` JSON envelope and structured `stderr` error contract to `inspect`, `monitor`, `sync-time`, `set-units`, and `config`.
