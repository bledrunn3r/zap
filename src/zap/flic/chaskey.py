"""Chaskey-LTS MAC (16 rounds), as used by the Flic 2 protocol for packet signatures.

Reference: Mouha et al., "Chaskey: An Efficient MAC Algorithm for 32-bit
Microcontrollers", https://eprint.iacr.org/2014/386.pdf (LTS = 16 rounds).
Written from the paper; checked in tests against vectors produced by the
official flic2lib-c-module.
"""

from __future__ import annotations

import struct

_M = 0xFFFFFFFF
ROUNDS = 16


def _rotl(x: int, b: int) -> int:
    return ((x << b) | (x >> (32 - b))) & _M


def _times_two(k: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    c = 0x87 if k[3] >> 31 else 0
    return (
        ((k[0] << 1) & _M) ^ c,
        ((k[1] << 1) | (k[0] >> 31)) & _M,
        ((k[2] << 1) | (k[1] >> 31)) & _M,
        ((k[3] << 1) | (k[2] >> 31)) & _M,
    )


def _permute(v: list[int]) -> None:
    v0, v1, v2, v3 = v
    for _ in range(ROUNDS):
        v0 = (v0 + v1) & _M
        v1 = _rotl(v1, 5) ^ v0
        v0 = _rotl(v0, 16)
        v2 = (v2 + v3) & _M
        v3 = _rotl(v3, 8) ^ v2
        v0 = (v0 + v3) & _M
        v3 = _rotl(v3, 13) ^ v0
        v2 = (v2 + v1) & _M
        v1 = _rotl(v1, 7) ^ v2
        v2 = _rotl(v2, 16)
    v[:] = [v0, v1, v2, v3]


class Chaskey:
    """Chaskey-LTS keyed with a 16-byte key; subkeys precomputed."""

    def __init__(self, key: bytes) -> None:
        if len(key) != 16:
            raise ValueError("Chaskey key must be 16 bytes")
        self.k = struct.unpack("<4I", key)
        self.k1 = _times_two(self.k)
        self.k2 = _times_two(self.k1)

    def mac(self, message: bytes) -> bytes:
        v = list(self.k)
        n = len(message)
        full_last = n > 0 and n % 16 == 0
        n_blocks_before_last = (n - 1) // 16 if n else 0
        for i in range(n_blocks_before_last):
            block = struct.unpack_from("<4I", message, i * 16)
            for j in range(4):
                v[j] ^= block[j]
            _permute(v)
        tail = message[n_blocks_before_last * 16 :]
        if full_last:
            last_key = self.k1
        else:
            last_key = self.k2
            tail = tail + b"\x01" + b"\x00" * (15 - len(tail))
        block = struct.unpack("<4I", tail)
        for j in range(4):
            v[j] ^= block[j] ^ last_key[j]
        _permute(v)
        for j in range(4):
            v[j] ^= last_key[j]
        return struct.pack("<4I", *v)

    def packet_signature(self, direction: int, counter: int, data: bytes) -> bytes:
        """5-byte Flic signature: MAC(counter_u64 || direction_u64 || opcode+data)[:5].

        direction: 0 = from button, 1 = to button.
        """
        return self.mac(struct.pack("<QQ", counter, direction) + data)[:5]
