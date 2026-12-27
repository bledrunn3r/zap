"""Flic 2 protocol session logic (no I/O).

Implements the subset of the open Flic 2 protocol needed to pair a button and
receive click / double click / hold events:
https://github.com/50ButtonsEach/flic2-documentation/wiki/Flic-2-Protocol-Specification

The Session object consumes reassembled incoming packets and returns a list of
outputs (packets to send, events, results). Fragmentation is handled by
`fragment()` and `Reassembler`. BLE transport lives in `ble.py`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import struct
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum, StrEnum

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey

from .chaskey import Chaskey

SERVICE_UUID = "00420000-8f59-4420-870d-84f3b617e493"
WRITE_UUID = "00420001-8f59-4420-870d-84f3b617e493"
NOTIFY_UUID = "00420002-8f59-4420-870d-84f3b617e493"
COMPANY_ID = 0x030F
# Flic's Ed25519 public key used to verify that a button is genuine (from the spec).
FLIC_ED25519_PUBLIC_KEY = bytes.fromhex(
    "d33f2440dd54b31b2e1dcf40132efa41d8f8a7474168df4008f5a95fb3b0d022"
)
MAX_PACKET = 129
SIGNATURE_LEN = 5

# Opcodes to the button
TO_FULL_VERIFY_REQUEST_1 = 0
TO_FULL_VERIFY_REQUEST_2 = 2
TO_FULL_VERIFY_ABORT_IND = 3
TO_QUICK_VERIFY_REQUEST = 5
TO_DISCONNECT_VERIFIED_LINK_IND = 9
TO_SET_CONNECTION_PARAMETERS_IND = 12
TO_PING_RESPONSE = 14
TO_ACK_BUTTON_EVENTS_IND = 16
TO_GET_BATTERY_LEVEL_REQUEST = 20
TO_INIT_BUTTON_EVENTS_LIGHT_REQUEST = 23

# Opcodes from the button
FROM_FULL_VERIFY_RESPONSE_1 = 0
FROM_FULL_VERIFY_RESPONSE_2 = 1
FROM_NO_LOGICAL_CONNECTION_SLOTS_IND = 2
FROM_FULL_VERIFY_FAIL_RESPONSE = 3
FROM_QUICK_VERIFY_NEGATIVE_RESPONSE = 6
FROM_QUICK_VERIFY_RESPONSE = 8
FROM_DISCONNECTED_VERIFIED_LINK_IND = 9
FROM_INIT_BUTTON_EVENTS_RESPONSE_WITH_BOOT_ID = 10
FROM_INIT_BUTTON_EVENTS_RESPONSE_WITHOUT_BOOT_ID = 11
FROM_BUTTON_EVENT_NOTIFICATION = 12
FROM_PING_REQUEST = 15
FROM_GET_BATTERY_LEVEL_RESPONSE = 20

DIR_FROM_BUTTON = 0
DIR_TO_BUTTON = 1


class State(Enum):
    IDLE = "idle"
    WAIT_FULL_VERIFY1 = "wait_full_verify1"
    WAIT_FULL_VERIFY2 = "wait_full_verify2"
    WAIT_QUICK_VERIFY = "wait_quick_verify"
    ESTABLISHED = "established"
    FAILED = "failed"


class Gesture(StrEnum):
    CLICK = "click"
    DOUBLE_CLICK = "double_click"
    HOLD = "hold"


@dataclass
class Pairing:
    pairing_id: int
    pairing_key: bytes  # 16 bytes, secret
    address: str | None = None  # "AA:BB:CC:DD:EE:FF" (big-endian display)
    ble_id: str | None = None  # platform identifier (CoreBluetooth UUID on macOS)
    button_uuid: str | None = None
    serial: str | None = None
    name: str | None = None
    firmware: int | None = None
    event_count: int = 0
    boot_id: int = 0


# ------------------------------------------------------------------ outputs


@dataclass(frozen=True)
class Send:
    packet: bytes  # complete, unfragmented packet (byte0 + opcode + data [+ signature])


@dataclass(frozen=True)
class Paired:
    pairing: Pairing
    battery_volts: float


@dataclass(frozen=True)
class Ready:
    """Session established (quick or full verify)."""


@dataclass(frozen=True)
class ButtonPressed:
    gesture: Gesture
    was_queued: bool
    age_seconds: float | None  # for queued events, time between event and init response


@dataclass(frozen=True)
class EventCounters:
    event_count: int
    boot_id: int


@dataclass(frozen=True)
class Failed:
    reason: str
    unpaired: bool = False  # the button no longer knows our pairing


@dataclass(frozen=True)
class Battery:
    volts: float


Output = Send | Paired | Ready | ButtonPressed | EventCounters | Failed | Battery


# ------------------------------------------------------------------ framing


def fragment(packet: bytes, max_len: int) -> list[bytes]:
    """Split a packet to fit `max_len` bytes per GATT write (byte #0 copied on each)."""
    if len(packet) <= max_len:
        return [packet]
    if max_len < 2:
        raise ValueError("max_len too small")
    head, body = packet[0] & 0x3F, packet[1:]
    chunk = max_len - 1
    parts = [body[i : i + chunk] for i in range(0, len(body), chunk)]
    out = []
    for i, part in enumerate(parts):
        b0 = head | (0x80 if i < len(parts) - 1 else 0)
        out.append(bytes([b0]) + part)
    return out


class Reassembler:
    """Turns GATT notification values into complete packets."""

    def __init__(self) -> None:
        self._buf: bytearray | None = None
        self._b0 = 0

    def feed(self, value: bytes) -> list[bytes]:
        packets: list[bytes] = []
        data = bytes(value)
        while data:
            b0 = data[0]
            if b0 & 0x80:  # not the last fragment
                if self._buf is None:
                    self._buf = bytearray()
                    self._b0 = b0 & 0x7F
                self._buf += data[1:]
                return packets
            if b0 & 0x40:  # several packets in one GATT value
                if len(data) < 2:
                    return packets
                n = data[1]
                body, data = data[2 : 2 + n], data[2 + n :]
                packets.append(bytes([b0 & 0x3F]) + body)
                continue
            if self._buf is not None:
                packets.append(bytes([self._b0 & 0x3F]) + bytes(self._buf) + data[1:])
                self._buf = None
            else:
                packets.append(data)
            data = b""
        return packets


# ------------------------------------------------------------------ helpers


def address_from_advertisement(local_name: str | None, mfr_data: bytes | None) -> bytes | None:
    """Rebuild the 6-byte little-endian BD address from public-mode advertising.

    Name 'F2' + 2-digit firmware + base64url(24 LSB, big-endian);
    manufacturer data (company 0x030f) = 02 + 24 MSB little-endian + flags.
    Returns address bytes followed by the address type byte (7 bytes), or None.
    """
    if not local_name or len(local_name) != 8 or not local_name.startswith("F2"):
        return None
    if not mfr_data or len(mfr_data) < 5 or mfr_data[0] != 0x02:
        return None
    try:
        lsb_be = base64.urlsafe_b64decode(local_name[4:])
    except (ValueError, TypeError):
        return None
    if len(lsb_be) != 3:
        return None
    return lsb_be[::-1] + mfr_data[1:4] + bytes([mfr_data[4] & 0x01])


def format_address(addr_le: bytes) -> str:
    return ":".join(f"{b:02X}" for b in addr_le[::-1])


def decode_event(event_encoded: int) -> Gesture | None:
    """Single click / double click / hold use case of the spec."""
    typ = event_encoded & 0x03
    was_hold = single = double = next_up_double = False
    if event_encoded & 0x08:
        typ = 0
        was_hold = (event_encoded & 4) != 0
        single = (event_encoded & 2) != 0 and (event_encoded & 1) == 0
        double = (event_encoded & 2) != 0 and (event_encoded & 1) != 0
    elif event_encoded == 7:
        next_up_double = True
    if (typ == 0 and not was_hold and single) or typ == 2:
        return Gesture.CLICK
    if typ == 0 and double:
        return Gesture.DOUBLE_CLICK
    if typ == 3 and not next_up_double:
        return Gesture.HOLD
    return None


def needs_ack(event_encoded: int) -> bool:
    typ = event_encoded & 0x03
    single = double = False
    if event_encoded & 0x08:
        typ = 0
        single = (event_encoded & 2) != 0 and (event_encoded & 1) == 0
        double = (event_encoded & 2) != 0 and (event_encoded & 1) != 0
    return (typ == 0 and (single or double)) or typ == 2


# ------------------------------------------------------------------ session


@dataclass
class SessionOptions:
    auto_disconnect_time: int = 511  # 511 = never auto-disconnect (lowest click latency)
    max_queued_packets: int = 31  # 31 = no limit on count
    max_queued_age_seconds: int = 10  # drop events older than this when (re)connecting
    set_connection_parameters: bool = True


@dataclass
class Session:
    options: SessionOptions = field(default_factory=SessionOptions)
    expected_address: bytes | None = None  # 7 bytes (address LE + type) from advertising
    rng: Callable[[int], bytes] = os.urandom

    state: State = State.IDLE
    conn_id: int = 0
    pairing: Pairing | None = None
    _tmp_id: int = 0
    _chaskey: Chaskey | None = None
    _tx_counter: int = 0
    _rx_counter: int = 0
    _full_hmac_key: bytes = b""
    _client_random: bytes = b""
    _init_timestamp: int | None = None
    _queue_done: bool = False
    _address: bytes = b""
    _resp1_flags: int = 0

    # ---------------------------------------------------- start

    def start_full_verify(self) -> Send:
        self._reset()
        self._tmp_id = struct.unpack("<I", self.rng(4))[0]
        self.state = State.WAIT_FULL_VERIFY1
        return Send(bytes([0, TO_FULL_VERIFY_REQUEST_1]) + struct.pack("<I", self._tmp_id))

    def start_quick_verify(self, pairing: Pairing) -> Send:
        self._reset()
        self.pairing = pairing
        self._client_random = self.rng(7)
        self._tmp_id = struct.unpack("<I", self.rng(4))[0]
        self.state = State.WAIT_QUICK_VERIFY
        body = struct.pack(
            "<B7sBII",
            TO_QUICK_VERIFY_REQUEST,
            self._client_random,
            0,
            self._tmp_id,
            pairing.pairing_id,
        )
        return Send(bytes([0]) + body)

    def disconnect_packet(self) -> Send | None:
        if self.state is not State.ESTABLISHED:
            return None
        return self._signed(bytes([TO_DISCONNECT_VERIFIED_LINK_IND]))

    def battery_request(self) -> Send | None:
        if self.state is not State.ESTABLISHED:
            return None
        return self._signed(bytes([TO_GET_BATTERY_LEVEL_REQUEST]))

    def _reset(self) -> None:
        self.state = State.IDLE
        self.conn_id = 0
        self._chaskey = None
        self._tx_counter = 0
        self._rx_counter = 0
        self._init_timestamp = None
        self._queue_done = False

    def _fail(self, reason: str, unpaired: bool = False) -> list[Output]:
        self.state = State.FAILED
        return [Failed(reason, unpaired)]

    # ---------------------------------------------------- signing

    def _signed(self, payload: bytes) -> Send:
        assert self._chaskey is not None  # noqa: S101
        sig = self._chaskey.packet_signature(DIR_TO_BUTTON, self._tx_counter, payload)
        self._tx_counter += 1
        return Send(bytes([self.conn_id]) + payload + sig)

    def _verify(self, payload_with_sig: bytes) -> bytes | None:
        if self._chaskey is None or len(payload_with_sig) < 1 + SIGNATURE_LEN:
            return None
        payload, sig = payload_with_sig[:-SIGNATURE_LEN], payload_with_sig[-SIGNATURE_LEN:]
        expected = self._chaskey.packet_signature(DIR_FROM_BUTTON, self._rx_counter, payload)
        if not hmac.compare_digest(expected, sig):
            return None
        self._rx_counter += 1
        return payload

    # ---------------------------------------------------- receive

    def receive(self, packet: bytes) -> list[Output]:
        if len(packet) < 2:
            return []
        b0 = packet[0]
        conn_id, newly = b0 & 0x1F, bool(b0 & 0x20)
        body = packet[1:]
        opcode = body[0]

        if self.state is State.WAIT_FULL_VERIFY1:
            return self._on_wait_full_verify1(conn_id, newly, opcode, body)
        if self.state is State.WAIT_QUICK_VERIFY:
            return self._on_wait_quick_verify(conn_id, newly, opcode, body)
        if conn_id != self.conn_id or conn_id == 0:
            return []  # other session or connection-less packet
        if self.state is State.WAIT_FULL_VERIFY2:
            return self._on_wait_full_verify2(opcode, body)
        if self.state is State.ESTABLISHED:
            payload = self._verify(body)
            if payload is None:
                return self._fail("invalid packet signature")
            return self._on_established(payload)
        return []

    def _no_slots(self, conn_id: int, opcode: int, body: bytes) -> bool:
        if conn_id != 0 or opcode != FROM_NO_LOGICAL_CONNECTION_SLOTS_IND:
            return False
        ids = [struct.unpack_from("<I", body, 1 + 4 * i)[0] for i in range((len(body) - 1) // 4)]
        return self._tmp_id in ids

    def _on_wait_full_verify1(self, conn_id: int, newly: bool, opcode: int, body: bytes):
        if self._no_slots(conn_id, opcode, body):
            return self._fail("button has no free connection slot")
        if opcode != FROM_FULL_VERIFY_RESPONSE_1 or not newly or len(body) < 117:
            return []
        (tmp_id,) = struct.unpack_from("<I", body, 1)
        if tmp_id != self._tmp_id:
            return []
        signature = bytearray(body[5:69])
        address = body[69:75]
        address_type = body[75]
        button_pub = body[76:108]
        button_random = body[108:116]
        self._resp1_flags = body[116]
        if self.expected_address is not None and (
            self.expected_address[:6] != address or self.expected_address[6] != address_type & 1
        ):
            self.state = State.FAILED
            return [Failed("button address does not match the advertised address")]
        message = address + bytes([address_type]) + button_pub
        pub = Ed25519PublicKey.from_public_bytes(FLIC_ED25519_PUBLIC_KEY)
        sig_bits = None
        for bits in range(4):
            signature[32] = (signature[32] & 0xFC) | bits
            try:
                pub.verify(bytes(signature), message)
            except InvalidSignature:
                continue
            sig_bits = bits
            break
        if sig_bits is None:
            self.state = State.FAILED
            return [Failed("button failed the genuineness check (Ed25519)")]

        self.conn_id = conn_id
        secret = X25519PrivateKey.from_private_bytes(self.rng(32))
        client_pub = secret.public_key().public_bytes_raw()
        shared = secret.exchange(X25519PublicKey.from_public_bytes(button_pub))
        self._client_random = self.rng(8)
        full_verify_secret = hashlib.sha256(
            shared + bytes([sig_bits]) + button_random + self._client_random + b"\x00"
        ).digest()
        self._full_hmac_key = full_verify_secret
        verifier = self._hmac(b"AT")[:16]
        self._chaskey = Chaskey(self._hmac(b"SK")[:16])
        self._address = address
        self.state = State.WAIT_FULL_VERIFY2
        req = struct.pack(
            "<B32s8sB16s", TO_FULL_VERIFY_REQUEST_2, client_pub, self._client_random, 0, verifier
        )
        return [Send(bytes([self.conn_id]) + req)]

    def _hmac(self, msg: bytes) -> bytes:
        return hmac.new(self._full_hmac_key, msg, hashlib.sha256).digest()

    def _on_wait_full_verify2(self, opcode: int, body: bytes) -> list[Output]:
        if opcode == FROM_FULL_VERIFY_FAIL_RESPONSE and len(body) >= 2:
            reason = {0: "invalid verifier", 1: "button left public mode (hold it 6 s and retry)"}
            public = (self._resp1_flags >> 1) & 1
            return self._fail(
                f"pairing refused: {reason.get(body[1], body[1])} "
                f"[button reported public mode={public} in its first response]"
            )
        if opcode != FROM_FULL_VERIFY_RESPONSE_2:
            return []
        payload = self._verify(body)
        if payload is None or len(payload) < 59:
            return self._fail("invalid signature on pairing response")
        flags = payload[1]
        if not flags & 0x01:
            return self._fail("button rejected app credentials")
        button_uuid = payload[2:18].hex()
        name_len = min(payload[18], 23)
        name = payload[19 : 19 + name_len].decode("utf-8", "replace")
        firmware, battery = struct.unpack_from("<IH", payload, 42)
        serial = payload[48:59].split(b"\x00")[0].decode("ascii", "replace")
        pk = self._hmac(b"PK")
        pairing = Pairing(
            pairing_id=struct.unpack("<I", pk[:4])[0],
            pairing_key=pk[4:20],
            address=format_address(self._address),
            button_uuid=button_uuid,
            serial=serial,
            name=name or None,
            firmware=firmware,
        )
        self.pairing = pairing
        self.state = State.ESTABLISHED
        out: list[Output] = [Paired(pairing, round(battery * 3.6 / 1024.0, 2)), Ready()]
        out.append(self._init_events())
        return out

    def _on_wait_quick_verify(self, conn_id: int, newly: bool, opcode: int, body: bytes):
        if self._no_slots(conn_id, opcode, body):
            return self._fail("button has no free connection slot; retry later")
        if conn_id == 0 and opcode == FROM_QUICK_VERIFY_NEGATIVE_RESPONSE and len(body) >= 5:
            if struct.unpack_from("<I", body, 1)[0] == self._tmp_id:
                return self._fail(
                    "button does not know this pairing (reset or paired elsewhere); "
                    "run `zap flic pair` again",
                    unpaired=True,
                )
            return []
        if opcode != FROM_QUICK_VERIFY_RESPONSE or not newly or len(body) < 14 + SIGNATURE_LEN:
            return []
        button_random = body[1:9]
        (tmp_id,) = struct.unpack_from("<I", body, 9)
        if tmp_id != self._tmp_id:
            return []
        assert self.pairing is not None  # noqa: S101
        session_key = Chaskey(self.pairing.pairing_key).mac(
            self._client_random + b"\x00" + button_random
        )
        self._chaskey = Chaskey(session_key)
        self.conn_id = conn_id
        if self._verify(body) is None:
            return self._fail("invalid signature on quick verify response")
        self.state = State.ESTABLISHED
        return [Ready(), self._init_events()]

    def _init_events(self) -> Send:
        p = self.pairing
        assert p is not None  # noqa: S101
        o = self.options
        bits = (
            (o.auto_disconnect_time & 0x1FF)
            | ((o.max_queued_packets & 0x1F) << 9)
            | ((o.max_queued_age_seconds & 0xFFFFF) << 14)
        )
        return self._signed(
            struct.pack(
                "<BIIQ", TO_INIT_BUTTON_EVENTS_LIGHT_REQUEST, p.event_count, p.boot_id, bits
            )
        )

    def _connection_parameters(self) -> list[Output]:
        if self._queue_done or not self.options.set_connection_parameters:
            self._queue_done = True
            return []
        self._queue_done = True
        # Spec recommendation: interval 100-112.5 ms, slave latency 17, timeout 8 s.
        return [
            self._signed(struct.pack("<BHHHH", TO_SET_CONNECTION_PARAMETERS_IND, 80, 90, 17, 800))
        ]

    def _on_established(self, payload: bytes) -> list[Output]:
        opcode = payload[0]
        p = self.pairing
        assert p is not None  # noqa: S101
        if opcode == FROM_PING_REQUEST:
            return [self._signed(bytes([TO_PING_RESPONSE]))]
        if opcode == FROM_DISCONNECTED_VERIFIED_LINK_IND:
            reason = payload[1] if len(payload) > 1 else -1
            return self._fail(f"button closed the session (reason {reason})")
        if opcode in (
            FROM_INIT_BUTTON_EVENTS_RESPONSE_WITH_BOOT_ID,
            FROM_INIT_BUTTON_EVENTS_RESPONSE_WITHOUT_BOOT_ID,
        ):
            if len(payload) < 11:
                return []
            word = int.from_bytes(payload[1:7], "little")
            has_queued = bool(word & 1)
            self._init_timestamp = word >> 1
            p.event_count = struct.unpack_from("<I", payload, 7)[0]
            if opcode == FROM_INIT_BUTTON_EVENTS_RESPONSE_WITH_BOOT_ID and len(payload) >= 15:
                p.boot_id = struct.unpack_from("<I", payload, 11)[0]
            out: list[Output] = [EventCounters(p.event_count, p.boot_id)]
            if not has_queued:
                out += self._connection_parameters()
            return out
        if opcode == FROM_BUTTON_EVENT_NOTIFICATION:
            if len(payload) < 5:
                return []
            event_count = struct.unpack_from("<I", payload, 1)[0]
            out = []
            ack = False
            last_queued = False
            for off in range(5, len(payload) - 6, 7):
                item = int.from_bytes(payload[off : off + 7], "little")
                timestamp = item & ((1 << 48) - 1)
                encoded = (item >> 48) & 0x0F
                was_queued = bool(item >> 52 & 1)
                last_queued = last_queued or bool(item >> 53 & 1)
                gesture = decode_event(encoded)
                ack = ack or needs_ack(encoded)
                if gesture is not None:
                    age = None
                    if was_queued and self._init_timestamp is not None:
                        age = max(0.0, (self._init_timestamp - timestamp) / 32768.0)
                    out.append(ButtonPressed(gesture, was_queued, age))
            p.event_count = event_count
            out.append(EventCounters(p.event_count, p.boot_id))
            if ack:
                out.append(self._signed(struct.pack("<BI", TO_ACK_BUTTON_EVENTS_IND, event_count)))
            if last_queued:
                out += self._connection_parameters()
            return out
        if opcode == FROM_GET_BATTERY_LEVEL_RESPONSE and len(payload) >= 3:
            (level,) = struct.unpack_from("<H", payload, 1)
            return [Battery(round(level * 3.6 / 1024.0, 2))]
        return []
