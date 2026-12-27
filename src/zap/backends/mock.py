"""In-memory backend for tests and hardware-free runs."""

from __future__ import annotations

import threading
import time
from typing import Any

from ..errors import AmbiguousDisplayError, BackendUnavailableError, ZapError
from ..models import DisplayInfo
from .base import Backend, validate_input_value, validate_pbp_value

DEFAULT_DISPLAY = DisplayInfo(
    index=1,
    name="Mock Display",
    serial="MOCK0001",
    uuid="MOCK-UUID",
    vendor="4268",
    model="41229",
    serial_number="12345678",
)


class MockBackend(Backend):
    name = "mock"

    def __init__(
        self,
        initial_input: int = 15,
        *,
        readback: bool = True,
        displays: list[DisplayInfo] | None = None,
        identifier: str | None = "serial=MOCK0001",
        delay_seconds: float = 0.0,
        set_error: ZapError | None = None,
        get_error: ZapError | None = None,
        sticky_input: int | None = None,
    ) -> None:
        self.current = initial_input
        self.readback = readback
        self.displays = [DEFAULT_DISPLAY] if displays is None else displays
        self.identifier = identifier
        self.delay_seconds = delay_seconds
        self.set_error = set_error
        self.get_error = get_error
        # Simulates a monitor that ignores the command and stays on this input.
        self.sticky_input = sticky_input
        self.set_calls: list[int] = []
        self.pbp = 0
        self.pbp_input = 27
        self.pbp_calls: list[tuple[str, int]] = []
        self.pbp_error: ZapError | None = None
        self._active = 0
        self.max_concurrency = 0
        self._lock = threading.Lock()

    def enumerate_displays(self) -> list[DisplayInfo]:
        return list(self.displays)

    def check_target(self) -> DisplayInfo:
        if not self.identifier:
            raise BackendUnavailableError("no display identifier configured")
        method, _, value = self.identifier.partition("=")
        attr = {"serial": "serial", "uuid": "uuid", "edid": "edid_uuid", "id": "display_id"}[method]
        matches = [d for d in self.displays if getattr(d, attr) == value]
        if not matches:
            raise BackendUnavailableError("configured display not found")
        if len(matches) > 1:
            raise AmbiguousDisplayError("configured display identifier matches several displays")
        return matches[0]

    def get_input(self) -> int:
        if self.get_error:
            raise self.get_error
        if not self.readback:
            raise BackendUnavailableError("readback not supported by mock")
        return self.current

    def set_input(self, value: int) -> None:
        value = validate_input_value(value)
        with self._lock:
            self._active += 1
            self.max_concurrency = max(self.max_concurrency, self._active)
        try:
            if self.delay_seconds:
                time.sleep(self.delay_seconds)
            if self.set_error:
                raise self.set_error
            self.set_calls.append(value)
            self.current = self.sticky_input if self.sticky_input is not None else value
        finally:
            with self._lock:
                self._active -= 1

    def get_pbp(self) -> int:
        if self.pbp_error:
            raise self.pbp_error
        return self.pbp

    def set_pbp(self, value: int) -> None:
        value = validate_pbp_value(value)
        self.pbp_calls.append(("pbp", value))
        self.pbp = value

    def set_pbp_input(self, value: int) -> None:
        value = validate_input_value(value)
        self.pbp_calls.append(("pbp-input", value))
        self.pbp_input = value

    def diagnostics(self) -> dict[str, Any]:
        return {"backend": self.name, "simulated": True, "identifier": self.identifier}
