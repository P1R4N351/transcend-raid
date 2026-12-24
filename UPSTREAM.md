# Upstream

`transcend_raid/` is TranscendRAID as of commit `71a55988cf150e29a83b5d8ee2b804bf1f5ac2d5` of the PiSCES internal
repository (path `skills/transcend-raid`): its main branch after the 0.2.0 work was
merged. 0.2.0 beta 1 was commit `1be51a34d1ee6214ec084185b3689daef863007a`, 0.1.x commit
`230bc3c93c271a200abb20a33164dad63240dab3`.

The import changes no behaviour except the device guard:

| Change | Why |
| --- | --- |
| `SKILL.md` and `SKILL.executive.md` are left out. `README.md` and `docs/OPERATIONS.md` replace them, and `test_bare_recovery.py` reads the recovery procedure from `README.md`. | They are written for an internal index. |
| Comments, docstrings, test names and three test file names lose internal references. | They point to a tracker that is not public. |
| The device guard admits NVMe (`/dev/nvme*`) and virtio (`/dev/vd*`) disks, and refuses every md array (`/dev/md*`) instead of `/dev/md0` only. The refusal of one internal array's drive model is removed. | The internal guard protects one host's system disks and would refuse ordinary NVMe pools. On an appliance the middleware already refuses boot and ZFS disks before it calls the tool. |

Packaging in this repository:

| Change | Why |
| --- | --- |
| Pool state defaults to `/data/subsystems/transcendraid` (wrapper script, no source change). | Appliance upgrades carry `/data` forward and replace `/var/lib`. |
| Boot-time assembly unit (`transcendraid-assemble.service`), with default dependencies and no start timeout. | Assembles pools on systems without the TranscendNAS middleware and starts every pool's timers. On TranscendNAS the middleware assembles pools during its boot-time pool import, before shares are exported. Mounting a large pool can take many minutes; each step has its own deadline. |

## Test evidence

- `1315 passed, 1 skipped` in the package build (Debian 13, Python 3.13.5,
  pytest 8.3.5). The skipped test checks `SKILL.executive.md`, which this
  repository leaves out. The suite also passes with unclosed files and
  unraisable exceptions turned into errors.
- `mutate_transcendraid.py`: each of its 1252 changes to the code makes the
  suite fail, and the neutral change does not.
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
  empties zones, and added `destroy`; `transcend_convert.py` is unchanged.
- A second reviewer ran these in a virtual machine (Linux 7.0): `destroy` on a
  healthy pool and on a pool with a detached drive; the `monitor` alert for a
  due scrub; a replacement beside another drive's unused partition; a partition
  that md fails during a rebuild, also with an interruption; a conversion undone
  after md's `start_ro` changed from 0 to 1. All passed.
- The package ran in a Debian 13 virtual machine (Linux 6.12, mdadm 4.4) with
  virtio, NVMe and SATA disks. 0.2.0 beta 1 made the pool, and this version was
  installed over it. Then: restarts; a disk late at boot; a disk lost while the
  machine was off, and its return; an added disk; power failures during writes
  on a healthy pool, with a disk missing at the next start, and with a disk
  that never comes back; a disk that died in the running machine, repaired by
  the timer; power failures during a replacement and at the moment a removal
  takes an array out of the filesystem; a disk of an unusual size and a zone
  split; the recovery procedure in `README.md`. All 75 checks passed, and every
  synced file was intact, up to 1025 files.
- In a second run, `destroy` without `--yes` refused with exit code 2. With it,
  no partition, array, mount or saved state was left but the pool's lock file,
  the command in `README.md` stopped the pool's timers, and the disks took a
  new pool.
