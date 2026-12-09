"""One registry must not relabel another home's checkpointed jobs.

``recover_from_checkpoint`` rewrites the checkpoint, and a multiplexer calls it
once per served profile against the process-global registry. The next profile's
save used to stamp the earlier jobs with its own home and drop the original
rows, so the owning home skipped them and the other gateway could stop them.
"""

import json
import os
from pathlib import Path

import pytest

from hermes_constants import hermes_home_key
from terminal_backends.process_registry import ProcessRegistry, ProcessSession


def _entry(sid: str, home: str) -> dict:
    return {
        "session_id": sid,
        "command": sid,
        "pid": os.getpid(),
        "pid_scope": "host",
        "host_start_time": 1,
        "task_id": sid,
        "owner_home": home,
        "started_at": 1.0,
    }


def _rows(home: Path) -> dict:
    data = json.loads((home / "processes.json").read_text(encoding="utf-8"))
    return {row["session_id"]: row for row in data}


def _prepare(tmp_path: Path, shared: bool) -> tuple[Path, Path]:
    home_a, home_b = tmp_path / "home-a", tmp_path / "home-b"
    home_a.mkdir()
    home_b.mkdir()
    if shared:
        target = tmp_path / "processes.json"
        target.write_text("[]", encoding="utf-8")
        (home_a / "processes.json").symlink_to(target)
        (home_b / "processes.json").symlink_to(target)
    return home_a, home_b


@pytest.mark.parametrize("shared", [False, True])
def test_second_profile_rewrite_keeps_the_first_homes_job(
    tmp_path, monkeypatch, shared
):
    """Recovering profile B into A's registry must leave A's job owned by A."""
    monkeypatch.setattr(
        ProcessRegistry, "_detached_host_fate", lambda self, pid, start: "running"
    )
    home_a, home_b = _prepare(tmp_path, shared)
    key_a, key_b = hermes_home_key(home_a), hermes_home_key(home_b)
    if shared:
        (tmp_path / "processes.json").write_text(
            json.dumps([_entry("proc_home_a", key_a), _entry("proc_home_b", key_b)]),
            encoding="utf-8",
        )
    else:
        (home_a / "processes.json").write_text(
            json.dumps([_entry("proc_home_a", key_a)]), encoding="utf-8"
        )
        (home_b / "processes.json").write_text(
            json.dumps([_entry("proc_home_b", key_b)]), encoding="utf-8"
        )

    registry = ProcessRegistry()
    monkeypatch.setenv("HERMES_HOME", str(home_a))
    assert registry.recover_from_checkpoint() == 1
    monkeypatch.setenv("HERMES_HOME", str(home_b))
    assert registry.recover_from_checkpoint() == 1

    rows_a, rows_b = _rows(home_a), _rows(home_b)
    assert rows_a["proc_home_a"]["owner_home"] == key_a
    assert rows_b["proc_home_b"]["owner_home"] == key_b
    if shared:
        assert rows_a["proc_home_b"]["owner_home"] == key_b
        assert rows_b["proc_home_a"]["owner_home"] == key_a
    else:
        assert set(rows_a) == {"proc_home_a"}
        assert set(rows_b) == {"proc_home_b"}

    # A later gateway for B adopts only B, so it cannot stop A's process.
    later = ProcessRegistry()
    assert later.recover_from_checkpoint() == 1
    assert later.get("proc_home_a") is None
    assert later.get("proc_home_b") is not None

    monkeypatch.setenv("HERMES_HOME", str(home_a))
    owner = ProcessRegistry()
    assert owner.recover_from_checkpoint() == 1
    assert owner.get("proc_home_a") is not None
    assert owner.get("proc_home_b") is None


def test_write_under_another_home_does_not_claim_a_spawned_job(tmp_path, monkeypatch):
    """A job checkpointed under A stays out of B's file when one registry writes both."""
    home_a, home_b = _prepare(tmp_path, shared=False)
    key_a, key_b = hermes_home_key(home_a), hermes_home_key(home_b)
    registry = ProcessRegistry()
    monkeypatch.setenv("HERMES_HOME", str(home_a))
    registry._running["proc_spawned"] = ProcessSession(
        id="proc_spawned",
        command="sleep",
        pid=1,
        pid_scope="host",
        host_start_time=1,
        started_at=1.0,
    )
    registry._write_checkpoint()

    monkeypatch.setenv("HERMES_HOME", str(home_b))
    registry._running["proc_other"] = ProcessSession(
        id="proc_other",
        command="other",
        pid=1,
        pid_scope="host",
        host_start_time=1,
        started_at=1.0,
    )
    registry._write_checkpoint()

    rows_a, rows_b = _rows(home_a), _rows(home_b)
    assert set(rows_a) == {"proc_spawned"}
    assert rows_a["proc_spawned"]["owner_home"] == key_a
    assert set(rows_b) == {"proc_other"}
    assert rows_b["proc_other"]["owner_home"] == key_b
