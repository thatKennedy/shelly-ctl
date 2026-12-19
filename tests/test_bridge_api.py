"""Unit and ASGI integration tests for bridge_api.py and bridge_client.py (no live BLE/broker)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError

import pytest

from shelly_ctl.bridge import BridgeRuntime
from shelly_ctl.bridge_api import (
    ApiServerConfig,
    create_bridge_asgi_app,
    create_uvicorn_server,
    is_loopback_host,
    parse_api_bind,
    validate_api_config,
)
from shelly_ctl.bridge_client import BridgeClient, BridgeClientError
from shelly_ctl.contract import (
    BridgeContract,
    DeviceEntry,
    MqttContractConfig,
    load_contract,
    save_contract,
)


class FakeMqtt:
    def __init__(self, *, connected: bool = True, last_error: str | None = None) -> None:
        self._connected = connected
        self._last_error = last_error

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def connect(self) -> None:
        pass

    def publish(self, topic: str, payload: str, *, qos: int = 1, retain: bool = False) -> bool:
        return self._connected

    def update_status_topic(self, status_topic: str) -> None:
        pass

    def disconnect(self) -> None:
        self._connected = False


async def _asgi_request(
    app: Any,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    """Invoke a Starlette ASGI app directly in-process (zero TCP sockets required)."""
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8421),
    }

    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            for k, v in message.get("headers", []):
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await app(scope, receive, send)
    return status_code, resp_headers, b"".join(chunks)


def test_parse_bind_and_fail_closed_security() -> None:
    assert parse_api_bind("127.0.0.1:8421") == ("127.0.0.1", 8421)
    assert parse_api_bind("0.0.0.0:9000") == ("0.0.0.0", 9000)
    assert parse_api_bind("[::1]:8421") == ("::1", 8421)

    with pytest.raises(ValueError):
        parse_api_bind("127.0.0.1")
    with pytest.raises(ValueError):
        parse_api_bind("127.0.0.1:99999")

    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("0.0.0.0") is False
    assert is_loopback_host("10.0.0.170") is False

    # Loopback allowed without token; non-loopback fails closed without token
    validate_api_config(ApiServerConfig(host="127.0.0.1", port=8421, token=None))
    validate_api_config(ApiServerConfig(host="0.0.0.0", port=8421, token="secret"))
    with pytest.raises(ValueError, match="Refusing to bind"):
        validate_api_config(ApiServerConfig(host="0.0.0.0", port=8421, token=None))


def test_uvicorn_server_disables_signal_handler_override(tmp_path: Path) -> None:
    contract_path = tmp_path / "contract.yaml"
    save_contract(BridgeContract(), contract_path)
    runtime = BridgeRuntime(contract_path, mqtt_transport=FakeMqtt())

    server = create_uvicorn_server(
        runtime,
        ApiServerConfig(host="127.0.0.1", port=8421, token="tok"),
    )
    # Must be overridden to a no-op so BridgeRuntime's SIGINT/SIGTERM/SIGHUP stay intact
    assert server.install_signal_handlers() is None


async def test_api_auth_health_200_503_and_read_only_mode(tmp_path: Path) -> None:
    contract_path = tmp_path / "contract.yaml"
    save_contract(
        BridgeContract(
            mqtt=MqttContractConfig(topic_prefix="home/sensors", retain=False),
            devices=(
                DeviceEntry(alias="desk-ht", model="SBHT-103C", ble_mac="C0:2C:ED:43:A2:64"),
            ),
        ),
        contract_path,
    )

    mqtt = FakeMqtt(connected=False, last_error="ConnectionRefusedError")
    runtime = BridgeRuntime(contract_path, mqtt_transport=mqtt, read_only=True)
    app = create_bridge_asgi_app(runtime, token="top-secret")

    # Missing or wrong bearer token -> 401
    code, headers, _ = await _asgi_request(app, "GET", "/v1/health")
    assert code == 401
    assert headers.get("www-authenticate") == "Bearer"

    code_bad, _, _ = await _asgi_request(
        app, "GET", "/v1/health", headers={"Authorization": "Bearer wrong"}
    )
    assert code_bad == 401

    auth = {"Authorization": "Bearer top-secret"}

    # Degraded health (BLE off + MQTT down) -> 503 with exact diagnostic JSON
    code_503, _, raw_503 = await _asgi_request(app, "GET", "/v1/health", headers=auth)
    assert code_503 == 503
    h503 = json.loads(raw_503)
    assert h503["status"] == "degraded"
    assert h503["read_only"] is True
    assert h503["ble_scanning"] is False
    assert h503["mqtt_connected"] is False
    assert h503["mqtt_last_error"] == "ConnectionRefusedError"
    assert h503["configured_devices"] == 1

    # Healthy (BLE scanning + MQTT connected) -> 200
    runtime._ble_scanning = True
    mqtt._connected = True
    mqtt._last_error = None
    code_200, _, raw_200 = await _asgi_request(app, "GET", "/v1/health", headers=auth)
    assert code_200 == 200
    assert json.loads(raw_200)["status"] == "ok"

    # GET /v1/seen and GET /v1/contract (JSON + YAML) succeed in read-only mode
    code_seen, _, raw_seen = await _asgi_request(app, "GET", "/v1/seen", headers=auth)
    assert code_seen == 200
    assert json.loads(raw_seen) == {"ok": True, "devices": []}

    code_yaml, hdr_yaml, raw_yaml = await _asgi_request(
        app, "GET", "/v1/contract", headers={**auth, "Accept": "application/yaml"}
    )
    assert code_yaml == 200
    assert "yaml" in hdr_yaml.get("content-type", "")
    assert b"topic_prefix: home/sensors" in raw_yaml

    # All mutating endpoints return 403 Forbidden in --read-only mode
    for method, path, body in [
        ("POST", "/v1/devices", b'{"alias":"x","model":"SBHT-203C","ble_mac":"08:B9:5F:E6:9B:82"}'),
        ("DELETE", "/v1/devices/desk-ht", b""),
        ("PUT", "/v1/contract", b'{"schema_version":1}'),
    ]:
        code_ro, _, raw_ro = await _asgi_request(app, method, path, headers=auth, body=body)
        assert code_ro == 403
        assert "read-only" in json.loads(raw_ro)["error"]


async def test_api_device_and_contract_mutations_persist_atomically(tmp_path: Path) -> None:
    contract_path = tmp_path / "contract.yaml"
    save_contract(
        BridgeContract(mqtt=MqttContractConfig(topic_prefix="home/sensors", retain=False)),
        contract_path,
    )
    runtime = BridgeRuntime(contract_path, mqtt_transport=FakeMqtt(connected=True), read_only=False)
    app = create_bridge_asgi_app(runtime)

    # POST /v1/devices -> 201 Created and persisted to contract.yaml
    body = json.dumps(
        {
            "alias": "chest-freezer",
            "model": "SBHT-203C",
            "ble_mac": "08:b9:5f:e6:9b:82",
            "tags": {"location": "basement", "role": "freezer"},
        }
    ).encode("utf-8")
    code, _, raw = await _asgi_request(app, "POST", "/v1/devices", body=body)
    assert code == 201
    assert json.loads(raw)["device"]["ble_mac"] == "08:B9:5F:E6:9B:82"
    assert len(load_contract(contract_path).devices) == 1

    # Duplicate POST without replace -> 409 Conflict
    code_dup, _, _ = await _asgi_request(app, "POST", "/v1/devices", body=body)
    assert code_dup == 409

    # POST with replace=True -> 200 OK
    body_rep = json.dumps(
        {
            "alias": "chest-freezer",
            "model": "SBHT-203C",
            "ble_mac": "08:B9:5F:E6:9B:82",
            "tags": {"location": "garage", "role": "freezer"},
            "replace": True,
        }
    ).encode("utf-8")
    code_rep, _, _ = await _asgi_request(app, "POST", "/v1/devices", body=body_rep)
    assert code_rep == 200
    assert load_contract(contract_path).devices[0].tags["location"] == "garage"

    # Invalid MAC -> 422
    code_bad, _, _ = await _asgi_request(
        app, "POST", "/v1/devices", body=b'{"alias":"a","model":"m","ble_mac":"bad"}'
    )
    assert code_bad == 422

    # DELETE existing -> 200, DELETE missing -> 404
    code_del, _, _ = await _asgi_request(app, "DELETE", "/v1/devices/chest-freezer")
    assert code_del == 200
    assert load_contract(contract_path).devices == ()

    code_404, _, _ = await _asgi_request(app, "DELETE", "/v1/devices/chest-freezer")
    assert code_404 == 404

    # PUT /v1/contract (valid -> 200, invalid -> 422)
    new_contract_body = json.dumps(
        {
            "schema_version": 1,
            "mqtt": {"topic_prefix": "home/env", "retain": False},
            "devices": [
                {"alias": "desk-ht", "model": "SBHT-103C", "ble_mac": "C0:2C:ED:43:A2:64"}
            ],
        }
    ).encode("utf-8")
    code_put, _, _ = await _asgi_request(app, "PUT", "/v1/contract", body=new_contract_body)
    assert code_put == 200
    reloaded = load_contract(contract_path)
    assert reloaded.mqtt.topic_prefix == "home/env"
    assert len(reloaded.devices) == 1

    code_put_bad, _, raw_put_bad = await _asgi_request(
        app, "PUT", "/v1/contract", body=b'{"schema_version": 99}'
    )
    assert code_put_bad == 422
    assert json.loads(raw_put_bad)["errors"]


def test_bridge_client_requests_and_error_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    import shelly_ctl.bridge_client as client_mod

    seen_requests: list[tuple[str, str, str | None, bytes | None]] = []

    class FakeResp:
        def __init__(self, status: int, body: dict[str, Any]) -> None:
            self.status = status
            self._raw = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> FakeResp:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    def fake_urlopen(req: Any, timeout: float = 10.0) -> FakeResp:
        seen_requests.append((req.get_method(), req.full_url, req.get_header("Authorization"), req.data))
        if req.full_url.endswith("/v1/health"):
            raise HTTPError(
                req.full_url,
                503,
                "Service Unavailable",
                hdrs={},  # type: ignore[arg-type]
                fp=io.BytesIO(b'{"status":"degraded","mqtt_connected":false,"ble_scanning":true}'),
            )
        if req.full_url.endswith("/v1/seen"):
            return FakeResp(200, {"ok": True, "devices": [{"ble_mac": "08:B9:5F:E6:9B:82"}]})
        if req.full_url.endswith("/v1/devices") and req.get_method() == "POST":
            raise HTTPError(
                req.full_url,
                403,
                "Forbidden",
                hdrs={},  # type: ignore[arg-type]
                fp=io.BytesIO(b'{"ok":false,"error":"Bridge is running in read-only mode"}'),
            )
        raise URLError("Connection refused")

    monkeypatch.setattr(client_mod, "urlopen", fake_urlopen)

    client = BridgeClient("http://10.0.0.170:8421/", token="my-tok")
    code, health = client.get_health()
    assert code == 503
    assert health["status"] == "degraded"
    assert seen_requests[0][2] == "Bearer my-tok"

    devices = client.get_seen()
    assert devices == [{"ble_mac": "08:B9:5F:E6:9B:82"}]

    with pytest.raises(BridgeClientError, match="read-only mode") as exc_info:
        client.add_device(alias="x", model="SBHT-203C", ble_mac="08:B9:5F:E6:9B:82")
    assert exc_info.value.status_code == 403

    with pytest.raises(BridgeClientError, match="Could not reach bridge"):
        client.get_contract()
