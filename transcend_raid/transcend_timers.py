#!/usr/bin/env python3
"""Start a pool's systemd timers after init and assemble, and stop them after destroy."""
from __future__ import annotations

import os
from typing import Any, Callable

from transcend_ops import DEFAULT_STATE_DIR
from transcend_sys import TranscendSysError, run_cmd

# The timers' services check the pools in this directory. A wrapper that passes its own --state-dir names it here.
TIMER_STATE_DIR_ENV = "TRANSCENDRAID_TIMER_STATE_DIR"
# Present only while systemd is the init system (sd_booted(3)); absent in a chroot or a build container.
SYSTEMD_RUN_DIR = "/run/systemd/system"
UNIT_KINDS = ("monitor", "scrub")
SYSTEMCTL_TIMEOUT_S = 120
MAX_STEPS = 4


def timer_units(pool: str) -> list[str]:
    """Return the pool's timer unit names, monitor first."""
    assert pool, "pool required"
    return [f"transcendraid-{kind}@{pool}.timer" for kind in UNIT_KINDS]


def timers_state_dir() -> str:
    """Return the state directory whose pools the timers' services check."""
    return os.environ.get(TIMER_STATE_DIR_ENV) or DEFAULT_STATE_DIR


def skip_reason(state_dir: str, loop_only: bool) -> str | None:
    """Return why the command leaves the pool's timers alone, or None when it starts or stops them."""
    assert state_dir, "state_dir required"
    if loop_only:
        return "loop-only test pool"
    if not os.path.isdir(SYSTEMD_RUN_DIR):
        return "systemd is not running"
    timer_dir = timers_state_dir()
    if os.path.realpath(state_dir) != os.path.realpath(timer_dir):
        # A pool of the same name in the timers' directory may be in service: its timers are not this pool's.
        return f"the timers check the pools in {timer_dir}"
    return None


def _systemctl(args: list[str], run: Callable[..., Any]) -> str | None:
    """Run one systemctl command; return None when it succeeds, otherwise what went wrong."""
    argv = ["systemctl", *args]
    try:
        proc = run(argv, check=False, timeout=SYSTEMCTL_TIMEOUT_S)
    except (TranscendSysError, OSError) as exc:
        return f"{' '.join(argv)}: {exc}"
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        reason = f": {lines[0].strip()}" if lines else ""  # a hint to read the logs may follow it
        return f"{' '.join(argv)} exited {proc.returncode}{reason}"
    return None


def _apply(steps: list[list[str]], action: str, units: list[str], run: Callable[..., Any]) -> dict[str, Any]:
    """Run the systemctl steps in order; the first that fails ends the sequence."""
    assert 0 < len(steps) <= MAX_STEPS, "between one and MAX_STEPS steps"
    for args in steps:
        error = _systemctl(args, run)
        if error:
            return {"action": "failed", "error": error, "units": units}
    return {"action": action, "units": units}


def start_pool_timers(pool: str, state_dir: str, loop_only: bool, run: Callable[..., Any] = run_cmd) -> dict[str, Any]:
    """Start the pool's timers, as boot-time assembly does; otherwise they would wait for the next boot."""
    units = timer_units(pool)
    reason = skip_reason(state_dir, loop_only)
    if reason:
        return {"action": "skipped", "reason": reason, "units": units}
    # --no-block: assembly can run early in boot, before the timers' own dependencies are up.
    return _apply([["start", "--no-block", *units]], "started", units, run)


def stop_pool_timers(pool: str, state_dir: str, loop_only: bool, run: Callable[..., Any] = run_cmd) -> dict[str, Any]:
    """Stop and disable the pool's timers, end a run that started during the command, and clear its failure."""
    units = timer_units(pool)
    reason = skip_reason(state_dir, loop_only)
    if reason:
        return {"action": "skipped", "reason": reason, "units": units}
    # A pattern matches loaded units only, so a service that never ran is not an error.
    services = f"transcendraid-*@{pool}.service"
    steps = [["disable", "--now", *units], ["stop", services], ["reset-failed", services]]
    return _apply(steps, "stopped", units, run)
