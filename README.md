# TranscendRAID

Mixed-size drive pooling on Linux md RAID and Btrfs, packaged for
[TranscendNAS](https://github.com/P1R4N351/TranscendNAS).

**0.2.0 beta 3 is a pre-release for testing.** Keep a copy of the data
elsewhere, and read [Known limitations](#known-limitations) first.

TranscendRAID cuts the drives into zones, builds one Linux md array per zone
from the drives that reach it, and joins the arrays under one Btrfs filesystem
(`-d single -m dup`). Each zone uses the widest layout its members allow:
RAID5, or RAID1 for two members, with single redundancy (SDR); RAID6, or a
three-way RAID1 for three members, with dual redundancy (DDR).

Zones end where a drive ends, and at the capacities that drives are sold in, so
that a drive added later joins every zone below its own end. Large spans are
cut further, so that emptying one zone for a rebuild needs little free space.

| Drives | Redundancy | Protected | Unprotected | Plain md | Btrfs RAID1 |
| --- | --- | --- | --- | --- | --- |
| 2T, 4T, 4T, 8T | SDR | 10T | 4T | 6T | 9T |
| 2T, 4T, 4T, 8T | DDR | 6T | 4T | 4T | 9T |
| 4T, 4T, 4T, 4T, 4T | SDR | 16T | 0 | 16T | 10T |

Figures are TiB, from `transcendraid --json plan` of this version. Unprotected
capacity is the part of the largest drive that no other drive reaches; it stays
out of the filesystem until a drive of at least that size joins.

## Install

TranscendNAS carries the package in its image. On another Debian 13 system,
download it from the
[releases page](https://github.com/P1R4N351/transcend-raid/releases) and
install it as root:

```sh
apt install ./transcend-raid_0.2.0-beta.3_all.deb
```

A pool created by 0.1 or by an earlier 0.2.0 beta can be used as it is. Do not
go back to an older version while an operation is pending: it may not know the
record.

## Commands

```sh
transcendraid plan --redundancy sdr --sizes 2T,4T,4T,8T
transcendraid init --pool tank --mountpoint /mnt/tank --redundancy sdr --devices /dev/sdb /dev/sdc /dev/sdd
transcendraid --json status --pool tank
transcendraid add --pool tank --device /dev/sde
transcendraid remove --pool tank --device d0
transcendraid replace --pool tank --old d0 --new /dev/sdf
transcendraid set-redundancy --pool tank --redundancy ddr
transcendraid relayout --pool tank
transcendraid reprotect --pool tank
transcendraid monitor --pool tank
transcendraid scrub --pool tank
transcendraid assemble --pool tank --mountpoint /mnt/tank
transcendraid destroy --pool tank --yes
```

- `reprotect` rebuilds the degraded zones on the drives that are left, if they
  have room. `monitor` runs it by itself when a drive fails.
- `relayout` splits a zone in which a drive of an unusual size ends, so that
  the drive's unused part joins the pool. `status` lists the splits that are
  worth making.
- `set-redundancy` converts the pool zone by zone. If it stops, run it again
  to go on, or with the other redundancy to go back.
- `destroy` unmounts the pool, stops its arrays, wipes and deletes the pool's
  partitions on the drives that are attached, and deletes its saved state. The
  data on the pool is gone. A drive that is not attached keeps its partitions.
  It refuses without `--yes`. It also stops and disables the pool's timers.

`/usr/sbin/transcendraid` keeps pool state in `/data/subsystems/transcendraid`,
which TranscendNAS upgrades carry forward. Set `TRANSCENDRAID_STATE_DIR`, or
pass `--state-dir`, to use another directory. The pool timers below check the
pools in `/data/subsystems/transcendraid`: for a pool there, `init` and
`assemble` start its timers, and `destroy` stops and disables them.

The package installs:

- `transcendraid-assemble.service`: after `basic.target`, assembles and mounts
  every pool with saved state that is not mounted yet, then starts each pool's
  timers. On TranscendNAS the middleware has already mounted the pools during
  its boot-time pool import, before any share is exported.
- `transcendraid-monitor@<pool>.timer`: health check every five minutes. A
  degraded pool is re-protected on the surviving drives when they have room.
- `transcendraid-scrub@<pool>.timer`: monthly Btrfs checksum scrub.

On TranscendNAS the middleware's `transcendraid.pool.*` API wraps these
commands and checks every disk against the boot pool and ZFS pools first.

## After an interruption

`add`, `replace`, `remove`, `relayout`, `reprotect` and `set-redundancy` record
each step before they take it. After a crash, a kill or a power failure:

1. After a restart, `transcendraid-assemble.service` mounts the pool again. By
   hand: `transcendraid assemble --pool tank --mountpoint /mnt/tank`.
2. `transcendraid status --pool tank` names the operation that waits and the
   command that finishes it.
3. Run that command. It continues where it stopped. An interrupted `add` or
   `replace` can also be finished on another disk. `remove` needs idle arrays:
   after a power failure it refuses until md has finished its resync.

While an operation waits, the other commands that change the pool refuse.
`monitor` continues a `reprotect` by itself; for the others it exits 1.
Until an interrupted `set-redundancy` has converted its last zone, the pool
counts as single redundancy.

[docs/OPERATIONS.md](docs/OPERATIONS.md) describes every pending state, what
the messages mean and what to do about them.

## A drive that is missing at boot

`assemble` waits up to 30 seconds for the drives that were in service, because
a disk can take that long to spin up (`TRANSCENDRAID_DISK_WAIT_SEC` sets
another limit). Then it starts the pool without the missing one, and the next
`monitor` run rebuilds the zones on the drives that are left, if they have
room. An SDR pool can do without one drive, a DDR pool without two.

## After a power failure

If the power fails while data is being written, md computes the parity of the
arrays again at the next start. A zone that lacks a drive has nothing to
compute it from. `assemble` then reads the headers of the drives that are left:

- If the missing drive was out of service before the power failed, `assemble`
  starts the zone without it.
- If it was in service until then, `assemble` stops and names the drive. Attach
  it and run `assemble` again: nothing is lost.
- If that drive is gone, run `assemble` with `--without-missing`.

A zone started without a drive can hold damaged blocks where data was being
written, also in older files that share a stripe with that data. Btrfs finds
them by their checksums. `status` names the zones to check, and `monitor`
alerts, until a `scrub` has ended without an error. If `scrub` reports damage,
restore or delete the damaged files and run it again. This command lists them:

```sh
find /mnt/tank -type f ! -exec sh -c 'cat "$1" > /dev/null 2>&1' _ {} \; -print
```

## Device guard

The tool refuses zvols (`/dev/zd*`), md arrays (`/dev/md*`), device-mapper
nodes (`/dev/dm-*`), mounted devices, devices that carry a filesystem or RAID
signature unless `--force-wipe` is given, and devices another process holds
open exclusively. `--loop-only` restricts every operation to loop devices
backed by files under `/var/tmp/transcend-` or `/tmp/transcend-`, for pools
whose names start with `trtest`.

## Recovery without TranscendRAID

Every zone is an md array with 1.2 metadata, and the filesystem is ordinary
Btrfs. On any Linux host with `mdadm` and `btrfs-progs`, set the pool name and
recovery directory in the first line and run the block as root:

```sh
sh -eu -s -- tank /mnt/recovery <<'RECOVER'
pool=$1
dest=$2
case "$pool" in ''|[!a-z]*|*[!a-z0-9_-]*) echo "Invalid pool name: $pool" >&2; exit 1;; esac
umask 077
tmp=$(mktemp -d "${TMPDIR:-/tmp}/transcend-recover.XXXXXXXX")
trap 'rm -f "$tmp/inventory" "$tmp/md.conf" "$tmp/running"; rmdir "$tmp"' 0
trap 'exit 1' HUP INT TERM
mdadm --examine --brief --scan --config=partitions > "$tmp/inventory"
awk -v pool="$pool" '
    $1 == "ARRAY" {
        path = $2; sub(/^.*\//, "", path); sub(/^.*:/, "", path)
        name = uuid = ""
        for (i = 3; i <= NF; i++) {
            if ($i ~ /^name=/) { name = substr($i, 6); sub(/^.*:/, "", name) }
            if ($i ~ /^UUID=/) uuid = tolower(substr($i, 6))
        }
        zone = "^" pool "_z[0-9]+$"
        if (name !~ zone && path !~ zone) next
        if (name != "" && path ~ /_z[0-9]+$/ && name != path) exit 1
        if (name == "") name = path
        if (name !~ zone || seen_name[name]++ || seen_uuid[uuid]++) exit 1
        if (split(uuid, groups, ":") != 4) exit 1
        for (i = 1; i <= 4; i++)
            if (length(groups[i]) != 8 || groups[i] !~ /^[[:xdigit:]]+$/) exit 1
        print "ARRAY /dev/md/" name " UUID=" uuid
    }
' "$tmp/inventory" > "$tmp/md.conf"
[ -s "$tmp/md.conf" ] || { echo "No md arrays found for $pool" >&2; exit 1; }
# At boot, Linux has started each array that has all its drives. It leaves the others inactive, and they keep the
# drives they have. Use the first kind as it is; stop the second and start it without the missing drive.
mdadm --detail --scan > "$tmp/running"
set --
while read -r kind device uuid; do
    found=$(awk -v uuid="$uuid" '{ for (i = 3; i <= NF; i++) if (tolower($i) == tolower(uuid)) print $1, $2 }' "$tmp/running")
    case "$found" in
        "ARRAY "*) device=${found#ARRAY };;
        *)
            case "$found" in "INACTIVE-ARRAY "*) mdadm --stop "${found#INACTIVE-ARRAY }";; esac
            mdadm --assemble --scan --config="$tmp/md.conf" --run "$device";;
    esac
    set -- "$@" "$device"
done < "$tmp/md.conf"
udevadm settle --timeout=90
fsid=
for device do
    type=$(blkid -p -s TYPE -o value "$device")
    label=$(blkid -p -s LABEL -o value "$device")
    uuid=$(blkid -p -s UUID -o value "$device")
    if [ "$type" != btrfs ] || [ "$label" != "$pool" ] || [ -z "$uuid" ] || [ "${fsid:-$uuid}" != "$uuid" ]; then
        echo "Unexpected filesystem identity on $device" >&2
        exit 1
    fi
    fsid=$uuid
done
mkdir -p -- "$dest"
for attempt in 1 2; do
    btrfs device scan "$@"
    udevadm settle --timeout=90
    if btrfs device ready "$1" && mount -t btrfs "$1" "$dest"; then exit 0; fi
    if [ "$attempt" = 1 ]; then sleep 1; fi
done
echo "Could not mount all members of $pool" >&2
exit 1
RECOVER
```

The procedure does not start an array that was being written to when the power
failed and that lacks a drive. `transcendraid assemble` can do that.

## Known limitations

- A power failure while a zone lacks a drive can damage blocks that were being
  written (see above). Files with copy-on-write switched off (`chattr +C`) have
  no checksums, so damage in them is not found.
- Btrfs keeps its metadata twice, but both copies can lie in the same zone. A
  power failure that damages both copies of one block keeps the pool from
  mounting. The tests never produced this; nothing rules it out.
- If a drive that had left the pool is attached again at a restart while an
  `add`, a `replace` or a `relayout` is unfinished, `status` can count zones as
  missing. Detach that drive, restart, and run the unfinished command again.
- There is no command to export a pool.
- Pool state lives on the boot device. A reinstall that does not carry
  `/data/subsystems/transcendraid` forward loses TranscendRAID's records; the
  data stays readable with the recovery procedure above.
- Tested on loop devices and virtual disks. It has not yet run on physical
  multi-disk hardware. A drive that reports a write as done before it is safe
  can lose more in a power failure than described here.

## Tests

```sh
cd transcend_raid && python3 -B -m pytest -q -p no:cacheprovider .
```

The package build runs the same suite unless `DEB_BUILD_OPTIONS=nocheck`.
`mutate_transcendraid.py` removes one guard or step after another and checks
that the suite notices each time; it edits the source tree in place and
restores it. `e2e_loopback_transcendraid.py` and `e2e_removal_monitor.py` run
the commands on loop devices; run them as root in a virtual machine.

## Support

If this work is useful to you, donations are gratefully accepted.
They are voluntary, unlock nothing, and go to this repository's maintainers (PiSCES).

- Bitcoin: `bc1q4a3lqcg87rvw7vxulausdqhhuwkwwa6w6v4mxx`
- VitaDB profile: [PiSCES](https://www.rinnegatamante.eu/vitadb/#/user/PiSCES)
- Hugging Face: [P1R4N351](https://huggingface.co/P1R4N351)
- Eden Forgejo (Switch ports, BananaNative): [P1R4N351](https://git.eden-emu.dev/P1R4N351)

## License

Code: [PolyForm Noncommercial 1.0.0](LICENSE). Documentation: [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/).
You may use, change and share this for any noncommercial purpose. You may not sell it or use it commercially.

Versions published before 2026-12-26 (up to 0.2.0 beta 3) were released under the Mozilla Public License 2.0, and copies of them keep that licence.
