from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from zap.api import create_app
from zap.backends.m1ddc import M1DDCBackend
from zap.backends.mock import MockBackend
from zap.config import parse_config
from zap.controller import SwitchController
from zap.display_mode import DisplayModes
from zap.errors import (
    BackendUnavailableError,
    ConfigError,
    PbpNotConfiguredError,
    UnknownActionError,
)

from .conftest import BASE, TOKEN
from .test_backend import LIST_ONE, patch_run

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def pbp_config(**pbp):
    data = {**BASE, "pbp": {"settle_seconds": 0, **pbp}}
    return parse_config(data)


class FakeModes:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[str, int | None]] = []
        self.fail = fail

    current_mode = "5120x1440@60"

    def current(self, display):
        return self.current_mode

    def set(self, display, resolution, refresh_hz):
        if self.fail:
            raise BackendUnavailableError("display mode: no matching mode offered by macOS")
        self.calls.append((resolution, refresh_hz))
        w, h = resolution.split("x")
        return {
            "ok": True,
            "changed": True,
            "current": {"width": int(w), "height": int(h), "refresh_hz": refresh_hz or 60},
        }


def ctl(backend=None, modes=None, **pbp):
    return SwitchController(
        pbp_config(**pbp),
        backend or MockBackend(),
        sleep=lambda s: None,
        display_modes=modes or FakeModes(),
    )


# ------------------------------------------------------------------ config


def test_pbp_config_defaults():
    cfg = pbp_config().pbp
    assert cfg.mode == 36 and cfg.main == "mac" and cfg.secondary == "dell"
    assert cfg.mac_resolution == "1920x1080" and cfg.mac_resolution_off == "5120x1440"


@pytest.mark.parametrize(
    "pbp, match",
    [
        ({"main": "xbox"}, "unknown source"),
        ({"main": "dell", "secondary": "dell"}, "different"),
        ({"mode": 0}, "pbp.mode"),
        ({"mac_resolution": "big"}, "1920x1080"),
        ({"helper_path": "zap-display"}, "absolute"),
        ({"extra": 1}, "unknown key"),
    ],
)
def test_pbp_config_invalid(pbp, match):
    with pytest.raises(ConfigError, match=match):
        pbp_config(**pbp)


def test_pbp_reserved_source_name_and_flic_action():
    with pytest.raises(ConfigError, match="reserved"):
        parse_config({**BASE, "sources": {"pbp": {"input": 3}}})
    with pytest.raises(ConfigError, match="requires a \\[pbp\\]"):
        parse_config({**BASE, "flic": {"hold": "pbp"}})
    cfg = parse_config({**BASE, "pbp": {}, "flic": {"hold": "pbp"}})
    assert cfg.flic.hold == "pbp"


def test_resolution_can_be_disabled():
    assert pbp_config(mac_resolution="").pbp.mac_resolution is None


# ------------------------------------------------------------------ controller


def test_pbp_on_sets_main_secondary_layout_and_resolution():
    b = MockBackend(initial_input=27)  # Dell shown: Mac must become main
    modes = FakeModes()
    r = ctl(b, modes).pbp("on", "r1")
    assert r["verified"] and r["readback"] == "confirmed" and r["requested"] == "on"
    assert b.set_calls == [15]
    assert b.pbp_calls == [("pbp-input", 27), ("pbp", 36)]
    assert modes.calls == [("1920x1080", 60)]
    assert r["mac_mode"] == "1920x1080@60" and r["main"] == "mac" and r["secondary"] == "dell"


def test_pbp_on_does_not_reselect_main_when_already_shown():
    b = MockBackend(initial_input=15)
    ctl(b).pbp("on", "r")
    assert b.set_calls == []


def test_pbp_off_restores_resolution():
    b = MockBackend()
    b.pbp = 36
    modes = FakeModes()
    r = ctl(b, modes).pbp("off", "r")
    assert r["verified"] and r["requested"] == "off" and b.pbp == 0
    assert modes.calls == [("5120x1440", 60)]


def test_pbp_toggle_uses_hardware_state():
    b = MockBackend()
    c = ctl(b)
    assert c.pbp("toggle", "1")["requested"] == "on"
    assert c.pbp("toggle", "2")["requested"] == "off"


def test_pbp_toggle_refuses_when_state_unreadable():
    b = MockBackend()
    b.pbp_error = BackendUnavailableError("no reply")
    with pytest.raises(BackendUnavailableError):
        ctl(b).pbp("toggle", "r")
    assert b.pbp_calls == []


def test_pbp_mismatch_reverts_resolution():
    class Ignoring(MockBackend):
        def set_pbp(self, value):
            self.pbp_calls.append(("pbp", value))  # monitor ignores it

    b, modes = Ignoring(), FakeModes()
    r = ctl(b, modes).pbp("on", "r")
    assert not r["verified"] and r["readback"] == "mismatch"
    assert modes.calls == [("1920x1080", 60), ("5120x1440", 60)]
    assert r["mac_mode"] == "5120x1440@60"
    assert any("reverted" in w for w in r["warnings"])


def test_pbp_unreadable_keeps_resolution():
    class Unreadable(MockBackend):
        reads = 0

        def get_pbp(self):
            Unreadable.reads += 1
            if Unreadable.reads == 1:
                return 0  # state before the command
            raise BackendUnavailableError("no reply")

    b, modes = Unreadable(), FakeModes()
    r = ctl(b, modes).pbp("toggle", "r")
    assert r["readback"] == "unavailable" and modes.calls == [("1920x1080", 60)]


def test_pbp_resolution_changed_before_readback():
    order = []

    class Tracking(MockBackend):
        def get_pbp(self):
            order.append("read")
            return super().get_pbp()

    class Modes(FakeModes):
        def set(self, display, resolution, refresh_hz):
            order.append("resolution")
            return super().set(display, resolution, refresh_hz)

    ctl(Tracking(), Modes()).pbp("on", "r")
    assert order == ["read", "resolution", "read"]


def test_pbp_resolution_failure_is_a_warning():
    r = ctl(modes=FakeModes(fail=True)).pbp("on", "r")
    assert r["verified"] and r["mac_mode"] is None
    assert any("1920x1080 not applied" in w for w in r["warnings"])


def test_pbp_not_configured_and_unknown_action():
    c = SwitchController(parse_config(BASE), MockBackend(), sleep=lambda s: None)
    with pytest.raises(PbpNotConfiguredError):
        c.pbp("on", "r")
    with pytest.raises(UnknownActionError):
        ctl().pbp("sideways", "r")


def test_select_turns_pbp_off_first():
    b = MockBackend()
    b.pbp = 36
    modes = FakeModes()
    r = ctl(b, modes).select("dell", "r")
    assert r.verified and b.pbp == 0 and b.set_calls == [27]
    assert modes.calls == [("5120x1440", 60)]
    assert any("PBP was on" in w for w in r.warnings)


def test_select_waits_for_monitor_after_leaving_pbp():
    b = MockBackend()
    b.pbp = 36
    sleeps: list[float] = []
    c = SwitchController(
        pbp_config(settle_seconds=2), b, sleep=sleeps.append, display_modes=FakeModes()
    )
    c.select("dell", "r")
    assert sleeps[0] == 2


def test_pbp_readback_polls_without_fixed_delay():
    class Slow(MockBackend):
        reads = 0

        def get_pbp(self):
            Slow.reads += 1
            return self.pbp if Slow.reads > 2 else 0  # confirmed on the 2nd readback

    b, sleeps = Slow(), []
    c = SwitchController(
        pbp_config(settle_seconds=1.5), b, sleep=sleeps.append, display_modes=FakeModes()
    )
    r = c.pbp("on", "r")
    assert r["verified"] and sleeps == [0.2]  # first readback immediate, one poll
    assert set(r["timings"]) == {"command_ms", "readback_ms", "resolution_ms"}


def test_select_restores_resolution_left_by_pbp_turned_off_elsewhere():
    b, modes = MockBackend(), FakeModes()
    modes.current_mode = "1920x1080@60"  # PBP left via the OSD
    r = ctl(b, modes).select("dell", "r")
    assert modes.calls == [("5120x1440", 60)] and b.pbp_calls == []
    assert any("restoring" in w for w in r.warnings)


def test_select_without_pbp_does_not_touch_it():
    b = MockBackend()
    modes = FakeModes()
    ctl(b, modes).select("dell", "r")
    assert b.pbp_calls == [] and modes.calls == []


def test_status_reports_pbp():
    b = MockBackend()
    b.pbp = 36
    assert ctl(b).status()["hardware"]["pbp"] == 36


# ------------------------------------------------------------------ API


def client(backend=None):
    app = create_app(pbp_config(), TOKEN, backend or MockBackend())
    app.state.controller._sleep = lambda s: None
    app.state.controller.display_modes = FakeModes()
    return TestClient(app, raise_server_exceptions=False)


def test_api_pbp_routes():
    b = MockBackend()
    c = client(b)
    assert c.post("/api/v1/pbp/on").status_code == 401
    r = c.post("/api/v1/pbp/on", headers=AUTH)
    assert r.status_code == 200 and r.json()["verified"] and b.pbp == 36
    s = c.get("/api/v1/pbp", headers=AUTH).json()
    assert s["configured"] and s["active"] and s["pbp"] == 36
    r = c.post("/api/zap/pbp", headers=AUTH)  # Flic-friendly toggle
    assert r.json()["requested"] == "off" and b.pbp == 0
    assert c.post("/api/v1/pbp/sideways", headers=AUTH).status_code == 404
    assert c.get("/api/v1/pbp/on", headers=AUTH).status_code == 405


# ------------------------------------------------------------------ m1ddc + helper


def test_m1ddc_pbp_commands(monkeypatch):
    b = M1DDCBackend(Path("/opt/homebrew/bin/m1ddc"), "serial=ABC1234")
    fake = patch_run(
        monkeypatch, [(0, "36\n", ""), (0, "Writing 36\n", ""), (0, "Writing 27\n", "")]
    )
    assert b.get_pbp() == 36
    b.set_pbp(36)
    b.set_pbp_input(27)
    argvs = [c["argv"][1:] for c in fake.calls]
    assert argvs == [
        ["display", "serial=ABC1234", "get", "pbp"],
        ["display", "serial=ABC1234", "set", "pbp", "36"],
        ["display", "serial=ABC1234", "set", "pbp-input", "27"],
    ]


def test_m1ddc_pbp_rejects_invalid_before_running(monkeypatch):
    b = M1DDCBackend(Path("/x/m1ddc"), "serial=ABC1234")
    fake = patch_run(monkeypatch, [])
    for bad in (-1, 256, "36", True):
        with pytest.raises(Exception):  # noqa: B017
            b.set_pbp(bad)
    assert fake.calls == []


def test_parse_numeric_serial():
    from zap.backends.m1ddc import parse_display_list

    (d,) = parse_display_list(LIST_ONE)
    assert (d.vendor, d.model, d.serial_number) == ("4268", "41229", "12345678")


def _helper(tmp_path, body: str) -> Path:
    p = tmp_path / "zap-display"
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return p


def test_display_modes_helper_contract(tmp_path):
    from zap.models import DisplayInfo

    log = tmp_path / "args"
    out = json.dumps(
        {"ok": True, "changed": True, "current": {"width": 1920, "height": 1080, "refresh_hz": 60}}
    )
    helper = _helper(tmp_path, f"echo \"$@\" > {log}\necho '{out}'\n")
    d = DisplayInfo(index=1, name="x", vendor="4268", model="41229", serial_number="12345678")
    data = DisplayModes(helper).set(d, "1920x1080", 60)
    assert data["current"]["width"] == 1920
    assert log.read_text().split() == ["set", "4268", "41229", "12345678", "1920x1080", "60"]


def test_display_modes_errors(tmp_path):
    from zap.models import DisplayInfo

    d = DisplayInfo(index=1, name="x", vendor="4268", model="41229", serial_number="1")
    failing = _helper(tmp_path, 'echo \'{"ok": false, "error": "no matching mode"}\'\nexit 4\n')
    with pytest.raises(BackendUnavailableError, match="no matching mode"):
        DisplayModes(failing).set(d, "1920x1080", None)
    with pytest.raises(BackendUnavailableError, match="not found"):
        DisplayModes(tmp_path / "missing").set(d, "1920x1080", None)
    with pytest.raises(BackendUnavailableError, match="invalid resolution"):
        DisplayModes(failing).set(d, "1920x1080; rm", None)
    no_ids = DisplayInfo(index=1, name="x")
    with pytest.raises(BackendUnavailableError, match="unknown"):
        DisplayModes(failing).set(no_ids, "1920x1080", None)


@pytest.mark.skipif(not os.path.exists("/usr/bin/swiftc"), reason="swiftc not available")
def test_zap_display_helper_compiles_and_rejects_usage(tmp_path):
    src = Path(__file__).resolve().parents[1] / "helpers" / "zap-display" / "main.swift"
    out = tmp_path / "zap-display"
    subprocess.run(
        ["/usr/bin/swiftc", "-O", "-o", str(out), str(src)],
        check=True,
        capture_output=True,
        timeout=300,
    )
    proc = subprocess.run([str(out)], capture_output=True, text=True, timeout=10)
    assert proc.returncode == 2 and json.loads(proc.stdout)["ok"] is False
