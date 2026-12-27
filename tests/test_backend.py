from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from zap.backends import create_backend
from zap.backends.m1ddc import M1DDCBackend, detect_version, parse_display_list
from zap.backends.mock import MockBackend
from zap.errors import (
    AmbiguousDisplayError,
    BackendProtocolError,
    BackendTimeoutError,
    BackendUnavailableError,
    InvalidInputValueError,
)

from .conftest import make_config

# Output captured from m1ddc 1.3.4 with a Dell U4919DW (2026-12-27); identifiers anonymized.
LIST_ONE = """\
[1] Dell U4919DW (00000000-1111-2222-3333-444444444444)
 - Product name:  Dell U4919DW
 - Manufacturer:  DEL
 - AN Serial:     ABC1234
 - Vendor:        4268 (0x10ac)
 - Model:         41229 (0xa10d)
 - Serial:        12345678 (0x00bc614e)
 - Display ID:    8
 - System UUID:   00000000-1111-2222-3333-444444444444
 - EDID UUID:     10AC0DA1-0000-0000-0000-000000000000
 - IO Location:   IOService:/AppleARMPE/arm-io/AppleT600xIO/dispext0@88000000/AppleCLCD2
 - Adapter:       16131
"""
LIST_TWO_SAME_SERIAL = LIST_ONE + LIST_ONE.replace("[1]", "[2]").replace(
    "00000000-1111-2222-3333-444444444444", "11111111-2222-3333-4444-555555555555"
)


class FakeRun:
    """Stands in for subprocess.run; records argv and replays scripted results."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": argv, **kwargs})
        r = self.responses.pop(0)
        if isinstance(r, BaseException):
            raise r
        rc, out, err = r
        return subprocess.CompletedProcess(argv, rc, out, err)


@pytest.fixture
def backend():
    return M1DDCBackend(Path("/opt/homebrew/bin/m1ddc"), "serial=ABC1234", timeout_seconds=5)


def patch_run(monkeypatch, responses) -> FakeRun:
    fake = FakeRun(responses)
    monkeypatch.setattr("zap.backends.m1ddc.subprocess.run", fake)
    return fake


def test_parse_display_list():
    (d,) = parse_display_list(LIST_ONE)
    assert d.index == 1 and d.name == "Dell U4919DW"
    assert d.serial == "ABC1234"
    assert d.uuid == "00000000-1111-2222-3333-444444444444"
    assert d.display_id == "8" and d.vendor == "4268"


def test_parse_malformed_list():
    with pytest.raises(BackendProtocolError):
        parse_display_list("garbage without header\n")


def test_get_input_low_byte_and_argv(monkeypatch, backend):
    fake = patch_run(monkeypatch, [(0, "3855\n", "")])
    assert backend.get_input() == 15
    call = fake.calls[0]
    assert call["argv"] == ["/opt/homebrew/bin/m1ddc", "display", "serial=ABC1234", "get", "input"]
    assert call["shell"] is False and call["timeout"] == 5
    assert "-v" not in call["argv"]


def test_get_input_usb_c(monkeypatch, backend):
    patch_run(monkeypatch, [(0, "3867\n", "")])
    assert backend.get_input() == 27


@pytest.mark.parametrize("out", ["", "abc", "15 16", "-1", "Writing 3"])
def test_get_input_malformed(monkeypatch, backend, out):
    patch_run(monkeypatch, [(0, out, "")])
    with pytest.raises(BackendProtocolError):
        backend.get_input()


def test_get_input_ddc_failure(monkeypatch, backend):
    err = "DDC communication failure: (iokit/?) unknown subsystem error"
    patch_run(monkeypatch, [(1, "", err)])
    with pytest.raises(BackendUnavailableError, match="DDC communication failed"):
        backend.get_input()


def test_display_does_not_exist(monkeypatch, backend):
    out = "The specified display does not exist. Use 'display list all'"
    patch_run(monkeypatch, [(1, out, "")])
    with pytest.raises(BackendUnavailableError, match="not found"):
        backend.get_input()


def test_set_input_ok(monkeypatch, backend):
    fake = patch_run(monkeypatch, [(0, "Writing 27\n", "")])
    backend.set_input(27)
    assert fake.calls[0]["argv"][-3:] == ["set", "input", "27"]


def test_set_input_unexpected_ack(monkeypatch, backend):
    patch_run(monkeypatch, [(0, "Writing 0\n", "")])
    with pytest.raises(BackendProtocolError):
        backend.set_input(27)


@pytest.mark.parametrize("value", [0, 256, -1, "27", "27; rm -rf /", 27.0, True, None])
def test_set_input_rejects_invalid_values_before_running(monkeypatch, backend, value):
    fake = patch_run(monkeypatch, [])
    with pytest.raises(InvalidInputValueError):
        backend.set_input(value)
    assert fake.calls == []


def test_missing_binary(monkeypatch, backend):
    patch_run(monkeypatch, [FileNotFoundError()])
    with pytest.raises(BackendUnavailableError, match="not found"):
        backend.get_input()


def test_permission_error(monkeypatch, backend):
    patch_run(monkeypatch, [PermissionError()])
    with pytest.raises(BackendUnavailableError, match="not executable"):
        backend.set_input(15)


def test_timeout(monkeypatch, backend):
    patch_run(monkeypatch, [subprocess.TimeoutExpired(["m1ddc"], 5)])
    with pytest.raises(BackendTimeoutError):
        backend.set_input(15)


def test_invalid_command(monkeypatch, backend):
    patch_run(monkeypatch, [(1, "Invalid command! Enter 'm1ddc help' for help!", "")])
    with pytest.raises(BackendProtocolError):
        backend.get_input()


def test_check_target_ok(monkeypatch, backend):
    patch_run(monkeypatch, [(0, LIST_ONE, "")])
    assert backend.check_target().serial == "ABC1234"


def test_check_target_ambiguous(monkeypatch, backend):
    patch_run(monkeypatch, [(0, LIST_TWO_SAME_SERIAL, "")])
    with pytest.raises(AmbiguousDisplayError):
        backend.check_target()


def test_check_target_by_uuid_unambiguous(monkeypatch):
    b = M1DDCBackend(Path("/x/m1ddc"), "uuid=11111111-2222-3333-4444-555555555555")
    patch_run(monkeypatch, [(0, LIST_TWO_SAME_SERIAL, "")])
    assert b.check_target().index == 2


def test_check_target_absent(monkeypatch, backend):
    patch_run(monkeypatch, [(0, LIST_ONE.replace("ABC1234", "OTHER"), "")])
    with pytest.raises(BackendUnavailableError, match="not found"):
        backend.check_target()


def test_invalid_identifier():
    with pytest.raises(BackendUnavailableError):
        M1DDCBackend(Path("/x/m1ddc"), "first")


def test_detect_version(tmp_path):
    real = tmp_path / "Cellar" / "m1ddc" / "1.3.4" / "bin" / "m1ddc"
    real.parent.mkdir(parents=True)
    real.write_text("")
    link = tmp_path / "m1ddc"
    link.symlink_to(real)
    assert detect_version(link) == "1.3.4"
    assert detect_version(tmp_path / "missing") is None


def test_diagnostics_missing_binary(tmp_path):
    d = M1DDCBackend(tmp_path / "nope", "serial=X").diagnostics()
    assert d["executable_found"] is False and d["simulated"] is False


def test_factory():
    assert isinstance(create_backend(make_config()), MockBackend)
    b = create_backend(make_config(display={"backend": "m1ddc", "identifier": "serial=X"}))
    assert isinstance(b, M1DDCBackend)


def test_mock_backend():
    m = MockBackend(initial_input=15)
    m.set_input(27)
    assert m.get_input() == 27 and m.set_calls == [27]
    with pytest.raises(InvalidInputValueError):
        m.set_input(300)
