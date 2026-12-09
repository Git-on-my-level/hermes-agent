"""Running-process checkpoint persistence and PID-safe recovery."""

import json
import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from agent.redact import redact_sensitive_text
from gateway.systemd_scope import _stop_systemd_unit
from hermes_constants import hermes_home_key
from terminal_backends.process_registry_output_log import _exit_path, adoptable_log

if TYPE_CHECKING:
    from terminal_backends.process_registry import ProcessSession

logger = logging.getLogger("terminal_backends.process_registry")


def _belongs_to_home(entry: dict, home: str, mirrored: bool) -> bool:
    owner_home = entry.get("owner_home")
    # Legacy rows have no way to identify their writer. Only read them from
    # the checkpoint's own home, never through a mirror into another home.
    return owner_home == home if owner_home is not None else not mirrored


class ProcessCheckpointMixin:
    _finished: dict[str, "ProcessSession"]

    def _detached_host_fate(self, pid: Optional[int], expected_start: Optional[int]) -> str:
        """Subclass supplies the live PID decision. See ProcessRegistry."""
        raise NotImplementedError

    # ----- Checkpoint (crash recovery) -----

    def _write_checkpoint(self, extra_entries: Optional[list[dict[str, Any]]] = None):
        """Write running process metadata to the checkpoint file atomically."""
        from terminal_backends.process_registry import _checkpoint_path, _CHECKPOINT_FIELDS
        from terminal_backends.hosted_scope import hosted_scope

        # A hosted caller only changes its own agent's records, which are never persisted here, so
        # it has no host change to write: it neither takes the lock nor rewrites this host's file.
        if hosted_scope() is not None:
            return
        from agent.runtime_session_store import is_worker_process
        # Every interpreter on the home writes this file; ``hermes update --force`` sweeps only what
        # the gateway it killed owns (update_cmd_force_stop): a managed worker's jobs are its owner's.
        owner_pid = os.getppid() if is_worker_process() else os.getpid()  # windows-footgun: ok — getppid exists on Windows
        try:
            path = _checkpoint_path()
            home = hermes_home_key(path.parent)
            shared_path = path.resolve()
            with self._lock:
                entries = []
                for s in self._running.values():
                    # A hosted agent's process is not this host's to persist: its record (command,
                    # cwd, owner) stays in memory, whoever triggers the write (scoped or not).
                    if s.exited or s.sandbox_key:
                        continue
                    # One registry holds every served profile. An unowned session is this
                    # writer's (its spawn); a job adopted for another home keeps that home.
                    owner = s.owner_home
                    if not owner:
                        s.owner_home = home
                        owner = home
                    if owner != home:
                        continue
                    # Backfill the start time so recovery can detect PID recycling
                    # even for sessions spawned before this field existed.
                    if s.host_start_time is None and s.pid_scope == "host" and s.pid:
                        s.host_start_time = self._safe_host_start_time(s.pid)
                    entry = {"session_id": s.id, **{f: getattr(s, f) for f in _CHECKPOINT_FIELDS}}
                    # Redact inline credentials before persisting (~/.hermes/processes.json).
                    # Recovery uses command only for display (adoption re-validates the
                    # PID, never re-runs it), so masking is lossless.
                    # See #77484.
                    entry["command"] = redact_sensitive_text(s.command, code_file=True)
                    entry["owner_task_id"] = s.owner_task_id or s.task_id
                    entry["owner_pid"] = owner_pid
                    entry["owner_home"] = owner
                    entries.append(entry)
                if extra_entries:
                    tracked_ids = {item.get("session_id") for item in entries}
                    entries.extend(item for item in extra_entries if item.get("session_id") not in tracked_ids)
                finished = set(self._finished)
                known = {*self._running, *finished}
            from hermes_cli.active_sessions import _FileLock
            from utils import atomic_json_write
            # Task homes can mirror one checkpoint. Lock the common target and
            # preserve other homes' records alongside worker output-log handoffs.
            with _FileLock(shared_path.with_name(shared_path.name + ".lock")):
                entries.extend(self._retained_checkpoint_entries(
                    shared_path, known, finished, home, path.is_symlink()))
                atomic_json_write(path, entries)
        except Exception as e:
            logger.debug("Failed to write checkpoint file: %s", e, exc_info=True)

    def _retained_checkpoint_entries(
        self, path: Path, known: set[str], finished: set[str], home: str, mirrored: bool,
    ) -> list[dict[str, Any]]:
        """Keep other homes' rows and this home's outstanding worker handoffs.

        Multiplexed recovery tracks every served home in one registry. A session id
        already in memory is not enough to drop another home's row: the writer's
        copy would replace the real owner. A finished session is gone, so drop it.
        """
        try:
            on_disk = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return []
        retained = []
        for entry in on_disk:
            if not isinstance(entry, dict):
                continue
            sid = entry.get("session_id")
            own = _belongs_to_home(entry, home, mirrored)
            if sid in known and (own or sid in finished):
                continue
            if not own:
                retained.append(entry)
                continue
            log = adoptable_log(entry.get("output_log"))
            if log and Path(log).exists() and (
                _exit_path(log).exists()
                or self._detached_host_fate(entry.get("pid"), entry.get("host_start_time")) == "running"
            ):
                retained.append(entry)
        return retained

    def recover_from_checkpoint(self) -> int:
        """On gateway startup, probe PIDs from the checkpoint file; returns how many
        were recovered as detached sessions."""
        from terminal_backends.process_registry import (
            ProcessSession, _CHECKPOINT_FIELDS, _checkpoint_path,
            _CHECKPOINT_DEFAULTS, _WATCHER_ROUTE_KEYS,
        )
        # This host adopts what a crashed predecessor left running, so the jobs it starts must
        # survive its own crash for the next one: they stay out of the owner-death supervisor.
        self._jobs_outlive_host = True
        checkpoint_path = _checkpoint_path()
        if not checkpoint_path.exists():
            return 0
        try:
            entries = json.loads(checkpoint_path.read_text(encoding="utf-8-sig"))
        except Exception:
            return 0
        recovered = 0
        unresolved_scope_entries: list[dict[str, Any]] = []
        home = hermes_home_key(checkpoint_path.parent)
        mirrored = checkpoint_path.is_symlink()
        for entry in entries:
            # Another task's gateway must keep ownership even when both
            # gateways use the same session key and physical checkpoint.
            if not _belongs_to_home(entry, home, mirrored):
                continue
            pid, pid_scope = entry.get("pid"), entry.get("pid_scope", "host")
            if not pid:
                continue
            # The registry is process-global, so every profile's checkpoint carries every live
            # process; a multiplexer recovering several homes must adopt each session once.
            with self._lock:
                already_tracked = entry.get("session_id") in self._running
            if already_tracked:
                continue
            if pid_scope != "host":  # in-sandbox PIDs mean nothing once the env handle is gone
                logger.info(
                    "Skipping recovery for non-host process: %s (pid=%s, scope=%s)",
                    entry.get("command", "unknown")[:60], pid, pid_scope)
                continue
            # Alive and still ours: re-attach. A start-time probe that cannot
            # be read is not proof the PID was reused — dropping it would leave
            # a live child unsupervised, and marking it exited would invent a
            # completion. A positive mismatch means the number was recycled:
            # do not adopt it and do not signal it.
            fate = self._detached_host_fate(pid, entry.get("host_start_time"))
            # A worker spawn's output log and recorded exit outlive both the spawner and the PID,
            # so its reader decides the outcome (a recycled PID is never signalled: fate != running).
            log = adoptable_log(entry.get("output_log"))
            if log:
                fate = "running"
            if fate == "reused":
                logger.info(
                    "Not recovering session %s: pid %d is alive but its "
                    "start time no longer matches — PID was recycled onto "
                    "an unrelated process; refusing to adopt or signal it.",
                    entry.get("session_id", "?"), pid)
                continue
            if fate != "running":
                systemd_unit = entry.get("systemd_unit", "")
                if systemd_unit and not _stop_systemd_unit(systemd_unit):
                    logger.warning(
                        "Could not reap persisted scope %s for dead wrapper pid %s; "
                        "retaining checkpoint entry for the next startup",
                        systemd_unit, pid)
                    unresolved_scope_entries.append(entry)
                continue
            fields = {f: entry.get(f, _CHECKPOINT_DEFAULTS[f]) for f in _CHECKPOINT_FIELDS}
            fields.update(
                command=entry.get("command", "unknown"),
                owner_task_id=entry.get("owner_task_id", "") or entry.get("task_id", ""),
                started_at=entry.get("started_at", time.time()), sandbox_key=entry.get("sandbox_key", ""))
            # detached: no Popen handle, but can report status + kill; a worker spawn's output log
            # (and recorded exit) outlives its spawner, so tail it from the start.
            fields["output_log"] = log
            session = ProcessSession(id=entry["session_id"], detached=True, **fields)
            # Pin the adopting home before the session is visible to the next profile's
            # rewrite. ``owner_home`` is absent on legacy rows; this home just claimed them.
            session.owner_home = entry.get("owner_home") or home
            if session.output_log:
                self._track_started(session, self._log_reader_loop, f"proc-log-reader-{session.id}")
            else:
                with self._lock:
                    self._running[session.id] = session
            recovered += 1
            logger.info("Recovered detached process: %s (pid=%d)", session.command[:60], pid)
            # Re-enqueue watcher so gateway can resume notifications
            if session.watcher_interval > 0:
                self.pending_watchers.append({
                    "session_id": session.id,
                    "check_interval": session.watcher_interval,
                    "session_key": session.session_key,
                    **{key: getattr(session, f"watcher_{key}") for key in _WATCHER_ROUTE_KEYS},
                    "notify_on_complete": session.notify_on_complete,
                    "parent_session_id": session.parent_session_id,
                })
        self._write_checkpoint(extra_entries=unresolved_scope_entries)
        return recovered
