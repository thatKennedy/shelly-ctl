"""Headless passive BLE-to-MQTT bridge daemon for Shelly BLU sensors."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import signal
import time
from typing import Any, Protocol

from bleak import BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from shelly_ctl import __version__
from shelly_ctl.bthome import SHELLY_MANUFACTURER_ID, parse_shelly_manufacturer_data
from shelly_ctl.contract import (
    CONTRACT_SCHEMA_VERSION,
    BridgeContract,
    ContractValidationError,
    DeviceEntry,
    load_contract,
    save_contract,
)
from shelly_ctl.logging_config import log_event
from shelly_ctl.scanner import BTHomeReading, decode_bthome_advertisement

logger = logging.getLogger(__name__)

DEFAULT_DEDUPE_TTL_SECONDS = 120.0
DEFAULT_SCAN_RESTART_DELAY_SECONDS = 2.0


def format_rfc3339_utc(dt: datetime) -> str:
    """Format a datetime as compact RFC 3339 UTC (`YYYY-MM-DDTHH:MM:SSZ`) for Telegraf."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class MqttConnectionConfig:
    """Host and credential settings for connecting the bridge to an MQTT broker."""

    host: str = "127.0.0.1"
    port: int = 1883
    username: str | None = None
    password: str | None = None
    tls: bool = False
    tls_ca_certs: str | None = None
    client_id: str | None = None
    keepalive: int = 60


@dataclass
class SeenDeviceRecord:
    """Summary of an unregistered Shelly BLU / BTHome device heard by the bridge."""

    ble_mac: str | None
    uuid: str
    name: str
    rssi_dbm: int
    packet_id: int | None
    encrypted: bool
    last_seen_utc: str
    packet_count: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "ble_mac": self.ble_mac,
            "uuid": self.uuid,
            "name": self.name,
            "rssi_dbm": self.rssi_dbm,
            "packet_id": self.packet_id,
            "encrypted": self.encrypted,
            "last_seen_utc": self.last_seen_utc,
            "packet_count": self.packet_count,
        }


@dataclass(frozen=True)
class BridgeHealthSnapshot:
    """Health & diagnostics snapshot aligned with `/v1/health` (Gatus + server_doctor)."""

    status: str
    version: str
    uptime_s: int
    read_only: bool
    ble_scanning: bool
    mqtt_connected: bool
    mqtt_last_error: str | None
    last_packet_utc: str | None
    configured_devices: int
    unregistered_seen_count: int

    @property
    def is_healthy(self) -> bool:
        return self.ble_scanning and self.mqtt_connected

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "version": self.version,
            "uptime_s": self.uptime_s,
            "read_only": self.read_only,
            "ble_scanning": self.ble_scanning,
            "mqtt_connected": self.mqtt_connected,
            "mqtt_last_error": self.mqtt_last_error,
            "last_packet_utc": self.last_packet_utc,
            "configured_devices": self.configured_devices,
            "unregistered_seen_count": self.unregistered_seen_count,
        }


def build_telemetry_payload(
    device: DeviceEntry,
    reading: BTHomeReading,
) -> dict[str, Any]:
    """Build a Telegraf `json_v2` & InfluxDB-safe `schema_version: 1` state payload.

    Omits absent (`None`) optional numeric fields so InfluxDB never encounters
    null or mixed field types across different sensor models.
    """
    payload: dict[str, Any] = {
        "schema_version": CONTRACT_SCHEMA_VERSION,
        "alias": device.alias,
        "model": device.model,
        "ble_mac": device.ble_mac,
        "tags": dict(device.tags),
    }
    if reading.temperature is not None:
        payload["temperature_c"] = float(reading.temperature)
    if reading.humidity is not None:
        payload["humidity_pct"] = float(reading.humidity)
    if reading.illuminance is not None:
        payload["illuminance_lx"] = float(reading.illuminance)
    if reading.battery is not None:
        payload["battery_pct"] = int(reading.battery)
    payload["rssi_dbm"] = int(reading.rssi)
    if reading.packet_id is not None:
        payload["packet_id"] = int(reading.packet_id)
    payload["seen_at_utc"] = format_rfc3339_utc(reading.seen_at)
    return payload


class PacketDeduplicator:
    """Suppress repeated BTHome burst frames sharing an identical `packet_id`.

    Uses exact `==` equality (never `<=`, so 255 -> 0 wraparound passes cleanly)
    and expires entries after `ttl_seconds` so a sensor reboot or battery swap
    resetting `packet_id` to 0 is never suppressed.
    """

    def __init__(self, ttl_seconds: float = DEFAULT_DEDUPE_TTL_SECONDS) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        self._ttl_seconds = ttl_seconds
        self._last_seen: dict[str, tuple[int, float]] = {}

    def is_duplicate(self, ble_mac: str, packet_id: int | None, *, now: float) -> bool:
        if packet_id is None:
            return False
        prev = self._last_seen.get(ble_mac)
        if prev is not None:
            prev_id, prev_ts = prev
            if prev_id == packet_id and (now - prev_ts) < self._ttl_seconds:
                return True
        self._last_seen[ble_mac] = (packet_id, now)
        return False

    def clear(self, ble_mac: str | None = None) -> None:
        if ble_mac is None:
            self._last_seen.clear()
        else:
            self._last_seen.pop(ble_mac, None)


class MqttTransport(Protocol):
    """Minimal MQTT transport interface for dependency injection and testing."""

    @property
    def connected(self) -> bool: ...

    @property
    def last_error(self) -> str | None: ...

    def connect(self) -> None: ...

    def publish(self, topic: str, payload: str, *, qos: int = 1, retain: bool = False) -> bool: ...

    def update_status_topic(self, status_topic: str) -> None: ...

    def disconnect(self) -> None: ...


class PahoMqttPublisher:
    """Resilient `paho-mqtt` 2.x client with LWT and automatic `on_connect` status republish."""

    def __init__(
        self,
        config: MqttConnectionConfig,
        *,
        status_topic: str,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._config = config
        self._status_topic = status_topic
        self._connected = False
        self._last_error: str | None = None
        self._started = False

        if client_factory is not None:
            self._client = client_factory(client_id=config.client_id or "")
        else:
            try:
                import paho.mqtt.client as mqtt  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "`shelly-ctl bridge run` requires the optional `[bridge]` dependencies. "
                    'Install with: uv sync --extra bridge (or `uv tool install "shelly-ctl[bridge]"`).'
                ) from exc

            self._client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                client_id=config.client_id or "",
            )

        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        if hasattr(self._client, "on_connect_fail"):
            self._client.on_connect_fail = self._on_connect_fail

        if config.username is not None:
            self._client.username_pw_set(config.username, config.password)
        if config.tls:
            self._client.tls_set(ca_certs=config.tls_ca_certs)
        if hasattr(self._client, "reconnect_delay_set"):
            self._client.reconnect_delay_set(min_delay=1, max_delay=30)

        # Register LWT BEFORE connecting so unexpected broker drops emit retained "offline".
        self._client.will_set(self._status_topic, payload="offline", qos=1, retain=True)

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def _reason_is_success(self, reason_code: Any) -> bool:
        if reason_code == 0:
            return True
        if hasattr(reason_code, "is_failure"):
            return not bool(reason_code.is_failure)
        return str(reason_code).lower() in {"0", "success"}

    def _on_connect(
        self,
        client: Any,
        _userdata: Any,
        _flags: Any,
        reason_code: Any,
        _properties: Any = None,
    ) -> None:
        if self._reason_is_success(reason_code):
            self._connected = True
            self._last_error = None
            # Re-publish retained "online" on EVERY connect/reconnect so a broker
            # restart never leaves {prefix}/bridge/status stuck at "offline".
            client.publish(self._status_topic, payload="online", qos=1, retain=True)
            log_event(
                logger,
                logging.INFO,
                "bridge.mqtt.connected",
                f"Connected to MQTT broker {self._config.host}:{self._config.port}",
                data={
                    "host": self._config.host,
                    "port": self._config.port,
                    "status_topic": self._status_topic,
                },
            )
        else:
            self._connected = False
            self._last_error = f"MQTT connect refused: {reason_code}"
            log_event(
                logger,
                logging.ERROR,
                "bridge.mqtt.connect_refused",
                self._last_error,
                data={"host": self._config.host, "port": self._config.port},
            )

    def _on_disconnect(
        self,
        _client: Any,
        _userdata: Any,
        _disconnect_flags: Any,
        reason_code: Any,
        _properties: Any = None,
    ) -> None:
        self._connected = False
        if not self._reason_is_success(reason_code):
            self._last_error = f"MQTT disconnected: {reason_code}"
            log_event(
                logger,
                logging.WARNING,
                "bridge.mqtt.disconnected",
                self._last_error,
                data={"host": self._config.host, "port": self._config.port},
            )

    def _on_connect_fail(self, _client: Any, _userdata: Any) -> None:
        self._connected = False
        self._last_error = f"MQTT connection failed ({self._config.host}:{self._config.port})"
        log_event(
            logger,
            logging.WARNING,
            "bridge.mqtt.connect_fail",
            self._last_error,
            data={"host": self._config.host, "port": self._config.port},
        )

    def connect(self) -> None:
        """Start background MQTT network loop and connect asynchronously with auto-reconnect."""
        try:
            self._client.connect_async(
                self._config.host,
                self._config.port,
                keepalive=self._config.keepalive,
            )
            self._client.loop_start()
            self._started = True
        except Exception as exc:  # noqa: BLE001 - keep bridge alive for /v1/health diagnostics
            self._connected = False
            self._last_error = f"{type(exc).__name__}: {exc}"
            log_event(
                logger,
                logging.ERROR,
                "bridge.mqtt.start_error",
                f"Failed to start MQTT client: {exc}",
                exc=exc,
            )

    def publish(self, topic: str, payload: str, *, qos: int = 1, retain: bool = False) -> bool:
        if not self._connected:
            return False
        try:
            info = self._client.publish(topic, payload=payload, qos=qos, retain=retain)
            rc = getattr(info, "rc", 0)
            if rc != 0:
                self._last_error = f"MQTT publish failed (rc={rc}) for {topic}"
                log_event(
                    logger,
                    logging.WARNING,
                    "bridge.mqtt.publish_error",
                    self._last_error,
                    data={"topic": topic, "rc": rc},
                )
                return False
            return True
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"{type(exc).__name__}: {exc}"
            log_event(
                logger,
                logging.ERROR,
                "bridge.mqtt.publish_exception",
                f"Exception publishing to {topic}: {exc}",
                data={"topic": topic},
                exc=exc,
            )
            return False

    def update_status_topic(self, status_topic: str) -> None:
        if status_topic == self._status_topic:
            return
        old_topic = self._status_topic
        self._status_topic = status_topic
        self._client.will_set(self._status_topic, payload="offline", qos=1, retain=True)
        if self._connected:
            self._client.publish(old_topic, payload="offline", qos=1, retain=True)
            self._client.publish(self._status_topic, payload="online", qos=1, retain=True)

    def disconnect(self) -> None:
        """Publish retained 'offline' status and shut down the MQTT client cleanly."""
        try:
            if self._connected:
                info = self._client.publish(self._status_topic, payload="offline", qos=1, retain=True)
                if hasattr(info, "wait_for_publish"):
                    try:
                        info.wait_for_publish(timeout=2.0)
                    except Exception:  # noqa: BLE001
                        pass
            self._client.disconnect()
        except Exception as exc:  # noqa: BLE001
            log_event(
                logger,
                logging.DEBUG,
                "bridge.mqtt.disconnect_error",
                f"Error during MQTT disconnect: {exc}",
            )
        finally:
            if self._started:
                try:
                    self._client.loop_stop()
                except Exception:  # noqa: BLE001
                    pass
                self._started = False
            self._connected = False


class BridgeRuntime:
    """Stateful BLE-to-MQTT bridge engine shared by `bridge run` and the HTTP API."""

    def __init__(
        self,
        contract_path: Path | str,
        *,
        mqtt_config: MqttConnectionConfig | None = None,
        read_only: bool = False,
        dedupe_ttl_seconds: float = DEFAULT_DEDUPE_TTL_SECONDS,
        scan_restart_delay: float = DEFAULT_SCAN_RESTART_DELAY_SECONDS,
        mqtt_transport: MqttTransport | None = None,
        scanner_factory: Callable[..., Any] = BleakScanner,
    ) -> None:
        self.contract_path = Path(contract_path)
        self._contract: BridgeContract = load_contract(self.contract_path)
        self.read_only = read_only
        self._scan_restart_delay = scan_restart_delay
        self._scanner_factory = scanner_factory

        self._mqtt: MqttTransport = (
            mqtt_transport
            if mqtt_transport is not None
            else PahoMqttPublisher(
                mqtt_config or MqttConnectionConfig(),
                status_topic=self._contract.bridge_status_topic(),
            )
        )
        self._deduplicator = PacketDeduplicator(ttl_seconds=dedupe_ttl_seconds)
        self._shelly_mac_cache: dict[str, str] = {}
        self._missing_mac_warned: set[str] = set()
        self._unregistered_seen: dict[str, SeenDeviceRecord] = {}
        self._started_monotonic = time.monotonic()
        self._ble_scanning = False
        self._last_packet_utc: str | None = None

    @property
    def contract(self) -> BridgeContract:
        return self._contract

    def apply_contract(self, new_contract: BridgeContract, *, persist: bool = False) -> BridgeContract:
        """Atomically swap the active contract in memory (and optionally persist to disk)."""
        if persist:
            save_contract(new_contract, self.contract_path)
        self._contract = new_contract
        self._mqtt.update_status_topic(self._contract.bridge_status_topic())
        # Prune any newly registered MACs from unregistered_seen
        for dev in self._contract.devices:
            self._unregistered_seen.pop(dev.ble_mac, None)
        log_event(
            logger,
            logging.INFO,
            "bridge.contract.applied",
            f"Loaded bridge contract v{self._contract.schema_version} ({len(self._contract.devices)} device(s))",
            data={
                "contract_path": str(self.contract_path),
                "device_count": len(self._contract.devices),
                "topic_prefix": self._contract.mqtt.topic_prefix,
                "retain": self._contract.mqtt.retain,
                "persisted": persist,
            },
        )
        return self._contract

    def reload_from_disk(self) -> bool:
        """Reload `contract.yaml` atomically (e.g. on SIGHUP), preserving old state on error."""
        try:
            reloaded = load_contract(self.contract_path)
        except (OSError, ContractValidationError) as exc:
            log_event(
                logger,
                logging.ERROR,
                "bridge.reload_error",
                f"Failed to reload {self.contract_path}; keeping active contract: {exc}",
                data={"contract_path": str(self.contract_path)},
                exc=exc,
            )
            return False

        self.apply_contract(reloaded, persist=False)
        return True

    def health_snapshot(self, *, now_mono: float | None = None) -> BridgeHealthSnapshot:
        """Return the standardized `/v1/health` JSON payload."""
        now = time.monotonic() if now_mono is None else now_mono
        uptime_s = max(0, int(now - self._started_monotonic))
        ble_ok = self._ble_scanning
        mqtt_ok = self._mqtt.connected
        return BridgeHealthSnapshot(
            status="ok" if (ble_ok and mqtt_ok) else "degraded",
            version=__version__,
            uptime_s=uptime_s,
            read_only=self.read_only,
            ble_scanning=ble_ok,
            mqtt_connected=mqtt_ok,
            mqtt_last_error=self._mqtt.last_error,
            last_packet_utc=self._last_packet_utc,
            configured_devices=len(self._contract.devices),
            unregistered_seen_count=len(self._unregistered_seen),
        )

    def seen_snapshot(self) -> list[dict[str, Any]]:
        """Return recently heard unregistered Shelly BLU devices, newest first."""
        ordered = sorted(
            self._unregistered_seen.values(),
            key=lambda item: item.last_seen_utc,
            reverse=True,
        )
        return [item.to_dict() for item in ordered]

    def _record_unregistered(self, reading: BTHomeReading, ble_mac: str | None) -> None:
        key = ble_mac or reading.uuid.upper()
        seen_iso = format_rfc3339_utc(reading.seen_at)
        existing = self._unregistered_seen.get(key)
        if existing is None:
            self._unregistered_seen[key] = SeenDeviceRecord(
                ble_mac=ble_mac,
                uuid=reading.uuid,
                name=reading.name,
                rssi_dbm=reading.rssi,
                packet_id=reading.packet_id,
                encrypted=reading.encrypted,
                last_seen_utc=seen_iso,
                packet_count=1,
            )
        else:
            if ble_mac is not None:
                existing.ble_mac = ble_mac
            if reading.name and reading.name != "Unknown BTHome":
                existing.name = reading.name
            existing.rssi_dbm = reading.rssi
            existing.packet_id = reading.packet_id
            existing.encrypted = existing.encrypted or reading.encrypted
            existing.last_seen_utc = seen_iso
            existing.packet_count += 1

        if self._contract.bridge.publish_unregistered_seen:
            seen_payload = json.dumps(
                {
                    "schema_version": CONTRACT_SCHEMA_VERSION,
                    "updated_at_utc": seen_iso,
                    "devices": self.seen_snapshot(),
                },
                separators=(",", ":"),
            )
            self._mqtt.publish(
                self._contract.bridge_seen_topic(),
                seen_payload,
                qos=self._contract.mqtt.qos,
                retain=True,
            )

    def handle_advertisement(
        self,
        device: BLEDevice,
        advertisement_data: AdvertisementData,
        *,
        now_mono: float | None = None,
        now_utc: datetime | None = None,
    ) -> bool:
        """Process one BLE advertisement; returns True if telemetry was published to MQTT."""
        addr_key = str(getattr(device, "address", "")).upper()
        raw_mfg = advertisement_data.manufacturer_data or {}
        if SHELLY_MANUFACTURER_ID in raw_mfg:
            shelly_mfg = parse_shelly_manufacturer_data(bytes(raw_mfg[SHELLY_MANUFACTURER_ID]))
            if shelly_mfg.ble_mac:
                self._shelly_mac_cache[addr_key] = shelly_mfg.ble_mac
                if self._contract.device_by_mac(shelly_mfg.ble_mac) is not None:
                    self._unregistered_seen.pop(addr_key, None)

        mono = time.monotonic() if now_mono is None else now_mono
        utc = datetime.now(timezone.utc) if now_utc is None else now_utc

        try:
            reading = decode_bthome_advertisement(
                device,
                advertisement_data,
                timestamp=mono,
                seen_at=utc,
            )
        except Exception as exc:  # noqa: BLE001
            log_event(
                logger,
                logging.ERROR,
                "bridge.bthome.decode_error",
                f"Failed to decode BLE advertisement from {addr_key}: {exc}",
                data={"uuid": addr_key},
                exc=exc,
            )
            return False

        if reading is None:
            return False

        self._last_packet_utc = format_rfc3339_utc(reading.seen_at)
        ble_mac = reading.ble_mac or self._shelly_mac_cache.get(addr_key)

        if reading.encrypted:
            log_event(
                logger,
                logging.DEBUG,
                "bridge.encrypted_ignored",
                f"Ignoring encrypted BTHome frame from {reading.name} ({ble_mac or reading.uuid})",
                data={"uuid": reading.uuid, "ble_mac": ble_mac, "name": reading.name},
            )
            if ble_mac is None or self._contract.device_by_mac(ble_mac) is None:
                self._record_unregistered(reading, ble_mac)
            return False

        if ble_mac is None:
            if addr_key not in self._missing_mac_warned:
                self._missing_mac_warned.add(addr_key)
                log_event(
                    logger,
                    logging.WARNING,
                    "bridge.missing_ble_mac",
                    f"Heard BTHome device {reading.name} ({reading.uuid}) without hardware ble_mac "
                    "(awaiting Shelly 0x0BA9 SCAN_RSP block 0x0a)",
                    data={"uuid": reading.uuid, "name": reading.name},
                )
            self._record_unregistered(reading, None)
            return False

        entry = self._contract.device_by_mac(ble_mac)
        if entry is None:
            self._record_unregistered(reading, ble_mac)
            return False

        # Remove from unregistered cache once matched
        self._unregistered_seen.pop(ble_mac, None)
        self._unregistered_seen.pop(addr_key, None)

        # Ignore beacon-only frames (e.g. 3-byte bLE pairing beacon 4000ec) with no sensor values
        has_measurement = any(
            v is not None
            for v in (reading.temperature, reading.humidity, reading.illuminance, reading.battery)
        )
        if not has_measurement:
            return False

        if self._contract.bridge.deduplicate_packet_id and self._deduplicator.is_duplicate(
            ble_mac, reading.packet_id, now=mono
        ):
            log_event(
                logger,
                logging.DEBUG,
                "bridge.duplicate_suppressed",
                f"Suppressed duplicate packet_id={reading.packet_id} for {entry.alias}",
                data={"alias": entry.alias, "ble_mac": ble_mac, "packet_id": reading.packet_id},
            )
            return False

        topic = self._contract.state_topic_for(entry.alias)
        payload_dict = build_telemetry_payload(entry, reading)
        payload_json = json.dumps(payload_dict, separators=(",", ":"))
        published = self._mqtt.publish(
            topic,
            payload_json,
            qos=self._contract.mqtt.qos,
            retain=self._contract.mqtt.retain,
        )
        log_event(
            logger,
            logging.DEBUG if published else logging.WARNING,
            "bridge.telemetry.published" if published else "bridge.telemetry.dropped",
            f"{'Published' if published else 'Dropped (MQTT offline)'} {entry.alias} -> {topic}",
            data={
                "alias": entry.alias,
                "ble_mac": ble_mac,
                "topic": topic,
                "packet_id": reading.packet_id,
                "temperature_c": reading.temperature,
                "humidity_pct": reading.humidity,
                "battery_pct": reading.battery,
                "rssi_dbm": reading.rssi,
            },
        )
        return published

    async def _run_ble_loop(self, stop_event: asyncio.Event) -> None:
        """Continuously scan for BTHome v2 advertisements until `stop_event` is set."""

        def _on_advertisement(device: BLEDevice, advertisement_data: AdvertisementData) -> None:
            self.handle_advertisement(device, advertisement_data)

        while not stop_event.is_set():
            try:
                async with self._scanner_factory(detection_callback=_on_advertisement):
                    self._ble_scanning = True
                    log_event(
                        logger,
                        logging.INFO,
                        "bridge.ble.scanning",
                        "Passive BLE BTHome v2 scanner active",
                    )
                    await stop_event.wait()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001 - keep daemon alive & surface degraded health
                self._ble_scanning = False
                log_event(
                    logger,
                    logging.ERROR,
                    "bridge.ble.error",
                    f"BLE scanner error (retrying in {self._scan_restart_delay:.1f}s): {exc}",
                    exc=exc,
                )
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=self._scan_restart_delay)
                except asyncio.TimeoutError:
                    continue
            finally:
                self._ble_scanning = False

    async def run(
        self,
        *,
        stop_event: asyncio.Event | None = None,
        install_signals: bool = True,
        api_server: Any | None = None,
    ) -> None:
        """Run the headless MQTT bridge (and optional embedded HTTP API) until stopped."""
        stop = stop_event or asyncio.Event()
        loop = asyncio.get_running_loop()
        installed_sigs: list[signal.Signals] = []

        def _request_stop() -> None:
            stop.set()
            if api_server is not None:
                api_server.should_exit = True

        if install_signals:
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, _request_stop)
                    installed_sigs.append(sig)
                except (NotImplementedError, RuntimeError):
                    pass
            if hasattr(signal, "SIGHUP"):
                try:
                    loop.add_signal_handler(signal.SIGHUP, self.reload_from_disk)
                    installed_sigs.append(signal.SIGHUP)
                except (NotImplementedError, RuntimeError):
                    pass

        log_event(
            logger,
            logging.INFO,
            "bridge.start",
            f"Starting shelly-ctl bridge (contract={self.contract_path}, devices={len(self._contract.devices)}, read_only={self.read_only})",
            data={
                "contract_path": str(self.contract_path),
                "configured_devices": len(self._contract.devices),
                "topic_prefix": self._contract.mqtt.topic_prefix,
                "retain": self._contract.mqtt.retain,
                "read_only": self.read_only,
                "api_enabled": api_server is not None,
            },
        )

        self._mqtt.connect()
        api_task: asyncio.Task[Any] | None = None
        if api_server is not None:
            api_task = asyncio.create_task(api_server.serve(), name="bridge-http-api")

        try:
            ble_task = asyncio.create_task(self._run_ble_loop(stop), name="bridge-ble-loop")
            if api_task is not None:
                done, pending = await asyncio.wait(
                    {ble_task, api_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                _request_stop()
                for task in pending:
                    try:
                        await asyncio.wait_for(task, timeout=5.0)
                    except asyncio.TimeoutError:
                        task.cancel()
                        try:
                            await task
                        except asyncio.CancelledError:
                            pass
                for task in done:
                    if not task.cancelled() and task.exception() is not None:
                        raise task.exception()  # type: ignore[misc]
            else:
                await ble_task
        finally:
            if api_server is not None:
                api_server.should_exit = True
            for sig in installed_sigs:
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError):
                    pass
            self._mqtt.disconnect()
            log_event(
                logger,
                logging.INFO,
                "bridge.stop",
                "Stopped shelly-ctl bridge cleanly",
            )
