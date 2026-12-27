"""Persistent storage of the Flic pairing (contains a secret key: chmod 600)."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict
from pathlib import Path

from ..errors import ConfigError
from ..security import check_token_file_permissions
from .protocol import Pairing


def load_pairing(path: Path) -> Pairing | None:
    if not path.exists():
        return None
    check_token_file_permissions(path)  # same rules as the token: 600, owned by user
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data["pairing_key"] = bytes.fromhex(data["pairing_key"])
        if len(data["pairing_key"]) != 16:
            raise ValueError("pairing_key length")
        return Pairing(**data)
    except (ValueError, KeyError, TypeError) as e:
        raise ConfigError(f"invalid Flic pairing file {path}: {e}") from None


def save_pairing(path: Path, pairing: Pairing) -> None:
    """Atomic write with 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = asdict(pairing)
    data["pairing_key"] = pairing.pairing_key.hex()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".flic-", suffix=".json")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
