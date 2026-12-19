"""Zero-dependency stdlib HTTP client for managing a remote `shelly-ctl bridge`."""

from __future__ import annotations

import json
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from shelly_ctl.contract import BridgeContract, contract_to_dict

DEFAULT_BRIDGE_URL = "http://127.0.0.1:8421"
DEFAULT_HTTP_TIMEOUT = 10.0


class BridgeClientError(RuntimeError):
    """Raised when a remote bridge HTTP API request fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


class BridgeClient:
    """Thin stdlib HTTP client for `shelly-ctl bridge status|seen|add|remove|export|apply`."""

    def __init__(
        self,
        base_url: str = DEFAULT_BRIDGE_URL,
        *,
        token: str | None = None,
        timeout: float = DEFAULT_HTTP_TIMEOUT,
    ) -> None:
        cleaned = base_url.strip().rstrip("/")
        if not cleaned.startswith(("http://", "https://")):
            raise ValueError(f"Bridge URL must start with http:// or https:// (got '{base_url}')")
        self.base_url = cleaned
        self._token = token.strip() if token else None
        self._timeout = timeout

    def _headers(
        self,
        *,
        content_type: str | None = None,
        accept: str = "application/json",
    ) -> dict[str, str]:
        headers = {"Accept": accept}
        if content_type is not None:
            headers["Content-Type"] = content_type
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        accept: str = "application/json",
        allow_statuses: set[int] | None = None,
    ) -> tuple[int, bytes]:
        url = f"{self.base_url}{path}"
        data: bytes | None = None
        content_type: str | None = None
        if json_body is not None:
            data = json.dumps(json_body, separators=(",", ":")).encode("utf-8")
            content_type = "application/json"

        req = Request(
            url,
            data=data,
            headers=self._headers(content_type=content_type, accept=accept),
            method=method,
        )

        try:
            with urlopen(req, timeout=self._timeout) as resp:
                return int(resp.status), resp.read()
        except HTTPError as exc:
            body_bytes = exc.read()
            status = int(exc.code)
            if allow_statuses and status in allow_statuses:
                return status, body_bytes
            parsed_err: dict[str, Any] | None = None
            detail = exc.reason
            try:
                decoded = json.loads(body_bytes.decode("utf-8"))
                if isinstance(decoded, dict):
                    parsed_err = decoded
                    detail = str(decoded.get("error") or decoded.get("errors") or detail)
            except Exception:  # noqa: BLE001
                pass
            raise BridgeClientError(
                f"HTTP {status} from {method} {path}: {detail}",
                status_code=status,
                payload=parsed_err,
            ) from exc
        except URLError as exc:
            raise BridgeClientError(
                f"Could not reach bridge at {self.base_url}: {exc.reason}"
            ) from exc
        except OSError as exc:
            raise BridgeClientError(
                f"Network error contacting bridge at {self.base_url}: {exc}"
            ) from exc

    def _decode_json(self, raw: bytes, path: str) -> dict[str, Any]:
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise BridgeClientError(f"Invalid JSON response from {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise BridgeClientError(f"Expected JSON object from {path}")
        return data

    def get_health(self) -> tuple[int, dict[str, Any]]:
        """Query `GET /v1/health`, returning `(status_code, payload)` for both 200 and 503."""
        status, raw = self._request("GET", "/v1/health", allow_statuses={503})
        return status, self._decode_json(raw, "/v1/health")

    def get_seen(self) -> list[dict[str, Any]]:
        """Query `GET /v1/seen` and return the list of unregistered Shelly BLU devices."""
        _, raw = self._request("GET", "/v1/seen")
        data = self._decode_json(raw, "/v1/seen")
        devices = data.get("devices", [])
        if not isinstance(devices, list):
            raise BridgeClientError("Malformed /v1/seen response: 'devices' must be a list")
        return devices

    def get_contract(self) -> dict[str, Any]:
        """Query `GET /v1/contract` as JSON."""
        _, raw = self._request("GET", "/v1/contract")
        return self._decode_json(raw, "/v1/contract")

    def add_device(
        self,
        *,
        alias: str,
        model: str,
        ble_mac: str,
        tags: dict[str, str] | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Register or update a device via `POST /v1/devices`."""
        body: dict[str, Any] = {
            "alias": alias,
            "model": model,
            "ble_mac": ble_mac,
            "tags": dict(tags or {}),
            "replace": replace,
        }
        _, raw = self._request("POST", "/v1/devices", json_body=body)
        return self._decode_json(raw, "/v1/devices")

    def remove_device(self, alias: str) -> dict[str, Any]:
        """Remove a device by alias via `DELETE /v1/devices/{alias}`."""
        safe_alias = quote(alias, safe="")
        _, raw = self._request("DELETE", f"/v1/devices/{safe_alias}")
        return self._decode_json(raw, f"/v1/devices/{safe_alias}")

    def apply_contract(self, contract: BridgeContract) -> dict[str, Any]:
        """Replace the remote bridge's active contract via `PUT /v1/contract`."""
        _, raw = self._request("PUT", "/v1/contract", json_body=contract_to_dict(contract))
        return self._decode_json(raw, "/v1/contract")
