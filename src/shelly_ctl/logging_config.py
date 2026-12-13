"""Structured JSONL file logging for shelly-ctl (CLI, TUI, and core BLE/GATT layers)."""

from __future__ import annotations

import atexit
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import platform
import sys
import tempfile
from typing import Any
import uuid

from shelly_ctl import __version__

DEFAULT_LOG_DIR_NAME = ".logs"
DEFAULT_LOG_FILENAME = "shelly-ctl.jsonl"
LOG_ENV_FILE = "SHELLY_CTL_LOG_FILE"
LOG_ENV_LEVEL = "SHELLY_CTL_LOG_LEVEL"
MAX_LOG_BYTES = 2_000_000
BACKUP_COUNT = 3

_LEVEL_MAP: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


@dataclass(frozen=True)
class LogSession:
    """Metadata describing the active shelly-ctl log session."""

    session_id: str
    path: Path | None
    enabled: bool
    interface: str
    command: str
    level: str


_current_session: LogSession | None = None
_atexit_registered: bool = False


class _FlushRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that flushes every record so external readers see live events."""

    _shelly_managed: bool = True

    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        if self.stream is not None:
            try:
                self.stream.flush()
            except OSError:
                pass


class _ForwardingHandler(logging.Handler):
    """Forwards records at or above its own level to a shared file handler."""

    _shelly_managed: bool = True

    def __init__(self, target: logging.Handler, level: int) -> None:
        super().__init__(level)
        self._target = target

    def emit(self, record: logging.LogRecord) -> None:
        self._target.handle(record)


class JsonlFormatter(logging.Formatter):
    """Format log records as single-line UTF-8 JSON objects."""

    def __init__(self, *, session_id: str, interface: str, command: str) -> None:
        super().__init__()
        self._session_id = session_id
        self._interface = interface
        self._command = command

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(
            timespec="milliseconds"
        )
        payload: dict[str, Any] = {
            "ts": ts,
            "level": record.levelname,
            "session_id": self._session_id,
            "interface": self._interface,
            "command": self._command,
            "logger": record.name,
            "event": getattr(record, "shelly_event", "log"),
            "message": record.getMessage(),
        }
        data = getattr(record, "shelly_data", None)
        if data is not None:
            payload["data"] = data

        if record.exc_info and record.exc_info[0] is not None:
            exc_type, exc_val, _exc_tb = record.exc_info
            payload["error"] = {
                "type": exc_type.__name__,
                "message": str(exc_val) if exc_val is not None else "",
                "traceback": self.formatException(record.exc_info),
            }

        return json.dumps(payload, default=str, ensure_ascii=False, separators=(",", ":"))


def normalize_log_level(level: str | None) -> tuple[str, int]:
    """Validate and normalize a log level string into (name, numeric_level)."""
    raw = (level or os.environ.get(LOG_ENV_LEVEL) or "INFO").strip().upper()
    if raw not in _LEVEL_MAP:
        allowed = ", ".join(("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"))
        raise ValueError(f"Invalid log level '{level}'. Expected one of: {allowed}")
    canonical = "WARNING" if raw == "WARN" else raw
    return canonical, _LEVEL_MAP[raw]


def _find_project_root(start: Path) -> Path | None:
    """Walk up from `start` looking for pyproject.toml to locate the workspace root."""
    for candidate in (start, *start.parents):
        if (candidate / "pyproject.toml").is_file():
            return candidate
    return None


def resolve_log_path(
    log_file: Path | str | None = None,
    *,
    cwd: Path | None = None,
) -> Path:
    """Resolve the active JSONL log file path."""
    if log_file is not None and str(log_file).strip():
        return Path(log_file).expanduser()

    env_path = os.environ.get(LOG_ENV_FILE, "").strip()
    if env_path:
        return Path(env_path).expanduser()

    base = (cwd or Path.cwd()).resolve()
    root = _find_project_root(base) or base
    return root / DEFAULT_LOG_DIR_NAME / DEFAULT_LOG_FILENAME


def _clear_managed_handlers() -> None:
    for logger_name in ("shelly_ctl", "bleak"):
        logger = logging.getLogger(logger_name)
        for handler in list(logger.handlers):
            if getattr(handler, "_shelly_managed", False):
                logger.removeHandler(handler)
                try:
                    handler.close()
                except OSError:
                    pass


def _open_handler(target: Path) -> tuple[_FlushRotatingFileHandler, Path]:
    """Create parent directories and open a rotating handler, falling back to /tmp if unwritable."""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handler = _FlushRotatingFileHandler(
            target,
            maxBytes=MAX_LOG_BYTES,
            backupCount=BACKUP_COUNT,
            encoding="utf-8",
        )
        return handler, target
    except OSError:
        fallback = Path(tempfile.gettempdir()) / "shelly-ctl" / DEFAULT_LOG_FILENAME
        fallback.parent.mkdir(parents=True, exist_ok=True)
        handler = _FlushRotatingFileHandler(
            fallback,
            maxBytes=MAX_LOG_BYTES,
            backupCount=BACKUP_COUNT,
            encoding="utf-8",
        )
        return handler, fallback


def _atexit_shutdown() -> None:
    shutdown_logging()


def shutdown_logging() -> None:
    """Emit a session.end record and cleanly close managed file handlers."""
    global _current_session
    if _current_session is not None and _current_session.enabled:
        log_event(
            logging.getLogger("shelly_ctl.session"),
            logging.INFO,
            "session.end",
            f"Ended {_current_session.interface} session ({_current_session.command})",
        )
    _clear_managed_handlers()
    _current_session = None


def get_current_session() -> LogSession | None:
    """Return the currently configured LogSession, if any."""
    return _current_session


def configure_logging(
    *,
    interface: str,
    command: str,
    log_file: Path | str | None = None,
    level: str | None = None,
    enabled: bool = True,
    metadata: dict[str, Any] | None = None,
    session_id: str | None = None,
) -> LogSession:
    """Configure rotating JSONL file logging for the current CLI or TUI invocation."""
    global _current_session, _atexit_registered

    level_name, numeric_level = normalize_log_level(level)
    sid = session_id or (
        _current_session.session_id if _current_session is not None else uuid.uuid4().hex[:8]
    )

    _clear_managed_handlers()

    explicit_target = log_file is not None or bool(os.environ.get(LOG_ENV_FILE, "").strip())
    if not enabled or (not explicit_target and os.environ.get("PYTEST_CURRENT_TEST")):
        session = LogSession(
            session_id=sid,
            path=None,
            enabled=False,
            interface=interface,
            command=command,
            level=level_name,
        )
        _current_session = session
        return session

    target = resolve_log_path(log_file)
    handler, actual_path = _open_handler(target)
    formatter = JsonlFormatter(session_id=sid, interface=interface, command=command)
    handler.setFormatter(formatter)
    handler.setLevel(numeric_level)

    pkg_logger = logging.getLogger("shelly_ctl")
    pkg_logger.setLevel(numeric_level)
    pkg_logger.propagate = False
    pkg_logger.addHandler(handler)

    # Forward Bleak logs into the same file handler (WARNING+ normally, DEBUG at debug level).
    bleak_level = logging.DEBUG if numeric_level <= logging.DEBUG else logging.WARNING
    bleak_logger = logging.getLogger("bleak")
    if numeric_level <= logging.DEBUG:
        bleak_logger.setLevel(logging.DEBUG)
        bleak_logger.propagate = False
    bleak_logger.addHandler(_ForwardingHandler(handler, bleak_level))

    session = LogSession(
        session_id=sid,
        path=actual_path,
        enabled=True,
        interface=interface,
        command=command,
        level=level_name,
    )
    _current_session = session

    if not _atexit_registered:
        atexit.register(_atexit_shutdown)
        _atexit_registered = True

    start_data: dict[str, Any] = {
        "version": __version__,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "log_path": str(actual_path),
        "stdin_tty": sys.stdin.isatty(),
        "stdout_tty": sys.stdout.isatty(),
    }
    if metadata:
        start_data.update(metadata)

    log_event(
        logging.getLogger("shelly_ctl.session"),
        logging.INFO,
        "session.start",
        f"Started {interface} session ({command})",
        data=start_data,
    )
    return session


def log_event(
    logger: logging.Logger,
    level: int,
    event: str,
    message: str,
    *,
    data: dict[str, Any] | None = None,
    exc: BaseException | None = None,
) -> None:
    """Emit a structured event record onto a shelly_ctl logger."""
    extra: dict[str, Any] = {"shelly_event": event}
    if data is not None:
        extra["shelly_data"] = data
    exc_info = (type(exc), exc, exc.__traceback__) if exc is not None else None
    logger.log(level, message, extra=extra, exc_info=exc_info)


def read_recent_logs(
    path: Path,
    *,
    tail: int = 50,
    session_id: str | None = None,
    level: str | None = None,
) -> list[dict[str, Any]]:
    """Read and filter recent JSONL log entries from `path`."""
    if not path.is_file():
        return []

    min_level = normalize_log_level(level)[1] if level is not None else 0
    sid_prefix = session_id.strip().lower() if session_id else None

    entries: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue

            if sid_prefix:
                rec_sid = str(record.get("session_id", "")).lower()
                if not rec_sid.startswith(sid_prefix):
                    continue

            if min_level:
                rec_level = _LEVEL_MAP.get(str(record.get("level", "")).upper(), 0)
                if rec_level < min_level:
                    continue

            entries.append(record)

    if tail <= 0:
        return []
    return entries[-tail:]
