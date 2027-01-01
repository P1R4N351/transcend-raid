"""Give the disks of a pool time to appear before the pool is started without one of them.

At boot a disk can need many seconds to spin up and to be found. A pool that starts without it is degraded, and the next
monitor run rebuilds its zones on the other drives. mdadm waits as well, for 30 seconds, before it starts an array that
lacks a member."""
import os
from pathlib import Path
import sys
import time

from transcend_sys import TranscendSysError

LABELS = Path("/dev/disk/by-partlabel")
GUIDS = Path("/dev/disk/by-partuuid")
DEFAULT_WAIT_S, MAX_WAIT_S = 30, 3600


def wait_seconds():
    """How long assemble may wait for a drive."""
    raw = os.environ.get("TRANSCENDRAID_DISK_WAIT_SEC", str(DEFAULT_WAIT_S))
    if not raw.isascii() or not raw.isdigit() or int(raw) > MAX_WAIT_S:
        raise TranscendSysError(f"TRANSCENDRAID_DISK_WAIT_SEC must be a whole number from 0 to {MAX_WAIT_S}")
    return int(raw)


def _link(state, drive, part):
    """udev's link to one of the pool's partitions. An old disk can have its label (transcend_sys.is_strange), so the PARTUUID counts where one
    was saved."""
    return GUIDS / part["partuuid"].lower() if part.get("partuuid") else LABELS / f"{state['pool']}_{drive['drive_id']}_p{part['part_num']}"


def absent(state):
    """The drives in service of which udev has not found a partition."""
    return [drive["drive_id"] for drive in state["drives"] if drive["status"] == "online" and drive["partitions"]
            and not any(_link(state, drive, part).exists() for part in drive["partitions"])]


def wait(state, seconds):
    """Return when every drive that was in service is there, or after so many seconds."""
    late = absent(state)
    if late and seconds:
        print(f"waiting up to {seconds} s for {' and '.join(late)} to appear", file=sys.stderr, flush=True)
    for _ in range(seconds):
        if not late:
            break
        time.sleep(1)
        late = absent(state)
