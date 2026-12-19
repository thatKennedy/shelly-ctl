# Contributing to `shelly-ctl`

Thank you for your interest in contributing to `shelly-ctl`!

## Development Setup

`shelly-ctl` uses [`uv`](https://docs.astral.sh/uv/) for dependency management and packaging:

```bash
git clone https://github.com/thatKennedy/shelly-ctl.git
cd shelly-ctl
uv sync --extra bridge
```

Run the full test suite (fully mocked — no Bluetooth hardware or MQTT broker required):

```bash
uv run pytest -v
```

## Architecture & Coding Guidelines

See [`AGENTS.md`](AGENTS.md) for the full architecture overview, little-endian byte-packing conventions, and macOS CoreBluetooth notes. Key rules to keep in mind:

1. **Zero-Compiler Binary Wheel Policy**: Keep runtime and `[bridge]` dependencies pure-Python or backed by prebuilt wheels across macOS (`x86_64` + `arm64`) and Linux. Before adding a dependency, verify:
   ```bash
   uv pip compile pyproject.toml --extra bridge \
     --python-platform x86_64-apple-darwin --python-version 3.12 --only-binary :all:
   ```
2. **Declarative GATT Profiles**: Never hardcode GATT UUIDs in Python modules — define them in YAML under `src/shelly_ctl/data/` and include round-trip encode/decode + read-only guard tests.
3. **Mockable I/O**: Inject BLE, MQTT, and HTTP dependencies (`client_factory`, `scanner_factory`, `mqtt_transport`) so all tests run offline without hardware.
4. **Public Repo Hygiene**: Never commit real personal BLE MAC addresses, local user paths (`/Users/<name>`), private LAN IPs, or secrets. Use synthetic documentation values (`AA:BB:CC:DD:EE:01`, `192.0.2.10`, `bridge.local`) in docs and tests.

## Pull Requests

- Ensure `uv run pytest -v` and `uv build` succeed cleanly.
- Update [`CHANGELOG.md`](CHANGELOG.md) and relevant docs (`README.md`, `docs/devices.md`, `docs/bridge.md`) for user-facing changes.
