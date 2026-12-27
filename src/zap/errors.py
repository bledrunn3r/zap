"""Error hierarchy. Each error carries the HTTP status and a stable code.

Messages must never contain secrets; backend stderr is sanitized before use.
"""

from __future__ import annotations


class ZapError(Exception):
    status_code = 500
    code = "internal_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ConfigError(ZapError):
    status_code = 500
    code = "config_error"


class UnknownSourceError(ZapError):
    status_code = 404
    code = "unknown_source"


class BackendUnavailableError(ZapError):
    """Binary missing, permission denied, display not found, DDC failure."""

    status_code = 503
    code = "backend_unavailable"


class AmbiguousDisplayError(ZapError):
    status_code = 409
    code = "ambiguous_display"


class PbpNotConfiguredError(ZapError):
    status_code = 404
    code = "pbp_not_configured"


class UnknownActionError(ZapError):
    status_code = 404
    code = "unknown_action"


class BusyError(ZapError):
    """Too many pending requests, or the hardware lock could not be acquired in time."""

    status_code = 409
    code = "busy"


class BackendTimeoutError(ZapError):
    status_code = 504
    code = "backend_timeout"


class BackendProtocolError(ZapError):
    """The backend answered something we cannot interpret (malformed output)."""

    status_code = 502
    code = "backend_protocol_error"


class InvalidInputValueError(ZapError):
    status_code = 500
    code = "invalid_input_value"
