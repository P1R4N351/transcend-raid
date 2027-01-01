# Upstream

`transcend_raid/` is TranscendRAID as of commit `726aade04287da669013f65f1aef234cfd9d3c7b` of the PiSCES internal
repository (path `skills/transcend-raid`): 0.2.0 beta 3's commit
`49b98ac1787a31440c499152b56ab19f77affe00`, with the fixes for
used disks, out-of-date copies and false alarms on top. 0.2.0 beta 2
was commit `71a55988cf150e29a83b5d8ee2b804bf1f5ac2d5`, 0.2.0 beta 1 commit
`1be51a34d1ee6214ec084185b3689daef863007a`, 0.1.x commit
`230bc3c93c271a200abb20a33164dad63240dab3`.

The import changes no behaviour except the device guard:

| Change | Why |
| --- | --- |
| `SKILL.md` and `SKILL.executive.md` are left out. `README.md` and `docs/OPERATIONS.md` replace them, and `test_bare_recovery.py` reads the recovery procedure from `README.md`. | They are written for an internal index. |
| Comments, docstrings, test names and three test file names lose internal references. | They point to a tracker that is not public. |
| One check in `test_code_hygiene.py` is left out. | It only concerns the internal source. |
| The device guard admits NVMe (`/dev/nvme*`) and virtio (`/dev/vd*`) disks, and refuses every md array (`/dev/md*`) instead of `/dev/md0` only. The refusal of one internal array's drive model is removed. | The internal guard protects one host's system disks and would refuse ordinary NVMe pools. On an appliance the middleware already refuses boot and ZFS disks before it calls the tool. |

Packaging in this repository:

| Change | Why |
| --- | --- |
| Pool state defaults to `/data/subsystems/transcendraid` (wrapper script, no source change). The wrapper also names that directory in `TRANSCENDRAID_TIMER_STATE_DIR`. | Appliance upgrades carry `/data` forward and replace `/var/lib`. The timers' services read that directory, and `init`, `assemble` and `destroy` start or stop a pool's timers only for a pool kept there. |
| Boot-time assembly unit (`transcendraid-assemble.service`), with default dependencies and no start timeout. | Assembles pools on systems without the TranscendNAS middleware and starts every pool's timers. On TranscendNAS the middleware assembles pools during its boot-time pool import, before shares are exported. Mounting a large pool can take many minutes; each step has its own deadline. |

## Test evidence

For this version:

- `2315 passed, 1 skipped` in the package build (Debian 13, Python 3.13.5,
  pytest 8.3.5, mdadm 4.4, btrfs-progs 6.14). The skipped test checks
  `SKILL.executive.md`, which this repository leaves out. The suite also passes
  with unclosed files and unraisable exceptions turned into errors.
- `mutate_transcendraid.py`: each of its 3110 changes to the code makes the
  suite fail, and the neutral change does not. Up to 0.2.0 beta 3 this could
  not show a gap: one test compares the source text with the table of changes,
  so it failed for every change. The checker now leaves such tests out while a
  change is in place. Beta 3's result, 1274 of 1274, was checked again this
  way and holds.
- Virtual machines (Debian 13, Linux 6.12, mdadm 4.4; virtio, NVMe and SATA
  disks): 107 runs passed every check, 6,371 in all. They unplug drives and
  exchange disks while commands work, kill commands, cut the power, and start
  the machine again with other sets of drives. Then they compare the files and
  the state of the pool, and in many steps the parity. 14 of the runs used the
  code of this version, the others development versions shortly before it. The
  faults that such runs showed are fixed in this version, except the limits
  that `README.md` names.
- A simulation of md, mdadm and the disks (not in this repository): 123,000
  random histories of commands, interruptions, and lost, returned and exchanged
  disks, and 47,629 systematic ones in which drives drop out at every step
  while a nearly full pool is changed. No file was lost. 48 of the random ones
  did not end by themselves. Each was looked at, and none is a fault of the
  program: for example, a part of the pool had lost more drives than it can do
  without.

From 0.2.0 beta 2:

- `set-redundancy` ran in virtual machines on loop devices (Linux 7.0), with md
  `start_ro` set to 0 and to 1. It was killed after each of its 82 commands,
  with and without a power cycle, and cut at chosen moments. 231 of 231 runs
  with `start_ro=0` and 184 of 184 with `start_ro=1` ended as intended.
- On a Debian 13 machine (Linux 6.12, mdadm with `start_ro=1`), the power was
  cut during `set-redundancy` in 72 trials, 78 cuts in all. After 17 of the
  cuts a new array had been built and was not yet part of the filesystem. All
  72 ended as intended. The same test on 0.2.0 beta 1 failed 8 of 12.
- These runs were made on commit `3f47a819`, which added the record. The later
  commits changed `monitor`, `replace` and the order in which `reprotect`
  empties zones, added `destroy`, made `init`, `assemble` and `destroy` start
  and stop the pool's timers, and added the handling of old arrays. In
  `transcend_convert.py` only the source of two status sentences changed.
- A second reviewer ran these in a virtual machine (Linux 7.0): `destroy` on a
  healthy pool and on a pool with a detached drive; the `monitor` alert for a
  due scrub; a replacement beside another drive's unused partition; a partition
  that md fails during a rebuild, also with an interruption; a conversion undone
  after md's `start_ro` changed from 0 to 1. All passed.
