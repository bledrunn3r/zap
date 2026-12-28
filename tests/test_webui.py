from __future__ import annotations

import json
from dataclasses import replace

from fastapi.testclient import TestClient

from zap.api import create_app
from zap.backends.mock import MockBackend
from zap.config import parse_config
from zap.webui import parse_activity

from .conftest import BASE, TOKEN

AUTH = {"Authorization": f"Bearer {TOKEN}"}

LOG = """\
2026-12-27T13:16:23+0100 INFO zap.controller request_id=a1 pbp=toggle target=36 readback=confirmed mac_mode=1920x1080@60 duration_ms=3710
2026-12-27T13:16:23+0100 INFO zap.flic gesture=hold source=pbp verified=True readback=confirmed duration_ms=3710
2026-12-27T13:17:34+0100 INFO zap.api request_id=b2 client=127.0.0.1 method=POST path=/x status=200 latency_ms=1
2026-12-27T13:17:34+0100 INFO zap.controller request_id=b2 source=dell input=27 result=commanded readback=confirmed current=27 duration_ms=1146
2026-12-27T13:17:35+0100 WARNING zap.controller request_id=b2 warning: PBP was on: turned off before switching
2026-12-27T13:18:00+0100 INFO zap.flic button connected and verified
not a log line
"""  # noqa: E501


def client(tmp_path, monkeypatch, pairing: dict | None = None, **flic):
    monkeypatch.setenv("ZAP_LOG_DIR", str(tmp_path))
    pairing_file = tmp_path / "flic.json"
    if pairing is not None:
        pairing_file.write_text(json.dumps(pairing))
        pairing_file.chmod(0o600)
    cfg = parse_config({**BASE, "pbp": {"settle_seconds": 0}, "flic": {"hold": "pbp", **flic}})
    cfg = replace(cfg, flic=replace(cfg.flic, pairing_file=pairing_file))
    return TestClient(create_app(cfg, TOKEN, MockBackend()), raise_server_exceptions=False)


def test_index_served_without_auth_with_security_headers(tmp_path, monkeypatch):
    r = client(tmp_path, monkeypatch).get("/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert "unsafe-inline" not in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert TOKEN not in r.text


def test_assets_whitelisted(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    assert c.get("/ui/app.js").headers["content-type"].startswith("text/javascript")
    assert c.get("/ui/app.css").headers["content-type"].startswith("text/css")
    for bad in ("/ui/index.html", "/ui/../webui.py", "/ui/%2e%2e%2fapi.py", "/ui/nope.js"):
        assert c.get(bad).status_code == 404


def test_ui_api_requires_auth(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    for path in ("/api/v1/flic", "/api/v1/activity"):
        assert c.get(path).status_code == 401


def test_flic_info_never_returns_secrets(tmp_path, monkeypatch):
    pairing = {
        "pairing_id": 1,
        "pairing_key": "00" * 16,
        "address": "AA:BB:CC:DD:EE:FF",
        "ble_id": "SECRET-BLE",
        "button_uuid": "U",
        "serial": "SER-1",
        "name": "Btn",
        "firmware": 10,
    }
    (tmp_path / "flic.log").write_text(LOG)
    r = client(tmp_path, monkeypatch, pairing).get("/api/v1/flic", headers=AUTH).json()
    assert r["paired"] and r["button"] == {"serial": "SER-1", "name": "Btn", "firmware": 10}
    assert r["mapping"]["hold"] == "pbp"
    assert r["link"]["state"] == "connected"
    text = json.dumps(r)
    assert "00000000" not in text and "SECRET-BLE" not in text and "AA:BB" not in text


def test_flic_not_paired(tmp_path, monkeypatch):
    r = client(tmp_path, monkeypatch).get("/api/v1/flic", headers=AUTH).json()
    assert r == {"paired": False, "button": None, "mapping": r["mapping"], "link": None}


def test_parse_activity_kinds_and_order():
    events = parse_activity(LOG.splitlines())
    kinds = [e["kind"] for e in events]
    assert kinds == ["flic_link", "warning", "select", "flic", "pbp"]  # newest first
    assert events[2]["fields"]["source"] == "dell"
    assert events[4]["fields"]["mac_mode"] == "1920x1080@60"


def test_activity_endpoint_reads_logs(tmp_path, monkeypatch):
    (tmp_path / "zap.log").write_text(LOG)
    r = client(tmp_path, monkeypatch).get("/api/v1/activity", headers=AUTH)
    assert r.status_code == 200 and len(r.json()["events"]) >= 4


def test_status_includes_pbp_layout(tmp_path, monkeypatch):
    s = client(tmp_path, monkeypatch).get("/api/v1/status", headers=AUTH).json()
    assert s["pbp"]["left"] == "mac" and s["pbp"]["right"] == "dell"
    assert s["hardware"]["pbp"] == 0
