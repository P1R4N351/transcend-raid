# TranscendRAID

Mixed-size drive pooling on Linux md RAID and Btrfs, packaged for
[TranscendNAS](https://github.com/P1R4N351/TranscendNAS).

**0.2.0 beta 4 is a pre-release for testing.** Keep a copy of the data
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
apt install ./transcend-raid_0.2.0-beta.4_all.deb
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

- The name of a new pool has 2 to 24 characters: small letters, digits, `-` and
  `_`. It begins with a letter.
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

If another drive of the pool fails before an `add` or a `replace` has finished,
run the command again all the same. If the new disk fails, run it again with
another one. If that one is too small for what was planned, the error says how
large it has to be. Leave a drive that is being replaced attached until the
command has ended, because Linux uses it until the new disk is filled.

Do not plug or unplug disks while a command changes the pool. Linux can give
another disk the device name of a drive that has gone. The command then stops
and leaves that disk alone. Run it again. `destroy` goes on without such a
drive and lists it as not attached.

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

## A drive that comes back

A drive that was away while the pool was used lacks what was written meanwhile.
The pool goes on without it, and everything has to be written to the drive
again. `status` names the command under the drive:

```sh
transcendraid replace --pool tank --old d1 --new /dev/sdX --force-wipe
```

The same command is right for a drive that came back wiped, and for one that
Linux has put out of its arrays because of a loose cable. It refuses while a
second drive is out and the pool may still need this one. It also refuses while
some of the pool's arrays still use the drive. The health check then repairs the
other arrays by itself.

If the pool repaired itself while the drive was away, the drive is no longer a
member. Give it to the pool like a new one:

```sh
transcendraid add --pool tank --device /dev/sdX --force-wipe
```

Both commands wipe the disk. Before you use them, make sure that the pool runs
with its newest state. `assemble` asks when it would not, with one exception in
[Known limitations](#known-limitations).

## A disk that was in a pool before

When a disk with old partitions of a pool is attached, Linux puts them into md
arrays again. With `--force-wipe`, `init`, `add` and `replace` stop such arrays
first. An array that runs is stopped only if the saved pools show that all its
members have left them. If an array has to stay, the command names it and
changes nothing. A disk that a saved pool on this machine still uses is refused,
also while that pool is stopped.

`assemble` also starts a pool while a disk of an earlier pool with the same
name is attached. It does not take that disk for one of the pool's drives. For
the details, and what to do about old arrays that run, see
[docs/OPERATIONS.md](docs/OPERATIONS.md#disks-that-were-in-a-pool-before).

## A copy of a drive

Copy a drive only while the pool is stopped, and then use either the drive or
the copy. After the pool was used with one of them, the other lacks what was
written since, but md often takes it for current. The same goes for a virtual
disk that was put back to a snapshot. `assemble` compares the times of md's last
writes and does not start the pool with such a disk. It names the disk: detach
it and run `assemble` again. `assemble` also refuses if disks of the pool were
in use without each other and md would go on with the older state. Until the
pool is started its arrays stay stopped, and `monitor` raises an alarm. See
[docs/OPERATIONS.md](docs/OPERATIONS.md#copies-that-are-out-of-date).

## When too many drives drop out

If more drives fail than the pool can do without, for example because they share
a cable, `status` says CRITICAL and the pool takes no more data. The drives
together usually still have all the data, so do not wipe or replace any of them.
Attach them all and restart the computer. `assemble`, which also runs at boot,
starts the pool from the drives that were in use last. If a missing drive can
have newer data, it does not start the pool and names the drive. Do not use
`mdadm --assemble --force`: it also takes drives that are out of date.

If the missing drive cannot be attached any more, `assemble --without-missing`
starts the pool without it. This option counts only for what the last message
has named, so run `assemble` without it first and read what would be lost. The
same goes for a pool of which only drives are attached that had dropped out
earlier, and for one whose drives were used without each other, when each of
them could start it: `assemble` asks which state you want. See
[docs/OPERATIONS.md](docs/OPERATIONS.md#when-too-many-drives-drop-out).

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
open exclusively. It reads the signatures from the disk itself. A disk whose
partitions Linux does not show is refused as well, and so is one with data that
has no signature, such as an encrypted disk. For that it looks at the first and
the last MiB of the disk and of each partition. Data that lies only between them
is not noticed, so check the model and the serial number before you pass a disk.
`--loop-only` restricts every operation to loop devices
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
- The health check notes a drive that drops out, at most five minutes later. If
  the computer stops before that, and only drives are attached at the next start
  that had dropped out, the pool starts with the state of that time, without a
  question. For a pool of two drives, one such drive is enough. If it has
  happened, shut the computer down, detach that drive, attach the other one, and
  start again.
- `assemble` can miss a copy that is less than five minutes out of date, above
  all if the pool has a single zone. The recovery procedure above does not look
  for copies at all. Do not attach an old copy in place of its drive.
- A power failure can, very rarely, make a drive look out of date that is not.
  `assemble` then refuses the pool. For the way out, see
  [docs/OPERATIONS.md](docs/OPERATIONS.md#copies-that-are-out-of-date).
- An `add` or a `replace` cannot be cancelled, and until it has ended the pool
  takes no other change. If one drive has dropped out of a zone meanwhile and
  another one takes no write, the command cannot end. The pool can still be
  read then, so the files can be copied away.
- When too many drives have dropped out, `assemble` can refuse to start the pool
  although all of them are attached again and nothing is missing. That happens
  if they dropped out in the very moment in which Linux began or ended to widen
  a part of the pool. `assemble` then says that what is attached does not have
  all the data, and writes nothing. Leave all drives as they are: this version
  cannot start such a pool.
- With double redundancy, a part of the pool can run on a single copy for a
  while. That happens when a disk that failed during an earlier `add` or
  `replace` is attached again at a restart, and only two drives of the pool are
  there. No file is lost. `status` shows the pool as DEGRADED, and the health
  check reports an error each time. Detach the failed disk. Then use `replace`
  for the missing drive, with its own disk or a new one. The next health check
  repairs that part.
- After a power failure Linux can start one half of a mirror by itself, for
  example when drives are switched on later. If the computer is restarted then
  before `assemble` has put both halves together, Linux may not compare the
  places that were being written. That can only be seen in files without
  checksums.
- Every command looks at a disk once more before it writes to it. If the disk is
  exchanged for another one in the instant after that, the command does not
  notice.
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

Some tests start `mdadm` and `btrfs`, so both must be installed. The package
build runs the same suite unless `DEB_BUILD_OPTIONS=nocheck`.
`mutate_transcendraid.py` removes one guard or step after another and checks
that the suite notices each time; it leaves out the tests that only read the
source text. It edits the source tree in place and restores it.
`e2e_loopback_transcendraid.py` and `e2e_removal_monitor.py` run the commands on
loop devices; run them as root in a virtual machine.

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
