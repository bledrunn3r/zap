"""Token handling: loading, constant-time verification, log redaction."""

from __future__ import annotations

import hmac
import logging
import os
import re
import secrets
import stat
from pathlib import Path

from .config import Config
from .errors import ConfigError

MIN_TOKEN_LENGTH = 32
TOKEN_ENV = "ZAP_TOKEN"  # noqa: S105 - env var name, not a secret
_TOKEN_CHARS_RE = re.compile(r"^[A-Za-z0-9._~+/=-]+$")


def generate_token() -> str:
    """~256 bits of entropy, URL/header safe."""
    return secrets.token_urlsafe(32)


def validate_token(token: str) -> str:
    token = token.strip()
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConfigError(f"token must be at least {MIN_TOKEN_LENGTH} characters")
    if not _TOKEN_CHARS_RE.match(token):
        raise ConfigError("token contains characters not allowed in an HTTP bearer token")
    return token


def check_token_file_permissions(path: Path) -> None:
    st = path.stat()
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ConfigError(f"token file {path} is accessible by group/others; run: chmod 600 {path}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise ConfigError(f"token file {path} is not owned by the current user")


def load_token(config: Config) -> str:
    """ZAP_TOKEN environment variable first, then [auth].token_file."""
    env = os.environ.get(TOKEN_ENV)
    if env:
        return validate_token(env)
    path = config.auth.token_file
    if path is None:
        raise ConfigError(f"no token configured: set [auth].token_file or {TOKEN_ENV}")
    try:
        check_token_file_permissions(path)
        token = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"token file not found: {path}") from None
    except OSError as e:
        raise ConfigError(f"cannot read token file {path}: {e.strerror}") from None
    return validate_token(token)


def bearer_matches(authorization: str | None, expected: str) -> bool:
    """Constant-time check of an 'Authorization: Bearer <token>' header value."""
    if not authorization:
        return False
    scheme, _, presented = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(presented.strip().encode(), expected.encode())


_REDACT_RE = re.compile(
    r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?(?:bearer\s+)?|bearer\s+)[^\s\"',]+"
)


def redact(text: str) -> str:
    return _REDACT_RE.sub(r"\1[REDACTED]", text)


class RedactingFilter(logging.Filter):
    """Defense in depth: scrub anything that looks like a credential from log records."""

    def __init__(self, secrets_to_hide: list[str] | None = None) -> None:
        super().__init__()
        self._secrets = [s for s in (secrets_to_hide or []) if s]

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        clean = redact(msg)
        for s in self._secrets:
            clean = clean.replace(s, "[REDACTED]")
        if clean != msg:
            record.msg = clean
            record.args = None
        return True
