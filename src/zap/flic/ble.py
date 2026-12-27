"""BLE transport for the Flic 2 protocol, using bleak (CoreBluetooth on macOS)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .protocol import (
    COMPANY_ID,
    NOTIFY_UUID,
    SERVICE_UUID,
    WRITE_UUID,
    Failed,
    Output,
    Reassembler,
    Send,
    Session,
    address_from_advertisement,
    fragment,
)

log = logging.getLogger(__name__)


class BluetoothError(Exception):
    pass


@dataclass
class Discovered:
    device: Any  # bleak BLEDevice
    ble_id: str
    name: str | None
    rssi: int | None
    expected_address: bytes | None


def _bleak():
    try:
        import bleak
    except ImportError as e:  # pragma: no cover - depends on installation
        raise BluetoothError("bleak is not installed; install ZAP with the 'flic' extra") from e
    return bleak


async def find_public_button(timeout: float) -> Discovered | None:
    """Scan for a Flic 2 in Public mode (held 6+ seconds)."""
    bleak = _bleak()
    found: asyncio.Future[Discovered] = asyncio.get_running_loop().create_future()

    def on_adv(device: Any, adv: Any) -> None:
        if found.done():
            return
        uuids = [u.lower() for u in (adv.service_uuids or [])]
        name = adv.local_name or device.name
        if SERVICE_UUID not in uuids and not (name and name.startswith("F2") and len(name) == 8):
            return
        expected = address_from_advertisement(name, adv.manufacturer_data.get(COMPANY_ID))
        found.set_result(Discovered(device, device.address, name, adv.rssi, expected))

    scanner = bleak.BleakScanner(detection_callback=on_adv, service_uuids=None)
    await scanner.start()
    try:
        return await asyncio.wait_for(found, timeout)
    except TimeoutError:
        return None
    finally:
        await scanner.stop()


async def find_by_id(ble_id: str, timeout: float) -> Any | None:
    bleak = _bleak()
    return await bleak.BleakScanner.find_device_by_address(ble_id, timeout=timeout)


async def run_link(
    device: Any,
    session: Session,
    first: Send,
    on_output: Callable[[Output], Awaitable[bool | None]],
    stop: asyncio.Event,
    connect_timeout: float = 15.0,
) -> Failed | None:
    """Connect, run one Flic session until disconnect/failure/stop.

    on_output returns True to request a clean end of the session.
    Returns the Failed output if the session failed, else None.
    """
    bleak = _bleak()
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def on_disconnect(_client: Any) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, None)

    client = bleak.BleakClient(device, disconnected_callback=on_disconnect, timeout=connect_timeout)
    t0 = loop.time()
    try:
        await client.connect()
    except Exception as e:  # noqa: BLE001 - bleak raises various backend errors
        raise BluetoothError(f"connection failed: {e}") from None
    log.info(
        "connected in %d ms (mtu %s)", (loop.time() - t0) * 1000, getattr(client, "mtu_size", "?")
    )
    reasm = Reassembler()
    try:
        await client.start_notify(
            NOTIFY_UUID, lambda _c, data: loop.call_soon_threadsafe(queue.put_nowait, bytes(data))
        )
        max_write = max(20, (getattr(client, "mtu_size", 23) or 23) - 3)

        async def send(pkt: Send) -> None:
            log.debug("tx opcode=%d len=%d", pkt.packet[1], len(pkt.packet))
            for part in fragment(pkt.packet, max_write):
                await client.write_gatt_char(WRITE_UUID, part, response=False)

        await send(first)
        while not stop.is_set():
            getter = asyncio.ensure_future(queue.get())
            stopper = asyncio.ensure_future(stop.wait())
            done, _ = await asyncio.wait({getter, stopper}, return_when=asyncio.FIRST_COMPLETED)
            if getter not in done:
                getter.cancel()
                break
            stopper.cancel()
            value = getter.result()
            if value is None:
                log.info("button disconnected")
                return None
            for pkt in reasm.feed(value):
                log.debug("rx conn=%d opcode=%d len=%d", pkt[0] & 0x1F, pkt[1], len(pkt))
                for out in session.receive(pkt):
                    if isinstance(out, Send):
                        await send(out)
                    elif isinstance(out, Failed):
                        return out
                    elif await on_output(out):
                        bye = session.disconnect_packet()
                        if bye:
                            await send(bye)
                        return None
        bye = session.disconnect_packet()
        if bye and client.is_connected:
            await send(bye)
        return None
    finally:
        with contextlib.suppress(Exception):  # best effort
            await client.disconnect()
