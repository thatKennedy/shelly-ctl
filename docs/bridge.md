# Headless MQTT Bridge, HTTP Control Plane & macOS `LaunchAgent` Guide

`shelly-ctl[bridge]` runs a lightweight, zero-compiler passive BLE-to-MQTT bridge (`shelly-ctl bridge run`) that forwards Shelly BLU BTHome v2 advertisements into an MQTT broker while exposing a broker-independent `/v1/*` HTTP management and health API.

## Installation (Zero-Compiler Safe for Intel `x86_64` & Apple Silicon macOS)

All base and `[bridge]` dependencies (`paho-mqtt`, `starlette`, `uvicorn`) are pure-Python or ship binary macOS `x86_64` / `universal2` wheels—no Xcode CLT (`clang`) or Rust (`cargo`) required:

```bash
# Install pinned server Release wheel with bridge extras (recommended for Intel x86_64 macOS; --no-build enforces zero source builds and needs no git/Xcode CLT)
uv tool install --python 3.12 --no-build \
  "shelly-ctl[bridge] @ https://github.com/thatKennedy/shelly-ctl/releases/download/v0.2.2/shelly_ctl-0.2.2-py3-none-any.whl"

# Base workstation install (no [bridge] extra needed for remote `bridge status/seen/add/...`!)
uv tool install "shelly-ctl @ git+https://github.com/thatKennedy/shelly-ctl@v0.2.2"
```

---

## `contract.yaml` (`schema_version: 1`)

Devices are keyed by their **hardware BLE MAC** (extracted from Shelly `0x0BA9` block `0x0a`, with Linux/BlueZ fallback) so one contract works identically across macOS and Linux hosts:

```yaml
schema_version: 1

mqtt:
  topic_prefix: "home/sensors"          # OSS default is "shelly/blu"
  state_topic_template: "{prefix}/{alias}/state"
  qos: 1
  retain: false                         # Controls {prefix}/{alias}/state ONLY; bridge LWT status is always retained

bridge:
  deduplicate_packet_id: true           # Exact == check (255 -> 0 safe) with 120s TTL
  publish_unregistered_seen: false      # Set true to publish retained JSON to {prefix}/bridge/seen

devices:
  - alias: desk-ht
    model: SBHT-103C
    ble_mac: "AA:BB:CC:DD:EE:01"
    tags:
      location: desk
      role: ambient
  - alias: chest-freezer
    model: SBHT-203C
    ble_mac: "AA:BB:CC:DD:EE:02"
    tags:
      location: basement
      role: freezer
```

### MQTT Topics
- **`{prefix}/{alias}/state`** (`retain` controlled by `mqtt.retain`, default `false`):
  ```json
  {
    "schema_version": 1,
    "alias": "chest-freezer",
    "model": "SBHT-203C",
    "ble_mac": "AA:BB:CC:DD:EE:02",
    "tags": {"location": "basement", "role": "freezer"},
    "temperature_c": -18.4,
    "humidity_pct": 35.0,
    "battery_pct": 100,
    "rssi_dbm": -72,
    "packet_id": 23,
    "seen_at_utc": "2026-12-19T20:15:02Z"
  }
  ```
  - Absent optional measurements (e.g., `illuminance_lx` on `SBHT-203C`) are **omitted** rather than emitted as `null` for clean InfluxDB schema compatibility.
  - `seen_at_utc` uses RFC 3339 UTC so Telegraf `json_v2` (`timestamp_path = "seen_at_utc"`) stamps metrics by true capture time.
- **`{prefix}/bridge/status`** (always `retain=true` + MQTT LWT): `"online"` (re-published on every `on_connect` / broker restart) or `"offline"` (LWT or clean shutdown).
- **`{prefix}/bridge/seen`** (optional, only when `publish_unregistered_seen: true`, retained JSON): unregistered sensors heard by the bridge (never matches `{prefix}/+/state`).

---

## Built-in HTTP Management API (`/v1/*`)

| Method | Path | Behavior |
| :--- | :--- | :--- |
| `GET` | `/v1/health` | Returns **`200`** when `ble_scanning && mqtt_connected`, **`503`** when degraded (always with full diagnostic JSON, even when Mosquitto is down). |
| `GET` | `/v1/seen` | Lists unregistered Shelly BLU sensors recently heard by the server (`ble_mac`, `uuid`, `name`, `rssi_dbm`, `packet_id`, `encrypted`, `last_seen_utc`, `packet_count`). |
| `GET` | `/v1/contract` | Returns active `contract.yaml` as JSON (or YAML when `Accept: application/yaml`). |
| `POST` | `/v1/devices` | Validates, atomically writes `contract.yaml`, and hot-reloads (`403` in `--read-only`). |
| `DELETE` | `/v1/devices/{alias}` | Removes device by alias, atomically writes `contract.yaml`, and hot-reloads (`403` in `--read-only`). |
| `PUT` | `/v1/contract` | Validates and atomically replaces the full contract (`403` in `--read-only`). |

### Security Defaults (Fail-Closed)
- Default bind is loopback only (`--api-bind 127.0.0.1:8421`).
- Binding to any non-loopback address (e.g., `0.0.0.0:8421`) **refuses to start** unless `--api-token` / `SHELLY_BRIDGE_TOKEN` is set.
- Pass `--read-only` for GitOps-managed servers so `/v1/health`, `/v1/seen`, and `/v1/contract` stay accessible while all remote mutations return `403 Forbidden` (deploy `contract.yaml` from Git and send `SIGHUP` to hot-reload!).
- Pass `--no-api` to disable the HTTP server entirely.

### Remote Workstation CLI
```bash
export SHELLY_BRIDGE_URL="http://bridge.local:8421"
export SHELLY_BRIDGE_TOKEN="your-secret-token"

shelly-ctl bridge status          # Exits 0 on 200 ok, 1 on 503 degraded or unreachable
shelly-ctl bridge seen            # See sensors in range of the server (great for freezer RSSI checks!)
shelly-ctl bridge export          # Print active server contract.yaml
shelly-ctl bridge add --alias desk-ht --model SBHT-103C --mac AA:BB:CC:DD:EE:01 --tag location=desk
shelly-ctl bridge remove desk-ht
shelly-ctl bridge apply ./contract.yaml
```

### Example Gatus `/v1/health` Check
```yaml
- name: Shelly BLE-MQTT Bridge
  url: "http://bridge.local:8421/v1/health"
  headers:
    Authorization: "Bearer ${SHELLY_BRIDGE_TOKEN}"
  interval: 60s
  conditions:
    - "[STATUS] == 200"
    - "[BODY].ble_scanning == true"
    - "[BODY].mqtt_connected == true"
```

---

## Sample macOS User `LaunchAgent` (GitOps `--read-only` Mode)

Run the bridge as a logged-in GUI **User `LaunchAgent`** (`~/Library/LaunchAgents/com.shelly-ctl.bridge.plist`, NOT a root `LaunchDaemon`) so macOS CoreBluetooth TCC permissions work cleanly:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.shelly-ctl.bridge</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/<user>/.local/bin/shelly-ctl</string>
    <string>bridge</string>
    <string>run</string>
    <string>--contract</string>
    <string>/Users/<user>/.config/shelly-ctl/contract.yaml</string>
    <string>--api-bind</string>
    <string>0.0.0.0:8421</string>
    <string>--read-only</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>SHELLY_MQTT_HOST</key>
    <string>127.0.0.1</string>
    <key>SHELLY_MQTT_PORT</key>
    <string>1883</string>
    <key>SHELLY_MQTT_USERNAME</key>
    <string>shelly_bridge</string>
    <key>SHELLY_MQTT_PASSWORD</key>
    <string>REPLACE_ME</string>
    <key>SHELLY_BRIDGE_TOKEN</key>
    <string>REPLACE_ME</string>
    <key>SHELLY_CTL_LOG_FILE</key>
    <string>/Users/<user>/Library/Logs/shelly-bridge.jsonl</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/Users/<user>/Library/Logs/shelly-bridge.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/<user>/Library/Logs/shelly-bridge.stderr.log</string>
</dict>
</plist>
```

Hot-reload `contract.yaml` after a GitOps sync without dropping BLE scanning or MQTT connections:

```bash
launchctl kill HUP gui/$(id -u)/com.shelly-ctl.bridge
```
