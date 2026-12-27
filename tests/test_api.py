from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient

from zap.api import create_app
from zap.backends.mock import MockBackend
from zap.errors import BackendProtocolError, BackendTimeoutError, BackendUnavailableError
from zap.models import DisplayInfo

from .conftest import TOKEN, make_config

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def client(backend=None, **sections):
    cfg = make_config(**sections)
    app = create_app(cfg, TOKEN, backend or MockBackend())
    app.state.controller._sleep = lambda s: None
    return TestClient(app, raise_server_exceptions=False)


def test_health_is_public_and_minimal():
    r = client().get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok", "service": "zap"}


@pytest.mark.parametrize("source, value", [("dell", 27), ("mac", 15), ("ps5", 17)])
def test_zap_aliases(source, value):
    b = MockBackend()
    r = client(b).post(f"/api/zap/{source}", headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["requested_source"] == source and body["input_value"] == value
    assert body["command_succeeded"] is True and body["verified"] is True
    assert body["current_source"] == source and isinstance(body["duration_ms"], int)
    assert r.headers["X-Request-ID"] == body["request_id"]
    assert b.set_calls == [value]


def test_versioned_select():
    r = client().post("/api/v1/sources/ps5/select", headers=AUTH)
    assert r.status_code == 200 and r.json()["requested_source"] == "ps5"


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/api/zap/dell"),
        ("POST", "/api/v1/sources/mac/select"),
        ("GET", "/api/v1/status"),
        ("GET", "/api/v1/sources"),
        ("POST", "/api/zap/unknown"),  # 401 before 404: no source enumeration without auth
    ],
)
@pytest.mark.parametrize(
    "headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {TOKEN}"}]
)
def test_auth_required(method, path, headers):
    b = MockBackend()
    r = client(b).request(method, path, headers=headers)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthorized"
    assert r.headers["WWW-Authenticate"] == "Bearer"
    assert b.set_calls == []


def test_get_cannot_switch():
    b = MockBackend()
    r = client(b).get("/api/zap/dell", headers=AUTH)
    assert r.status_code == 405
    assert b.set_calls == []


def test_unknown_source_404():
    r = client().post("/api/zap/xbox", headers=AUTH)
    assert r.status_code == 404 and r.json()["error"]["code"] == "unknown_source"


def test_sources_listing():
    r = client(sources={"dell": {"input": 27, "label": "Laptop"}, "mac": {"input": 15}})
    body = r.get("/api/v1/sources", headers=AUTH).json()
    assert body["sources"][0] == {"name": "dell", "input": 27, "label": "Laptop"}


def test_status_distinguishes_states():
    b = MockBackend(initial_input=15)
    c = client(b)
    c.post("/api/zap/dell", headers=AUTH)
    s = c.get("/api/v1/status", headers=AUTH).json()
    assert s["hardware"]["verified"] is True and s["hardware"]["current_source"] == "dell"
    assert s["last_commanded"]["source"] == "dell"
    assert s["requested"]["source"] == "dell"


def test_status_when_readback_fails():
    b = MockBackend(get_error=BackendUnavailableError("no reply"))
    s = client(b).get("/api/v1/status", headers=AUTH).json()
    assert s["hardware"]["verified"] is False and s["hardware"]["current_source"] is None


def test_unverified_result_when_readback_fails():
    b = MockBackend(get_error=BackendUnavailableError("no reply"))
    body = client(b).post("/api/zap/ps5", headers=AUTH).json()
    assert body["command_succeeded"] is True and body["verified"] is False
    assert body["readback"] == "unavailable" and body["current_source"] is None


@pytest.mark.parametrize(
    "error, status, code",
    [
        (BackendUnavailableError("m1ddc not found at /x"), 503, "backend_unavailable"),
        (BackendTimeoutError("m1ddc did not answer within 5s"), 504, "backend_timeout"),
        (BackendProtocolError("malformed"), 502, "backend_protocol_error"),
    ],
)
def test_backend_errors_mapped(error, status, code):
    r = client(MockBackend(set_error=error)).post("/api/zap/dell", headers=AUTH)
    assert r.status_code == status
    assert r.json()["error"]["code"] == code


def test_ambiguous_display_409():
    d = DisplayInfo(index=1, name="A", serial="MOCK0001")
    b = MockBackend(displays=[d, DisplayInfo(index=2, name="B", serial="MOCK0001")])
    r = client(b).post("/api/zap/dell", headers=AUTH)
    assert r.status_code == 409 and r.json()["error"]["code"] == "ambiguous_display"


def test_unexpected_exception_is_opaque():
    class Boom(MockBackend):
        def set_input(self, value):
            raise RuntimeError("secret internal detail /Users/someone")

    r = client(Boom()).post("/api/zap/dell", headers=AUTH)
    assert r.status_code == 500
    assert "secret" not in r.text and "Traceback" not in r.text
    assert r.json()["error"]["code"] == "internal_error"


def test_docs_disabled():
    c = client()
    assert c.get("/docs").status_code == 404
    assert c.get("/openapi.json").status_code == 404


def test_request_id_header_sanitized():
    c = client()
    r = c.get("/health", headers={"X-Request-ID": "abc-123"})
    assert r.headers["X-Request-ID"] == "abc-123"
    r = c.get("/health", headers={"X-Request-ID": "bad\nvalue"})
    assert r.headers["X-Request-ID"] != "bad\nvalue"


def test_no_secrets_in_logs(caplog):
    with caplog.at_level(logging.DEBUG):
        c = client()
        c.post("/api/zap/dell", headers=AUTH)
        c.post("/api/zap/dell", headers={"Authorization": f"Bearer {TOKEN}nope"})
        c.get("/api/v1/status", headers=AUTH)
    assert "request_id=" in caplog.text
    assert TOKEN not in caplog.text
    assert "Bearer" not in caplog.text
