from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import struct

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey

from zap.config import parse_config
from zap.errors import ConfigError
from zap.flic import protocol as P
from zap.flic.bridge import Bridge
from zap.flic.chaskey import Chaskey
from zap.flic.store import load_pairing, save_pairing

from .conftest import BASE, make_config

# Vectors produced by the official flic2lib-c-module (chaskey_with_dir_and_packet_counter
# and chaskey_16_bytes), used only as an external oracle.
SIG_VECTORS = [
    (
        "4420823cfde6f1c26b30f90ec7dd01e4",
        0,
        440467799190,
        "7534a20f0b0d04c36ed80e71e0fd77b07670eb940bd5335f973daad8619b91ffc911f57cced458bbbf2ce0"
        "3753c9bdfa0ff0169dc9575674066676cfb0b4eb8902c44269da",
        "c6132ef114",
    ),
    (
        "d3f8b6d4b100a9ea0e755a5c2e821024",
        0,
        847448608282,
        "08e7078f7f89385eb09423555182568b96e8a4fef23a",
        "b0381b97ef",
    ),
    ("000102030405060708090a0b0c0d0e0f", 1, 0, "0a0b0c", "d0b9831c6f"),
]
MAC16_VECTORS = [
    (
        "bb8be25def263e326ebc5bd1e3977e93",
        "0162026dda7ba58c9f2bb9f05e58d5bd",
        "80dd938d0b611401f837eaf61fd3b021",
    ),
    (
        "000102030405060708090a0b0c0d0e0f",
        "00112233445566778899aabbccddeeff",
        "cca152d0a0a2cc3980c9cc16deffaa9b",
    ),
]


@pytest.mark.parametrize("key, direction, counter, data, expected", SIG_VECTORS)
def test_chaskey_packet_signature(key, direction, counter, data, expected):
    sig = Chaskey(bytes.fromhex(key)).packet_signature(direction, counter, bytes.fromhex(data))
    assert sig.hex() == expected


@pytest.mark.parametrize("key, msg, expected", MAC16_VECTORS)
def test_chaskey_16_bytes(key, msg, expected):
    assert Chaskey(bytes.fromhex(key)).mac(bytes.fromhex(msg)).hex() == expected


# ------------------------------------------------------------------ fake button


class FakeButton:
    """Button side of the protocol, written from the spec, for tests."""

    def __init__(self, ed_priv: Ed25519PrivateKey | None = None, conn_id: int = 3) -> None:
        self.ed_priv = ed_priv
        self.conn_id = conn_id
        self.pairings: dict[int, bytes] = {}
        self.address = bytes.fromhex("064276aabbcc")  # LE of CC:BB:AA:76:42:06
        self.address_type = 1
        self.key: Chaskey | None = None
        self.tx = 0
        self.rx = 0
        self.received: list[bytes] = []
        self.event_count = 0

    def signed(self, payload: bytes, newly: bool = False) -> bytes:
        sig = self.key.packet_signature(P.DIR_FROM_BUTTON, self.tx, payload)
        self.tx += 1
        return bytes([self.conn_id | (0x20 if newly else 0)]) + payload + sig

    def verify_in(self, packet: bytes) -> bytes:
        payload, sig = packet[1:-5], packet[-5:]
        assert packet[0] & 0x1F == self.conn_id
        assert self.key.packet_signature(P.DIR_TO_BUTTON, self.rx, payload) == sig
        self.rx += 1
        self.received.append(payload)
        return payload

    # quick verify
    def quick_verify(self, request: bytes) -> bytes:
        assert request[0] == 0 and request[1] == P.TO_QUICK_VERIFY_REQUEST
        rand7, _rfu, tmp_id, pairing_id = struct.unpack_from("<7sBII", request, 2)
        if pairing_id not in self.pairings:
            return bytes([0, P.FROM_QUICK_VERIFY_NEGATIVE_RESPONSE]) + struct.pack("<I", tmp_id)
        brand = os.urandom(8)
        self.key = Chaskey(Chaskey(self.pairings[pairing_id]).mac(rand7 + b"\x00" + brand))
        self.tx = self.rx = 0
        return self.signed(
            struct.pack("<B8sIB", P.FROM_QUICK_VERIFY_RESPONSE, brand, tmp_id, 0), newly=True
        )

    # full verify
    def full_verify_1(self, request: bytes) -> bytes:
        (tmp_id,) = struct.unpack_from("<I", request, 2)
        self.x_priv = X25519PrivateKey.generate()
        x_pub = self.x_priv.public_key().public_bytes_raw()
        sig = bytearray(self.ed_priv.sign(self.address + bytes([self.address_type]) + x_pub))
        self.sig_bits = sig[32] & 0x03
        sig[32] &= 0xFC
        self.brand = os.urandom(8)
        body = struct.pack(
            "<BI64s6sB32s8sB",
            P.FROM_FULL_VERIFY_RESPONSE_1,
            tmp_id,
            bytes(sig),
            self.address,
            self.address_type,
            x_pub,
            self.brand,
            0b010,
        )
        return bytes([self.conn_id | 0x20]) + body

    def full_verify_2(self, request: bytes) -> bytes:
        assert request[0] == self.conn_id and request[1] == P.TO_FULL_VERIFY_REQUEST_2
        client_pub, crand, _rfu, verifier = struct.unpack_from("<32s8sB16s", request, 2)
        shared = self.x_priv.exchange(X25519PublicKey.from_public_bytes(client_pub))
        secret = hashlib.sha256(shared + bytes([self.sig_bits]) + self.brand + crand + b"\x00")
        h = lambda m: hmac.new(secret.digest(), m, hashlib.sha256).digest()  # noqa: E731
        if h(b"AT")[:16] != verifier:
            return bytes([self.conn_id, P.FROM_FULL_VERIFY_FAIL_RESPONSE, 0])
        self.key = Chaskey(h(b"SK")[:16])
        self.tx = self.rx = 0
        pk = h(b"PK")
        self.pairings[struct.unpack("<I", pk[:4])[0]] = pk[4:20]
        name = b"Desk".ljust(23, b"\x00")
        body = struct.pack(
            "<BB16sB23sIH11s",
            P.FROM_FULL_VERIFY_RESPONSE_2,
            0b11,
            bytes(range(16)),
            4,
            name,
            12,
            850,
            b"AB12-C34567",
        )
        return self.signed(body)

    def init_response(self, queued: bool = False, timestamp: int = 32768 * 100) -> bytes:
        word = (timestamp << 1) | int(queued)
        return self.signed(
            bytes([P.FROM_INIT_BUTTON_EVENTS_RESPONSE_WITH_BOOT_ID])
            + word.to_bytes(6, "little")
            + struct.pack("<II", 0, 0xB007)
        )

    def events(self, *items: tuple[int, int, bool, bool]) -> bytes:
        """items: (timestamp, encoded, was_queued, was_queued_last)."""
        self.event_count += 4
        data = bytes([P.FROM_BUTTON_EVENT_NOTIFICATION]) + struct.pack("<I", self.event_count)
        for ts, enc, q, ql in items:
            v = ts | (enc << 48) | (int(q) << 52) | (int(ql) << 53)
            data += v.to_bytes(7, "little")
        return self.signed(data)


def sends(outs):
    return [o.packet for o in outs if isinstance(o, P.Send)]


def established_quick_session(**opts):
    button = FakeButton()
    pairing = P.Pairing(pairing_id=0x1234, pairing_key=os.urandom(16))
    button.pairings[pairing.pairing_id] = pairing.pairing_key
    s = P.Session(options=P.SessionOptions(**opts))
    outs = s.receive(button.quick_verify(s.start_quick_verify(pairing).packet))
    assert any(isinstance(o, P.Ready) for o in outs)
    (init,) = sends(outs)
    payload = button.verify_in(init)
    assert payload[0] == P.TO_INIT_BUTTON_EVENTS_LIGHT_REQUEST
    return s, button, pairing, payload


# ------------------------------------------------------------------ tests


def test_quick_verify_and_init_request_fields():
    s, button, pairing, init = established_quick_session(max_queued_age_seconds=10)
    assert s.state is P.State.ESTABLISHED and s.conn_id == 3
    _, ec, boot, bits = struct.unpack("<BIIQ", init)
    assert (ec, boot) == (0, 0)
    assert bits & 0x1FF == 511  # never auto-disconnect
    assert (bits >> 14) & 0xFFFFF == 10


def test_quick_verify_unknown_pairing_reports_unpaired():
    button = FakeButton()
    s = P.Session()
    outs = s.receive(
        button.quick_verify(
            s.start_quick_verify(P.Pairing(pairing_id=9, pairing_key=b"\0" * 16)).packet
        )
    )
    assert isinstance(outs[0], P.Failed) and outs[0].unpaired
    assert s.state is P.State.FAILED


def test_quick_verify_wrong_key_fails():
    button = FakeButton()
    button.pairings[7] = os.urandom(16)
    s = P.Session()
    outs = s.receive(
        button.quick_verify(
            s.start_quick_verify(P.Pairing(pairing_id=7, pairing_key=os.urandom(16))).packet
        )
    )
    assert isinstance(outs[0], P.Failed) and "signature" in outs[0].reason


@pytest.mark.parametrize(
    "encoded, gesture",
    [
        (10, P.Gesture.CLICK),
        (2, P.Gesture.CLICK),
        (11, P.Gesture.DOUBLE_CLICK),
        (3, P.Gesture.HOLD),
        (7, None),
        (12, None),
        (0, None),
        (1, None),
    ],
)
def test_decode_event(encoded, gesture):
    assert P.decode_event(encoded) == gesture


def test_events_dispatch_ack_and_counters():
    s, button, pairing, _ = established_quick_session()
    outs = s.receive(button.init_response())
    assert outs[0] == P.EventCounters(0, 0xB007)
    # no queued events -> connection parameters sent right away
    (params,) = sends(outs)
    assert button.verify_in(params)[0] == P.TO_SET_CONNECTION_PARAMETERS_IND

    outs = s.receive(button.events((1000, 1, False, False), (2000, 10, False, False)))
    presses = [o for o in outs if isinstance(o, P.ButtonPressed)]
    assert [p.gesture for p in presses] == [P.Gesture.CLICK]
    (ack,) = sends(outs)
    payload = button.verify_in(ack)
    assert payload[0] == P.TO_ACK_BUTTON_EVENTS_IND
    assert struct.unpack_from("<I", payload, 1)[0] == button.event_count
    assert pairing.event_count == button.event_count and pairing.boot_id == 0xB007

    outs = s.receive(button.events((5000, 3, False, False)))  # hold: no ack needed
    assert [o.gesture for o in outs if isinstance(o, P.ButtonPressed)] == [P.Gesture.HOLD]
    assert sends(outs) == []


def test_queued_events_age_and_deferred_connection_parameters():
    s, button, _, _ = established_quick_session()
    outs = s.receive(button.init_response(queued=True, timestamp=32768 * 100))
    assert sends(outs) == []  # wait for queued events first
    outs = s.receive(button.events((32768 * 97, 11, True, True)))
    (press,) = [o for o in outs if isinstance(o, P.ButtonPressed)]
    assert press.gesture is P.Gesture.DOUBLE_CLICK and press.was_queued
    assert press.age_seconds == pytest.approx(3.0)
    kinds = [button.verify_in(p)[0] for p in sends(outs)]
    assert kinds == [P.TO_ACK_BUTTON_EVENTS_IND, P.TO_SET_CONNECTION_PARAMETERS_IND]


def test_ping_is_answered():
    s, button, _, _ = established_quick_session()
    (pong,) = sends(s.receive(button.signed(bytes([P.FROM_PING_REQUEST]))))
    assert button.verify_in(pong) == bytes([P.TO_PING_RESPONSE])


def test_tampered_packet_fails_session():
    s, button, _, _ = established_quick_session()
    pkt = bytearray(button.events((1, 10, False, False)))
    pkt[3] ^= 0xFF
    outs = s.receive(bytes(pkt))
    assert isinstance(outs[0], P.Failed) and s.state is P.State.FAILED


def test_packets_for_other_connection_ignored():
    s, button, _, _ = established_quick_session()
    button.conn_id = 5
    assert s.receive(button.signed(bytes([P.FROM_PING_REQUEST]))) == []


def test_disconnected_by_button():
    s, button, _, _ = established_quick_session()
    outs = s.receive(button.signed(bytes([P.FROM_DISCONNECTED_VERIFIED_LINK_IND, 1])))
    assert isinstance(outs[0], P.Failed)


def test_full_verify_pairing(monkeypatch):
    ed = Ed25519PrivateKey.generate()
    monkeypatch.setattr(P, "FLIC_ED25519_PUBLIC_KEY", ed.public_key().public_bytes_raw())
    button = FakeButton(ed)
    s = P.Session(expected_address=button.address + bytes([button.address_type]))
    outs = s.receive(button.full_verify_1(s.start_full_verify().packet))
    (req2,) = sends(outs)
    outs = s.receive(button.full_verify_2(req2))
    paired = next(o for o in outs if isinstance(o, P.Paired))
    p = paired.pairing
    assert button.pairings[p.pairing_id] == p.pairing_key
    assert p.serial == "AB12-C34567" and p.name == "Desk" and p.firmware == 12
    assert p.address == "CC:BB:AA:76:42:06"
    assert paired.battery_volts == pytest.approx(850 * 3.6 / 1024, abs=0.01)
    (init,) = sends(outs)
    assert button.verify_in(init)[0] == P.TO_INIT_BUTTON_EVENTS_LIGHT_REQUEST
    # the new pairing works for quick verify
    s2 = P.Session()
    outs = s2.receive(button.quick_verify(s2.start_quick_verify(p).packet))
    assert any(isinstance(o, P.Ready) for o in outs)


def test_full_verify_rejects_non_genuine_button():
    button = FakeButton(Ed25519PrivateKey.generate())  # not signed by Flic's key
    s = P.Session()
    outs = s.receive(button.full_verify_1(s.start_full_verify().packet))
    assert isinstance(outs[0], P.Failed) and "genuine" in outs[0].reason
    assert sends(outs) == []


def test_full_verify_rejects_address_mismatch(monkeypatch):
    ed = Ed25519PrivateKey.generate()
    monkeypatch.setattr(P, "FLIC_ED25519_PUBLIC_KEY", ed.public_key().public_bytes_raw())
    button = FakeButton(ed)
    s = P.Session(expected_address=bytes(6) + b"\x01")
    outs = s.receive(button.full_verify_1(s.start_full_verify().packet))
    assert isinstance(outs[0], P.Failed) and "address" in outs[0].reason


def test_no_logical_connection_slots():
    s = P.Session()
    req = s.start_full_verify().packet
    tmp_id = struct.unpack_from("<I", req, 2)[0]
    outs = s.receive(
        bytes([0, P.FROM_NO_LOGICAL_CONNECTION_SLOTS_IND]) + struct.pack("<II", 1, tmp_id)
    )
    assert isinstance(outs[0], P.Failed)


def test_address_from_advertisement_spec_example():
    # Spec: firmware 7, address XX:XX:XX:76:42:06 -> name "F207dkIG"
    addr = P.address_from_advertisement("F207dkIG", bytes([0x02, 0xAA, 0xBB, 0xCC, 0x01]))
    assert addr == bytes.fromhex("064276aabbcc") + b"\x01"
    assert P.address_from_advertisement("Other", b"\x02\x00\x00\x00\x00") is None
    assert P.address_from_advertisement("F207dkIG", None) is None


def test_fragment_and_reassemble():
    pkt = bytes([0x03]) + bytes(range(100))
    parts = P.fragment(pkt, 20)
    assert len(parts) > 1 and all(len(x) <= 20 for x in parts)
    assert all(x[0] & 0x80 for x in parts[:-1]) and not parts[-1][0] & 0x80
    r = P.Reassembler()
    got = [p for part in parts for p in r.feed(part)]
    assert got == [pkt]
    assert P.fragment(pkt, 200) == [pkt]


def test_reassemble_multi_packet_value():
    value = bytes([0x43, 2, 0xAA, 0xBB]) + bytes([0x03, 0xCC])
    assert P.Reassembler().feed(value) == [bytes([0x03, 0xAA, 0xBB]), bytes([0x03, 0xCC])]


# ------------------------------------------------------------------ store & config


def test_pairing_store_roundtrip_and_permissions(tmp_path):
    path = tmp_path / "flic.json"
    p = P.Pairing(pairing_id=5, pairing_key=os.urandom(16), ble_id="UUID", serial="AB12-C34567")
    save_pairing(path, p)
    assert path.stat().st_mode & 0o777 == 0o600
    assert load_pairing(path) == p
    os.chmod(path, 0o644)
    with pytest.raises(ConfigError):
        load_pairing(path)
    assert load_pairing(tmp_path / "none.json") is None


def test_flic_config_defaults_and_validation():
    assert make_config().flic.double_click == "mac"
    data = {**BASE, "flic": {"click": "mac", "hold": ""}}
    cfg = parse_config(data)
    assert cfg.flic.click == "mac" and cfg.flic.hold is None
    with pytest.raises(ConfigError, match="unknown source"):
        parse_config({**BASE, "flic": {"click": "xbox"}})
    with pytest.raises(ConfigError, match="unknown key"):
        parse_config({**BASE, "flic": {"triple": "mac"}})


def test_bridge_maps_gestures_and_drops_stale_presses():
    cfg = make_config()
    bridge = Bridge(cfg, select=lambda s: {})

    async def go():
        bridge.queue = asyncio.Queue(maxsize=8)
        bridge.handle_press(P.ButtonPressed(P.Gesture.CLICK, False, None))
        bridge.handle_press(P.ButtonPressed(P.Gesture.HOLD, True, 2.0))
        bridge.handle_press(P.ButtonPressed(P.Gesture.DOUBLE_CLICK, True, 60.0))  # too old
        return [bridge.queue.get_nowait() for _ in range(bridge.queue.qsize())]

    items = asyncio.run(go())
    assert items == [("dell", P.Gesture.CLICK), ("ps5", P.Gesture.HOLD)]
