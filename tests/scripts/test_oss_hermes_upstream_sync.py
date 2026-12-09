"""Behavior gates for the automated upstream sync and its installed timer."""

import json
from pathlib import Path
from typing import Callable

import pytest

from scripts.ops import oss_hermes_upstream_sync as sync_module
from scripts.prune_fork_branches import PRE_SYNC_RE

PROD_BASELINE = "1" * 40
MAIN_BASELINE = "2" * 40
NOUS_SHA = "3" * 40
CANDIDATE = "4" * 40
OTHER_SHA = "5" * 40


class FakeRunner:
    def __init__(self, handler: Callable | None = None):
        self.handler = handler or (lambda args, cwd: sync_module.Result(0))
        self.calls: list[list[str]] = []

    def __call__(self, args, cwd=None, check=True):
        args = list(args)
        self.calls.append(args)
        result = self.handler(args, cwd)
        if check and result.returncode:
            raise sync_module.SyncError(f"fake command failed: {args[0]}")
        return result


def make_sync(tmp_path: Path, runner: FakeRunner, **config_overrides):
    receipt = sync_module.Receipt("20261110-020000", "sync/upstream-20261110-020000")
    config = sync_module.Config(
        source=tmp_path / "live", state_root=tmp_path / "state",
        ci_timeout_seconds=0, ci_poll_seconds=0,
        delegation_backoff_seconds=0,
        **config_overrides,
    )
    engine = sync_module.UpstreamSync(
        config, receipt, runner=runner, sleeper=lambda _: None, monotonic=lambda: 0,
    )
    receipt.source_sha = NOUS_SHA
    receipt.target_prod_sha = PROD_BASELINE
    receipt.target_main_sha = MAIN_BASELINE
    return engine


def ci_run(sha=CANDIDATE, status="completed", conclusion="success", branch=None):
    return {
        "databaseId": 100, "url": f"https://example.test/runs/{sha[:8]}",
        "headBranch": branch or "sync/upstream-20261110-020000", "headSha": sha,
        "status": status, "conclusion": conclusion,
    }


def green_handler(runner: FakeRunner, changed_paths="", *, same_tree=False):
    def handle(args, cwd):
        if len(args) >= 3 and args[1] == "rev-parse" and str(args[2]).endswith("^{tree}"):
            spec = args[2].removesuffix("^{tree}")
            baseline = spec in {PROD_BASELINE, MAIN_BASELINE}
            tree = "b" * 40 if same_tree or baseline else "a" * 40
            return sync_module.Result(0, tree + "\n")
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return sync_module.Result(0, CANDIDATE + "\n")
        if args[:3] == ["git", "status", "--porcelain"]:
            return sync_module.Result(0)
        if args[:4] == ["git", "rev-parse", "--verify", "CHERRY_PICK_HEAD"]:
            return sync_module.Result(1)
        if args[:3] == ["git", "rev-parse", "refs/remotes/fork/prod"]:
            landed = any(call[:3] == ["git", "push", "--atomic"] for call in runner.calls)
            return sync_module.Result(0, (CANDIDATE if landed else PROD_BASELINE) + "\n")
        if args[:3] == ["git", "rev-parse", "refs/remotes/fork/main"]:
            landed = any(call[:3] == ["git", "push", "--atomic"] for call in runner.calls)
            return sync_module.Result(0, (CANDIDATE if landed else MAIN_BASELINE) + "\n")
        if args[:3] == ["git", "rev-parse", "refs/remotes/fork/sync/upstream-20261110-020000"]:
            return sync_module.Result(0, CANDIDATE + "\n")
        if args[:3] == ["git", "diff", "--name-only"]:
            return sync_module.Result(0, changed_paths)
        if args[:2] == ["gh", "run"]:
            return sync_module.Result(0, json.dumps([ci_run()]))
        return sync_module.Result(0)
    return handle


@pytest.mark.parametrize("condition,expected", [
    ("missing", "is missing"),
    ("disabled", "is not enabled"),
    ("inactive", "is not active"),
])
def test_check_install_refuses_missing_disabled_or_inactive_timer(condition, expected):
    def handle(args, cwd):
        if args[:2] == ["systemctl", "cat"]:
            failed = condition == "missing" and args[2] == sync_module.UNIT_NAME
            return sync_module.Result(1 if failed else 0, "" if failed else "[Unit]\n")
        if args[:2] == ["systemctl", "is-enabled"]:
            return sync_module.Result(1 if condition == "disabled" else 0,
                                      "disabled\n" if condition == "disabled" else "enabled\n")
        if args[:2] == ["systemctl", "is-active"]:
            return sync_module.Result(1 if condition == "inactive" else 0,
                                      "inactive\n" if condition == "inactive" else "active\n")
        raise AssertionError(args)

    failures = sync_module.check_install(FakeRunner(handle))
    assert any(expected in failure for failure in failures)


def test_check_install_accepts_only_an_enabled_active_timer():
    runner = FakeRunner(lambda args, cwd: sync_module.Result(
        0, "active\n" if args[1] == "is-active" else "enabled\n" if args[1] == "is-enabled" else "[Unit]\n"))
    assert sync_module.check_install(runner) == []
    assert all(call[1] not in {"enable", "start"} for call in runner.calls)


@pytest.mark.parametrize("failed_gate", ["features", "tests"])
def test_failed_local_gate_cannot_reach_candidate_push(tmp_path, failed_gate):
    def handle(args, cwd):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return sync_module.Result(0, CANDIDATE + "\n")
        if args[:4] == ["git", "rev-parse", "--verify", "CHERRY_PICK_HEAD"]:
            return sync_module.Result(1)
        if "scripts/check_fork_features.py" in args and failed_gate == "features":
            return sync_module.Result(1)
        if "scripts/run_tests.sh" in args and failed_gate == "tests":
            return sync_module.Result(1)
        return sync_module.Result(0)

    runner = FakeRunner(handle)
    engine = make_sync(tmp_path, runner)
    with pytest.raises(sync_module.SyncError):
        engine.push_wait_and_stabilize()
    assert not any(call[:2] == ["git", "push"] for call in runner.calls)


def test_clean_green_unrelated_candidate_cannot_reach_any_push(tmp_path):
    def handle(args, cwd):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return sync_module.Result(0, CANDIDATE + "\n")
        if args[:4] == ["git", "rev-parse", "--verify", "CHERRY_PICK_HEAD"]:
            return sync_module.Result(1)
        if args[:3] == ["git", "merge-base", "--is-ancestor"]:
            return sync_module.Result(1)
        return sync_module.Result(0)

    runner = FakeRunner(handle)
    engine = make_sync(tmp_path, runner)
    with pytest.raises(sync_module.SyncError):
        engine.push_wait_and_stabilize()
    assert not any(call[:2] == ["git", "push"] for call in runner.calls)


def test_delegated_reporter_inherits_no_git_write_credentials(tmp_path):
    engine = make_sync(tmp_path, FakeRunner())
    command = engine.delegation_command("port one keep", yolo=True)
    assert command[:11] == [
        "env", "-u", "SSH_AUTH_SOCK", "-u", "GIT_ASKPASS", "-u", "SSH_ASKPASS",
        "-u", "GH_TOKEN", "-u", "GITHUB_TOKEN",
    ]
    assert "GIT_CONFIG_NOSYSTEM=1" in command
    assert any(value.startswith("GIT_CONFIG_GLOBAL=") for value in command)
    assert any(value.startswith("GH_CONFIG_DIR=") for value in command)
    assert any(value.startswith("GIT_SSH_COMMAND=") and "-F /dev/null" in value for value in command)


@pytest.mark.parametrize("status", ["failed", "running"])
def test_health_check_refuses_failed_or_stale_last_receipt(tmp_path, status):
    report = tmp_path / "reports" / "latest.json"
    report.parent.mkdir()
    report.write_text(json.dumps({"status": status}), encoding="utf-8")
    runner = FakeRunner(lambda args, cwd: sync_module.Result(
        0, "active\n" if args[1] == "is-active" else "enabled\n" if args[1] == "is-enabled" else "[Unit]\n"))

    failures = sync_module.check_install(runner, state_root=tmp_path, now=report.stat().st_mtime + 13 * 60 * 60)
    assert failures


@pytest.mark.parametrize("rows", [
    [],
    [ci_run(sha=OTHER_SHA)],
    [ci_run(branch="sync/other-branch")],
    [ci_run(status="completed", conclusion="failure")],
    [ci_run(status="completed", conclusion="cancelled")],
])
def test_missing_stale_mismatched_or_failed_ci_cannot_land(tmp_path, rows):
    runner = FakeRunner()
    engine = make_sync(tmp_path, runner)

    def handle(args, cwd):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return sync_module.Result(0, CANDIDATE + "\n")
        if args[:4] == ["git", "rev-parse", "--verify", "CHERRY_PICK_HEAD"]:
            return sync_module.Result(1)
        if args[:2] == ["gh", "run"]:
            return sync_module.Result(0, json.dumps(rows))
        return sync_module.Result(0)

    runner.handler = handle
    with pytest.raises(sync_module.SyncError):
        engine.qualify_and_land()
    assert not any(call[:3] == ["git", "push", "--atomic"] for call in runner.calls)
    assert not engine.receipt.archive_refs


def test_happy_path_lands_automatically_without_human_approval(tmp_path):
    runner = FakeRunner()
    runner.handler = green_handler(runner)
    engine = make_sync(tmp_path, runner)

    engine.qualify_and_land()

    assert engine.receipt.candidate_sha == CANDIDATE
    assert engine.receipt.ci_run_url == ci_run()["url"]
    assert engine.receipt.tip_verification == {"prod": CANDIDATE, "main": CANDIDATE}
    assert not engine.receipt.manual_flip_required
    assert not any(call[:2] == ["gh", "pr"] for call in runner.calls)
    assert not any(call[0] == "input" for call in runner.calls)


def test_both_archives_precede_atomic_exact_sha_dual_lease_landing(tmp_path):
    runner = FakeRunner()
    runner.handler = green_handler(runner)
    engine = make_sync(tmp_path, runner)

    engine.qualify_and_land()

    archive_index = next(index for index, call in enumerate(runner.calls)
                         if call[:2] == ["git", "push"] and "archive" in " ".join(call))
    land_index = next(index for index, call in enumerate(runner.calls)
                      if call[:3] == ["git", "push", "--atomic"])
    assert archive_index < land_index
    archive = runner.calls[archive_index]
    prod_archive = "archive/prod-pre-sync-2026-11-10"
    main_archive = "archive/main-pre-sync-2026-11-10"
    assert f"{PROD_BASELINE}:refs/heads/{prod_archive}" in archive
    assert f"{MAIN_BASELINE}:refs/heads/{main_archive}" in archive
    assert PRE_SYNC_RE.match(prod_archive)
    assert PRE_SYNC_RE.match(main_archive)
    assert PRE_SYNC_RE.match("archive/prod-pre-sync-20261110-020000") is None
    assert runner.calls[land_index] == [
        "git", "push", "--atomic",
        f"--force-with-lease=refs/heads/prod:{PROD_BASELINE}",
        f"--force-with-lease=refs/heads/main:{MAIN_BASELINE}",
        "fork", f"{CANDIDATE}:refs/heads/prod", f"{CANDIDATE}:refs/heads/main",
    ]


def test_same_day_archive_is_replaced_under_lease(tmp_path):
    previous = "6" * 40
    archive_pushes = {"n": 0}

    def handle(args, cwd):
        if args[:2] == ["git", "push"] and any("pre-sync" in arg for arg in args):
            archive_pushes["n"] += 1
            if archive_pushes["n"] == 1:
                return sync_module.Result(1, "", "non-fast-forward")
            assert f"--force-with-lease=refs/heads/archive/prod-pre-sync-2026-11-10:{previous}" in args
            assert f"--force-with-lease=refs/heads/archive/main-pre-sync-2026-11-10:{previous}" in args
            return sync_module.Result(0)
        if args[:3] == ["git", "rev-parse", "--verify"] and any("pre-sync" in arg for arg in args):
            return sync_module.Result(0, previous + "\n")
        return base(args, cwd)

    runner = FakeRunner()
    base = green_handler(runner)
    runner.handler = handle
    engine = make_sync(tmp_path, runner)

    engine.qualify_and_land()

    assert archive_pushes["n"] == 2
    assert engine.receipt.tip_verification == {"prod": CANDIDATE, "main": CANDIDATE}


def test_actuator_delta_emits_prominent_manual_flip_receipt(tmp_path):
    runner = FakeRunner()
    runner.handler = green_handler(runner, "hermes_cli/update_converge.py\nhermes_cli/update_cmd.py\n")
    engine = make_sync(tmp_path, runner)

    engine.qualify_and_land()
    engine.receipt.status = "landed"
    sync_module.write_report(engine.config.state_root, engine.receipt)

    reports = engine.config.state_root / "reports"
    data = json.loads((reports / "latest.json").read_text(encoding="utf-8"))
    markdown = (reports / "latest.md").read_text(encoding="utf-8")
    assert data["manual_flip_required"] is True
    assert data["actuator_paths"] == ["hermes_cli/update_cmd.py", "hermes_cli/update_converge.py"]
    assert sync_module.MANUAL_FLIP_NOTICE in data["manual_flip_notice"]
    assert markdown.splitlines()[4] == f"**{sync_module.MANUAL_FLIP_NOTICE}**"


def test_candidate_changed_by_ci_reruns_local_and_exact_sha_ci_gates(tmp_path):
    current = {"sha": CANDIDATE}
    fetches = {"count": 0}
    gate_shas = []

    def handle(args, cwd):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return sync_module.Result(0, current["sha"] + "\n")
        if args[:4] == ["git", "rev-parse", "--verify", "CHERRY_PICK_HEAD"]:
            return sync_module.Result(1)
        if "scripts/run_tests.sh" in args:
            gate_shas.append(current["sha"])
        if args[:2] == ["gh", "run"]:
            return sync_module.Result(0, json.dumps([ci_run(sha=current["sha"])]))
        if args[:2] == ["git", "fetch"] and "sync/upstream" in " ".join(args):
            fetches["count"] += 1
        if args[:3] == ["git", "rev-parse", "refs/remotes/fork/sync/upstream-20261110-020000"]:
            remote_sha = OTHER_SHA if fetches["count"] == 1 else current["sha"]
            return sync_module.Result(0, remote_sha + "\n")
        if args[:2] == ["git", "merge"]:
            current["sha"] = OTHER_SHA
        return sync_module.Result(0)

    runner = FakeRunner(handle)
    engine = make_sync(tmp_path, runner)
    engine.push_wait_and_stabilize()

    assert gate_shas == [CANDIDATE, OTHER_SHA]
    assert engine.receipt.candidate_sha == OTHER_SHA
    assert len([call for call in runner.calls if call[:2] == ["gh", "run"]]) == 2


def _prepare_result(args, *, ancestor):
    """SHA and ancestry answers for ``UpstreamSync.prepare`` plus the no-op check."""
    if args[:3] == ["git", "rev-parse", "refs/remotes/nous/main"]:
        return sync_module.Result(0, NOUS_SHA + "\n")
    if args[:3] == ["git", "rev-parse", "refs/remotes/fork/prod"]:
        return sync_module.Result(0, PROD_BASELINE + "\n")
    if args[:3] == ["git", "rev-parse", "refs/remotes/fork/main"]:
        return sync_module.Result(0, MAIN_BASELINE + "\n")
    if args[:3] == ["git", "rev-parse", "HEAD"]:
        return sync_module.Result(0, NOUS_SHA + "\n")
    if args[:4] == ["git", "rev-parse", "--verify", "CHERRY_PICK_HEAD"]:
        return sync_module.Result(1)
    if (len(args) >= 5 and args[:3] == ["git", "merge-base", "--is-ancestor"]
            and args[4] == PROD_BASELINE):
        return sync_module.Result(0 if ancestor else 1)
    if len(args) >= 3 and args[1] == "rev-parse" and str(args[2]).endswith("^{tree}"):
        return sync_module.Result(0, "c" * 40 + "\n")
    return None


def test_unchanged_upstream_does_not_rewrite_tips(tmp_path):
    def handle(args, cwd):
        prepared = _prepare_result(args, ancestor=True)
        if prepared is not None:
            return prepared
        if args[:3] == ["git", "rev-list", "--reverse"]:
            raise AssertionError("re-port started for an unchanged upstream")
        return sync_module.Result(0)

    runner = FakeRunner(handle)
    engine = make_sync(tmp_path, runner)
    engine.run()

    assert engine.receipt.status == "unchanged"
    assert engine.receipt.tip_verification == {"prod": PROD_BASELINE, "main": MAIN_BASELINE}
    assert not any(call[:2] == ["git", "push"] for call in runner.calls)
    assert not any(call[:2] == ["git", "cherry-pick"] for call in runner.calls)
    sync_module.write_report(engine.config.state_root, engine.receipt)
    report = engine.config.state_root / "reports" / "latest.md"
    text = report.read_text(encoding="utf-8")
    assert "tips were not rewritten" in text
    assert "Landing is not verified" not in text


def test_moved_upstream_still_re_ports(tmp_path):
    def handle(args, cwd):
        prepared = _prepare_result(args, ancestor=False)
        if prepared is not None:
            return prepared
        if args[:3] == ["git", "rev-list", "--reverse"]:
            return sync_module.Result(0, f"{'e' * 40}\n")
        if args[:3] == ["git", "cherry", "HEAD"]:
            return sync_module.Result(0, f"+ {args[3]}\n")
        if args[:2] == ["git", "cherry-pick"]:
            return sync_module.Result(1, "", "conflict")
        if args[0] == "env":
            return sync_module.Result(1, "", "delegate stopped")
        return sync_module.Result(0)

    runner = FakeRunner(handle)
    engine = make_sync(tmp_path, runner)
    with pytest.raises(sync_module.SyncError, match="delegation failed"):
        engine.run()
    assert any(call[:2] == ["git", "cherry-pick"] for call in runner.calls)


def test_identical_candidate_tree_does_not_force_lease(tmp_path):
    runner = FakeRunner()
    runner.handler = green_handler(runner, same_tree=True)
    engine = make_sync(tmp_path, runner)

    engine.qualify_and_land()

    assert engine.receipt.status == "unchanged"
    assert engine.receipt.tip_verification == {"prod": PROD_BASELINE, "main": MAIN_BASELINE}
    assert engine.receipt.archive_refs == {}
    assert not any(call[:3] == ["git", "push", "--atomic"] for call in runner.calls)
    assert not any("pre-sync" in arg for call in runner.calls for arg in call)


def test_health_check_accepts_an_unchanged_receipt(tmp_path):
    report = tmp_path / "reports" / "latest.json"
    report.parent.mkdir()
    report.write_text(json.dumps({"status": "unchanged"}), encoding="utf-8")
    runner = FakeRunner(lambda args, cwd: sync_module.Result(
        0, "active\n" if args[1] == "is-active" else "enabled\n" if args[1] == "is-enabled" else "[Unit]\n"))

    failures = sync_module.check_install(
        runner, state_root=tmp_path, now=report.stat().st_mtime + 13 * 60 * 60)
    assert failures == []


def _budget_engine(tmp_path, runner, clock):
    engine = make_sync(tmp_path, runner)
    engine.monotonic = lambda: clock["now"]
    clock["deadline"] = engine.deadline
    return engine


def test_re_port_stops_before_the_next_keep_once_the_budget_is_spent(tmp_path):
    clock = {"now": 0.0, "deadline": 0.0}
    seen = []

    def handle(args, cwd):
        if args[:3] == ["git", "rev-list", "--reverse"]:
            return sync_module.Result(0, f"{'a' * 40}\n{'b' * 40}\n")
        if args[:3] == ["git", "cherry", "HEAD"]:
            return sync_module.Result(0, f"+ {args[3]}\n")
        if args[:2] == ["git", "cherry-pick"]:
            seen.append(args[2])
            clock["now"] = clock["deadline"]
            return sync_module.Result(0)
        if args[:3] == ["git", "status", "--porcelain"]:
            return sync_module.Result(0)
        if args[:4] == ["git", "rev-parse", "--verify", "CHERRY_PICK_HEAD"]:
            return sync_module.Result(1)
        raise AssertionError(args)

    runner = FakeRunner(handle)
    engine = _budget_engine(tmp_path, runner, clock)
    with pytest.raises(sync_module.SyncError, match="10-hour budget"):
        engine.port_kept_commits()
    assert seen == ["a" * 40]


def test_re_port_does_not_delegate_after_the_budget_is_spent(tmp_path):
    clock = {"now": 0.0, "deadline": 0.0}

    def handle(args, cwd):
        if args[:3] == ["git", "rev-list", "--reverse"]:
            return sync_module.Result(0, f"{'c' * 40}\n")
        if args[:3] == ["git", "cherry", "HEAD"]:
            return sync_module.Result(0, f"+ {args[3]}\n")
        if args[:2] == ["git", "cherry-pick"]:
            clock["now"] = clock["deadline"]
            return sync_module.Result(1, "", "conflict")
        raise AssertionError(args)

    runner = FakeRunner(handle)
    engine = _budget_engine(tmp_path, runner, clock)
    with pytest.raises(sync_module.SyncError, match="10-hour budget"):
        engine.port_kept_commits()
    assert not any(call[0] == "env" for call in runner.calls)


def test_yolo_retry_stops_at_the_run_budget(tmp_path):
    clock = {"now": 0.0, "deadline": 0.0}
    hermes_calls = {"n": 0}

    def handle(args, cwd):
        if args[:3] == ["git", "rev-list", "--reverse"]:
            return sync_module.Result(0, f"{'d' * 40}\n")
        if args[:3] == ["git", "cherry", "HEAD"]:
            return sync_module.Result(0, "- equivalent\n")
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return sync_module.Result(0, CANDIDATE + "\n")
        if args[0] == "env":
            hermes_calls["n"] += 1
            clock["now"] = clock["deadline"]
            return sync_module.Result(1, "", "unrecognized argument: --yolo")
        raise AssertionError(args)

    runner = FakeRunner(handle)
    engine = _budget_engine(tmp_path, runner, clock)
    with pytest.raises(sync_module.SyncError, match="10-hour budget"):
        engine.port_kept_commits()
    assert hermes_calls["n"] == 1


def test_command_runner_inherits_and_enforces_the_sync_budget(tmp_path, monkeypatch):
    runner = sync_module.CommandRunner()
    sync_module.UpstreamSync(
        sync_module.Config(source=tmp_path / "live", state_root=tmp_path / "state"),
        sync_module.Receipt("20261110-020000", "sync/upstream-20261110-020000"),
        runner=runner,
        monotonic=lambda: 5.0,
    )
    assert runner.deadline == 5.0 + sync_module.Config().max_run_seconds
    assert runner.monotonic() == 5.0

    captured = {}

    def fake_run(argv, **kwargs):
        captured["timeout"] = kwargs["timeout"]
        return sync_module.subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(sync_module.subprocess, "run", fake_run)
    runner.deadline = 1_000.0
    runner.monotonic = lambda: 700.0
    runner([sync_module.HERMES, "chat", "-q", "port"], None, True)
    assert captured["timeout"] == 300.0

    def refuse(*args, **kwargs):
        raise AssertionError("started after the budget")

    monkeypatch.setattr(sync_module.subprocess, "run", refuse)
    runner.monotonic = lambda: 1_000.0
    with pytest.raises(sync_module.SyncError, match="10-hour budget"):
        runner(["git", "status"], None, True)


def test_delegation_command_forwards_model_provider_and_max_turns(tmp_path):
    engine = make_sync(
        tmp_path, FakeRunner(),
        provider="zai-coding-plan", model="glm-5.3", max_turns=500,
    )
    command = engine.delegation_command("port one keep", yolo=True)
    assert command[:11] == [
        "env", "-u", "SSH_AUTH_SOCK", "-u", "GIT_ASKPASS", "-u", "SSH_ASKPASS",
        "-u", "GH_TOKEN", "-u", "GITHUB_TOKEN",
    ]
    hermes_idx = command.index(sync_module.HERMES)
    assert command[hermes_idx:] == [
        sync_module.HERMES, "--yolo", "chat",
        "--provider", "zai-coding-plan", "-m", "glm-5.3", "--max-turns", "500",
        "-q", "port one keep",
    ]


def test_delegation_retries_failed_and_dirty_attempts_and_logs_output(tmp_path):
    attempts = {"n": 0}
    prompts = []

    def handle(args, cwd):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return sync_module.Result(0, (OTHER_SHA if attempts["n"] == 3 else CANDIDATE) + "\n")
        if args[0] == "env":
            attempts["n"] += 1
            prompts.append(args[-1])
            if attempts["n"] == 1:
                return sync_module.Result(1, "", "HTTP 429 transient")
            return sync_module.Result(0, f"pass {attempts['n']} done", "")
        if args[:3] == ["git", "status", "--porcelain"]:
            return sync_module.Result(0, "M file.py\n" if attempts["n"] == 2 else "")
        if args[:4] == ["git", "rev-parse", "--verify", "CHERRY_PICK_HEAD"]:
            return sync_module.Result(0 if attempts["n"] == 2 else 1)
        return sync_module.Result(0)

    runner = FakeRunner(handle)
    engine = make_sync(tmp_path, runner, max_delegation_attempts=3)
    engine.delegate("a" * 40, "conflict")

    assert attempts["n"] == 3
    assert "Continuation attempt 2/3" in prompts[1]
    assert "Continuation attempt 3/3" in prompts[2]
    log_text = (tmp_path / "state" / "reports" / "20261110-020000.log").read_text(encoding="utf-8")
    assert "HTTP 429 transient" in log_text
    assert "pass 3 done" in log_text


def test_delegation_refuses_silent_drop_and_reapplies_aborted_cherry_pick(tmp_path):
    commit = "a" * 40
    attempts = {"n": 0}

    def handle(args, cwd):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return sync_module.Result(0, CANDIDATE + "\n")
        if args[:3] == ["git", "status", "--porcelain"]:
            return sync_module.Result(0)
        if args[:4] == ["git", "rev-parse", "--verify", "CHERRY_PICK_HEAD"]:
            return sync_module.Result(1)
        if args[0] == "env":
            attempts["n"] += 1
            if attempts["n"] == 1:
                return sync_module.Result(1, "", "crashed after abort")
            return sync_module.Result(0, "nothing to commit", "")
        return sync_module.Result(0)

    runner = FakeRunner(handle)
    engine = make_sync(tmp_path, runner, max_delegation_attempts=2)
    with pytest.raises(sync_module.SyncError, match="without an explicit retirement marker"):
        engine.delegate(commit, "conflict", reapply_cherry_pick=True)
    assert ["git", "cherry-pick", commit] in runner.calls

    # Explicit retirement marker is accepted when clean and exit 0.
    retire_runner = FakeRunner(lambda args, cwd: (
        sync_module.Result(0, CANDIDATE + "\n") if args[:3] == ["git", "rev-parse", "HEAD"]
        else sync_module.Result(1) if args[:4] == ["git", "rev-parse", "--verify", "CHERRY_PICK_HEAD"]
        else sync_module.Result(0, f"Verified contract test.\nRETIRED_COMMIT: {commit}\n") if args[0] == "env"
        else sync_module.Result(0)
    ))
    retire_engine = make_sync(tmp_path, retire_runner, max_delegation_attempts=1)
    retire_engine.delegate(commit, "patch-equivalent")


def test_delegation_retries_after_command_timeout_while_budget_remains(tmp_path):
    attempts = {"n": 0}

    def handle(args, cwd):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return sync_module.Result(0, (OTHER_SHA if attempts["n"] == 2 else CANDIDATE) + "\n")
        if args[:3] == ["git", "status", "--porcelain"]:
            return sync_module.Result(0)
        if args[:4] == ["git", "rev-parse", "--verify", "CHERRY_PICK_HEAD"]:
            return sync_module.Result(1)
        if args[0] == "env":
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise sync_module.subprocess.TimeoutExpired(args, 7200, output="partial", stderr="slow")
            return sync_module.Result(0, "finished on retry")
        return sync_module.Result(0)

    runner = FakeRunner(handle)
    engine = make_sync(tmp_path, runner, max_delegation_attempts=2)
    engine.delegate("b" * 40, "conflict")
    assert attempts["n"] == 2
    log_text = (tmp_path / "state" / "reports" / "20261110-020000.log").read_text(encoding="utf-8")
    assert "Hermes delegation timed out" in log_text


def test_ci_fix_refuses_protected_gate_modifications(tmp_path):
    current = {"sha": CANDIDATE}

    def handle(args, cwd):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return sync_module.Result(0, current["sha"] + "\n")
        if args[:3] == ["git", "status", "--porcelain"]:
            return sync_module.Result(0)
        if args[:4] == ["git", "rev-parse", "--verify", "CHERRY_PICK_HEAD"]:
            return sync_module.Result(1)
        if args[:3] == ["gh", "run", "list"]:
            return sync_module.Result(0, json.dumps([ci_run(sha=CANDIDATE, conclusion="failure")]))
        if args[:3] == ["gh", "run", "view"]:
            return sync_module.Result(0, "FAILED tests/foo.py")
        if args[0] == "env":
            current["sha"] = OTHER_SHA
            return sync_module.Result(0, "edited workflow")
        if args[:4] == ["git", "diff", "--name-only", "--no-renames"]:
            return sync_module.Result(0, ".github/workflows/fork-ci.yml\nscripts/run_tests.sh\n")
        return sync_module.Result(0)

    runner = FakeRunner(handle)
    engine = make_sync(tmp_path, runner, max_ci_rounds=2)
    with pytest.raises(sync_module.SyncError, match="protected qualification gates"):
        engine.push_wait_and_stabilize()
    assert any(call[:4] == ["git", "diff", "--name-only", "--no-renames"] for call in runner.calls)
    assert not any(call[:3] == ["git", "push", "--atomic"] for call in runner.calls)


def test_check_install_verifies_configured_notify_cmd(tmp_path):
    notify = tmp_path / "notify"
    service = f"[Service]\nExecStart=/usr/bin/python3 /usr/local/lib/x.py run --notify-cmd {notify}\n"
    runner = FakeRunner(lambda args, cwd: sync_module.Result(
        0, "active\n" if args[1] == "is-active"
        else "enabled\n" if args[1] == "is-enabled"
        else service if args[2] == sync_module.SERVICE_NAME
        else "[Timer]\n",
    ))

    failures = sync_module.check_install(runner, state_root=tmp_path)
    assert any("not executable" in failure for failure in failures)

    notify.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    notify.chmod(0o755)
    assert sync_module.check_install(runner, state_root=tmp_path) == []


def test_post_land_fork_ci_apply_timeout_does_not_fail_landed_sync(tmp_path):
    runner = FakeRunner()
    base = green_handler(runner)

    def handle(args, cwd):
        if args[0] == "env" and any("fork_ci_apply.sh" in str(arg) for arg in args):
            raise sync_module.SyncError("Upstream sync exceeded its overall 10-hour budget")
        return base(args, cwd)

    runner.handler = handle
    engine = make_sync(tmp_path, runner)
    script = engine.candidate / "scripts" / "fork_ci_apply.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    engine.qualify_and_land()
    assert engine.receipt.tip_verification == {"prod": CANDIDATE, "main": CANDIDATE}


def test_delegation_waits_out_gateway_draining_without_burning_attempts(tmp_path):
    calls = {"n": 0}
    sleeps = []

    def handle(args, cwd):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return sync_module.Result(0, (OTHER_SHA if calls["n"] >= 3 else CANDIDATE) + "\n")
        if args[:3] == ["git", "status", "--porcelain"]:
            return sync_module.Result(0)
        if args[:4] == ["git", "rev-parse", "--verify", "CHERRY_PICK_HEAD"]:
            return sync_module.Result(1)
        if args[0] == "env":
            calls["n"] += 1
            if calls["n"] < 3:
                return sync_module.Result(1, "Gateway draining: service_draining", "")
            return sync_module.Result(0, "ported cleanly")
        return sync_module.Result(0)

    runner = FakeRunner(handle)
    engine = make_sync(tmp_path, runner, max_delegation_attempts=1)
    engine.sleeper = lambda sec: sleeps.append(sec)
    engine.delegate("e" * 40, "conflict")

    assert calls["n"] == 3
    assert sleeps == [20, 20]


def test_failed_ci_round_one_delegates_fix_and_lands_on_round_two(tmp_path):
    current = {"sha": CANDIDATE}
    fixed = {"done": False}
    gate_shas = []

    def handle(args, cwd):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return sync_module.Result(0, current["sha"] + "\n")
        if args[:3] == ["git", "status", "--porcelain"]:
            return sync_module.Result(0)
        if args[:4] == ["git", "rev-parse", "--verify", "CHERRY_PICK_HEAD"]:
            return sync_module.Result(1)
        if "scripts/run_tests.sh" in args:
            gate_shas.append(current["sha"])
        if args[:3] == ["gh", "run", "list"]:
            if current["sha"] == CANDIDATE:
                return sync_module.Result(0, json.dumps([ci_run(sha=CANDIDATE, conclusion="failure")]))
            return sync_module.Result(0, json.dumps([ci_run(sha=OTHER_SHA, conclusion="success")]))
        if args[:3] == ["gh", "run", "view"]:
            return sync_module.Result(0, "FAILED tests/foo.py::test_bar\n")
        if args[0] == "env":
            fixed["done"] = True
            current["sha"] = OTHER_SHA
            return sync_module.Result(0, "committed fix")
        if args[:3] == ["git", "rev-parse", "refs/remotes/fork/sync/upstream-20261110-020000"]:
            return sync_module.Result(0, current["sha"] + "\n")
        return sync_module.Result(0)

    runner = FakeRunner(handle)
    engine = make_sync(tmp_path, runner, max_ci_rounds=2)
    engine.push_wait_and_stabilize()

    assert fixed["done"] is True
    assert gate_shas == [CANDIDATE, OTHER_SHA]
    assert engine.receipt.candidate_sha == OTHER_SHA
    assert engine.receipt.ci_run_url == ci_run(sha=OTHER_SHA)["url"]


def test_send_notification_delivers_for_failed_and_landed_and_skips_unchanged(tmp_path, monkeypatch):
    sent = []

    def fake_run(argv, **kwargs):
        sent.append((argv, kwargs["input"]))
        return sync_module.subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(sync_module.subprocess, "run", fake_run)
    notify = tmp_path / "notify"

    unchanged = sync_module.Receipt("20261110-020000", "sync/upstream-20261110-020000", status="unchanged")
    assert sync_module.send_notification(notify, tmp_path, unchanged) is False
    assert sent == []

    failed = sync_module.Receipt(
        "20261110-020000", "sync/upstream-20261110-020000", status="failed",
        source_sha=NOUS_SHA, target_prod_sha=PROD_BASELINE, error="boom",
    )
    assert sync_module.send_notification(notify, tmp_path, failed) is True
    assert "FAILED" in sent[-1][1] and "boom" in sent[-1][1]

    landed = sync_module.Receipt(
        "20261110-020000", "sync/upstream-20261110-020000", status="landed",
        source_sha=NOUS_SHA, candidate_sha=CANDIDATE, manual_flip_required=True,
    )
    assert sync_module.send_notification(notify, tmp_path, landed) is True
    assert "LANDED" in sent[-1][1] and sync_module.MANUAL_FLIP_NOTICE in sent[-1][1]


def test_prune_old_worktrees_keeps_newest_two_prior_directories(tmp_path):
    worktrees = tmp_path / "state" / "worktrees"
    for name in ("20261001-020000", "20261008-020000", "20261015-020000", "20261022-020000"):
        (worktrees / name).mkdir(parents=True)

    runner = FakeRunner()
    engine = make_sync(tmp_path, runner, keep_worktrees=2)
    engine._prune_old_worktrees()

    remaining = sorted(entry.name for entry in worktrees.iterdir())
    assert remaining == ["20261015-020000", "20261022-020000"]
    assert any(call[:3] == ["git", "worktree", "prune"] for call in runner.calls)


def test_prepare_disables_git_hooks_and_delegation_sets_lefthook_off(tmp_path):
    runner = FakeRunner(lambda args, cwd: _prepare_result(args, ancestor=True) or sync_module.Result(0))
    engine = make_sync(tmp_path, runner)
    engine.prepare()

    assert ["git", "config", "core.hooksPath", "/dev/null"] in runner.calls
    command = engine.delegation_command("port one keep", yolo=True)
    assert "LEFTHOOK=0" in command


@pytest.mark.platforms("posix")
def test_fork_ci_apply_skips_404_workflows_and_disables_remaining(tmp_path):
    import os
    import subprocess

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    disabled_log = tmp_path / "disabled.txt"
    gh_stub = fake_bin / "gh"
    gh_stub.write_text(
        "#!/usr/bin/env bash\n"
        "if [ \"$1\" = workflow ] && [ \"$2\" = list ]; then\n"
        "  printf 'Fork CI\\tactive\\t1\\n'\n"
        "  printf 'Lint (ruff + ty)\\tactive\\t2\\n'\n"
        "  printf 'Deleted Workflow\\tactive\\t3\\n'\n"
        "  printf 'New Upstream Workflow\\tactive\\t4\\n'\n"
        "  exit 0\n"
        "fi\n"
        "if [ \"$1\" = workflow ] && [ \"$2\" = disable ]; then\n"
        "  if [ \"$3\" = 3 ]; then\n"
        "    echo 'HTTP 404: Not Found' >&2\n"
        "    exit 1\n"
        "  fi\n"
        "  echo \"$3\" >> " + repr(str(disabled_log)) + "\n"
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    gh_stub.chmod(0o755)

    script = Path(__file__).resolve().parents[2] / "scripts" / "fork_ci_apply.sh"
    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}", "FORK_CI_REPO": "org/repo"}
    done = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, check=False)

    assert done.returncode == 0, done.stderr
    assert "skip    Deleted Workflow (3: workflow file removed from default branch)" in done.stdout
    assert disabled_log.read_text(encoding="utf-8").splitlines() == ["4"]
