# Supported Shelly BLU Devices & Commissioning Guide

This document covers the Shelly BLU devices currently in scope for `shelly-ctl`, their hardware and BLE capabilities, GATT support boundaries, physical button shortcuts, and step-by-step commissioning checklists.

## Device Matrix

| Device | Model / Operating Range | Typical Role | BTHome v2 Telemetry | `shelly-ctl` GATT Commissioning | Verification Status |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Shelly BLU H&T Display ZB** | `SBHT-103C` (`-10°C` to `40°C`, 30–70% RH, 2× CR2032, e-paper) | Indoor ambient / desk (`desk-ht`) | `temperature`, `humidity`, `illuminance`, `battery`, `packet_id`, `ble_mac` (`0x0BA9` block `0x0a`) | **Supported** (`sbht_103c.yaml`: `inspect`, `sync-time`, `set-units`, `config`) | Verified on hardware (`C0:2C:ED:43:A2:64`, fw `251118/v1.1.9`) |
| **Shelly BLU H&T ZB** *(no display)* | **`SBHT-203C`**; IP54 (`-20°C` to `60°C`, 0–100% RH, 1× CR2032) | Cold / chest freezer (`chest-freezer`, alarms in `home-server-ops`) | `temperature`, `humidity`, `battery`, `packet_id`, `ble_mac` (`0x0BA9` block `0x0a`) | **Passive BTHome only** *(no screen/clock GATT; do not use `SBHT-103C` GATT commands)* | Verified on hardware (`08:B9:5F:E6:9B:82`) |

> **Important Hardware Guardrails**:
> - **Do not** place the **BLU H&T Display ZB (`SBHT-103C`)** inside a `-18°C` (0°F) chest freezer—its operating floor is `-10°C` and sub-freezing temperatures freeze the e-paper display. Keep it indoors (e.g. desk/office).
> - **GATT commands (`inspect`, `sync-time`, `set-units`, `config`) are `SBHT-103C`-only.** They target the Display ZB GATT profile in [`src/shelly_ctl/data/sbht_103c.yaml`](../src/shelly_ctl/data/sbht_103c.yaml) and do not apply to the non-display **BLU H&T ZB**.

---

## Cross-Mac Identity (`ble_mac` vs. CoreBluetooth UUID)

macOS CoreBluetooth hides hardware BLE MAC addresses from `BLEDevice.address`, exposing a deterministic per-Mac UUID instead. That UUID **differs from Mac to Mac** (your commissioning laptop and your macOS home server see different CoreBluetooth UUIDs for the exact same physical sensor).

`shelly-ctl` resolves this automatically by extracting the sensor's **6-byte little-endian hardware BLE MAC** from Shelly's `0x0BA9` manufacturer data block `0x0a` (with a Linux/BlueZ MAC fallback when `BLEDevice.address` is already a MAC). Always key devices in `contract.yaml` by their hardware **`ble_mac`** (e.g. `C0:2C:ED:43:A2:64`).

---

## Commissioning Checklist A — Shelly BLU H&T Display ZB (`SBHT-103C`, Desk)

1. **Discover & verify passive BTHome v2**:
   ```bash
   uv run shelly-ctl scan --timeout 120 --first
   ```
   Confirm:
   - `encrypted: false` (unencrypted BTHome v2)
   - `ble_mac` is extracted cleanly (e.g., `C0:2C:ED:43:A2:64`)
   - Temperature, humidity, illuminance (if exposed), and battery % decode properly.
2. **Enter connectable `bLE` GATT mode**:
   - Press the physical button **1×** so the display shows **`SEt`**.
   - While **`SEt`** is shown, press the button **4× rapidly** so the display shows **`bLE`** (the TUI and `scan` will also show a `[bLE]` badge).
3. **Inspect & configure via GATT** (or use the interactive TUI via `uv run shelly-ctl`):
   ```bash
   uv run shelly-ctl inspect <COREBLUETOOTH-UUID>
   uv run shelly-ctl sync-time <COREBLUETOOTH-UUID> --format 12h
   uv run shelly-ctl set-units <COREBLUETOOTH-UUID> f
   uv run shelly-ctl config <COREBLUETOOTH-UUID> --no-invert
   ```
   - `inspect` displays firmware revision (`2A26`), both individual coin-cell voltages (`battery_cell_1` / `battery_cell_2`) and cell delta, plus all configuration flags.
   - `sync-time` defaults to `--tz-mode auto`, automatically handling the firmware `< 1.2.0` (`v1.1.9`) negative `utc_offset` bug over the same BLE connection.
4. **Verify normal screen mode**:
   - If the top segment shows a date (e.g., `12.14`) instead of the clock, press the button **2× rapidly** on the normal screen to switch back to time.
5. **Register in `contract.yaml`**:
   ```bash
   uv run shelly-ctl contract add-device contract.yaml \
     --alias desk-ht --model SBHT-103C --mac C0:2C:ED:43:A2:64 \
     --tag location=desk --tag role=ambient
   ```

### Physical Button Reference (`SBHT-103C`)

#### Normal Display
| Action | Behavior | Notes |
| :--- | :--- | :--- |
| **1× press** | Enter Setup Mode (`SEt`) | Active ~3 min; press 1× again to exit. |
| **2× rapid** | Toggle **Clock ↔ Date** | Hardware-only (`MM.DD` in °F / `DD.MM` in °C); not exposed over GATT. |
| **3× rapid** | Toggle **°C ↔ °F** | Also configurable over GATT (`set-units`). |
| **4× rapid** | **Invert display colors** | Light ↔ dark e-paper polarity. Also configurable over GATT (`config --invert/--no-invert`). |

#### Inside `SEt` Mode (after pressing 1×)
| Action | Behavior | Notes |
| :--- | :--- | :--- |
| **1× press** | Exit `SEt` mode | Returns to normal temp/humidity view. |
| **4× rapid** | Enter **`bLE` GATT mode** | Required for `shelly-ctl` GATT commands (`inspect`, `sync-time`, `set-units`, `config`). |
| **5× rapid** | Enter **Zigbee pairing** | Displays `zig` / `ZbP`. |

#### Press-and-Hold
- **Hold 5s**: Toggle Bluetooth radio on/off
- **Hold 10s**: Toggle Zigbee radio on/off
- **Hold 30s**: Factory reset

---

## Commissioning Checklist B — Shelly BLU H&T ZB (No Display, IP54, Chest Freezer)

Because the non-display **BLU H&T ZB** has no screen or clock, it does **not** require `shelly-ctl` GATT commissioning—just wake it, verify unencrypted BTHome v2 + `ble_mac`, and validate sustained RF signal from your bridge host before enabling alarms.

1. **Wake & verify unencrypted BTHome v2 (on your desk)**:
   - Pull the battery tab (or install a fresh cold-rated CR2032).
   - Run a passive scan and 3-minute monitor:
     ```bash
     uv run shelly-ctl scan --timeout 120 --format json
     uv run shelly-ctl monitor <COREBLUETOOTH-UUID> --duration 180
     ```
   - *Tip*: A **1× short press** of the physical button forces an immediate BTHome v2 broadcast so you don't have to wait 60 seconds between checks.
   - Verify:
     - Advertised local name / model code (`SBHT-203C` on verified hardware)
     - `encrypted: false`
     - `ble_mac` extracted cleanly from Shelly `0x0BA9` block `0x0a` (e.g. `08:B9:5F:E6:9B:82`)
     - `temperature_c`, `humidity_pct`, and `battery_pct` (~100%) decode cleanly on ~60s cadence.
2. **Optional one-time firmware / radio check (Shelly app)**:
   - Zigbee on Shelly BLU ZB devices is typically **off by default** (and toggled via a multi-press sequence such as `5×` press), so **avoid accidental multi-presses** while waking it.
   - If you want to check or update firmware before freezer installation, do that once in the Shelly Smart Control / BLE Debug app while keeping **BTHome encryption OFF** for Phase 1.
3. **In-freezer RF placement test (Phase 1 go/no-go gate from your bridge host)**:
   - Place the sensor high inside the chest freezer near the rubber lid gasket (optionally with a small desiccant pouch) and close the lid.
   - Testing with a laptop standing next to the freezer confirms the lid isn't a total Faraday cage, but the **actual Phase 1 go/no-go gate** is measuring sustained RSSI **from the bridge server (e.g., `10.0.0.170`) in its permanent location** (`shelly-ctl monitor` on the server or `shelly-ctl bridge seen --url http://10.0.0.170:8421`):
     - Confirm RSSI stays comfortably above **`-85 dBm`** across several 60s intervals (giving healthy margin above `-90 dBm` / `NoData` alert thresholds in `home-server-ops`).
4. **Register in `contract.yaml` & enable alarms**:
   ```bash
   uv run shelly-ctl contract add-device contract.yaml \
     --alias chest-freezer --model SBHT-203C --mac 08:B9:5F:E6:9B:82 \
     --tag location=basement --tag role=freezer
   ```
   Then commit to `home-server-ops/configs/home_sensors/contract.yaml` and configure threshold/dead-man alerts in `alerts.yaml`.
