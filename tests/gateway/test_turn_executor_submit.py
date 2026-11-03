"""Turn-executor submit/shutdown invariants that hold across the starter-thread design.

The dispatcher-era tests this file carried (submit returns while another worker's
``Thread.start`` is in flight, ``_start_registered``/``_dispatch`` gates) were superseded
by the starter-thread redesign: the equivalent contracts live in
``tests/gateway/test_turn_executor_reuse.py`` (a starting worker is counted by the drain;
queued cold starts are dropped) and ``tests/gateway/test_turn_pool_unbounded.py``
(a failed start fails the future without stranding an unregistered thread).
"""

from __future__ import annotations

import threading
import time

from gateway.turn_executor import _UnboundedThreadExecutor


def test_shutdown_observes_a_worker_that_is_still_starting():
    release = threading.Event()
    executor = _UnboundedThreadExecutor(thread_name_prefix="hermes-gateway")
    try:
        future = executor.submit(lambda: release.wait(2))
        for _ in range(50):
            if executor._threads:
                break
            time.sleep(0.01)
        executor.shutdown(wait=False, cancel_futures=True)
        assert any(thread.name.startswith("hermes-gateway_") for thread in executor._threads)
        release.set()
        assert future.result(timeout=2) is True
    finally:
        release.set()
        executor.shutdown(wait=True)


def test_submit_after_shutdown_is_refused():
    executor = _UnboundedThreadExecutor(thread_name_prefix="hermes-gateway")
    executor.shutdown(wait=True)
    try:
        executor.submit(lambda: None)
    except RuntimeError as exc:
        assert "shutdown" in str(exc)
    else:
        raise AssertionError("submit after shutdown was accepted")
