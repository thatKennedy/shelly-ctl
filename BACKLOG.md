# BACKLOG.md

Deferred post-MVP enhancements for `shelly-ctl`.

- [ ] **Simple GUI**: Lightweight desktop or local web UI wrapping `shelly-ctl` scanning, monitoring, and configuration workflows.
- [ ] **Local Device Alias Registry**: Persistent local registry (`devices.toml` or SQLite) mapping friendly names (e.g., `office-ht`, `bedroom-ht`) to macOS CoreBluetooth UUIDs and BTHome MAC addresses.
- [ ] **Declarative Configuration Profiles (`export` / `apply`)**: Export a device's GATT configuration to TOML/JSON and idempotently apply profiles across one or more devices.
- [ ] **Multi-Sensor Reference Calibration Wizard**: Interactive workflow comparing readings against a reference hygrometer/thermometer to compute and write `temp_offset` (`0.1 °C`) and `humidity_offset` (`1 %RH`) GATT values.
- [ ] **Custom Dark/Bright Lux Thresholds**: Configure ambient light lux thresholds governing power-saver e-paper display updates.
- [ ] **Wi-Fi Shelly Gen2/Gen3/Gen4 LAN Support**: Discover and manage Wi-Fi Shelly devices over LAN using mDNS (`zeroconf`) and HTTP JSON-RPC (`httpx`).
- [ ] **Background MQTT Bridge Daemon (`shelly-ctl bridge`)**: Long-running subcommand publishing decoded BTHome v2 telemetry to an MQTT broker using `paho-mqtt` for homelab / Home Assistant deployment.
  - or the sbht_103c.yaml file is passed along with another .yaml "contract" so the MQTT broker can be built