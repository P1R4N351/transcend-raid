# TranscendRAID

Mixed-size drive pooling on Linux md RAID and Btrfs, packaged for
[TranscendNAS](https://github.com/P1R4N351/TranscendNAS).

TranscendRAID cuts the drives into zones where their sizes differ, splits
large spans into smaller zones (it aims for 8 to 32 per pool) so that
evacuating one zone needs little free space, builds one Linux md array per
zone from the drives that reach it, and joins the arrays under one Btrfs
filesystem (`-d single -m dup`). Each zone
uses the widest layout its members allow: RAID5, or RAID1 for two members,
with single redundancy (SDR); RAID6, or a three-way RAID1 for three members,
with dual redundancy (DDR).

| Drives | Redundancy | Protected | Unprotected | Plain md | Btrfs RAID1 |
| --- | --- | --- | --- | --- | --- |
| 2T, 4T, 4T, 8T | SDR | 10T | 4T | 6T | 9T |
| 2T, 4T, 4T, 8T | DDR | 6T | 4T | 4T | 9T |
| 4T, 4T, 4T, 4T, 4T | SDR | 16T | 0 | 16T | 10T |

Figures are TiB, from `transcendraid --json plan` at upstream commit
`230bc3c9`. Unprotected capacity is the part of the largest drive that no
other drive reaches; it stays out of the filesystem until a drive of at
least that size joins.

## Commands

```sh
transcendraid plan --redundancy sdr --sizes 2T,4T,4T,8T
transcendraid init --pool tank --mountpoint /mnt/tank --redundancy sdr --devices /dev/sdb /dev/sdc /dev/sdd
transcendraid --json status --pool tank
transcendraid add --pool tank --device /dev/sde
transcendraid remove --pool tank --device d0
transcendraid replace --pool tank --old d0 --new /dev/sdf
transcendraid set-redundancy --pool tank --redundancy ddr
transcendraid reprotect --pool tank
transcendraid monitor --pool tank
transcendraid scrub --pool tank
transcendraid assemble --pool tank --mountpoint /mnt/tank
```

`/usr/sbin/transcendraid` keeps pool state in `/data/subsystems/transcendraid`,
which TranscendNAS upgrades carry forward. Set `TRANSCENDRAID_STATE_DIR`, or
pass `--state-dir`, to use another directory.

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
trap 'rm -f "$tmp/inventory" "$tmp/md.conf"; rmdir "$tmp"' 0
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
set --
while read -r kind device identity; do set -- "$@" "$device"; done < "$tmp/md.conf"
[ "$#" -gt 0 ] || { echo "No md arrays found for $pool" >&2; exit 1; }
mdadm --assemble --scan --config="$tmp/md.conf" --run "$@"
udevadm settle --timeout=10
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
    udevadm settle --timeout=10
    if btrfs device ready "$1" && mount -t btrfs "$1" "$dest"; then exit 0; fi
    if [ "$attempt" = 1 ]; then sleep 1; fi
done
echo "Could not mount all members of $pool" >&2
exit 1
RECOVER
```

## Known limitations at upstream commit 230bc3c9

- There is no command to destroy or export a pool.
- Pool state lives on the boot device. A reinstall that does not carry
  `/data/subsystems/transcendraid` forward loses TranscendRAID's records; the
  data stays readable with the recovery procedure above.
- Re-protection saves its rebuilt zones only after the last one. If it stops
  part-way, later runs can fail until the state is repaired.
- A removal can keep waiting on a replacement array that can no longer
  finish its build.
- Tested on loop devices and in virtual machines. It has not yet run on
  physical multi-disk hardware.

## Tests

```sh
cd transcend_raid && python3 -B -m pytest -q -p no:cacheprovider .
```

The package build runs the same suite unless `DEB_BUILD_OPTIONS=nocheck`.

## License

Mozilla Public License 2.0. See `LICENSE` and `NOTICE`.
