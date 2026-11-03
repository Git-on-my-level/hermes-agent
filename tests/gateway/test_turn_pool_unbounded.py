"""An accepted turn must never queue behind other turn bodies on the gateway's turn pool.

A turn body holds its executor thread for the whole turn (every tool call blocks). With a finite
pool (it was 10 threads), a burst of turns after a restart (resumed sessions plus new messages)
filled it, and every later turn, including the user's next message, waited in the executor queue
for minutes with no log line naming the wait. Concurrency is bounded by one live turn per session
(plus turns abandoned by the inactivity timeout), not by the pool.
"""

from __future__ import annotations

import threading

import pytest

from gateway.run import GatewayRunner


def _runner():
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._executor_lock = threading.Lock()
    runner._executor = None
    runner._housekeeping_executor = None
    runner._executor_closing = False
    return runner


def test_a_new_turn_starts_while_many_are_parked():
    runner = _runner()
    release = threading.Event()
    parked = threading.Semaphore(0)

    def parked_body():
        parked.release()
        assert release.wait(30)

    ex = runner._get_executor()
    try:
        for _ in range(40):
            ex.submit(parked_body)
        for _ in range(40):
            assert parked.acquire(timeout=10), "a parked body never started"
        started = threading.Event()
        ex.submit(started.set)
        assert started.wait(2), "the 41st turn body queued behind 40 parked ones"
    finally:
        release.set()
        runner._shutdown_executor(drain_timeout=5)


def test_failed_thread_start_leaves_nothing_for_shutdown_to_join(monkeypatch):
    import asyncio

    runner = _runner()
    wedge = threading.Event()
    entered = threading.Event()

    def wedged():
        entered.set()
        assert wedge.wait(30)

    ex = runner._get_executor()
    ex.submit(wedged)
    assert entered.wait(5)

    # At the OS thread limit Thread.start raises. A loop-side submit stays nonblocking:
    # the starter thread does the start and the Future carries the failure.
    # An unstarted thread must not be registered, or shutdown's join() raises and
    # skips the quiesce decision. (An off-loop submit deliberately surfaces the
    # same failure to its caller — see _UnboundedThreadExecutor.submit.)
    ran = []

    def refuse(self):
        raise RuntimeError("can't start new thread")

    async def failing_submit_on_loop():
        import asyncio

        with monkeypatch.context() as m:
            m.setattr(threading.Thread, "start", refuse)
            failed = ex.submit(lambda: ran.append("body"))
            error = failed.exception(timeout=5)  # the starter pays the refusal inside the patch window
        return failed, error

    _, error = asyncio.run(failing_submit_on_loop())
    assert isinstance(error, RuntimeError)
    assert "can't start new thread" in str(error)
    assert ran == []
    assert all(thread.ident is not None for thread in ex._threads)
    # Release first and give a real deadline so the drain joins EVERY registered thread,
    # whatever the set's iteration order; a leftover unstarted one then always raises.
    wedge.set()
    assert runner._shutdown_executor(drain_timeout=5) == 0
