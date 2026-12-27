from __future__ import annotations

import logging
import os

import pytest

from zap.errors import ConfigError
from zap.security import (
    RedactingFilter,
    bearer_matches,
    generate_token,
    load_token,
    redact,
    validate_token,
)

from .conftest import TOKEN, make_config


def test_generate_token_is_strong_and_valid():
    t = generate_token()
    assert len(t) >= 32
    assert validate_token(t) == t
    assert generate_token() != t


@pytest.mark.parametrize(
    "header, ok",
    [
        (f"Bearer {TOKEN}", True),
        (f"bearer {TOKEN}", True),
        (f"Bearer {TOKEN}x", False),
        (f"Basic {TOKEN}", False),
        (TOKEN, False),
        ("Bearer ", False),
        ("", False),
        (None, False),
    ],
)
def test_bearer_matches(header, ok):
    assert bearer_matches(header, TOKEN) is ok


def test_short_token_rejected():
    with pytest.raises(ConfigError, match="at least"):
        validate_token("short")


def test_token_with_bad_chars_rejected():
    with pytest.raises(ConfigError, match="characters"):
        validate_token("a" * 40 + "\n" + "b")


def test_load_token_from_env(monkeypatch):
    monkeypatch.setenv("ZAP_TOKEN", TOKEN)
    assert load_token(make_config()) == TOKEN


def test_load_token_from_file(tmp_path):
    p = tmp_path / "token"
    p.write_text(TOKEN + "\n")
    os.chmod(p, 0o600)
    assert load_token(make_config(auth={"token_file": str(p)})) == TOKEN


def test_token_file_world_readable_rejected(tmp_path):
    p = tmp_path / "token"
    p.write_text(TOKEN)
    os.chmod(p, 0o644)
    with pytest.raises(ConfigError, match="chmod 600"):
        load_token(make_config(auth={"token_file": str(p)}))


def test_missing_token(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_token(make_config(auth={"token_file": str(tmp_path / "none")}))
    with pytest.raises(ConfigError, match="no token configured"):
        load_token(make_config())


def test_redact():
    assert TOKEN not in redact(f"Authorization: Bearer {TOKEN}")
    assert TOKEN not in redact(f"{{'authorization': '{TOKEN}'}}")


def test_redacting_filter_hides_known_secret(caplog):
    logger = logging.getLogger("zap.test.redact")
    f = RedactingFilter([TOKEN])
    logger.addFilter(f)
    try:
        with caplog.at_level(logging.INFO, logger="zap.test.redact"):
            logger.info("oops %s", TOKEN)
    finally:
        logger.removeFilter(f)
    assert TOKEN not in caplog.text
    assert "[REDACTED]" in caplog.text
