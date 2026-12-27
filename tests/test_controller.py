from __future__ import annotations

import threading
import time

import pytest

from zap.backends.mock import MockBackend
from zap.controller import FifoLock, SwitchController
from zap.errors import (
    AmbiguousDisplayError,
    BackendTimeoutError,
    BackendUnavailableError,
    BusyError,
    UnknownSourceError,
)
from zap.models import DisplayInfo, Readback

from .conftest import make_config


def ctl(backend=None, **sections):
    return SwitchController(make_config(**sections), backend or MockBackend(), sleep=lambda s: None)


@pytest.mark.parametrize("name, value", [("dell", 27), ("mac", 15), ("ps5", 17)])
def test_select_each_source_verified(name, value):
    b = MockBackend(initial_input=15)
    c = ctl(b)
    r = c.select(name, "r1")
    assert r.command_succeeded and r.verified and r.readback is Readback.CONFIRMED
    assert r.input_value == value and r.current_source == name and r.current_input == value
    assert b.set_calls == [value]
    assert c.last_commanded.source == name and c.last_confirmed.source == name


def test_unknown_source():
    b = MockBackend()
    with pytest.raises(UnknownSourceError):
        ctl(b).select("xbox", "r")
    assert b.set_calls == []


def test_readback_mismatch_is_not_verified():
    b = MockBackend(sticky_input=15)  # monitor ignores the command
    r = ctl(b).select("dell", "r")
    assert r.command_succeeded and not r.verified
    assert r.readback is Readback.MISMATCH
    assert r.current_source == "mac" and r.current_input == 15
    assert any("expected 27" in w for w in r.warnings)


def test_readback_unavailable_is_not_verified():
    b = MockBackend(get_error=BackendUnavailableError("DDC communication failed"))
    c = ctl(b)
    r = c.select("ps5", "r")
    assert r.command_succeeded and not r.verified
    assert r.readback is Readback.UNAVAILABLE and r.current_source is None
    assert c.last_commanded.source == "ps5"
    assert c.last_confirmed is None  # never present cached state as verified
    assert len(r.warnings) == 2  # two bounded readback attempts


def test_readback_disabled():
    r = ctl(display={"readback": False}).select("mac", "r")
    assert r.readback is Readback.DISABLED and not r.verified


def test_set_failure_records_error_and_no_commanded_state():
    b = MockBackend(set_error=BackendTimeoutError("m1ddc did not answer"))
    c = ctl(b)
    with pytest.raises(BackendTimeoutError):
        c.select("dell", "r")
    assert c.last_commanded is None
    assert c.requested.source == "dell"
    assert c.last_error["code"] == "backend_timeout"


def test_no_retry_on_set_failure():
    calls = []

    class Counting(MockBackend):
        def set_input(self, value):
            calls.append(value)
            raise BackendUnavailableError("DDC communication failed")

    with pytest.raises(BackendUnavailableError):
        ctl(Counting()).select("dell", "r")
    assert calls == [27]


def test_ambiguous_display_blocks_switch():
    d = DisplayInfo(index=1, name="A", serial="MOCK0001")
    b = MockBackend(displays=[d, DisplayInfo(index=2, name="B", serial="MOCK0001")])
    with pytest.raises(AmbiguousDisplayError):
        ctl(b).select("dell", "r")
    assert b.set_calls == []


def test_display_absent():
    b = MockBackend(displays=[])
    with pytest.raises(BackendUnavailableError):
        ctl(b).select("dell", "r")


def test_restart_does_not_switch():
    b = MockBackend(initial_input=27)
    c = ctl(b)
    assert b.set_calls == []
    assert c.requested is None and c.last_commanded is None and c.last_confirmed is None


def test_status_live_and_cached():
    b = MockBackend(initial_input=27)
    c = ctl(b)
    s = c.status()
    assert s["hardware"]["verified"] is True and s["hardware"]["current_source"] == "dell"
    assert s["last_commanded"] is None
    b.get_error = BackendUnavailableError("no reply")
    s = c.status()
    assert s["hardware"]["verified"] is False and s["hardware"]["error"] == "backend_unavailable"


def test_repeated_selection_is_safe():
    b = MockBackend()
    c = ctl(b)
    for i in range(3):
        assert c.select("mac", f"r{i}").verified
    assert b.set_calls == [15, 15, 15]


def _run_threads(targets):
    results, errors = {}, {}

    def worker(i, fn):
        try:
            results[i] = fn()
        except Exception as e:  # noqa: BLE001
            errors[i] = e

    threads = [threading.Thread(target=worker, args=(i, fn)) for i, fn in enumerate(targets)]
    for t in threads:
        t.start()
        time.sleep(0.02)  # deterministic arrival order
    for t in threads:
        t.join(10)
    return results, errors


def test_distinct_requests_serialized_in_order():
    b = MockBackend(delay_seconds=0.1)
    c = ctl(b)
    order = ["dell", "mac", "ps5"]
    results, errors = _run_threads([lambda n=n: c.select(n, n) for n in order])
    assert not errors
    assert b.max_concurrency == 1
    assert b.set_calls == [27, 15, 17]  # FIFO: last request wins
    assert b.current == 17


def test_identical_concurrent_requests_coalesced():
    b = MockBackend(delay_seconds=0.2)
    c = ctl(b)
    results, errors = _run_threads([lambda: c.select("ps5", "a"), lambda: c.select("ps5", "b")])
    assert not errors
    assert b.set_calls == [17]
    assert sorted(r.coalesced for r in results.values()) == [False, True]
    assert {r.request_id for r in results.values()} == {"a", "b"}


def test_identical_request_not_coalesced_across_distinct_one():
    """dell (running), mac (queued), dell again: the last dell must execute after mac."""
    b = MockBackend(delay_seconds=0.15)
    c = ctl(b)
    results, errors = _run_threads(
        [lambda: c.select("dell", "1"), lambda: c.select("mac", "2"), lambda: c.select("dell", "3")]
    )
    assert not errors
    assert b.set_calls == [27, 15, 27]
    assert b.current == 27


def test_queue_bound():
    b = MockBackend(delay_seconds=0.3)
    c = ctl(b, server={"max_pending_requests": 2})
    results, errors = _run_threads(
        [lambda: c.select("dell", "1"), lambda: c.select("mac", "2"), lambda: c.select("ps5", "3")]
    )
    assert len(results) == 2
    assert isinstance(errors[2], BusyError)
    assert 17 not in b.set_calls  # rejected request never reached hardware


def test_lock_wait_timeout():
    b = MockBackend(delay_seconds=1.5)
    c = ctl(b, server={"lock_wait_seconds": 1})
    results, errors = _run_threads([lambda: c.select("dell", "1"), lambda: c.select("mac", "2")])
    assert isinstance(errors.get(1), BusyError)
    assert b.set_calls == [27]


def test_fifo_lock_abandoned_ticket_does_not_deadlock():
    lock = FifoLock()
    assert lock.acquire(1)
    assert lock.acquire(0.05) is False  # abandons ticket 1
    lock.release()
    assert lock.acquire(0.5)  # ticket 2 is served despite abandoned ticket 1
    lock.release()
