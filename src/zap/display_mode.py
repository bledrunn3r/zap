"""Mac display mode switching through the `zap-display` helper (CoreGraphics).

Used by PBP: the U4919DW does not tell macOS that the Mac only owns half the
panel, so ZAP selects a 16:9 mode itself while PBP is on and restores the
native mode afterwards. Only modes macOS already offers are used.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

from .errors import BackendProtocolError, BackendTimeoutError, BackendUnavailableError
from .models import DisplayInfo

log = logging.getLogger(__name__)
RESOLUTION_RE = re.compile(r"^(\d{3,5})x(\d{3,5})$")


class DisplayModes:
    def __init__(self, helper: Path, timeout_seconds: float = 10.0) -> None:
        self.helper = Path(helper)
        self.timeout = timeout_seconds

    @staticmethod
    def _ids(display: DisplayInfo) -> list[str]:
        ids = [display.vendor, display.model, display.serial_number]
        if not all(i and i.isdigit() for i in ids):
            raise BackendUnavailableError(
                "display vendor/model/serial numbers unknown; cannot change the Mac resolution"
            )
        return [str(i) for i in ids]

    def _run(self, args: list[str]) -> dict[str, Any]:
        try:
            proc = subprocess.run(
                [str(self.helper), *args],
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
                shell=False,
                env={"PATH": "/usr/bin:/bin", "LANG": "C"},
            )
        except FileNotFoundError:
            raise BackendUnavailableError(
                f"zap-display helper not found at {self.helper} (re-run scripts/install.sh)"
            ) from None
        except PermissionError:
            raise BackendUnavailableError(
                f"zap-display at {self.helper} is not executable"
            ) from None
        except subprocess.TimeoutExpired:
            raise BackendTimeoutError("zap-display did not answer in time") from None
        try:
            data = json.loads(proc.stdout or "{}")
        except ValueError:
            raise BackendProtocolError("zap-display returned malformed output") from None
        if proc.returncode != 0 or not data.get("ok"):
            raise BackendUnavailableError(f"display mode: {data.get('error', 'failed')}")
        return data

    def current(self, display: DisplayInfo) -> str:
        c = self._run(["get", *self._ids(display)])["current"]
        return f"{c['width']}x{c['height']}@{c['refresh_hz']}"

    def set(self, display: DisplayInfo, resolution: str, refresh_hz: int | None) -> dict[str, Any]:
        if not RESOLUTION_RE.match(resolution):
            raise BackendUnavailableError(f"invalid resolution {resolution!r}")
        args = ["set", *self._ids(display), resolution]
        if refresh_hz:
            args.append(str(int(refresh_hz)))
        data = self._run(args)
        c = data["current"]
        log.info(
            "mac display mode %s -> %sx%s@%s (changed=%s)",
            resolution,
            c["width"],
            c["height"],
            c["refresh_hz"],
            data.get("changed"),
        )
        return data
