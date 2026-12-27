"""Data models shared by the controller, API and CLI."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


class Readback(StrEnum):
    CONFIRMED = "confirmed"  # hardware reported the requested input
    MISMATCH = "mismatch"  # hardware reported another input
    UNAVAILABLE = "unavailable"  # readback failed (no reply, malformed output...)
    DISABLED = "disabled"  # readback turned off in configuration


@dataclass(frozen=True)
class DisplayInfo:
    index: int
    name: str
    serial: str | None = None  # alphanumeric EDID serial ("AN Serial")
    uuid: str | None = None
    edid_uuid: str | None = None
    display_id: str | None = None
    vendor: str | None = None
    model: str | None = None
    serial_number: str | None = None  # numeric EDID serial (CoreGraphics serial number)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SourceState:
    source: str | None
    input_value: int | None
    at: str  # ISO 8601 timestamp


@dataclass
class SwitchResult:
    requested_source: str
    input_value: int
    command_succeeded: bool
    verified: bool
    readback: Readback
    current_source: str | None
    current_input: int | None
    duration_ms: int
    request_id: str
    coalesced: bool = False
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["readback"] = self.readback.value
        return d
