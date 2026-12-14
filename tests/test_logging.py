"""Unit and integration tests for structured JSONL troubleshooting logs."""

from __future__ import annotations

from collections.abc import Callable
import json
import logging
from pathlib import Path
from typing import Any

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
import pytest

from shelly_ctl import scanner
from shelly_ctl.gatt import inspect_device, load_characteristics, write_settings
from shelly_ctl.logging_config import (
    DEFAULT_LOG_DIR_NAME,
    DEFAULT_LOG_FILENAME,
    LOG_ENV_FILE,
    configure_logging,
    log_event,
    read_recent_logs,
    resolve_log_path,
    shutdown_logging,
)


@pytest.fixture(autouse=True)
def _cleanup_logging() -> Any:
    yield
    shutdown_logging()


def test_resolve_log_path_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    sub = repo / "src" / "pkg"
    sub.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")

    monkeypatch.delenv(LOG_ENV_FILE, raising=False)
    assert resolve_log_path(cwd=sub) == repo / DEFAULT_LOG_DIR_NAME / DEFAULT_LOG_FILENAME

    env_target = tmp_path / "env.jsonl"
    monkeypatch.setenv(LOG_ENV_FILE, str(env_target))
    assert resolve_log_path(cwd=sub) == env_target

    explicit = tmp_path / "explicit.jsonl"
    assert resolve_log_path(explicit, cwd=sub) == explicit


def test_configure_logging_skips_by_default_during_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(LOG_ENV_FILE, raising=False)
    session = configure_logging(interface="cli", command="scan")
    assert session.enabled is False
    assert session.path is None


def test_configure_logging_writes_jsonl_without_stdio_leak_and_no_duplicates(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    log_path = tmp_path / "shelly.jsonl"
    s1 = configure_logging(interface="cli", command="scan", log_file=log_path, level="DEBUG")
    assert s1.enabled is True
    assert s1.path == log_path

    # Re-configuring should replace managed handlers rather than duplicate records
    s2 = configure_logging(
        interface="tui",
        command="tui",
        log_file=log_path,
        level="INFO",
        session_id="deadbeef",
    )
    assert s2.session_id == "deadbeef"

    test_logger = logging.getLogger("shelly_ctl.test_unit")
    log_event(test_logger, logging.DEBUG, "debug.skipped", "Should be filtered at INFO")
    log_event(test_logger, logging.INFO, "unit.ping", "Hello log", data={"count": 3})

    try:
        raise RuntimeError("boom")
    except RuntimeError as exc:
        log_event(test_logger, logging.ERROR, "unit.boom", "Exploded", exc=exc)

    shutdown_logging()

    # Zero leakage to stdout/stderr
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""

    entries = read_recent_logs(log_path, tail=50)
    tui_entries = [e for e in entries if e["session_id"] == "deadbeef"]
    events = [e["event"] for e in tui_entries]
    assert events == ["session.start", "unit.ping", "unit.boom", "session.end"]

    ping = tui_entries[1]
    assert ping["interface"] == "tui"
    assert ping["data"] == {"count": 3}

    boom = tui_entries[2]
    assert boom["level"] == "ERROR"
    assert boom["error"]["type"] == "RuntimeError"
    assert boom["error"]["message"] == "boom"
    assert "RuntimeError: boom" in boom["error"]["traceback"]

    # Filtering by session prefix and minimum level
    err_only = read_recent_logs(log_path, tail=10, session_id="dead", level="ERROR")
    assert [e["event"] for e in err_only] == ["unit.boom"]


async def test_scanner_logs_decode_errors_without_crashing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_path = tmp_path / "scan.jsonl"
    configure_logging(interface="cli", command="scan", log_file=log_path, level="INFO")

    def broken_decode(*_args: Any, **_kwargs: Any) -> Any:
        raise TypeError("Simulated PyObjC type error")

    monkeypatch.setattr(scanner, "decode_bthome_advertisement", broken_decode)

    dev = BLEDevice("AA-BB", "SBHT-103C", None)
    adv = AdvertisementData("SBHT-103C", {}, {scanner.BTHOME_SERVICE_UUID: b"\x40"}, [], None, -60, ())

    class FakeScanner:
        def __init__(self, *, detection_callback: Callable[[BLEDevice, AdvertisementData], None]) -> None:
            self._cb = detection_callback

        async def __aenter__(self) -> FakeScanner:
            self._cb(dev, adv)
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

    results = await scanner.scan_devices(timeout=0.01, scanner_factory=FakeScanner)
    assert results == []

    entries = read_recent_logs(log_path, tail=20)
    decode_errors = [e for e in entries if e["event"] == "bthome.decode_error"]
    assert len(decode_errors) == 1
    assert decode_errors[0]["error"]["type"] == "TypeError"
    assert "Simulated PyObjC type error" in decode_errors[0]["error"]["message"]


async def test_gatt_inspect_and_write_emit_structured_log_events(tmp_path: Path) -> None:
    log_path = tmp_path / "gatt.jsonl"
    configure_logging(interface="cli", command="inspect", log_file=log_path, level="INFO")

    specs = load_characteristics()
    read_map = {specs["temp_units"].uuid: b"\x00", specs["battery_cell_1"].uuid: b"\x2a\x01"}

    class FakeClient:
        def __init__(self, address: str, *, timeout: float = 15.0) -> None:
            self.address = address

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def read_gatt_char(self, char_uuid: str) -> bytearray:
            if char_uuid not in read_map:
                raise RuntimeError("not found")
            return bytearray(read_map[char_uuid])

        async def write_gatt_char(self, char_uuid: str, data: bytes, response: bool = True) -> None:
            return None

    await inspect_device("UUID-1", client_factory=FakeClient)
    await write_settings("UUID-1", {"invert_display": 1}, client_factory=FakeClient)

    entries = read_recent_logs(log_path, tail=50)
    events = [e["event"] for e in entries]
    assert "gatt.inspect.start" in events
    assert "gatt.inspect.complete" in events
    assert "gatt.read_error" in events
    assert "gatt.write.start" in events
    assert "gatt.write.complete" in events

    write_start = next(e for e in entries if e["event"] == "gatt.write.start")
    assert write_start["data"]["updates"]["invert_display"] == {"value": 1, "hex": "01"}
    raw_lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    for line in raw_lines:
        assert isinstance(json.loads(line), dict)


async def test_gatt_write_logs_verify_and_mismatch_warnings(tmp_path: Path) -> None:
    log_path = tmp_path / "verify.jsonl"
    configure_logging(interface="cli", command="sync-time", log_file=log_path, level="INFO")

    specs = load_characteristics()
    # Simulate a device where temp_units persists, but unix_time silently stays 960s behind (16 min)
    stale_epoch = 1797268000
    target_epoch = 1797268960
    store = {
        specs["temp_units"].uuid: b"\x00",
        specs["unix_time"].uuid: stale_epoch.to_bytes(4, "little"),
    }

    class StubbornClient:
        def __init__(self, _target: Any, *, timeout: float = 30.0) -> None:
            pass

        async def __aenter__(self) -> StubbornClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def read_gatt_char(self, char_uuid: str) -> bytearray:
            return bytearray(store[char_uuid])

        async def write_gatt_char(self, char_uuid: str, data: bytes, response: bool = True) -> None:
            if char_uuid == specs["temp_units"].uuid:
                store[char_uuid] = bytes(data)
            # unix_time intentionally ignored to simulate silent firmware rejection

    await write_settings(
        "UUID-1",
        {"temp_units": 1, "unix_time": target_epoch},
        settle_seconds=0.0,
        client_factory=StubbornClient,
    )

    entries = read_recent_logs(log_path, tail=50)
    verify_events = [e for e in entries if e["event"] == "gatt.write.verify"]
    mismatch_events = [e for e in entries if e["event"] == "gatt.write.mismatch"]

    assert len(verify_events) == 1
    assert verify_events[0]["data"]["key"] == "temp_units"
    assert verify_events[0]["data"]["before_hex"] == "00"
    assert verify_events[0]["data"]["after_hex"] == "01"
    assert verify_events[0]["data"]["matched"] is True

    assert len(mismatch_events) == 1
    assert mismatch_events[0]["level"] == "WARNING"
    assert mismatch_events[0]["data"]["key"] == "unix_time"
    assert mismatch_events[0]["data"]["clock_delta_s"] == -960
    assert mismatch_events[0]["data"]["matched"] is False
