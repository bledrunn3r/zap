"""Web UI: static page served by ZAP itself, plus read-only helper endpoints.

The page holds no secret. It asks for the bearer token and calls the same
authenticated API as the CLI (header auth, no cookies, so no CSRF surface).
The page may not be framed (clickjacking) and only loads its own files.
"""

from __future__ import annotations

import json
import os
import re
from importlib import resources
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import Response

from .config import Config

STATIC = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
}
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}
DEFAULT_LOG_DIR = Path("~/Library/Logs/zap")
_LINE_RE = re.compile(r"^(?P<ts>\S+) (?P<level>[A-Z]+) (?P<logger>\S+) (?P<msg>.*)$")
_KV_RE = re.compile(r"(\w+)=(\S+)")
PAIRING_PUBLIC_FIELDS = ("serial", "name", "firmware")


def _static(name: str) -> Response:
    body = resources.files("zap").joinpath("web", name).read_bytes()
    return Response(body, media_type=STATIC[name], headers=SECURITY_HEADERS)


def log_dir() -> Path:
    return Path(os.environ.get("ZAP_LOG_DIR", str(DEFAULT_LOG_DIR))).expanduser()


def _tail(path: Path, max_bytes: int = 256_000) -> list[str]:
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = data.splitlines()
    return lines[1:] if size > max_bytes else lines


def parse_activity(lines: list[str], limit: int = 30) -> list[dict[str, Any]]:
    """Switch, PBP and Flic events from ZAP's own (already redacted) logs."""
    events: list[dict[str, Any]] = []
    for line in lines:
        m = _LINE_RE.match(line)
        if not m:
            continue
        logger, msg = m["logger"], m["msg"]
        kv = dict(_KV_RE.findall(msg))
        if logger == "zap.controller" and "pbp" in kv:
            kind = "pbp"
        elif logger == "zap.controller" and "result" in kv:
            kind = "select"
        elif logger == "zap.controller" and "warning:" in msg:
            kind = "warning"
        elif logger == "zap.flic" and "gesture" in kv:
            kind = "flic"
        elif logger == "zap.flic" and m["level"] in ("WARNING", "ERROR"):
            kind = "flic_error"
        elif logger == "zap.flic" and ("connected" in msg or "disconnected" in msg):
            kind = "flic_link"
        else:
            continue
        events.append(
            {"at": m["ts"], "level": m["level"], "kind": kind, "fields": kv, "message": msg[:300]}
        )
    events.sort(key=lambda e: e["at"])
    return events[-limit:][::-1]


def flic_info(config: Config) -> dict[str, Any]:
    flic = config.flic
    mapping = {"click": flic.click, "double_click": flic.double_click, "hold": flic.hold}
    paired, button = False, None
    path = flic.pairing_file
    if path.exists():
        paired = True
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            # Never return the pairing key or Bluetooth identifiers.
            button = {k: data.get(k) for k in PAIRING_PUBLIC_FIELDS}
        except (OSError, ValueError):
            button = None
    link = None
    for line in reversed(_tail(log_dir() / "flic.log", 64_000)):
        m = _LINE_RE.match(line)
        if not m:
            continue
        msg = m["msg"]
        if "connected and verified" in msg or "gesture=" in msg:
            link = {"state": "connected", "at": m["ts"]}
        elif "disconnected" in msg or "not found" in msg or m["level"] == "ERROR":
            link = {"state": "disconnected", "at": m["ts"], "message": msg[:200]}
        else:
            continue
        break
    return {"paired": paired, "button": button, "mapping": mapping, "link": link}


def register(app: FastAPI, config: Config, controller: Any, auth: list[Any]) -> None:
    @app.get("/", include_in_schema=False)
    def index() -> Response:
        return _static("index.html")

    @app.get("/ui/{name}", include_in_schema=False)
    def asset(name: str) -> Response:
        if name not in STATIC or name == "index.html":
            return Response(status_code=404)
        return _static(name)

    @app.get("/api/v1/flic", dependencies=auth)
    def flic() -> dict[str, Any]:
        return flic_info(config)

    @app.get("/api/v1/activity", dependencies=auth)
    def activity() -> dict[str, Any]:
        lines = _tail(log_dir() / "zap.log") + _tail(log_dir() / "flic.log", 64_000)
        return {"events": parse_activity(lines)}
