# /plan 

Build a Python CLI application named `shelly-ctl` for discovering, diagnosing, and configuring Shelly BLU devices (specifically the Shelly BLU H&T Display ZB, model SBHT-103C) from macOS.

The first unit for development has EAN 3800238073121.

3800238073121 is not a different device or a functional subset—it is the EAN / GTIN barcode (and retailer SKU) specifically for the White variant of the SBHT-103C (Shelly BLU H&T Display ZB).
• Hardware & Firmware: Identical to SBHT-103C. It runs the exact same firmware, dual Bluetooth 5.0 (BTHome v2) + Zigbee 3.0 radios, e-paper display, and GATT characteristic UUIDs. 
• Difference: SBHT-103C is Shelly's internal engineering model code covering both colorways, whereas 3800238073121 identifies the white enclosure SKU (the black enclosure carries its own separate EAN). 


### Tooling & Repo Conventions
- Use `uv` for Python environment and dependency management (`uv init`, `uv add`, `uv run`).
- Use `typer` for the CLI interface, `rich` for formatted terminal tables/output, `bleak` for macOS CoreBluetooth GATT and passive scanning, and `bthome-ble` for BTHome v2 advertisement decoding.
- Include `pytest` and `pytest-asyncio` as dev dependencies.
- Create an `AGENTS.md` file in the repository root documenting architecture, `uv` commands, macOS CoreBluetooth caveats (peripheral UUIDs vs MAC addresses, setup-mode connection window), byte-packing conventions, and testing expectations.
- Create a `BACKLOG.md` file in the repository root capturing deferred post-MVP enhancements.

### V1 MVP Scope
1. **Repository & Package Structure:**
   - `pyproject.toml` configured with `uv` and entrypoint `shelly-ctl = "shelly_ctl.cli:app"`.
   - Modular package layout under `src/shelly_ctl/`:
     - `gatt.py`: GATT characteristic UUID registry, little-endian `struct` encoders/decoders, and async `BleakClient` read/write helpers.
     - `scanner.py`: Passive BTHome (`0xFCD2`) BLE scanner and RSSI/packet-cadence monitor.
     - `cli.py`: Typer CLI commands (`scan`, `inspect`, `sync-time`, `set-units`, `config`, `monitor`).
   - `tests/` with unit tests covering GATT byte encoding/decoding, BTHome parsing, and mocked `BleakClient` operations.

2. **CLI Commands to Implement in V1:**
   - `shelly-ctl scan [--timeout 10]`: Scan for Shelly BLU advertisements, decode BTHome v2 payloads (temp, humidity, lux, battery %, RSSI), and print a Rich table with CoreBluetooth UUIDs.
   - `shelly-ctl inspect <uuid>`: Connect via GATT (prompting user to ensure device is in connectable setup mode) and display all current settings (temp unit, clock format, display inversion, power saver, temp/RH offsets, Zigbee enabled) plus individual coin-cell voltages (`0.01V`).
   - `shelly-ctl sync-time <uuid> [--format 12h|24h]`: Read local system UTC epoch and timezone offset in minutes, write UNIX time (`uint32`), UTC offset (`int16`), and optional clock format (`uint8`) to the device.
   - `shelly-ctl set-units <uuid> <c|f>`: Set temperature display unit (`0` = Celsius, `1` = Fahrenheit).
   - `shelly-ctl config <uuid> [--invert/--no-invert] [--power-saver/--no-power-saver] [--zigbee/--no-zigbee]`: Write boolean display/radio flags.
   - `shelly-ctl monitor <uuid> [--duration 30]`: Passively monitor advertisements from a specific UUID and report packet count, min/avg/max RSSI, and broadcast interval statistics.

3. **GATT Characteristic Reference (`SBHT-103C`) to be saved in a .yaml data file:**
   - Temp Units: `8645a7a9-6bb6-41fa-a120-4034629c2519` (`uint8`: 0=C, 1=F)
   - UNIX Time: `d56a3410-115e-41d1-945b-3a7f189966a1` (`uint32` little-endian)
   - UTC Offset (mins): `08b83239-6f5e-4412-892d-81e59224716e` (`int16` little-endian)
   - Clock Format: `a9e33a3f-0396-41e5-a7c4-30511ffba2ad` (`uint8`: 0=24h, 1=12h)
   - Invert Display: `611723f5-53dd-4289-888a-7523db56bb59` (`uint8`: 0=normal, 1=inverted)
   - Power Saver: `ca9d7a88-2ad3-4940-9b8b-75558d08a3b0` (`uint8`: 0=off, 1=on)
   - Temp Offset (0.1C): `0de178e5-a95d-4988-b042-7145d540a000` (`int16` little-endian)
   - Humidity Offset (1%): `0de178e5-a95d-4988-b042-7145d540a002` (`int16` little-endian)
   - Zigbee Enable: `68348d04-f62c-435d-b075-cc54b9f049cc` (`uint8`: 0=off, 1=on)
   - Battery Cell 1 (0.01V): `8f8e2438-535d-478d-af0f-c3692c3c1bb1` (`uint16` little-endian, read-only)
   - Battery Cell 2 (0.01V): `8f8e2438-535d-478d-af0f-c3692c3c1bb2` (`uint16` little-endian, read-only)

4. **`BACKLOG.md` Items to Include in root:**
   - simple GUI
   - Local device alias registry (`devices.toml` or SQLite) mapping friendly names to macOS CoreBluetooth UUIDs and BTHome MAC addresses.
   - Declarative configuration profile `export` and `apply` commands (TOML/JSON).
   - Multi-sensor reference calibration wizard for computing and writing temperature/humidity offsets.
   - Custom dark/bright lux threshold configuration for power-saver e-ink updates.
   - Wi-Fi Shelly Gen2/Gen3/Gen4 LAN support via mDNS (`zeroconf`) and HTTP JSON-RPC (`httpx`).
   - Background MQTT bridge daemon subcommand (`shelly-ctl bridge`) using `paho-mqtt` for homelab deployment.
