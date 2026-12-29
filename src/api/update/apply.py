"""Run the multi-step update from the dashboard.

The applier fetches, checks out and resets to the target, then starts
``apply_finish.sh`` in a new session. The finisher refreshes dependencies
and runs migrations while the service is up, then restarts Meshpoint.
WisMesh checks the target's upgrade support before changing the tree.

Dashboard apply intentionally does **not** run full ``install.sh`` (no
``apt-get upgrade`` on every click). Use ``sudo bash scripts/install.sh``
over SSH when release notes require system packages, HAL, or a deep upgrade.

Each synchronous git step is its own subprocess invocation so the dashboard
can stream a running log to the operator and so a step that exits
non-zero stops the chain immediately with the failing step labelled.

Subprocess invocation is delegated to a ``Runner`` callable so tests
inject a fake without needing real git or sudo. In production the
default ``ShellRunner`` shells out via ``subprocess.run`` with
``shell=False`` (each command is already a list of args) and the
working directory pinned to ``/opt/meshpoint``.

The applier captures a pre-update commit SHA before mutating the
working tree so the watchdog can roll back by ``git reset --hard``
if the new build fails to come up healthy.
"""

from __future__ import annotations

import logging
import re
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

import yaml

from src.api.update.identity import IdentityError, prepare_rollback_identity
from src.config import AppConfig
from src.api.dangerous.handlers import (
    schedule_detached_apply_finish,
    schedule_systemctl_restart,
)
from src.api.update.install_status import read_head_full_sha
from src.api.update.rollback_state import (
    DEFAULT_ROLLBACK_STATE_PATH,
    write_rollback_state,
)

logger = logging.getLogger(__name__)


@dataclass
class ApplyAttempt:
    """One step in the apply chain."""

    label: str
    args: list[str]
    cwd: Optional[str] = None
    timeout_seconds: float = 600.0
    detached: bool = False
    finish_script: Optional[str] = None
    verify_oid: bool = False


@dataclass
class ApplyResult:
    """Aggregate result for the whole chain."""

    success: bool
    duration_seconds: float
    pre_update_sha: Optional[str]
    target_branch: str
    failed_step: Optional[str] = None
    log: list[dict] = field(default_factory=list)


# Runner takes the args list and returns ``(returncode, stdout, stderr)``.
Runner = Callable[[list[str], Optional[str], float], tuple[int, str, str]]
StreamCallback = Callable[[str, str, Optional[dict]], None]


def shell_runner(
    args: list[str], cwd: Optional[str], timeout_seconds: float,
) -> tuple[int, str, str]:
    """Default :data:`Runner` -- shells out via ``subprocess.run``."""
    completed = subprocess.run(  # noqa: S603 -- args is a structured list
        args,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )
    return completed.returncode, completed.stdout, completed.stderr


class UpdateApplier:
    """Orchestrate the dashboard-driven update flow."""

    def __init__(
        self,
        *,
        repo_path: str = "/opt/meshpoint",
        install_script: str = "/opt/meshpoint/scripts/install.sh",
        finish_script: str = "/opt/meshpoint/scripts/apply_finish.sh",
        service_name: str = "meshpoint",
        runner: Runner = shell_runner,
        rollback_state_path: Path | None = None,
        wismesh: bool = False,
        config: AppConfig | None = None,
    ) -> None:
        self._repo_path = repo_path
        self._install_script = install_script
        self._finish_script = finish_script
        self._service_name = service_name
        self._runner = runner
        self._wismesh = wismesh
        self._config = config
        self._rollback_state_path = (
            rollback_state_path or DEFAULT_ROLLBACK_STATE_PATH
        )

    def apply(
        self,
        *,
        branch: str,
        on_step: Optional[StreamCallback] = None,
    ) -> ApplyResult:
        """Run the chain end-to-end; return an :class:`ApplyResult`."""
        start = time.time()
        log: list[dict] = []
        pre_sha = self._capture_head_sha()
        pinned = None
        if self._wismesh:
            # The target supplies its own finisher. Reject legacy targets
            # before even replacing the last known rollback pointer.
            # Update this specific tracking ref even on single-branch clones.
            # Another update check could point FETCH_HEAD at a different branch.
            target_ref = f"refs/remotes/origin/{branch}"
            fetch = self._fetch_step(f"+refs/heads/{branch}:{target_ref}")
            log.append(self._run_step(fetch, on_step))
            if log[-1]["returncode"] == 0:
                pinned = self._wismesh_target(target_ref, log, on_step)
            if not pinned:
                return ApplyResult(
                    success=False, duration_seconds=time.time() - start,
                    pre_update_sha=pre_sha, target_branch=branch,
                    failed_step=log[-1]["step"], log=log,
                )
        if pre_sha:
            # Persist before mutating the tree. The apply stream often dies when
            # systemctl restart drops the HTTP connection; route-level persist
            # on the final NDJSON line then never runs.
            if not write_rollback_state(
                pre_sha,
                target_branch=branch,
                path=self._rollback_state_path,
            ):
                logger.error(
                    "apply: rollback state not saved under %s",
                    self._rollback_state_path,
                )
        else:
            logger.error(
                "apply: could not capture pre-update SHA in %s; "
                "dashboard rollback will stay disabled for this run",
                self._repo_path,
            )
        steps = self._build_chain(branch, pinned)
        for step in steps:
            entry = self._run_step(step, on_step)
            log.append(entry)
            if entry["returncode"] != 0:
                return ApplyResult(
                    success=False,
                    duration_seconds=time.time() - start,
                    pre_update_sha=pre_sha,
                    target_branch=branch,
                    failed_step=step.label,
                    log=log,
                )
        return ApplyResult(
            success=True,
            duration_seconds=time.time() - start,
            pre_update_sha=pre_sha,
            target_branch=branch,
            log=log,
        )

    def rollback(
        self,
        *,
        sha: str,
        on_step: Optional[StreamCallback] = None,
    ) -> ApplyResult:
        """Reset the install tree to a prior commit and restart service."""
        start = time.time()
        log: list[dict] = []
        if self._wismesh:
            pinned = self._wismesh_target(sha, log, on_step)
            if not pinned:
                return ApplyResult(
                    success=False, duration_seconds=time.time() - start,
                    pre_update_sha=sha, target_branch="rollback",
                    failed_step=log[-1]["step"], log=log,
                )
            sha = pinned
        cfg = self._config
        if (cfg is not None and cfg.upstream.enabled is True
                and cfg.device.device_id is None and cfg.reporting_device_id):
            # Both dashboard routes share this boundary. The old finisher is
            # already in charge after reset, too late for an ID migration.
            try:
                if not re.fullmatch(r"[0-9a-fA-F]{4,64}", sha):
                    raise IdentityError()
                target = self._resolve_rollback_object(f"{sha}^{{commit}}")
                if not target:
                    raise IdentityError()
                marker = self._resolve_rollback_object(f"{target}:src/provisioned_identity.py")
                prepare_rollback_identity(cfg, supports_sidecar=bool(marker))
                sha = target
            except (OSError, ValueError, yaml.YAMLError, subprocess.TimeoutExpired):
                label = "rollback identity"
                detail = {
                    "command": "Check reporting and radio identity",
                    "returncode": 1,
                    "stdout": "",
                    "stderr": (
                        "Cannot safely preserve the provisioned device ID. "
                        "Use a rollback revision with reporting ID support."
                    ),
                }
                if on_step:
                    on_step(label, "error", detail)
                return ApplyResult(
                    success=False, duration_seconds=time.time() - start,
                    pre_update_sha=sha, target_branch="rollback",
                    failed_step=label, log=[{"step": label, **detail}],
                )
        steps = [
            ApplyAttempt(
                label="git reset",
                args=["sudo", "git", "reset", "--hard", sha],
                cwd=self._repo_path,
            ),
            ApplyAttempt(
                label="upgrade",
                args=["sudo", "bash", self._finish_script],
                timeout_seconds=60,
                detached=True,
                finish_script=self._finish_script,
            ),
        ]
        for step in steps:
            entry = self._run_step(step, on_step)
            log.append(entry)
            if entry["returncode"] != 0:
                return ApplyResult(
                    success=False,
                    duration_seconds=time.time() - start,
                    pre_update_sha=sha,
                    target_branch="rollback",
                    failed_step=step.label,
                    log=log,
                )
        return ApplyResult(
            success=True,
            duration_seconds=time.time() - start,
            pre_update_sha=sha,
            target_branch="rollback",
            log=log,
        )

    def _resolve_rollback_object(self, spec: str) -> str | None:
        rc, out, err = self._runner(
            ["sudo", "git", "rev-parse", "--verify", "--quiet", "--end-of-options", spec],
            self._repo_path, 30,
        )
        if rc == 1 and not err.strip():
            return None
        if rc or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", out.strip()):
            raise IdentityError()
        return out.strip()

    def _fetch_step(self, refspec: str) -> ApplyAttempt:
        return ApplyAttempt(
            label="git fetch",
            args=["sudo", "git", "fetch", "origin", refspec],
            cwd=self._repo_path,
            timeout_seconds=180,
        )

    def _wismesh_target(
        self, ref: str, log: list[dict], on_step: Optional[StreamCallback],
    ) -> str | None:
        """Pin the commit and check for the platform-aware upgrade helper."""
        def resolve(label: str, spec: str) -> str | None:
            step = ApplyAttempt(
                label=label,
                args=["sudo", "git", "rev-parse", "--verify", "--end-of-options", spec],
                cwd=self._repo_path,
                timeout_seconds=30,
                verify_oid=True,
            )
            entry = self._run_step(step, on_step)
            log.append(entry)
            return entry["stdout"].strip() if entry["returncode"] == 0 else None

        commit = resolve("WisMesh target commit", f"{ref}^{{commit}}")
        if not commit or not resolve(
            "WisMesh upgrade support", f"{commit}:scripts/upgrade_platform.py",
        ):
            return None
        return commit

    def _build_chain(
        self, branch: str, pinned: str | None = None,
    ) -> Iterable[ApplyAttempt]:
        if not pinned:
            yield self._fetch_step(branch)
        # Never check out a stale local branch or re-resolve a moving ref
        # between the WisMesh compatibility check and the final hard reset.
        checkout = ["-B", branch, pinned] if pinned else [branch]
        yield from (
            ApplyAttempt(
                label="git checkout",
                args=["sudo", "git", "checkout", "-f", *checkout],
                cwd=self._repo_path,
                timeout_seconds=60,
            ),
            ApplyAttempt(
                label="git reset",
                args=["sudo", "git", "reset", "--hard", pinned or f"origin/{branch}"],
                cwd=self._repo_path,
                timeout_seconds=60,
            ),
            ApplyAttempt(
                label="upgrade",
                args=["sudo", "bash", self._finish_script],
                timeout_seconds=60,
                detached=True,
                finish_script=self._finish_script,
            ),
        )

    def _run_step(
        self, step: ApplyAttempt, on_step: Optional[StreamCallback],
    ) -> dict:
        started_detail = {"command": shlex.join(step.args)}
        if on_step:
            on_step(step.label, "started", started_detail)
        if step.detached:
            if step.finish_script:
                proc = schedule_detached_apply_finish(step.finish_script)
            else:
                proc = schedule_systemctl_restart(self._service_name)
            entry = {
                "step": step.label,
                "command": shlex.join(step.args),
                "returncode": 0,
                "stdout": "",
                "stderr": "",
                "detached": True,
                "pid": proc.pid,
            }
            if on_step:
                on_step(step.label, "completed", _public_step_detail(entry))
            return entry
        try:
            rc, stdout, stderr = self._runner(
                step.args, step.cwd, step.timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            entry = {
                "step": step.label,
                "command": shlex.join(step.args),
                "returncode": -1,
                "stdout": "",
                "stderr": "timeout",
            }
            if on_step:
                on_step(step.label, "error", _public_step_detail(entry))
            return entry
        if step.verify_oid and (
            rc or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", stdout.strip())
        ):
            rc = rc or 1
            stderr = (
                "Cannot verify WisMesh upgrade support in this revision. "
                "Choose a revision with scripts/upgrade_platform.py."
            )
        entry = {
            "step": step.label,
            "command": shlex.join(step.args),
            "returncode": rc,
            "stdout": stdout,
            "stderr": stderr,
        }
        if on_step:
            on_step(
                step.label,
                "completed" if rc == 0 else "error",
                _public_step_detail(entry),
            )
        return entry

    def _capture_head_sha(self) -> Optional[str]:
        if not Path(self._repo_path).exists():
            return None
        try:
            return read_head_full_sha(
                self._repo_path,
                runner=self._runner,
                use_sudo=True,
            )
        except Exception:
            logger.warning(
                "failed to capture pre-update SHA in %s",
                self._repo_path,
                exc_info=True,
            )
        return None


def _public_step_detail(entry: dict) -> dict:
    """Trim step output for NDJSON streaming to the dashboard."""
    detail: dict = {
        "command": entry.get("command", ""),
        "returncode": entry.get("returncode"),
    }
    if entry.get("detached"):
        detail["detached"] = True
        detail["note"] = (
            "Dependency refresh and post-update migrations continue in the "
            "background before the service restarts."
        )
    stdout = (entry.get("stdout") or "").strip()
    stderr = (entry.get("stderr") or "").strip()
    if stdout:
        detail["stdout"] = stdout[-4000:] if len(stdout) > 4000 else stdout
    if stderr:
        detail["stderr"] = stderr[-4000:] if len(stderr) > 4000 else stderr
    return detail
