"""m1ddc adapter (https://github.com/waydabber/m1ddc), validated against 1.3.4.

Observed behavior of m1ddc 1.3.4 that shapes this adapter:
- Without a display selector the default display may be an unreadable DDC
  service ("DDC communication failure"): always pass an explicit selector.
- `-v` combined with `display serial=...` fails with "Invalid command": never use -v.
- `set input <non-number>` writes 0 and exits 0: values are validated here first.
- `get input` on a Dell U4919DW returns 0x0F00 | input (e.g. 3855 = 0x0F0F for DP):
  only the low byte is meaningful.
- `max input` returns a meaningless value (14) and is not used.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..errors import (
    AmbiguousDisplayError,
    BackendProtocolError,
    BackendTimeoutError,
    BackendUnavailableError,
)
from ..models import DisplayInfo
from .base import Backend, validate_input_value, validate_pbp_value

log = logging.getLogger(__name__)

_HEADER_RE = re.compile(r"^\[(\d+)\]\s+(.*?)(?:\s+\(([^()]*)\))?\s*$")
_FIELD_RE = re.compile(r"^\s*-\s+([A-Za-z ]+?):\s*(.*?)\s*$")
_FIELD_MAP = {
    "Product name": "name",
    "AN Serial": "serial",
    "System UUID": "uuid",
    "EDID UUID": "edid_uuid",
    "Display ID": "display_id",
    "Vendor": "vendor",
    "Model": "model",
    "Serial": "serial_number",
}
_SELECTOR_ATTR = {"serial": "serial", "uuid": "uuid", "edid": "edid_uuid", "id": "display_id"}
_MAX_ERR = 200


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str
    stderr: str
    duration_ms: int


def _first_line(text: str) -> str:
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line[:_MAX_ERR]


def parse_display_list(text: str) -> list[DisplayInfo]:
    displays: list[DisplayInfo] = []
    current: dict[str, Any] | None = None

    def flush() -> None:
        if current is not None:
            displays.append(DisplayInfo(**current))

    for line in text.splitlines():
        if not line.strip():
            continue
        m = _HEADER_RE.match(line)
        if m:
            flush()
            current = {"index": int(m.group(1)), "name": m.group(2).strip()}
            continue
        f = _FIELD_RE.match(line)
        if f and current is not None:
            key = _FIELD_MAP.get(f.group(1).strip())
            if key:
                value = f.group(2)
                if key in ("vendor", "model", "serial_number"):
                    value = value.split()[0] if value else value
                current[key] = value
            continue
        raise BackendProtocolError("unexpected line in m1ddc display list output")
    flush()
    return displays


def detect_version(path: Path) -> str | None:
    """Homebrew installs symlink to .../Cellar/m1ddc/<version>/bin/m1ddc."""
    try:
        real = Path(os.path.realpath(path))
    except OSError:
        return None
    parts = real.parts
    if "Cellar" in parts:
        i = parts.index("Cellar")
        if len(parts) > i + 2 and parts[i + 1] == "m1ddc":
            return parts[i + 2]
    return None


class M1DDCBackend(Backend):
    name = "m1ddc"

    def __init__(self, path: Path, identifier: str, timeout_seconds: float = 5.0) -> None:
        method, sep, value = identifier.partition("=")
        if not sep or method not in _SELECTOR_ATTR or not value:
            raise BackendUnavailableError("invalid display identifier")
        self.path = Path(path)
        self.identifier = identifier
        self.timeout = timeout_seconds
        self._method = method
        self._value = value

    # ------------------------------------------------------------ subprocess

    def _run(self, args: list[str]) -> RunResult:
        if not self.path.is_absolute():
            raise BackendUnavailableError("m1ddc path must be absolute")
        argv = [str(self.path), *args]
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
                shell=False,
                env={"PATH": "/usr/bin:/bin", "LANG": "C", "HOME": os.environ.get("HOME", "/")},
            )
        except FileNotFoundError:
            raise BackendUnavailableError(f"m1ddc not found at {self.path}") from None
        except PermissionError:
            raise BackendUnavailableError(f"m1ddc at {self.path} is not executable") from None
        except subprocess.TimeoutExpired:
            raise BackendTimeoutError(f"m1ddc did not answer within {self.timeout:g}s") from None
        except OSError as e:
            raise BackendUnavailableError(f"cannot run m1ddc: {e.strerror}") from None
        dur = int((time.monotonic() - t0) * 1000)
        res = RunResult(proc.returncode, proc.stdout or "", proc.stderr or "", dur)
        log.debug(
            "m1ddc %s rc=%d dur=%dms stderr=%r",
            " ".join(args),
            res.returncode,
            dur,
            _first_line(res.stderr),
        )
        return res

    def _selector(self) -> list[str]:
        return ["display", self.identifier]

    @staticmethod
    def _raise_for(res: RunResult) -> None:
        msg = _first_line(res.stderr) or _first_line(res.stdout) or f"exit status {res.returncode}"
        lowered = msg.lower()
        if "does not exist" in lowered:
            raise BackendUnavailableError(
                "configured display not found (off, asleep or unplugged?)"
            )
        if "ddc communication failure" in lowered or "no valid reply" in lowered:
            raise BackendUnavailableError(f"DDC communication failed: {msg}")
        if "invalid command" in lowered:
            raise BackendProtocolError(f"m1ddc rejected the command: {msg}")
        raise BackendUnavailableError(f"m1ddc failed: {msg}")

    # ------------------------------------------------------------ interface

    def enumerate_displays(self) -> list[DisplayInfo]:
        res = self._run(["display", "list", "detailed"])
        if res.returncode != 0:
            self._raise_for(res)
        return parse_display_list(res.stdout)

    def check_target(self) -> DisplayInfo:
        attr = _SELECTOR_ATTR[self._method]
        matches = [d for d in self.enumerate_displays() if getattr(d, attr) == self._value]
        if not matches:
            raise BackendUnavailableError(
                "configured display not found (off, asleep, unplugged, or wrong identifier)"
            )
        if len(matches) > 1:
            raise AmbiguousDisplayError(
                f"identifier {self._method}=... matches {len(matches)} displays; "
                "use a more specific selector"
            )
        return matches[0]

    def get_input(self) -> int:
        res = self._run([*self._selector(), "get", "input"])
        if res.returncode != 0:
            self._raise_for(res)
        out = res.stdout.strip()
        if not re.fullmatch(r"\d{1,6}", out):
            raise BackendProtocolError("m1ddc returned a malformed input value")
        return int(out) & 0xFF

    def set_input(self, value: int) -> None:
        value = validate_input_value(value)
        res = self._run([*self._selector(), "set", "input", str(value)])
        if res.returncode != 0:
            self._raise_for(res)
        if res.stdout.strip() != f"Writing {value}":
            raise BackendProtocolError("m1ddc acknowledged the command with unexpected output")

    def _get_number(self, control: str) -> int:
        res = self._run([*self._selector(), "get", control])
        if res.returncode != 0:
            self._raise_for(res)
        out = res.stdout.strip()
        if not re.fullmatch(r"\d{1,6}", out):
            raise BackendProtocolError(f"m1ddc returned a malformed {control} value")
        return int(out)

    def _set_number(self, control: str, value: int) -> None:
        res = self._run([*self._selector(), "set", control, str(value)])
        if res.returncode != 0:
            self._raise_for(res)
        if res.stdout.strip() != f"Writing {value}":
            raise BackendProtocolError("m1ddc acknowledged the command with unexpected output")

    def get_pbp(self) -> int:
        return self._get_number("pbp") & 0xFF

    def set_pbp(self, value: int) -> None:
        self._set_number("pbp", validate_pbp_value(value))

    def set_pbp_input(self, value: int) -> None:
        self._set_number("pbp-input", validate_input_value(value))

    def diagnostics(self) -> dict[str, Any]:
        exists = self.path.exists()
        return {
            "backend": self.name,
            "simulated": False,
            "executable": str(self.path),
            "executable_found": exists,
            "executable_ok": exists and os.access(self.path, os.X_OK),
            "version": detect_version(self.path) if exists else None,
            "identifier": self.identifier,
            "timeout_seconds": self.timeout,
        }
