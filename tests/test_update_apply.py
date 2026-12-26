"""Tests for ``UpdateApplier`` using a fake :data:`Runner`.

The applier is unit-testable because subprocess invocation is
delegated; we plug in a recorder runner that returns canned
exit codes and captures the command list for assertion.
"""

from __future__ import annotations

import subprocess
import unittest
from typing import Optional
from unittest.mock import ANY, patch

from src.api.update.apply import UpdateApplier


class _RecorderRunner:
    """Test double for :data:`src.api.update.apply.Runner`."""

    def __init__(self, *, fail_at: Optional[str] = None) -> None:
        self.calls: list[list[str]] = []
        self.cwds: list[Optional[str]] = []
        self._fail_at = fail_at

    def __call__(
        self, args: list[str], cwd: Optional[str], timeout_seconds: float,
    ) -> tuple[int, str, str]:
        self.calls.append(list(args))
        self.cwds.append(cwd)
        if "rev-parse" in args and "HEAD" in args:
            return 0, "abc123\n", ""
        if self._fail_at and self._fail_at in " ".join(args):
            return 1, "", "boom"
        return 0, "ok", ""


class TestUpdateApplier(unittest.TestCase):
    def setUp(self) -> None:
        self.write = self.enterContext(patch("src.api.update.apply.write_rollback_state"))
        self.finish = self.enterContext(patch("src.api.update.apply.schedule_detached_apply_finish"))
        self.finish.return_value.pid = 1234

    def test_apply_persists_rollback_before_git_steps(self) -> None:
        runner = _RecorderRunner()
        applier = UpdateApplier(runner=runner, repo_path=".")
        applier.apply(branch="feat/v0.7.4")
        self.write.assert_called_once_with(
            "abc123", target_branch="feat/v0.7.4", path=ANY,
        )

    def test_apply_runs_full_chain_in_order(self) -> None:
        runner = _RecorderRunner()
        applier = UpdateApplier(runner=runner, repo_path=".")
        result = applier.apply(branch="main")
        self.assertTrue(result.success)
        self.assertEqual(result.target_branch, "main")
        self.assertEqual(result.pre_update_sha, "abc123")
        labels = [entry["step"] for entry in result.log]
        self.assertEqual(
            labels,
            [
                "git fetch",
                "git checkout",
                "git reset",
                "upgrade",
            ],
        )
        joined = " ".join(" ".join(c) for c in runner.calls)
        self.assertNotIn("apply_finish", joined)
        self.assertNotIn("systemctl restart", joined)
        self.assertNotIn("install.sh", joined)
        self.assertTrue(result.log[-1].get("detached"))

    def test_apply_stops_on_first_failure(self) -> None:
        runner = _RecorderRunner(fail_at="checkout")
        applier = UpdateApplier(runner=runner, repo_path=".")
        result = applier.apply(branch="main")
        self.assertFalse(result.success)
        self.assertEqual(result.failed_step, "git checkout")
        labels = [entry["step"] for entry in result.log]
        self.assertEqual(labels, ["git fetch", "git checkout"])

    def test_apply_streams_each_step_via_callback(self) -> None:
        runner = _RecorderRunner()
        applier = UpdateApplier(runner=runner, repo_path=".")
        events: list[tuple[str, str]] = []
        applier.apply(
            branch="main",
            on_step=lambda label, state, detail=None: events.append((label, state)),
        )
        starts = [e for e in events if e[1] == "started"]
        completions = [e for e in events if e[1] == "completed"]
        self.assertEqual(len(starts), 4)
        self.assertEqual(len(completions), 4)

    def test_rollback_runs_reset_then_restart(self) -> None:
        runner = _RecorderRunner()
        applier = UpdateApplier(runner=runner, repo_path=".")
        result = applier.rollback(sha="deadbeef")
        self.assertTrue(result.success)
        steps = [entry["step"] for entry in result.log]
        self.assertEqual(steps, ["git reset", "upgrade"])
        self.assertIn("deadbeef", " ".join(runner.calls[0]))
        self.assertEqual(len(runner.calls), 1)
        self.assertTrue(result.log[-1].get("detached"))

    def test_rollback_failure_returns_failed_step(self) -> None:
        runner = _RecorderRunner(fail_at="reset")
        applier = UpdateApplier(runner=runner, repo_path=".")
        result = applier.rollback(sha="deadbeef")
        self.assertFalse(result.success)
        self.assertEqual(result.failed_step, "git reset")

    def _wismesh_applier(self, *, commit="a" * 40, marker="b" * 40):
        self.calls = []

        def runner(args, cwd, timeout):
            self.calls.append(args)
            if args[2] == "rev-parse":
                if args[-1] == "HEAD":
                    return 0, "c" * 40, ""
                self.assertEqual(args[3:5], ["--verify", "--end-of-options"])
                if args[-1].endswith("^{commit}"):
                    return 0, commit + "\n", ""
                if marker is None:
                    return 128, "", "missing path"
                if marker == "timeout":
                    raise subprocess.TimeoutExpired(args, timeout)
                return 0, marker + "\n", ""
            return 0, "", ""

        return UpdateApplier(runner=runner, repo_path=".", wismesh=True)

    def test_wismesh_apply_checks_target_and_pins_checkout_and_reset(self) -> None:
        applier = self._wismesh_applier()
        sha = "a" * 40
        branch = "feat/v0.8.1"
        def record_write(*args, **kw):
            self.assertEqual(self.calls[-1][-1], f"{sha}:scripts/upgrade_platform.py")
            return True

        self.write.side_effect = record_write
        result = applier.apply(branch=branch)
        self.assertTrue(result.success)
        self.assertEqual([c[2] for c in self.calls], [
            "rev-parse", "fetch", "rev-parse", "rev-parse", "checkout", "reset",
        ])
        self.assertEqual(self.calls[1][3:], ["origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"])
        self.assertEqual(self.calls[2][-1], f"refs/remotes/origin/{branch}^{{commit}}")
        self.assertEqual(self.calls[3][-1], f"{sha}:scripts/upgrade_platform.py")
        self.assertEqual(self.calls[4][3:], ["-f", "-B", branch, sha])
        self.assertEqual(self.calls[5][3:], ["--hard", sha])
        self.write.assert_called_once_with("c" * 40, target_branch=branch, path=ANY)
        self.finish.assert_called_once()

    def test_wismesh_rejects_legacy_or_unverified_apply_and_rollback(self) -> None:
        for options in ({"marker": None}, {"marker": "timeout"}, {"marker": "ok"},
                        {"commit": "not a sha"}):
            for action in ("apply", "rollback"):
                with self.subTest(options=options, action=action):
                    applier = self._wismesh_applier(**options)
                    events = []
                    def record(label, state, detail):
                        events.append((label, state))

                    if action == "apply":
                        result = applier.apply(branch="feat/wismesh-hat", on_step=record)
                    else:
                        result = applier.rollback(sha="ad65606", on_step=record)
                    self.assertFalse(result.success)
                    self.assertEqual(events[-1], (result.failed_step, "error"))
                    self.assertTrue(all(c[2] in ("fetch", "rev-parse") for c in self.calls))
                    self.write.assert_not_called()
                    self.finish.assert_not_called()

    def test_wismesh_failed_fetch_never_uses_a_stale_tracking_ref(self) -> None:
        runner = _RecorderRunner(fail_at="fetch")
        result = UpdateApplier(runner=runner, repo_path=".", wismesh=True).apply(branch="main")
        self.assertFalse(result.success)
        self.assertEqual(result.failed_step, "git fetch")
        self.assertEqual([c[2] for c in runner.calls], ["rev-parse", "fetch"])
        self.write.assert_not_called()
        self.finish.assert_not_called()

    def test_wismesh_rollback_resets_only_to_verified_commit(self) -> None:
        result = self._wismesh_applier().rollback(sha="aaaaaaa")
        self.assertTrue(result.success)
        self.assertEqual(self.calls[0][-1], "aaaaaaa^{commit}")
        self.assertEqual(self.calls[1][-1], "a" * 40 + ":scripts/upgrade_platform.py")
        self.assertEqual(self.calls[2], ["sudo", "git", "reset", "--hard", "a" * 40])
        self.write.assert_not_called()
        self.finish.assert_called_once()


if __name__ == "__main__":
    unittest.main()
