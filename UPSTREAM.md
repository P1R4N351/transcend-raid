# Upstream

`transcend_raid/` is TranscendRAID as of commit
`230bc3c93c271a200abb20a33164dad63240dab3` of the PiSCES internal repository
(path `skills/transcend-raid`). The first commit in this repository imports
those files with three changes: the two internal skill-index documents
(`SKILL.md`, `SKILL.executive.md`) are left out and `README.md` replaces
them; `test_bare_recovery.py` reads the published recovery procedure from
`README.md` (with a comment in `e2e_loopback_transcendraid.py` to match);
and one test docstring drops an internal name.

Changes made in this repository on top of that import:

| Change | Why |
| --- | --- |
| Device guard admits NVMe (`/dev/nvme*`) and virtio (`/dev/vd*`) disks, and refuses every md array (`/dev/md*`) instead of `/dev/md0` only. The model-specific refusal for one internal array's drives is removed. | On an appliance the middleware already refuses boot and ZFS disks before calling the tool. The internal guard protected one host's system disks and would refuse ordinary NVMe pools. |
| Pool state defaults to `/data/subsystems/transcendraid` (wrapper script, no source change). | Appliance upgrades carry `/data` forward and replace `/var/lib`. |
| Boot-time assembly unit (`transcendraid-assemble.service`), with default dependencies. | Assembles pools on systems without the TranscendNAS middleware and starts every pool's timers. On TranscendNAS the middleware assembles pools during its boot-time pool import, before shares are exported. |
| Scrub unit has no start timeout (upstream: 6 hours). | A scrub of a large pool runs longer than any fixed limit. |

Test evidence for the import: `python3 -B -m pytest -q -p no:cacheprovider .`
in `transcend_raid/` reported `400 passed` on Debian 13 (Python 3.13.5,
pytest 8.3.5) at the imported commit.
