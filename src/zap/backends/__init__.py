"""Backend factory."""

from __future__ import annotations

from ..config import Config
from .base import Backend
from .m1ddc import M1DDCBackend
from .mock import MockBackend

__all__ = ["Backend", "M1DDCBackend", "MockBackend", "create_backend"]


def create_backend(config: Config) -> Backend:
    d = config.display
    if d.backend == "mock":
        return MockBackend(identifier=d.identifier or "serial=MOCK0001")
    assert d.identifier is not None  # guaranteed by config validation  # noqa: S101
    return M1DDCBackend(d.m1ddc_path, d.identifier, d.command_timeout_seconds)
