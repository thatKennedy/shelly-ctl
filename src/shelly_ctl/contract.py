"""Versioned `contract.yaml` (v1) schema, validation, and atomic persistence."""

from __future__ import annotations

from dataclasses import dataclass, field
from importlib import resources
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

import yaml

CONTRACT_SCHEMA_VERSION = 1
DEFAULT_TOPIC_PREFIX = "shelly/blu"
DEFAULT_STATE_TOPIC_TEMPLATE = "{prefix}/{alias}/state"

_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5}$")
_RESERVED_ALIASES = frozenset({"bridge"})


class ContractValidationError(ValueError):
    """Raised when a bridge contract violates schema_version 1 rules."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = list(errors)
        joined = "; ".join(self.errors)
        super().__init__(f"Invalid bridge contract: {joined}")


@dataclass(frozen=True)
class MqttContractConfig:
    """MQTT topic and publish settings inside `contract.yaml`."""

    topic_prefix: str = DEFAULT_TOPIC_PREFIX
    state_topic_template: str = DEFAULT_STATE_TOPIC_TEMPLATE
    qos: int = 1
    retain: bool = False


@dataclass(frozen=True)
class BridgeBehaviorConfig:
    """Bridge-side deduplication and unregistered-device publishing flags."""

    deduplicate_packet_id: bool = True
    publish_unregistered_seen: bool = True


@dataclass(frozen=True)
class DeviceEntry:
    """Single registered Shelly BLU sensor keyed by hardware BLE MAC."""

    alias: str
    model: str
    ble_mac: str
    tags: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BridgeContract:
    """Top-level validated `contract.yaml` (schema_version 1) document."""

    schema_version: int = CONTRACT_SCHEMA_VERSION
    mqtt: MqttContractConfig = field(default_factory=MqttContractConfig)
    bridge: BridgeBehaviorConfig = field(default_factory=BridgeBehaviorConfig)
    devices: tuple[DeviceEntry, ...] = ()

    def device_by_mac(self, ble_mac: str) -> DeviceEntry | None:
        """Look up a registered device by hardware BLE MAC (case-insensitive)."""
        try:
            target = normalize_mac(ble_mac)
        except ValueError:
            return None
        for dev in self.devices:
            if dev.ble_mac == target:
                return dev
        return None

    def device_by_alias(self, alias: str) -> DeviceEntry | None:
        """Look up a registered device by exact alias."""
        for dev in self.devices:
            if dev.alias == alias:
                return dev
        return None

    def state_topic_for(self, alias: str) -> str:
        """Render the MQTT telemetry state topic for a device alias."""
        return self.mqtt.state_topic_template.format(
            prefix=self.mqtt.topic_prefix,
            alias=alias,
        )

    def bridge_status_topic(self) -> str:
        """Return the always-retained bridge LWT status topic."""
        return f"{self.mqtt.topic_prefix}/bridge/status"

    def bridge_seen_topic(self) -> str:
        """Return the optional unregistered-seen topic (never matches `{prefix}/+/state`)."""
        return f"{self.mqtt.topic_prefix}/bridge/seen"


def load_contract_schema() -> dict[str, Any]:
    """Load the bundled JSON Schema for `contract.yaml` v1."""
    schema_file = resources.files("shelly_ctl.data").joinpath("contract_schema_v1.json")
    return json.loads(schema_file.read_text(encoding="utf-8"))


def normalize_mac(value: str) -> str:
    """Validate and canonicalize a 6-octet BLE MAC address to uppercase `XX:XX:XX:XX:XX:XX`."""
    if not isinstance(value, str):
        raise ValueError(f"BLE MAC must be a string (got {type(value).__name__})")
    cleaned = value.strip()
    if not _MAC_RE.match(cleaned):
        raise ValueError(f"Invalid BLE MAC address '{value}' (expected XX:XX:XX:XX:XX:XX)")
    return cleaned.replace("-", ":").upper()


def _validate_topic_prefix(value: Any, errors: list[str]) -> str:
    if not isinstance(value, str) or not value.strip():
        errors.append("mqtt.topic_prefix must be a non-empty string")
        return DEFAULT_TOPIC_PREFIX
    prefix = value.strip()
    if prefix.startswith("/") or prefix.endswith("/") or "//" in prefix:
        errors.append("mqtt.topic_prefix must not start/end with '/' or contain '//'")
    if "+" in prefix or "#" in prefix or any(ch.isspace() for ch in prefix):
        errors.append("mqtt.topic_prefix must not contain MQTT wildcards ('+', '#') or whitespace")
    return prefix


def _validate_state_topic_template(value: Any, prefix: str, errors: list[str]) -> str:
    if not isinstance(value, str) or not value.strip():
        errors.append("mqtt.state_topic_template must be a non-empty string")
        return DEFAULT_STATE_TOPIC_TEMPLATE
    tmpl = value.strip()
    if "{alias}" not in tmpl:
        errors.append("mqtt.state_topic_template must contain '{alias}'")
        return tmpl
    if "+" in tmpl or "#" in tmpl or any(ch.isspace() for ch in tmpl):
        errors.append("mqtt.state_topic_template must not contain MQTT wildcards ('+', '#') or whitespace")
    try:
        sample = tmpl.format(prefix=prefix, alias="sample-device")
    except (KeyError, ValueError) as exc:
        errors.append(f"mqtt.state_topic_template has invalid placeholder: {exc}")
        return tmpl
    if sample.startswith("/") or sample.endswith("/") or "//" in sample:
        errors.append("mqtt.state_topic_template must not produce leading/trailing '/' or '//'")
    return tmpl


def _validate_bool(value: Any, field_path: str, errors: list[str], default: bool) -> bool:
    if not isinstance(value, bool):
        errors.append(f"{field_path} must be a boolean (got {type(value).__name__})")
        return default
    return value


def parse_contract(raw: Any) -> BridgeContract:
    """Validate an untyped mapping (e.g. from `yaml.safe_load`) into a `BridgeContract`."""
    if not isinstance(raw, dict):
        raise ContractValidationError([f"Contract root must be a mapping (got {type(raw).__name__})"])

    errors: list[str] = []

    allowed_top = {"schema_version", "mqtt", "bridge", "devices"}
    unknown_top = sorted(set(raw.keys()) - allowed_top)
    if unknown_top:
        errors.append(f"Unknown top-level key(s): {', '.join(unknown_top)}")

    schema_version = raw.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != CONTRACT_SCHEMA_VERSION:
        errors.append(
            f"schema_version must be {CONTRACT_SCHEMA_VERSION} (got {schema_version!r})"
        )

    # mqtt section
    mqtt_raw = raw.get("mqtt", {})
    if not isinstance(mqtt_raw, dict):
        errors.append(f"mqtt must be a mapping (got {type(mqtt_raw).__name__})")
        mqtt_cfg = MqttContractConfig()
    else:
        allowed_mqtt = {"topic_prefix", "state_topic_template", "qos", "retain"}
        unknown_mqtt = sorted(set(mqtt_raw.keys()) - allowed_mqtt)
        if unknown_mqtt:
            errors.append(f"Unknown mqtt key(s): {', '.join(unknown_mqtt)}")

        topic_prefix = _validate_topic_prefix(
            mqtt_raw.get("topic_prefix", DEFAULT_TOPIC_PREFIX),
            errors,
        )
        state_template = _validate_state_topic_template(
            mqtt_raw.get("state_topic_template", DEFAULT_STATE_TOPIC_TEMPLATE),
            topic_prefix,
            errors,
        )
        qos_raw = mqtt_raw.get("qos", 1)
        if isinstance(qos_raw, bool) or not isinstance(qos_raw, int) or qos_raw not in {0, 1, 2}:
            errors.append(f"mqtt.qos must be 0, 1, or 2 (got {qos_raw!r})")
            qos = 1
        else:
            qos = qos_raw
        retain = _validate_bool(mqtt_raw.get("retain", False), "mqtt.retain", errors, False)
        mqtt_cfg = MqttContractConfig(
            topic_prefix=topic_prefix,
            state_topic_template=state_template,
            qos=qos,
            retain=retain,
        )

    # bridge section
    bridge_raw = raw.get("bridge", {})
    if not isinstance(bridge_raw, dict):
        errors.append(f"bridge must be a mapping (got {type(bridge_raw).__name__})")
        bridge_cfg = BridgeBehaviorConfig()
    else:
        allowed_bridge = {"deduplicate_packet_id", "publish_unregistered_seen"}
        unknown_bridge = sorted(set(bridge_raw.keys()) - allowed_bridge)
        if unknown_bridge:
            errors.append(f"Unknown bridge key(s): {', '.join(unknown_bridge)}")

        dedup = _validate_bool(
            bridge_raw.get("deduplicate_packet_id", True),
            "bridge.deduplicate_packet_id",
            errors,
            True,
        )
        pub_seen = _validate_bool(
            bridge_raw.get("publish_unregistered_seen", True),
            "bridge.publish_unregistered_seen",
            errors,
            True,
        )
        bridge_cfg = BridgeBehaviorConfig(
            deduplicate_packet_id=dedup,
            publish_unregistered_seen=pub_seen,
        )

    # devices section
    devices_raw = raw.get("devices", [])
    devices: list[DeviceEntry] = []
    if devices_raw is None:
        devices_raw = []
    if not isinstance(devices_raw, list):
        errors.append(f"devices must be a list (got {type(devices_raw).__name__})")
    else:
        seen_aliases: set[str] = set()
        seen_macs: set[str] = set()
        allowed_dev_keys = {"alias", "model", "ble_mac", "tags"}

        for idx, item in enumerate(devices_raw):
            prefix_path = f"devices[{idx}]"
            if not isinstance(item, dict):
                errors.append(f"{prefix_path} must be a mapping (got {type(item).__name__})")
                continue

            unknown_dev = sorted(set(item.keys()) - allowed_dev_keys)
            if unknown_dev:
                errors.append(f"{prefix_path} has unknown key(s): {', '.join(unknown_dev)}")

            # alias
            alias_raw = item.get("alias")
            alias = ""
            if not isinstance(alias_raw, str) or not alias_raw.strip():
                errors.append(f"{prefix_path}.alias must be a non-empty string")
            else:
                alias = alias_raw.strip()
                if not _ALIAS_RE.match(alias):
                    errors.append(
                        f"{prefix_path}.alias '{alias}' must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$"
                    )
                elif alias.lower() in _RESERVED_ALIASES:
                    errors.append(f"{prefix_path}.alias '{alias}' is reserved")
                elif alias in seen_aliases:
                    errors.append(f"Duplicate device alias '{alias}'")
                else:
                    seen_aliases.add(alias)

            # model
            model_raw = item.get("model")
            model = ""
            if not isinstance(model_raw, str) or not model_raw.strip():
                errors.append(f"{prefix_path}.model must be a non-empty string")
            else:
                model = model_raw.strip()

            # ble_mac
            mac_raw = item.get("ble_mac")
            ble_mac = ""
            if mac_raw is None:
                errors.append(f"{prefix_path}.ble_mac is required")
            else:
                try:
                    ble_mac = normalize_mac(mac_raw)
                except ValueError as exc:
                    errors.append(f"{prefix_path}.ble_mac: {exc}")
                else:
                    if ble_mac in seen_macs:
                        errors.append(f"Duplicate device ble_mac '{ble_mac}'")
                    else:
                        seen_macs.add(ble_mac)

            # tags (strictly flat dict[str, str] for Telegraf json_v2)
            tags_raw = item.get("tags", {})
            tags: dict[str, str] = {}
            if tags_raw is None:
                tags_raw = {}
            if not isinstance(tags_raw, dict):
                errors.append(f"{prefix_path}.tags must be a flat string mapping")
            else:
                for tag_k, tag_v in tags_raw.items():
                    if not isinstance(tag_k, str) or not tag_k.strip():
                        errors.append(f"{prefix_path}.tags keys must be non-empty strings")
                        continue
                    if not isinstance(tag_v, str):
                        errors.append(
                            f"{prefix_path}.tags.{tag_k} must be a string "
                            f"(got {type(tag_v).__name__}); quote numeric/boolean values in YAML"
                        )
                        continue
                    tags[tag_k.strip()] = tag_v

            if alias and model and ble_mac:
                devices.append(
                    DeviceEntry(
                        alias=alias,
                        model=model,
                        ble_mac=ble_mac,
                        tags=tags,
                    )
                )

    if errors:
        raise ContractValidationError(errors)

    return BridgeContract(
        schema_version=CONTRACT_SCHEMA_VERSION,
        mqtt=mqtt_cfg,
        bridge=bridge_cfg,
        devices=tuple(devices),
    )


def contract_to_dict(contract: BridgeContract) -> dict[str, Any]:
    """Serialize a `BridgeContract` into a canonical JSON/YAML dictionary."""
    device_dicts: list[dict[str, Any]] = []
    for dev in contract.devices:
        entry: dict[str, Any] = {
            "alias": dev.alias,
            "model": dev.model,
            "ble_mac": dev.ble_mac,
        }
        if dev.tags:
            entry["tags"] = dict(dev.tags)
        device_dicts.append(entry)

    return {
        "schema_version": contract.schema_version,
        "mqtt": {
            "topic_prefix": contract.mqtt.topic_prefix,
            "state_topic_template": contract.mqtt.state_topic_template,
            "qos": contract.mqtt.qos,
            "retain": contract.mqtt.retain,
        },
        "bridge": {
            "deduplicate_packet_id": contract.bridge.deduplicate_packet_id,
            "publish_unregistered_seen": contract.bridge.publish_unregistered_seen,
        },
        "devices": device_dicts,
    }


def dump_contract_yaml(contract: BridgeContract) -> str:
    """Serialize a `BridgeContract` to human-readable YAML."""
    return yaml.safe_dump(contract_to_dict(contract), sort_keys=False)


def load_contract(path: Path | str) -> BridgeContract:
    """Read and validate a `contract.yaml` file from disk."""
    target = Path(path)
    text = target.read_text(encoding="utf-8")
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ContractValidationError([f"YAML syntax error: {exc}"]) from exc
    return parse_contract(raw)


def save_contract(contract: BridgeContract, path: Path | str) -> Path:
    """Validate and atomically persist a `BridgeContract` to `path` (temp file + os.replace)."""
    validated = parse_contract(contract_to_dict(contract))
    rendered = dump_contract_yaml(validated)

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return target


def with_device_added(
    contract: BridgeContract,
    device: DeviceEntry,
    *,
    replace: bool = False,
) -> BridgeContract:
    """Return a new validated `BridgeContract` with `device` added (or replaced by alias)."""
    raw = contract_to_dict(contract)
    devices: list[dict[str, Any]] = list(raw["devices"])

    new_entry: dict[str, Any] = {
        "alias": device.alias,
        "model": device.model,
        "ble_mac": device.ble_mac,
    }
    if device.tags:
        new_entry["tags"] = dict(device.tags)

    if replace:
        replaced = False
        for idx, existing in enumerate(devices):
            if existing.get("alias") == device.alias:
                devices[idx] = new_entry
                replaced = True
                break
        if not replaced:
            devices.append(new_entry)
    else:
        devices.append(new_entry)

    raw["devices"] = devices
    return parse_contract(raw)


def with_device_removed(contract: BridgeContract, alias: str) -> BridgeContract:
    """Return a new validated `BridgeContract` with `alias` removed, raising KeyError if absent."""
    remaining = tuple(dev for dev in contract.devices if dev.alias != alias)
    if len(remaining) == len(contract.devices):
        raise KeyError(f"Device alias '{alias}' not found in contract")
    return BridgeContract(
        schema_version=contract.schema_version,
        mqtt=contract.mqtt,
        bridge=contract.bridge,
        devices=remaining,
    )
