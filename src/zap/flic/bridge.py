"""`zap flic pair` and `zap flic run`: Flic 2 over Bluetooth -> ZAP REST service."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from collections.abc import Callable
from typing import Any

from ..config import Config
from .ble import BluetoothError, find_by_id, find_public_button, run_link
from .protocol import (
    Battery,
    ButtonPressed,
    EventCounters,
    Gesture,
    Output,
    Paired,
    Pairing,
    Ready,
    Session,
    SessionOptions,
)
from .store import load_pairing, save_pairing

log = logging.getLogger("zap.flic")

SelectFn = Callable[[str], dict[str, Any]]


def gesture_source(config: Config, gesture: Gesture) -> str | None:
    return getattr(config.flic, gesture.value)


def session_options(config: Config) -> SessionOptions:
    return SessionOptions(max_queued_age_seconds=config.flic.max_queued_age_seconds)


# ------------------------------------------------------------------ pair


async def pair(config: Config, timeout: float, echo: Callable[[str], None] = print) -> Pairing:
    echo("Hold the Flic button for 6+ seconds until it enters pairing mode, then release.")
    echo(f"Scanning for {timeout:.0f}s...")
    found = await find_public_button(timeout)
    if found is None:
        raise BluetoothError(
            "no Flic in pairing mode found. Is it still connected to a phone/app? "
            "Remove it there first, then hold it 6+ s and retry."
        )
    echo(f"Found {found.name or 'Flic 2'} (rssi {found.rssi}); verifying and pairing...")
    session = Session(options=session_options(config), expected_address=found.expected_address)
    result: dict[str, Pairing] = {}

    async def on_output(out: Output) -> bool | None:
        if isinstance(out, Paired):
            out.pairing.ble_id = found.ble_id
            result["pairing"] = out.pairing
            echo(
                f"Paired: serial {out.pairing.serial}, firmware {out.pairing.firmware}, "
                f"battery {out.battery_volts} V"
            )
            return True
        return None

    failed = await run_link(
        found.device, session, session.start_full_verify(), on_output, asyncio.Event()
    )
    if failed is not None:
        raise BluetoothError(failed.reason)
    if "pairing" not in result:
        raise BluetoothError("the button disconnected before pairing completed")
    save_pairing(config.flic.pairing_file, result["pairing"])
    echo(f"Pairing saved to {config.flic.pairing_file} (secret, chmod 600).")
    return result["pairing"]


# ------------------------------------------------------------------ run


class Bridge:
    def __init__(self, config: Config, select: SelectFn) -> None:
        self.config = config
        self.select = select
        self.queue: asyncio.Queue[tuple[str, Gesture]] = asyncio.Queue(maxsize=8)
        self.stop = asyncio.Event()

    async def worker(self) -> None:
        """Send selections to ZAP one at a time, in press order."""
        while True:
            source, gesture = await self.queue.get()
            try:
                result = await asyncio.to_thread(self.select, source)
                log.info(
                    "gesture=%s source=%s verified=%s readback=%s duration_ms=%s",
                    gesture.value,
                    source,
                    result.get("verified"),
                    result.get("readback"),
                    result.get("duration_ms"),
                )
            except Exception as e:  # noqa: BLE001 - report and keep serving
                log.error("gesture=%s source=%s failed: %s", gesture.value, source, e)
            finally:
                self.queue.task_done()

    def handle_press(self, out: ButtonPressed) -> None:
        source = gesture_source(self.config, out.gesture)
        if source is None:
            log.info("gesture=%s ignored (not mapped)", out.gesture.value)
            return
        max_age = self.config.flic.max_queued_age_seconds
        if out.was_queued and out.age_seconds is not None and out.age_seconds > max_age:
            log.info("gesture=%s ignored: queued %.1fs ago", out.gesture.value, out.age_seconds)
            return
        try:
            self.queue.put_nowait((source, out.gesture))
        except asyncio.QueueFull:
            log.warning("gesture=%s dropped: too many pending presses", out.gesture.value)

    async def run(self) -> int:
        pairing = load_pairing(self.config.flic.pairing_file)
        if pairing is None or not pairing.ble_id:
            log.error(
                "no Flic pairing found at %s; run `zap flic pair`", self.config.flic.pairing_file
            )
            return 78
        log.info("flic bridge starting for button %s", pairing.serial or pairing.button_uuid)
        worker = asyncio.create_task(self.worker())
        backoff = 1.0
        try:
            while not self.stop.is_set():
                try:
                    device = await find_by_id(pairing.ble_id, timeout=30.0)
                except BluetoothError as e:
                    log.error("%s", e)
                    return 1
                except Exception as e:  # noqa: BLE001 - e.g. Bluetooth off / not authorized
                    log.warning("scan failed: %s", e)
                    await self._sleep(10)
                    continue
                if device is None:
                    continue  # not advertising (asleep, out of range, or connected elsewhere)
                session = Session(options=session_options(self.config))

                async def on_output(out: Output, session: Session = session) -> bool | None:
                    if isinstance(out, Ready):
                        log.info("button connected and verified")
                    elif isinstance(out, ButtonPressed):
                        self.handle_press(out)
                    elif isinstance(out, EventCounters):
                        save_pairing(self.config.flic.pairing_file, session.pairing or pairing)
                    elif isinstance(out, Battery):
                        log.info("battery %.2f V", out.volts)
                    return None

                try:
                    failed = await run_link(
                        device, session, session.start_quick_verify(pairing), on_output, self.stop
                    )
                except BluetoothError as e:
                    log.warning("%s; retrying in %.0fs", e, backoff)
                    await self._sleep(backoff)
                    backoff = min(backoff * 2, 30.0)
                    continue
                backoff = 1.0
                if failed is not None:
                    log.error("flic session failed: %s", failed.reason)
                    await self._sleep(60 if failed.unpaired else 5)
        finally:
            worker.cancel()
        return 0

    async def _sleep(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.stop.wait(), seconds)


def run_bridge(config: Config, select: SelectFn) -> int:
    async def main() -> int:
        bridge = Bridge(config, select)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, bridge.stop.set)
        return await bridge.run()

    return asyncio.run(main())
