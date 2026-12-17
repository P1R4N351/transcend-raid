# Upstream

`transcend_raid/` is TranscendRAID as of commit `1be51a34d1ee6214ec084185b3689daef863007a` of the PiSCES internal
repository (path `skills/transcend-raid`). That commit is a candidate: its
internal review is not complete. 0.1.x was commit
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

- `1236 passed` in the package build (Debian 13, Python 3.13.5, pytest
  8.3.5).
- `mutate_transcendraid.py`: each of its 1146 changes to the code makes the
  suite fail, and the neutral change does not.
- The code ran in virtual machines on loop devices (Linux 7.0): the end-to-end
  script, interrupted operations with a restart after each step, and 176
  simulated power failures. Every pool came back, and only files that a test
  damages on purpose were damaged. The exceptions are the interrupted
  `set-redundancy` and the returned drive that `README.md` lists as known
  limitations.
- The package ran in Debian 13 virtual machines (Linux 6.12) with virtio, NVMe
  and SATA disks: installed over 0.1.1 and its pool; a disk missing or late at
  boot; a disk pulled out of the running machine; a disk of an unusual size; 23
  power failures during writes, a replacement, a removal, a repair, an addition
  and a zone split; the recovery procedure in `README.md`. Every file that had
  been synced was intact, with one exception that `README.md` explains: in one
  of four starts with `--without-missing`, 1 of 479 files was damaged, and
  `scrub` reported it.
