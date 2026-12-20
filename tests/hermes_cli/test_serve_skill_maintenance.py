"""Exercise the real periodic maintenance loop with isolated on-disk state."""
import asyncio
import time
from contextlib import asynccontextmanager, suppress
from types import SimpleNamespace

import pytest

from tests.waiting import async_wait_until


@asynccontextmanager
async def _maintenance_ticks(monkeypatch):
    """Release one real sweep per call and wait for it to reach the next interval."""
    from hermes_cli import web_server_sessions

    waiting, resume = asyncio.Event(), asyncio.Event()

    async def interval(_delay):
        waiting.set()
        await resume.wait()
        resume.clear()

    async def tick():
        waiting.clear()
        resume.set()
        await asyncio.wait_for(waiting.wait(), timeout=8)

    # Only gate this module's timer. The sweep still runs on the normal worker thread.
    monkeypatch.setattr(web_server_sessions, "asyncio", SimpleNamespace(
        sleep=interval, to_thread=asyncio.to_thread))
    task = asyncio.create_task(web_server_sessions._auto_archive_ticker_loop())
    try:
        await asyncio.wait_for(waiting.wait(), timeout=8)
        yield tick
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def _wait_for_summary():
    from agent.curator import load_state

    # run_count is persisted before the background report finishes.
    await async_wait_until(lambda: "consolidation off" in (load_state().get("last_run_summary") or ""),
                           what="terminal curator summary")


@pytest.mark.asyncio
async def test_removed_sessions_keep_profile_idle_watermark(tmp_path, monkeypatch):
    from pathlib import Path

    import tui_gateway.server as gateway
    from agent.curator import load_state, save_state
    from hermes_cli import web_server_sessions

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / "skills").mkdir()
    (tmp_path / "config.yaml").write_text(
        "curator:\n  enabled: true\n  interval_hours: 168\n"
        "  min_idle_hours: 0.002\n  prune_builtins: false\n", encoding="utf-8")
    save_state({"last_run_at": "2020-01-01T00:00:00+00:00", "run_count": 0})
    started = now = 1000.0
    monkeypatch.setattr(web_server_sessions, "time", SimpleNamespace(
        time=lambda: now, monotonic=time.monotonic))
    async with _maintenance_ticks(monkeypatch) as tick:
        try:
            # The server is old enough to run. Only recent profile activity can defer it.
            now += 3600
            for reason in ("tui_close", "ws_orphan_reap"):
                with gateway._sessions_lock:
                    gateway._sessions["watermark"] = {
                        "last_active": now, "running": False, "profile_home": str(tmp_path)}
                assert gateway._close_session_by_id("watermark", end_reason=reason)
                now += 1
                assert web_server_sessions._skill_maintenance_idle_for(started) == 1
            # A running sibling must not prevent a sweep once our 7.2s threshold passes.
            with gateway._sessions_lock:
                gateway._sessions["other-profile"] = {
                    "running": True, "profile_home": str(tmp_path / "other")}
            assert web_server_sessions._skill_maintenance_idle_for(started) == 1
            await tick()
            assert load_state()["run_count"] == 0
            now += 7
            await tick()
            await _wait_for_summary()
            assert load_state()["run_count"] == 1
        finally:
            with gateway._sessions_lock:
                gateway._sessions.pop("other-profile", None)
                gateway._sessions.pop("watermark", None)


@pytest.mark.asyncio
async def test_serve_timer_runs_due_curator_once_and_honors_pause(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "skills").mkdir()
    (tmp_path / "config.yaml").write_text(
        "curator:\n  enabled: true\n  consolidate: false\n  interval_hours: 168\n"
        "  min_idle_hours: 0\n  prune_builtins: false\n", encoding="utf-8")
    from agent.curator import load_state, save_state, set_paused

    save_state({"last_run_at": "2020-01-01T00:00:00+00:00", "run_count": 0, "paused": True})
    async with _maintenance_ticks(monkeypatch) as tick:
        await tick()
        assert load_state()["run_count"] == 0
        # Active turns must suppress maintenance even with a zero idle threshold.
        import tui_gateway.server as gateway
        with gateway._sessions_lock:
            gateway._sessions["maintenance-test"] = {"running": True}
        try:
            set_paused(False)
            await tick()
            assert load_state()["run_count"] == 0
        finally:
            with gateway._sessions_lock:
                gateway._sessions.pop("maintenance-test", None)
        await tick()
        await _wait_for_summary()
        await tick()  # A further eligible idle tick must honor the 168-hour interval.
        state = load_state()
        assert state["run_count"] == 1
        assert "consolidation off" in state["last_run_summary"]
