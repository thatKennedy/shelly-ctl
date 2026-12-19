"""Embedded pure-Python HTTP Management API (Starlette + Uvicorn) for `shelly-ctl bridge run`."""

from __future__ import annotations

from dataclasses import dataclass
import hmac
import ipaddress
import json
import logging
from typing import Any

import yaml

from shelly_ctl.bridge import BridgeRuntime
from shelly_ctl.contract import (
    ContractValidationError,
    DeviceEntry,
    contract_to_dict,
    dump_contract_yaml,
    normalize_mac,
    parse_contract,
    with_device_added,
    with_device_removed,
)
from shelly_ctl.logging_config import log_event

logger = logging.getLogger(__name__)

DEFAULT_API_BIND = "127.0.0.1:8421"


@dataclass(frozen=True)
class ApiServerConfig:
    """Configuration for the embedded bridge HTTP management server."""

    host: str = "127.0.0.1"
    port: int = 8421
    token: str | None = None


def parse_api_bind(bind: str) -> tuple[str, int]:
    """Parse a `host:port` (or `[ipv6]:port`) bind string into `(host, port)`."""
    raw = bind.strip()
    if not raw:
        raise ValueError("API bind address cannot be empty")

    host: str
    port_str: str
    if raw.startswith("["):
        if "]:" not in raw:
            raise ValueError(f"Invalid IPv6 API bind '{bind}' (expected [host]:port)")
        host_part, port_str = raw[1:].split("]:", 1)
        host = host_part.strip()
    else:
        if ":" not in raw:
            raise ValueError(f"Invalid API bind '{bind}' (expected host:port)")
        host, port_str = raw.rsplit(":", 1)
        host = host.strip()

    if not host:
        raise ValueError(f"Missing host in API bind '{bind}'")

    try:
        port = int(port_str)
    except ValueError as exc:
        raise ValueError(f"Invalid port '{port_str}' in API bind '{bind}'") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"Port must be between 1 and 65535 (got {port})")
    return host, port


def is_loopback_host(host: str) -> bool:
    """Return True if `host` refers strictly to loopback (localhost, 127.0.0.0/8, ::1)."""
    normalized = host.strip().lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def validate_api_config(config: ApiServerConfig) -> None:
    """Enforce fail-closed auth: non-loopback binds require a non-empty bearer token."""
    if not is_loopback_host(config.host) and not (config.token and config.token.strip()):
        raise ValueError(
            f"Refusing to bind bridge HTTP API to non-loopback address '{config.host}:{config.port}' "
            "without a bearer token. Set SHELLY_BRIDGE_TOKEN or pass --api-token "
            "(or bind to 127.0.0.1:8421 / pass --no-api)."
        )


def _check_bearer_auth(auth_header: str | None, expected_token: str | None) -> bool:
    """Verify `Authorization: Bearer <token>` in constant time when a token is configured."""
    if not expected_token:
        return True
    if not auth_header:
        return False
    parts = auth_header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    provided = parts[1].strip()
    return hmac.compare_digest(provided.encode("utf-8"), expected_token.encode("utf-8"))


def create_bridge_asgi_app(
    runtime: BridgeRuntime,
    *,
    token: str | None = None,
) -> Any:
    """Create the Starlette ASGI application exposing `/v1/*` bridge endpoints."""
    try:
        from starlette.applications import Starlette  # type: ignore[import-not-found]
        from starlette.requests import Request  # type: ignore[import-not-found]
        from starlette.responses import JSONResponse, Response  # type: ignore[import-not-found]
        from starlette.routing import Route  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "Embedded bridge HTTP API requires the optional `[bridge]` dependencies. "
            'Install with: uv sync --extra bridge (or `uv tool install "shelly-ctl[bridge]"`).'
        ) from exc

    configured_token = token.strip() if token else None

    def _unauthorized() -> JSONResponse:
        return JSONResponse(
            {"ok": False, "error": "Unauthorized"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )

    def _forbidden_read_only() -> JSONResponse:
        return JSONResponse(
            {"ok": False, "error": "Bridge is running in read-only mode"},
            status_code=403,
        )

    def _is_authorized(request: Request) -> bool:
        return _check_bearer_auth(request.headers.get("authorization"), configured_token)

    async def get_health(request: Request) -> Response:
        if not _is_authorized(request):
            return _unauthorized()
        snap = runtime.health_snapshot()
        return JSONResponse(snap.to_dict(), status_code=200 if snap.is_healthy else 503)

    async def get_seen(request: Request) -> Response:
        if not _is_authorized(request):
            return _unauthorized()
        return JSONResponse({"ok": True, "devices": runtime.seen_snapshot()}, status_code=200)

    async def get_contract(request: Request) -> Response:
        if not _is_authorized(request):
            return _unauthorized()
        accept = request.headers.get("accept", "").lower()
        if "application/yaml" in accept or "text/yaml" in accept:
            return Response(
                content=dump_contract_yaml(runtime.contract),
                status_code=200,
                media_type="application/yaml",
            )
        return JSONResponse(contract_to_dict(runtime.contract), status_code=200)

    async def post_device(request: Request) -> Response:
        if not _is_authorized(request):
            return _unauthorized()
        if runtime.read_only:
            return _forbidden_read_only()

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": "Request body must be valid JSON"}, status_code=400)

        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Request body must be a JSON object"}, status_code=400)

        alias = body.get("alias")
        model = body.get("model")
        ble_mac_raw = body.get("ble_mac")
        tags = body.get("tags", {})
        replace = bool(body.get("replace", False))

        if not isinstance(alias, str) or not alias.strip():
            return JSONResponse({"ok": False, "error": "Field 'alias' is required"}, status_code=422)
        if not isinstance(model, str) or not model.strip():
            return JSONResponse({"ok": False, "error": "Field 'model' is required"}, status_code=422)
        if not isinstance(ble_mac_raw, str):
            return JSONResponse({"ok": False, "error": "Field 'ble_mac' is required"}, status_code=422)
        if not isinstance(tags, dict):
            return JSONResponse({"ok": False, "error": "Field 'tags' must be a flat string map"}, status_code=422)

        try:
            ble_mac = normalize_mac(ble_mac_raw)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)

        entry = DeviceEntry(alias=alias.strip(), model=model.strip(), ble_mac=ble_mac, tags=tags)
        already_exists = runtime.contract.device_by_alias(entry.alias) is not None
        try:
            updated = with_device_added(runtime.contract, entry, replace=replace)
            runtime.apply_contract(updated, persist=True)
        except ContractValidationError as exc:
            is_conflict = any("Duplicate device" in msg for msg in exc.errors)
            return JSONResponse(
                {"ok": False, "error": str(exc), "errors": exc.errors},
                status_code=409 if is_conflict else 422,
            )

        log_event(
            logger,
            logging.INFO,
            "bridge.api.device_saved",
            f"Saved device '{entry.alias}' ({entry.ble_mac}) via HTTP API",
            data={"alias": entry.alias, "ble_mac": entry.ble_mac, "replaced": already_exists and replace},
        )
        return JSONResponse(
            {
                "ok": True,
                "device": {
                    "alias": entry.alias,
                    "model": entry.model,
                    "ble_mac": entry.ble_mac,
                    "tags": dict(entry.tags),
                },
            },
            status_code=200 if (already_exists and replace) else 201,
        )

    async def delete_device(request: Request) -> Response:
        if not _is_authorized(request):
            return _unauthorized()
        if runtime.read_only:
            return _forbidden_read_only()

        alias = str(request.path_params.get("alias", "")).strip()
        try:
            updated = with_device_removed(runtime.contract, alias)
            runtime.apply_contract(updated, persist=True)
        except KeyError as exc:
            return JSONResponse({"ok": False, "error": str(exc).strip("'")}, status_code=404)

        log_event(
            logger,
            logging.INFO,
            "bridge.api.device_removed",
            f"Removed device '{alias}' via HTTP API",
            data={"alias": alias},
        )
        return JSONResponse({"ok": True, "removed": alias}, status_code=200)

    async def put_contract(request: Request) -> Response:
        if not _is_authorized(request):
            return _unauthorized()
        if runtime.read_only:
            return _forbidden_read_only()

        raw_bytes = await request.body()
        content_type = request.headers.get("content-type", "").lower()
        try:
            if "yaml" in content_type:
                raw_obj = yaml.safe_load(raw_bytes.decode("utf-8"))
            else:
                raw_obj = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                {"ok": False, "error": f"Could not parse contract body: {exc}"},
                status_code=400,
            )

        try:
            validated = parse_contract(raw_obj)
            runtime.apply_contract(validated, persist=True)
        except ContractValidationError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc), "errors": exc.errors},
                status_code=422,
            )

        log_event(
            logger,
            logging.INFO,
            "bridge.api.contract_applied",
            f"Applied full contract v{validated.schema_version} ({len(validated.devices)} device(s)) via HTTP API",
            data={"device_count": len(validated.devices)},
        )
        return JSONResponse(
            {"ok": True, "contract": contract_to_dict(validated)},
            status_code=200,
        )

    routes = [
        Route("/v1/health", get_health, methods=["GET"]),
        Route("/v1/seen", get_seen, methods=["GET"]),
        Route("/v1/contract", get_contract, methods=["GET"]),
        Route("/v1/contract", put_contract, methods=["PUT"]),
        Route("/v1/devices", post_device, methods=["POST"]),
        Route("/v1/devices/{alias:str}", delete_device, methods=["DELETE"]),
    ]
    return Starlette(routes=routes)


def create_uvicorn_server(
    runtime: BridgeRuntime,
    config: ApiServerConfig,
) -> Any:
    """Build an embedded `uvicorn.Server` with signal handler installation disabled.

    Disabling Uvicorn's own signal handlers preserves `BridgeRuntime`'s SIGINT,
    SIGTERM (clean MQTT "offline" shutdown), and SIGHUP (atomic contract reload).
    """
    validate_api_config(config)
    try:
        import uvicorn  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "Embedded bridge HTTP API requires the optional `[bridge]` dependencies. "
            'Install with: uv sync --extra bridge (or `uv tool install "shelly-ctl[bridge]"`).'
        ) from exc

    app = create_bridge_asgi_app(runtime, token=config.token)
    uv_config = uvicorn.Config(
        app,
        host=config.host,
        port=config.port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(uv_config)
    # CRITICAL: prevent Uvicorn from overwriting BridgeRuntime's SIGINT/SIGTERM/SIGHUP handlers.
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    return server
