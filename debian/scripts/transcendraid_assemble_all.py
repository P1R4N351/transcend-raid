#!/usr/bin/python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (c) 2026 PiSCES - The Piranesi-Satraj Composite Expert System.
"""Assemble and mount every TranscendRAID pool that has saved state, then start its timers.

Runs once at boot from transcendraid-assemble.service, before the appliance
middleware starts its sharing services, so no share exports an empty mount
point. Exits 1 if any pool could not be mounted; the others are still
mounted.
"""
import json
import os
import re
import subprocess
import sys

STATE_DIR = os.environ.get('TRANSCENDRAID_STATE_DIR', '/data/subsystems/transcendraid')
TRANSCENDRAID = '/usr/sbin/transcendraid'
SYSTEMCTL = '/usr/bin/systemctl'
POOL_NAME_RE = re.compile(r'^[a-z][a-z0-9_-]{1,31}$')
STATE_SCHEMA = 'transcendraid.pool/v1'
# TranscendRAID writes at most a state file, a lock and per-zone grow backups per pool.
MAX_STATE_ENTRIES = 4096


def log(message):
    print(message, flush=True)


def saved_pools(state_dir):
    """Return [(name, mountpoint)] for each valid pool state file, sorted by name."""
    try:
        entries = sorted(os.listdir(state_dir))
    except FileNotFoundError:
        return []
    if len(entries) > MAX_STATE_ENTRIES:
        raise RuntimeError(f'{state_dir} holds {len(entries)} entries, more than the {MAX_STATE_ENTRIES} expected')
    pools = []
    for entry in entries:
        name = entry[:-len('.json')] if entry.endswith('.json') else ''
        if entry.startswith('.') or not POOL_NAME_RE.fullmatch(name):
            continue
        try:
            with open(os.path.join(state_dir, entry), encoding='utf-8') as f:
                state = json.load(f)
        except (OSError, ValueError) as e:
            log(f'{name}: unreadable state file: {e}')
            continue
        if not isinstance(state, dict) or state.get('schema') != STATE_SCHEMA or state.get('pool') != name:
            log(f'{name}: {entry} is not a TranscendRAID pool state; skipped')
            continue
        mountpoint = state.get('mountpoint')
        if not isinstance(mountpoint, str) or not mountpoint.startswith('/'):
            log(f'{name}: saved state has no absolute mountpoint; skipped')
            continue
        pools.append((name, mountpoint))
    return pools


def main():
    failures = 0
    for name, mountpoint in saved_pools(STATE_DIR):
        if os.path.ismount(mountpoint):
            log(f'{name}: already mounted at {mountpoint}')
        else:
            log(f'{name}: assembling and mounting at {mountpoint}')
            argv = [TRANSCENDRAID, '--state-dir', STATE_DIR, '--json', 'assemble', '--pool', name,
                    '--mountpoint', mountpoint]
            if subprocess.run(argv, stdin=subprocess.DEVNULL).returncode != 0:
                failures += 1
                log(f'{name}: assembly failed; the pool stays unmounted')
                continue
        timers = [f'transcendraid-monitor@{name}.timer', f'transcendraid-scrub@{name}.timer']
        if subprocess.run([SYSTEMCTL, 'start', '--no-block', *timers], stdin=subprocess.DEVNULL).returncode != 0:
            log(f'{name}: could not start {", ".join(timers)}')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
