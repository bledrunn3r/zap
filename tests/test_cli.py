from __future__ import annotations

import os

import pytest

from zap import cli

from .conftest import TOKEN

CONFIG = """
[server]
host = "0.0.0.0"
port = 18765
[auth]
token_file = "{token}"
[display]
backend = "mock"
identifier = "serial=MOCK0001"
[sources.dell]
input = 27
[sources.mac]
input = 15
[sources.ps5]
input = 17
"""


@pytest.fixture
def cfg_path(tmp_path):
    token = tmp_path / "token"
    token.write_text(TOKEN)
    os.chmod(token, 0o600)
    p = tmp_path / "zap.toml"
    p.write_text(CONFIG.format(token=token))
    return str(p)


@pytest.fixture
def fake_service(monkeypatch):
    calls = []
    state = {"status": {}}

    def fake_call(config, method, path, **kw):
        calls.append((method, path))
        if path == "/api/v1/status":
            return state["status"]
        src = path.split("/")[-2]
        return {
            "requested_source": src,
            "input_value": config.sources[src].input,
            "command_succeeded": True,
            "verified": True,
            "readback": "confirmed",
            "current_source": src,
            "current_input": config.sources[src].input,
            "duration_ms": 1,
            "request_id": "x",
            "coalesced": False,
            "warnings": [],
        }

    monkeypatch.setattr(cli, "call", fake_call)
    return calls, state


def test_service_url_maps_wildcard_to_loopback(cfg_path):
    from zap.config import load_config

    assert cli.service_url(load_config(cfg_path)) == "http://127.0.0.1:18765"


def test_select_calls_service(cfg_path, fake_service, capsys):
    calls, _ = fake_service
    assert cli.main(["--config", cfg_path, "select", "ps5"]) == 0
    assert calls == [("POST", "/api/v1/sources/ps5/select")]
    assert "confirmed" in capsys.readouterr().out


def test_cycle_from_verified_reading(cfg_path, fake_service):
    calls, state = fake_service
    state["status"] = {"hardware": {"verified": True, "current_source": "mac"}}
    assert cli.main(["--config", cfg_path, "cycle"]) == 0
    assert calls[-1] == ("POST", "/api/v1/sources/ps5/select")


def test_cycle_wraps_around(cfg_path, fake_service):
    calls, state = fake_service
    state["status"] = {"hardware": {"verified": True, "current_source": "ps5"}}
    cli.main(["--config", cfg_path, "cycle"])
    assert calls[-1] == ("POST", "/api/v1/sources/dell/select")


def test_cycle_refuses_without_readback(cfg_path, fake_service, capsys):
    calls, state = fake_service
    state["status"] = {"hardware": {"verified": False}, "last_commanded": {"source": "dell"}}
    assert cli.main(["--config", cfg_path, "cycle"]) == 2
    assert all(m == "GET" for m, _ in calls)
    assert "refusing" in capsys.readouterr().err


def test_cycle_from_last_warns(cfg_path, fake_service, capsys):
    calls, state = fake_service
    state["status"] = {"hardware": {"verified": False}, "last_commanded": {"source": "dell"}}
    assert cli.main(["--config", cfg_path, "cycle", "--from-last"]) == 0
    assert calls[-1] == ("POST", "/api/v1/sources/mac/select")
    assert "not a verified reading" in capsys.readouterr().err


def test_unreachable_service(cfg_path, monkeypatch, capsys):
    monkeypatch.setenv("ZAP_URL", "http://127.0.0.1:9")  # discard port: nothing listens
    assert cli.main(["--config", cfg_path, "status"]) == 1
    assert "cannot reach" in capsys.readouterr().err


def test_check_config(cfg_path):
    assert cli.main(["--config", cfg_path, "check-config"]) == 0


def test_serve_launchd_mode_does_not_loop_on_bad_config(tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text("[server]\nport = 0\n")
    assert cli.main(["--config", str(bad), "serve", "--launchd"]) == 0
    assert cli.main(["--config", str(bad), "serve"]) == cli.EX_CONFIG
