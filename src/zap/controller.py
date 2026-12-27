"""Serialized switch controller shared by the REST API (and therefore the CLI)."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from .backends.base import Backend
from .config import Config, SourceConfig
from .errors import BusyError, UnknownSourceError, ZapError
from .models import Readback, SourceState, SwitchResult

log = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class FifoLock:
    """Lock granted strictly in arrival order, with a bounded wait.

    A plain threading.Lock does not guarantee FIFO: two queued requests
    (dell then mac) could run as mac then dell and leave the wrong input.
    """

    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._next = 0
        self._serving = 0
        self._abandoned: set[int] = set()

    def acquire(self, timeout: float) -> bool:
        with self._cv:
            ticket = self._next
            self._next += 1
            if self._cv.wait_for(lambda: self._serving == ticket, timeout):
                return True
            self._abandoned.add(ticket)
            return False

    def release(self) -> None:
        with self._cv:
            self._serving += 1
            while self._serving in self._abandoned:
                self._abandoned.discard(self._serving)
                self._serving += 1
            self._cv.notify_all()


@dataclass
class _InFlight:
    source: str
    done: threading.Event = field(default_factory=threading.Event)
    result: SwitchResult | None = None
    error: ZapError | None = None


class SwitchController:
    def __init__(
        self,
        config: Config,
        backend: Backend,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.backend = backend
        self._sleep = sleep
        self._hw = FifoLock()
        self._state = threading.Lock()
        self._inflight: dict[str, _InFlight] = {}
        self._last_enqueued: _InFlight | None = None
        self._pending = 0
        # Three distinct notions of state; none is persisted across restarts.
        self.requested: SourceState | None = None
        self.last_commanded: SourceState | None = None
        self.last_confirmed: SourceState | None = None  # hardware readback only
        self.last_error: dict[str, Any] | None = None
        # Startup performs no hardware command (spec: never switch at startup).

    # ------------------------------------------------------------ select

    def select(self, name: str, request_id: str) -> SwitchResult:
        src = self.config.source(name)
        if src is None:
            raise UnknownSourceError(f"unknown source {name!r}")

        with self._state:
            entry = self._inflight.get(name)
            # Coalesce only if the identical request is the most recent one queued;
            # otherwise a later distinct request would override this caller's intent.
            joined = entry is not None and entry is self._last_enqueued
            if not joined:
                if self._pending >= self.config.server.max_pending_requests:
                    raise BusyError("too many pending switch requests; try again")
                entry = _InFlight(source=name)
                self._inflight[name] = entry
                self._last_enqueued = entry
                self._pending += 1
            self.requested = SourceState(name, src.input, _now())

        assert entry is not None  # noqa: S101
        if joined:
            return self._join(entry, request_id)

        try:
            if not self._hw.acquire(self.config.server.lock_wait_seconds):
                raise BusyError("timed out waiting for the display to be free")
            try:
                entry.result = self._perform(src, request_id)
            finally:
                self._hw.release()
            return entry.result
        except ZapError as e:
            entry.error = e
            self.last_error = {"code": e.code, "message": e.message, "source": name, "at": _now()}
            log.warning(
                "request_id=%s source=%s input=%d result=error code=%s msg=%s",
                request_id,
                name,
                src.input,
                e.code,
                e.message,
            )
            raise
        finally:
            with self._state:
                self._pending -= 1
                if self._inflight.get(name) is entry:
                    del self._inflight[name]
                if self._last_enqueued is entry:
                    self._last_enqueued = None
            entry.done.set()

    def _join(self, entry: _InFlight, request_id: str) -> SwitchResult:
        timeout = self.config.server.lock_wait_seconds + self._max_operation_seconds()
        if not entry.done.wait(timeout):
            raise BusyError("timed out waiting for an identical in-flight request")
        if entry.error is not None:
            raise entry.error
        assert entry.result is not None  # noqa: S101
        log.info(
            "request_id=%s source=%s coalesced_with=%s",
            request_id,
            entry.source,
            entry.result.request_id,
        )
        return replace(
            entry.result,
            request_id=request_id,
            coalesced=True,
            warnings=list(entry.result.warnings),
        )

    def _max_operation_seconds(self) -> float:
        d = self.config.display
        return d.command_timeout_seconds * (2 + d.readback_attempts) + (
            d.readback_delay_seconds * d.readback_attempts
        )

    def _perform(self, src: SourceConfig, request_id: str) -> SwitchResult:
        t0 = time.monotonic()
        self.backend.check_target()
        self.backend.set_input(src.input)
        self.last_commanded = SourceState(src.name, src.input, _now())

        readback = Readback.DISABLED
        current: int | None = None
        warnings: list[str] = []
        if self.config.display.readback:
            for attempt in range(1, self.config.display.readback_attempts + 1):
                self._sleep(self.config.display.readback_delay_seconds)
                try:
                    current = self.backend.get_input()
                except ZapError as e:
                    readback = Readback.UNAVAILABLE
                    current = None
                    warnings.append(f"readback attempt {attempt} failed: {e.code}")
                    continue
                if current == src.input:
                    readback = Readback.CONFIRMED
                    break
                readback = Readback.MISMATCH
            if current is not None:
                self.last_confirmed = SourceState(
                    self.config.source_for_input(current), current, _now()
                )
            if readback is Readback.MISMATCH:
                warnings.append(f"display reports input {current}, expected {src.input}")

        result = SwitchResult(
            requested_source=src.name,
            input_value=src.input,
            command_succeeded=True,
            verified=readback is Readback.CONFIRMED,
            readback=readback,
            current_source=self.config.source_for_input(current),
            current_input=current,
            duration_ms=int((time.monotonic() - t0) * 1000),
            request_id=request_id,
            warnings=warnings,
        )
        log.info(
            "request_id=%s source=%s input=%d result=commanded readback=%s current=%s "
            "duration_ms=%d",
            request_id,
            src.name,
            src.input,
            readback.value,
            current,
            result.duration_ms,
        )
        return result

    # ------------------------------------------------------------ status

    def read_hardware(self, lock_timeout: float = 2.0) -> dict[str, Any]:
        """Live readback. The only source of a `verified` current input."""
        if not self._hw.acquire(lock_timeout):
            return {
                "verified": False,
                "current_input": None,
                "current_source": None,
                "error": BusyError.code,
                "read_at": _now(),
            }
        try:
            value = self.backend.get_input()
        except ZapError as e:
            return {
                "verified": False,
                "current_input": None,
                "current_source": None,
                "error": e.code,
                "message": e.message,
                "read_at": _now(),
            }
        finally:
            self._hw.release()
        name = self.config.source_for_input(value)
        self.last_confirmed = SourceState(name, value, _now())
        return {
            "verified": True,
            "current_input": value,
            "current_source": name,
            "error": None,
            "read_at": self.last_confirmed.at,
        }

    def status(self, live: bool = True) -> dict[str, Any]:
        def st(s: SourceState | None) -> dict[str, Any] | None:
            return asdict(s) if s else None

        return {
            "backend": self.backend.diagnostics(),
            "hardware": self.read_hardware() if live else None,
            "requested": st(self.requested),
            "last_commanded": st(self.last_commanded),
            "last_confirmed": st(self.last_confirmed),
            "last_error": self.last_error,
            "note": "requested/last_commanded are cached intent, not verified hardware state",
        }
