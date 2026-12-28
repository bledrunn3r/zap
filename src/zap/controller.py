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
from .config import Config, PbpConfig, SourceConfig
from .display_mode import DisplayModes
from .errors import (
    BusyError,
    PbpNotConfiguredError,
    UnknownActionError,
    UnknownSourceError,
    ZapError,
)
from .models import DisplayInfo, Readback, SourceState, SwitchResult

log = logging.getLogger(__name__)


PBP_POLL_SECONDS = 0.2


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
        display_modes: DisplayModes | None = None,
    ) -> None:
        self.config = config
        self.backend = backend
        self._sleep = sleep
        if display_modes is None and config.pbp is not None:
            display_modes = DisplayModes(config.pbp.helper_path)
        self.display_modes = display_modes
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
        self.last_pbp: dict[str, Any] | None = None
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
        display = self.backend.check_target()
        warnings: list[str] = self._leave_pbp_if_active(display)
        self.backend.set_input(src.input)
        self.last_commanded = SourceState(src.name, src.input, _now())

        readback = Readback.DISABLED
        current: int | None = None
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
        for w in warnings:
            log.warning("request_id=%s warning: %s", request_id, w)
        return result

    # ------------------------------------------------------------ PBP

    def _leave_pbp_if_active(self, display: DisplayInfo) -> list[str]:
        """Selecting a single source while PBP is on turns PBP off first."""
        if self.config.pbp is None:
            return []
        try:
            value = self.backend.get_pbp()
        except ZapError as e:
            return [f"PBP state unreadable ({e.code}); not changed"]
        if value == 0:
            return self._restore_stale_resolution(display)
        self.backend.set_pbp(0)
        warnings = ["PBP was on: turned off before switching"]
        # The monitor reconfigures after leaving PBP; a DDC command sent right
        # away is applied but cannot be read back (observed on the U4919DW).
        self._sleep(self.config.pbp.settle_seconds)
        self._apply_resolution(display, on=False, warnings=warnings)
        self.last_pbp = {"value": 0, "commanded": True, "at": _now()}
        return warnings

    def mac_mode(self) -> str | None:
        """Current Mac display mode of the monitor (read-only, no DDC)."""
        if self.display_modes is None:
            return None
        try:
            return self.display_modes.current(self.backend.check_target())
        except ZapError:
            return None

    def _restore_stale_resolution(self, display: DisplayInfo) -> list[str]:
        """PBP is off but the Mac still uses the PBP resolution (PBP left via the
        OSD, or by the monitor itself): restore the full-width mode."""
        cfg = self.config.pbp
        if not (cfg and cfg.mac_resolution and cfg.mac_resolution_off and self.display_modes):
            return []
        try:
            current = self.display_modes.current(display)
        except ZapError:
            return []
        if current.split("@")[0] != cfg.mac_resolution:
            return []
        warnings = [f"PBP is off but the Mac was at {current}: restoring"]
        self._apply_resolution(display, on=False, warnings=warnings)
        return warnings

    def _apply_resolution(self, display: DisplayInfo, on: bool, warnings: list[str]) -> str | None:
        cfg = self.config.pbp
        assert cfg is not None  # noqa: S101
        wanted = cfg.mac_resolution if on else cfg.mac_resolution_off
        if not wanted or self.display_modes is None:
            return None
        try:
            data = self.display_modes.set(display, wanted, cfg.refresh_hz)
        except ZapError as e:
            warnings.append(f"Mac resolution {wanted} not applied: {e.message}")
            return None
        c = data["current"]
        return f"{c['width']}x{c['height']}@{c['refresh_hz']}"

    def pbp(self, action: str, request_id: str) -> dict[str, Any]:
        cfg = self.config.pbp
        if cfg is None:
            raise PbpNotConfiguredError("PBP is not configured (add a [pbp] section)")
        if action not in ("on", "off", "toggle"):
            raise UnknownActionError(f"unknown PBP action {action!r} (on, off, toggle)")
        if not self._hw.acquire(self.config.server.lock_wait_seconds):
            raise BusyError("timed out waiting for the display to be free")
        try:
            return self._perform_pbp(cfg, action, request_id)
        except ZapError as e:
            self.last_error = {"code": e.code, "message": e.message, "pbp": action, "at": _now()}
            log.warning(
                "request_id=%s pbp=%s result=error code=%s msg=%s",
                request_id,
                action,
                e.code,
                e.message,
            )
            raise
        finally:
            self._hw.release()

    def _perform_pbp(self, cfg: PbpConfig, action: str, request_id: str) -> dict[str, Any]:
        t0 = time.monotonic()
        display = self.backend.check_target()
        warnings: list[str] = []
        try:
            before: int | None = self.backend.get_pbp()
        except ZapError as e:
            if action == "toggle":
                raise  # never toggle blindly
            before = None
            warnings.append(f"PBP state unreadable before command ({e.code})")
        turn_on = action == "on" or (action == "toggle" and before == 0)
        main, secondary = self.config.sources[cfg.main], self.config.sources[cfg.secondary]
        if turn_on:
            try:
                current_input: int | None = self.backend.get_input()
            except ZapError:
                current_input = None
            if current_input != main.input:
                self.backend.set_input(main.input)
                self.last_commanded = SourceState(main.name, main.input, _now())
            self.backend.set_pbp_input(secondary.input)
            target = cfg.mode
        else:
            target = 0
        self.backend.set_pbp(target)
        t_sent = time.monotonic()

        # Change the Mac resolution right away, while the monitor reconfigures
        # (it needs ~1.5-1.9 s before reporting the new PBP value). If the
        # monitor then reports that PBP did not change, the resolution is reverted.
        mac_mode = self._apply_resolution(display, on=turn_on, warnings=warnings)
        t_resolution = time.monotonic()

        # Poll the readback right away instead of waiting a fixed delay;
        # settle_seconds is the maximum time spent waiting for confirmation.
        after: int | None = None
        readback = Readback.UNAVAILABLE
        attempts = 1 + int(cfg.settle_seconds / PBP_POLL_SECONDS)
        for attempt in range(attempts):
            if attempt:
                self._sleep(PBP_POLL_SECONDS)
            try:
                after = self.backend.get_pbp()
            except ZapError as e:
                after, readback = None, Readback.UNAVAILABLE
                last_read_error = e.code
                continue
            readback = Readback.CONFIRMED if after == target else Readback.MISMATCH
            if readback is Readback.CONFIRMED:
                break
        if readback is Readback.UNAVAILABLE:
            warnings.append(f"PBP readback failed ({last_read_error})")
        t_checked = time.monotonic()
        if readback is Readback.MISMATCH:
            warnings.append(f"display reports PBP {after}, expected {target}")
            if turn_on and mac_mode is not None:
                # The monitor refused PBP: give the Mac its full-width mode back.
                warnings.append("Mac resolution reverted because PBP did not turn on")
                mac_mode = self._apply_resolution(display, on=False, warnings=warnings)

        t_end = time.monotonic()
        timings = {
            "command_ms": int((t_sent - t0) * 1000),
            "resolution_ms": int((t_resolution - t_sent) * 1000),
            "readback_ms": int((t_checked - t_resolution) * 1000),
        }
        self.last_pbp = {"value": after, "commanded": True, "at": _now()}
        result = {
            "requested": "on" if turn_on else "off",
            "action": action,
            "pbp_value": target,
            "command_succeeded": True,
            "verified": readback is Readback.CONFIRMED,
            "readback": readback.value,
            "current_pbp": after,
            "main": main.name if turn_on else None,
            "secondary": secondary.name if turn_on else None,
            "mac_mode": mac_mode,
            "duration_ms": int((t_end - t0) * 1000),
            "timings": timings,
            "request_id": request_id,
            "warnings": warnings,
        }
        log.info(
            "request_id=%s pbp=%s target=%d readback=%s mac_mode=%s duration_ms=%d "
            "command_ms=%d resolution_ms=%d readback_ms=%d",
            request_id,
            action,
            target,
            readback.value,
            mac_mode,
            result["duration_ms"],
            timings["command_ms"],
            timings["resolution_ms"],
            timings["readback_ms"],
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
        pbp_value: int | None = None
        try:
            value = self.backend.get_input()
            if self.config.pbp is not None:
                try:
                    pbp_value = self.backend.get_pbp()
                except ZapError:
                    pbp_value = None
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
            "pbp": pbp_value,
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
            "last_pbp": self.last_pbp,
            "note": "requested/last_commanded are cached intent, not verified hardware state",
        }
