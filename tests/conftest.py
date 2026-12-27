from __future__ import annotations

import copy
from typing import Any

import pytest

from zap.config import Config, parse_config

TOKEN = "t" * 20 + "SECRET-token-0123456789"

BASE: dict[str, Any] = {
    "server": {"host": "127.0.0.1", "port": 18765, "lock_wait_seconds": 5},
    "display": {
        "backend": "mock",
        "identifier": "serial=MOCK0001",
        "readback_delay_seconds": 0,
        "readback_attempts": 2,
    },
    "sources": {"dell": {"input": 27}, "mac": {"input": 15}, "ps5": {"input": 17}},
}


def make_config(**sections: dict[str, Any]) -> Config:
    data = copy.deepcopy(BASE)
    for key, value in sections.items():
        if value is None:
            data.pop(key, None)
        elif key == "sources":
            data[key] = value
        else:
            data.setdefault(key, {}).update(value)
    return parse_config(data)


@pytest.fixture
def config() -> Config:
    return make_config()


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.delenv("ZAP_TOKEN", raising=False)
    monkeypatch.delenv("ZAP_CONFIG", raising=False)
    monkeypatch.delenv("ZAP_URL", raising=False)
    monkeypatch.setenv("ZAP_LOG_DIR", str(tmp_path / "logs"))
