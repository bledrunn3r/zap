"""Backend interface for DDC/CI input switching."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from ..errors import InvalidInputValueError
from ..models import DisplayInfo

MIN_INPUT = 1
MAX_INPUT = 255


def validate_pbp_value(value: Any) -> int:
    """PBP layout: 0 (off) .. 255."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_INPUT:
        raise InvalidInputValueError(f"PBP value must be an integer 0..{MAX_INPUT}")
    return value


def validate_input_value(value: Any) -> int:
    """Refuse anything but an int in 1..255 before it can reach the hardware.

    m1ddc 1.3.4 does not validate: `set input abc` writes 0 and exits 0.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidInputValueError(f"input value must be an integer, got {type(value).__name__}")
    if not MIN_INPUT <= value <= MAX_INPUT:
        raise InvalidInputValueError(f"input value {value} outside {MIN_INPUT}..{MAX_INPUT}")
    return value


class Backend(ABC):
    name: str = "abstract"

    @abstractmethod
    def enumerate_displays(self) -> list[DisplayInfo]:
        """List displays visible to the backend."""

    @abstractmethod
    def check_target(self) -> DisplayInfo:
        """Ensure exactly one display matches the configured identifier.

        Raises BackendUnavailableError (none) or AmbiguousDisplayError (several).
        """

    @abstractmethod
    def get_input(self) -> int:
        """Return the current input (VCP 0x60 low byte). Raises on failure."""

    @abstractmethod
    def set_input(self, value: int) -> None:
        """Command the input. Returning normally means the command was accepted,
        not that the monitor physically switched."""

    def get_pbp(self) -> int:
        """Current PIP/PBP layout value (0 = off)."""
        raise NotImplementedError

    def set_pbp(self, value: int) -> None:
        """Set the PIP/PBP layout (0 = off)."""
        raise NotImplementedError

    def set_pbp_input(self, value: int) -> None:
        """Set the secondary (right-hand) PBP input."""
        raise NotImplementedError

    @abstractmethod
    def diagnostics(self) -> dict[str, Any]:
        """Non-sensitive information for `zap doctor` and /api/v1/status."""
