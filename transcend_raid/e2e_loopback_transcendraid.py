#!/usr/bin/env python3
"""9-phase live Linux kernel mdadm + btrfs loopback E2E verification for TranscendRAID."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CLI = os.path.join(HERE, "transcendraid.py")
MIB = 1024 * 1024
MD_DIR = Path("/dev/md")
SYS_BLOCK = Path("/sys/class/block")
MOUNTINFO = Path("/proc/self/mountinfo")


def sh(argv: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run subprocess with explicit argv."""
    assert len(argv) > 0, "empty argv"
    proc = subprocess.run(argv, text=True, capture_output=True, timeout=180, check=False)
    if check and proc.returncode != 0:
        raise RuntimeError(f"cmd failed ({proc.returncode}): {' '.join(argv)}\n{proc.stderr}")
    return proc


def attach_sparse_loop(img_path: str, size_mib: int, loop_dev: str | None = None) -> str:
    """Create sparse image file and attach partitioned loop device, forcing loop_dev when given."""
    assert size_mib > 0, "size_mib must be positive"
    with open(img_path, "wb") as fh:
        fh.truncate(size_mib * MIB)
    if loop_dev is None:
        return sh(["losetup", "--find", "--show", "-P", img_path]).stdout.strip()
    sh(["losetup", "-P", loop_dev, img_path])
    return loop_dev


def write_payloads(mountpoint: str, count: int, start_idx: int = 0) -> dict[str, str]:
    """Write deterministic payload files and return {relpath: sha256}."""
    assert count > 0, "count must be positive"
    hashes: dict[str, str] = {}
    data_dir = os.path.join(mountpoint, "payloads")
    os.makedirs(data_dir, exist_ok=True)
    for i in range(start_idx, start_idx + count):
        rel = f"payloads/blob_{i:02d}.bin"
        full = os.path.join(mountpoint, rel)
        chunk = (f"TranscendRAID-chunk-{i:02d}-".encode("ascii") * 4096)[:65536]
        h = hashlib.sha256()
        with open(full, "wb") as fh:
            for blk in range(64):
                block = bytes([(b ^ (i + blk)) & 0xFF for b in chunk])
                fh.write(block)
                h.update(block)
            fh.flush()
            os.fsync(fh.fileno())
        hashes[rel] = h.hexdigest()
    sh(["sync"])
    return hashes


def verify_payloads(mountpoint: str, expected: dict[str, str]) -> None:
    """Verify every file on mountpoint matches expected SHA-256."""
    assert len(expected) > 0, "expected manifest empty"
    for rel, want in sorted(expected.items()):
        full = os.path.join(mountpoint, rel)
        h = hashlib.sha256()
        with open(full, "rb") as fh:
            for _ in range(1024):
                buf = fh.read(65536)
                if not buf:
                    break
                h.update(buf)
        got = h.hexdigest()
        if got != want:
            raise AssertionError(f"SHA-256 mismatch for {rel}: got {got}, want {want}")


def foreign_md0_identity() -> tuple[str, str, str, tuple[str, ...]] | None:
    """Read md0 identity and geometry, refusing an inactive or degraded array."""
    device = SYS_BLOCK / "md0"
    if not device.exists():
        return None
    md = device / "md"
    if (md / "degraded").read_text().strip() != "0":
        raise RuntimeError("foreign array md0 is degraded")
    detail = sh(["mdadm", "--detail", "--export", "/dev/md0"]).stdout.splitlines()
    uuids = [line.removeprefix("MD_UUID=") for line in detail if line.startswith("MD_UUID=")]
    if len(uuids) != 1 or not uuids[0]:
        raise RuntimeError("cannot identify foreign array md0")
    members = tuple(sorted(entry.name for entry in (device / "slaves").iterdir()))
    return uuids[0], (md / "level").read_text().strip(), (md / "raid_disks").read_text().strip(), members


def _cli_json(state_dir: str, args: list[str]) -> dict:
    """Invoke transcendraid.py with --state-dir --loop-only --json and parse output."""
    out = sh([sys.executable, CLI, "--state-dir", state_dir, "--loop-only", "--json", *args]).stdout
    return json.loads(out)


def _detach_drive(loop_dev: str, zones: list[dict], drive_id: str) -> None:
    """Fail/remove drive_id partitions from active md zones and detach loop device."""
    for z in zones:
        for z_idx, real_md in [(z["zone_idx"], z["real_dev"])]:
            part = f"{loop_dev}p{z_idx + 1}"
            if os.path.exists(part):
                sh(["mdadm", "--manage", real_md, "--fail", part], check=False)
                sh(["mdadm", "--manage", real_md, "--remove", part], check=False)
    sh(["losetup", "-d", loop_dev])


def _phase_a_init(workdir: str, state_dir: str, mnt_dir: str, pool: str) -> tuple[dict[str, str], dict[str, str], dict, dict[str, str]]:
    """Phase A: Mixed-size SDR init (256M, 384M, 384M, 640M) + 16 payloads."""
    sizes = [256, 384, 384, 640]
    imgs: dict[str, str] = {}
    loops: dict[str, str] = {}
    for idx, sz in enumerate(sizes):
        did = f"d{idx}"
        imgs[did] = os.path.join(workdir, f"disk_{did}_{sz}m.img")
        loops[did] = attach_sparse_loop(imgs[did], sz)
    dev_order = [loops[f"d{i}"] for i in range(4)]
    res = _cli_json(
        state_dir,
        ["init", "--pool", pool, "--mountpoint", mnt_dir, "--redundancy", "sdr", "--min-zone-mib", "64", "--devices", *dev_order],
    )
    assert res["state"] == "PROTECTED" and res["degraded_zones"] == 0, res
    assert res["unprotected_tail_bytes"] > 200 * MIB, res
    manifest = write_payloads(mnt_dir, 16, start_idx=0)
    verify_payloads(mnt_dir, manifest)
    print(f"PHASE_A PASS: zones={len(res['zones'])} usable={res['protected_usable_bytes']} tail={res['unprotected_tail_bytes']} files=16/16")
    return imgs, loops, res, manifest


def _kernel_zone_slots(zones: list[dict]) -> dict:
    """Snapshot member slots to detect a second drive being ejected on refusal."""
    live = {}
    for zone in zones:
        md = SYS_BLOCK / Path(zone["real_dev"]).name / "md"
        members = {entry.name: ((entry / "slot").read_text(), (entry / "state").read_text())
                   for entry in md.glob("dev-*")}
        live[zone["zone_idx"]] = ((md / "uuid").read_text(), (md / "degraded").read_text(), members)
    return live


def _assert_degraded_remove_refused(state_dir: str, pool: str, zones: list[dict]) -> None:
    """Attempt planned removal of healthy d0 while another member is missing."""
    state_path = Path(state_dir) / (pool + ".json")
    before_state = state_path.read_bytes()
    before_slots = _kernel_zone_slots(zones)
    refusal = sh([sys.executable, CLI, "--state-dir", state_dir, "--loop-only", "--json",
                  "remove", "--pool", pool, "--device", "d0"], check=False)
    assert refusal.returncode == 2 and "degraded" in refusal.stderr.lower(), refusal
    assert before_slots == _kernel_zone_slots(zones), "refused removal changed live md membership"
    assert before_state == state_path.read_bytes(), "refused removal changed saved pool state"


def _phase_b_reprotect(
    state_dir: str, mnt_dir: str, pool: str, loops: dict[str, str], imgs: dict[str, str], res_a: dict, manifest: dict[str, str]
) -> dict:
    """Phase B: Fail & detach 384M d1 -> DEGRADED -> zero-spare reprotect."""
    _detach_drive(loops.pop("d1"), res_a["zones"], "d1")
    imgs.pop("d1")
    st_deg = _cli_json(state_dir, ["status", "--pool", pool])
    assert st_deg["state"] == "DEGRADED", st_deg
    _assert_degraded_remove_refused(state_dir, pool, res_a["zones"])
    verify_payloads(mnt_dir, manifest)
    res_b = _cli_json(state_dir, ["reprotect", "--pool", pool])
    assert res_b["state"] == "PROTECTED" and res_b["degraded_zones"] == 0, res_b
    levels = {z["raid_level"] for z in res_b["zones"]}
    assert "raid1" in levels and "raid5" in levels, levels
    verify_payloads(mnt_dir, manifest)
    print(f"PHASE_B PASS: state={res_b['state']} levels={sorted(levels)} usable={res_b['protected_usable_bytes']} files=16/16")
    return res_b


def _phase_c_add(
    workdir: str, state_dir: str, mnt_dir: str, pool: str, imgs: dict[str, str], loops: dict[str, str], res_b: dict, manifest: dict[str, str]
) -> dict:
    """Phase C: Add 640M drive online -> unlock dormant tail + widen zones."""
    img4 = os.path.join(workdir, "disk_d4_640m.img")
    lp4 = attach_sparse_loop(img4, 640)
    res_c = _cli_json(state_dir, ["add", "--pool", pool, "--device", lp4])
    new_d = [d["drive_id"] for d in res_c["drives"] if d["path"] == lp4 and d.get("status") == "online"][0]
    imgs[new_d] = img4
    loops[new_d] = lp4
    assert res_c["state"] == "PROTECTED" and res_c["degraded_zones"] == 0, res_c
    assert res_c["unprotected_tail_bytes"] == 0, res_c
    assert res_c["protected_usable_bytes"] > res_b["protected_usable_bytes"], (res_c, res_b)
    manifest.update(write_payloads(mnt_dir, 1, start_idx=16))
    verify_payloads(mnt_dir, manifest)
    print(f"PHASE_C PASS: usable={res_c['protected_usable_bytes']} tail={res_c['unprotected_tail_bytes']} zones={len(res_c['zones'])} files=17/17")
    return res_c


def _phase_d_replace(
    workdir: str, state_dir: str, mnt_dir: str, pool: str, imgs: dict[str, str], loops: dict[str, str], res_c: dict, manifest: dict[str, str]
) -> dict:
    """Phase D: In-place upsize replace d0 (256M -> 384M) across 4-bay pool [384,384,640,640]."""
    img_rep = os.path.join(workdir, "disk_rep0_384m.img")
    lp_rep = attach_sparse_loop(img_rep, 384)
    res_d = _cli_json(state_dir, ["replace", "--pool", pool, "--old", "d0", "--new", lp_rep])
    sh(["losetup", "-d", loops.pop("d0")])
    imgs.pop("d0")
    new_d = [d["drive_id"] for d in res_d["drives"] if d["path"] == lp_rep and d.get("status") == "online"][0]
    imgs[new_d] = img_rep
    loops[new_d] = lp_rep
    assert res_d["state"] == "PROTECTED" and res_d["degraded_zones"] == 0, res_d
    assert res_d["protected_usable_bytes"] > res_c["protected_usable_bytes"], (res_d, res_c)
    verify_payloads(mnt_dir, manifest)
    print(f"PHASE_D PASS: replaced d0->{new_d} usable={res_d['protected_usable_bytes']} zones={len(res_d['zones'])} files=17/17")
    return res_d


def _assert_rebuilt_ddr_members(pool: str, zones: list[dict], replacements: dict[str, str], imgs: dict[str, str]) -> None:
    """Verify the kernel's in-sync MD slots against the original zone membership and test images."""
    for zone in zones:
        md = SYS_BLOCK / Path(zone["md_path"]).resolve(strict=True).name / "md"
        expected = {replacements.get(did, did) for did in zone["members"]}
        observed = set()
        for slot in md.glob("dev-*"):
            states = (slot / "state").read_text().strip().split(",")
            if "in_sync" not in states or not (slot / "slot").read_text().strip().isdigit():
                continue
            part = (slot / "block").resolve(strict=True)
            properties = dict(line.split("=", 1) for line in (part / "uevent").read_text().splitlines())
            label = properties.get("PARTNAME", "")
            match = re.fullmatch(re.escape(pool) + r"_(d[0-9]+)_p([0-9]+)", label)
            assert match and match[2] == properties.get("PARTN"), f"unexpected GPT identity on {part}: {label}"
            did = match[1]
            backing = (part.parent / "loop" / "backing_file").read_text().strip()
            assert did in expected and did not in observed, f"unexpected in-sync member {did} on {md}"
            assert Path(backing).samefile(imgs[did]), f"{did} uses {backing}, expected {imgs[did]}"
            observed.add(did)
        assert observed == expected, f"{md}: in-sync identities {sorted(observed)}, expected {sorted(expected)}"


def _phase_e_ddr_double_fail(
    workdir: str, state_dir: str, mnt_dir: str, pool: str, imgs: dict[str, str], loops: dict[str, str], manifest: dict[str, str]
) -> dict:
    """Phase E: Convert SDR->DDR (RAID6), survive 2 simultaneous dead drives, replace both, DDR->SDR."""
    res_ddr = _cli_json(state_dir, ["set-redundancy", "--pool", pool, "--redundancy", "ddr"])
    assert res_ddr["redundancy"] == "ddr" and res_ddr["state"] == "PROTECTED", res_ddr
    assert {z["raid_level"] for z in res_ddr["zones"]} == {"raid6"}, res_ddr
    assert res_ddr["unprotected_tail_bytes"] > 400 * MIB, res_ddr
    verify_payloads(mnt_dir, manifest)

    # Simultaneously kill 2 drives and deterministically force recycled path reuse on the first replacement
    online_ids = sorted(loops.keys(), key=lambda k: os.path.getsize(imgs[k]))
    v_small, v_large = online_ids[0], online_ids[-1]
    dead: dict[str, str] = {}
    for vid in (v_small, v_large):
        lp = loops.pop(vid)
        dead[vid] = lp
        for z in res_ddr["zones"]:
            for p in [f"{lp}p{i}" for i in range(1, 16)]:
                if os.path.exists(p):
                    sh(["mdadm", "--manage", z["real_dev"], "--fail", p], check=False)
                    sh(["mdadm", "--manage", z["real_dev"], "--remove", p], check=False)
        sh(["losetup", "-d", lp])
    st_deg2 = _cli_json(state_dir, ["status", "--pool", pool])
    assert st_deg2["state"] == "DEGRADED", st_deg2
    verify_payloads(mnt_dir, manifest)

    replacements = {}
    reused = 0
    for idx, (vid, sz) in enumerate(((v_small, 384), (v_large, 640))):
        imgs.pop(vid)
        img_n = os.path.join(workdir, f"disk_r_{vid}_{sz}m.img")
        forced = dead[v_large] if idx == 0 else None
        lp_n = attach_sparse_loop(img_n, sz, forced)
        reused += int(forced is not None and lp_n == forced)
        res_r = _cli_json(state_dir, ["replace", "--pool", pool, "--old", vid, "--new", lp_n])
        nd = [d["drive_id"] for d in res_r["drives"] if d["path"] == lp_n and d.get("status") == "online"][0]
        replacements[vid] = nd
        imgs[nd] = img_n
        loops[nd] = lp_n
    assert reused == 1, f"expected deterministic reused path (reused={reused})"
    _assert_rebuilt_ddr_members(pool, res_ddr["zones"], replacements, imgs)
    res_sdr = _cli_json(state_dir, ["set-redundancy", "--pool", pool, "--redundancy", "sdr"])
    assert res_sdr["redundancy"] == "sdr" and res_sdr["state"] == "PROTECTED", res_sdr
    assert res_sdr["degraded_zones"] == 0 and res_sdr["unprotected_tail_bytes"] == 0, res_sdr
    verify_payloads(mnt_dir, manifest)
    print(f"PHASE_E PASS: SDR->DDR(RAID6)->2-disk-loss->replace-both->DDR->SDR zones={len(res_sdr['zones'])} tail=0 files=17/17 forced_reused={reused}")
    return res_sdr


def _phase_f_monitor_scrub(
    state_dir: str, mnt_dir: str, pool: str, imgs: dict[str, str], loops: dict[str, str], res_e: dict, manifest: dict[str, str]
) -> dict:
    """Phase F: Detach 384M drive -> monitor auto-reprotects -> scrub passes."""
    small_id = sorted(loops.keys(), key=lambda k: os.path.getsize(imgs[k]))[0]
    lp = loops.pop(small_id)
    imgs.pop(small_id)
    for z in res_e["zones"]:
        for p in [f"{lp}p{i}" for i in range(1, 16)]:
            if os.path.exists(p):
                sh(["mdadm", "--manage", z["real_dev"], "--fail", p], check=False)
                sh(["mdadm", "--manage", z["real_dev"], "--remove", p], check=False)
    sh(["losetup", "-d", lp])
    res_mon = _cli_json(state_dir, ["monitor", "--pool", pool])
    assert res_mon["state"] == "PROTECTED" and res_mon["degraded_zones"] == 0, res_mon
    res_scr = _cli_json(state_dir, ["scrub", "--pool", pool])
    assert res_scr["state"] == "PROTECTED", res_scr
    verify_payloads(mnt_dir, manifest)
    print(f"PHASE_F PASS: monitor auto-reprotect + scrub clean usable={res_scr['protected_usable_bytes']} files=17/17")
    return res_scr


# Operator recipe from README.md. test_bare_recovery.py executes the published block.
BARE_RECOVERY = r"""pool=$1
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
"""


def _phase_g_assemble_and_bare_recovery(
    state_dir: str, mnt_dir: str, pool: str, imgs: dict[str, str], loops: dict[str, str], res_f: dict, manifest: dict[str, str]
) -> None:
    """Phase G: cmd_assemble with bay reversal + mountpoint update, then bare-Linux recovery."""
    sh(["umount", mnt_dir])
    for z in res_f["zones"]:
        sh(["mdadm", "--stop", z["real_dev"]], check=False)
    original_slots = dict(loops)
    assert set(imgs) == set(original_slots), "each test image needs one known loop device"
    for did, slot in original_slots.items():
        backing = (SYS_BLOCK / Path(slot).name / "loop" / "backing_file").read_text().strip()
        assert Path(backing).samefile(imgs[did]), f"{slot} no longer belongs to {did}"
        sh(["losetup", "-d", slot])
    expected = {d["drive_id"] for d in res_f["drives"] if d["status"] == "online"}
    reversed_slots = reversed([original_slots[did] for did in imgs])
    for (did, img), slot in zip(imgs.items(), reversed_slots):
        assert not (SYS_BLOCK / Path(slot).name / "loop" / "backing_file").exists(), f"{slot} is still in use"
        sh(["losetup", "-P", slot, img])
        loops[did] = slot
    assert any(loops[did] != original_slots[did] for did in expected), "no online drive changed bays"
    sh(["udevadm", "settle", "--timeout=10"], check=False)
    mnt_rec = mnt_dir + "-rec"
    res_asm = _cli_json(state_dir, ["assemble", "--pool", pool, "--mountpoint", mnt_rec])
    assert res_asm["mounted"] and res_asm["mountpoint"] == mnt_rec, res_asm
    online = {d["drive_id"]: d["path"] for d in res_asm["drives"] if d["status"] == "online"}
    assert set(online) == expected, f"drive identities after bay reversal: {online}, expected {sorted(expected)}"
    for did, path in online.items():
        backing = (SYS_BLOCK / Path(path).name / "loop" / "backing_file").read_text().strip()
        assert path == loops[did] and Path(backing).samefile(imgs[did]), (
            f"after bay reversal {did} reported {path} ({backing}), expected {loops[did]} ({imgs[did]})"
        )
    verify_payloads(mnt_rec, manifest)
    sh(["umount", mnt_rec])
    devices = [z["real_dev"] for z in res_asm["zones"]]
    assert devices, "bare recovery requires assembled test arrays"
    sh(["btrfs", "device", "scan", "--forget", *devices])
    for device in devices:
        sh(["mdadm", "--stop", device])
    sh(["sh", "-eu", "-c", BARE_RECOVERY, "recover", pool, mnt_dir])
    verify_payloads(mnt_dir, manifest)
    print("PHASE_G PASS: cmd_assemble + bare-Linux reversed-bay mdadm+btrfs verified 17/17 SHA-256")


def _phase_i_online_remove(
    state_dir: str, mnt_dir: str, pool: str, res_f: dict, manifest: dict[str, str]
) -> dict:
    """Phase I: Online healthy drive removal/evacuation via cmd_remove preserving 17/17 payloads."""
    assert len(res_f["drives"]) >= 3, "need >=3 drives before online remove"
    online_ids = [d["drive_id"] for d in res_f["drives"] if d["status"] == "online"]
    target_id = online_ids[0]
    res_i = _cli_json(state_dir, ["remove", "--pool", pool, "--device", target_id])
    assert res_i["state"] == "PROTECTED", res_i
    verify_payloads(mnt_dir, manifest)
    print(f"PHASE_I PASS: cmd_remove({target_id}) state=PROTECTED usable={res_i['protected_usable_bytes']} files=17/17")
    return res_i


def _owned_loops(root: Path) -> set[Path]:
    """Select loop devices by the canonical path of their backing image."""
    result = sh(["losetup", "--list", "--json", "--output", "NAME,BACK-FILE"])
    owned = set()
    for row in json.loads(result.stdout)["loopdevices"]:
        image = row["back-file"]
        if image and Path(image).resolve().parent == root:
            name = row["name"]
            if not re.fullmatch(r"/dev/loop[0-9]+", name):
                raise RuntimeError(f"cannot identify loop for {image}: {name}")
            owned.add(Path(name))
    return owned


def _owned_arrays(pool: str, loops: set[Path]) -> set[Path]:
    """Select this pool's exact zone names and verify every live member."""
    arrays = set()
    for alias in MD_DIR.glob(f"{pool}_z*"):
        if not re.fullmatch(re.escape(pool) + r"_z[0-9]+", alias.name):
            continue
        try:
            device = alias.resolve(strict=True)
        except FileNotFoundError:
            # udev can retain a dangling zone alias briefly after mdadm stops an array.
            device = alias.resolve()
            if not alias.is_symlink() and not alias.exists():
                continue
            if re.fullmatch(r"md[0-9]+", device.name) and not (SYS_BLOCK / device.name).exists():
                continue
            raise
        members = list((SYS_BLOCK / device.name / "slaves").iterdir())
        if not members:
            raise RuntimeError(f"cannot verify an array with no members: {alias}")
        for member in members:
            disk = re.fullmatch(r"(loop[0-9]+)(?:p[0-9]+)?", member.name)
            if not disk or Path("/dev", disk[1]) not in loops:
                raise RuntimeError(f"refusing to stop {alias} with foreign member {member.name}")
        arrays.add(device)
    return arrays


def _workspace_mounts(root: Path) -> dict[Path, Path]:
    """Read mountinfo, including nested and bind mounts on the same filesystem."""
    mounts = {}
    for line in MOUNTINFO.read_text().splitlines():
        location, filesystem = line.split(" - ", 1)
        # Linux mountinfo octal-escapes whitespace and literal backslashes.
        target = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), location.split()[4]))
        if target == root or root in target.parents:
            if target in mounts:
                raise RuntimeError(f"stacked mounts at {target}")
            mounts[target] = Path(filesystem.split()[1]).resolve()
    return mounts


def _mount_id(fd: int) -> str:
    """Identify a mount even if it shares a filesystem with a bind mount."""
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return line.split()[1]
    raise RuntimeError("cannot determine mount identity")


def _discard_workdir(root: Path, pool: str) -> None:
    """Unlink only files in the harness layout. Never recursively remove a tree."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(root, flags)
    try:
        parent_fd = os.open(root.parent, flags)
        try:
            if _mount_id(root_fd) != _mount_id(parent_fd):
                raise RuntimeError("workspace is a separate mount")
        finally:
            os.close(parent_fd)
        if "state" in os.listdir(root_fd):
            state_fd = os.open("state", flags, dir_fd=root_fd)
            try:
                if _mount_id(state_fd) != _mount_id(root_fd):
                    raise RuntimeError("state directory is a separate mount")
                names = os.listdir(state_fd)
                allowed = re.compile(re.escape(pool) + r"(?:\.json|\.lock|-grow-z[0-9]+\.bak)")
                if any(not allowed.fullmatch(name) for name in names):
                    raise RuntimeError("unrecognized contents in state directory")
                for name in names:
                    os.unlink(name, dir_fd=state_fd)
            finally:
                os.close(state_fd)
            os.rmdir("state", dir_fd=root_fd)
        for name in os.listdir(root_fd):
            if name in ("mnt", "mnt-rec"):
                os.rmdir(name, dir_fd=root_fd)
            elif name == "mdadm-bare.conf" or re.fullmatch(r"disk_[a-zA-Z0-9_]+\.img", name):
                os.unlink(name, dir_fd=root_fd)
            else:
                raise RuntimeError(f"unrecognized workspace entry {name}")
    finally:
        os.close(root_fd)
    root.rmdir()


def _cleanup(workdir: str, mnt_dir: str, pool: str) -> None:
    """Leave the workspace intact whenever device or mount release cannot be verified."""
    root = Path(workdir).resolve(strict=True)
    loops = _owned_loops(root)
    arrays = _owned_arrays(pool, loops)
    mounts = _workspace_mounts(root)
    for target, source in mounts.items():
        if target not in (Path(mnt_dir), Path(mnt_dir + "-rec")) or source not in arrays:
            raise RuntimeError(f"unexpected mount {source} at {target}; keeping {root}")
    for target in mounts:
        sh(["umount", str(target)])
    if _workspace_mounts(root):
        raise RuntimeError(f"mounts still present; keeping {root}")
    for device in sorted(arrays):
        if device not in _owned_arrays(pool, _owned_loops(root)):
            raise RuntimeError(f"array ownership changed; keeping {root}")
        sh(["mdadm", "--stop", str(device)])
    sh(["udevadm", "settle", "--timeout=5"])
    if _owned_arrays(pool, loops):
        raise RuntimeError(f"arrays still active; keeping {root}")
    for loop in sorted(loops):
        if loop in _owned_loops(root):
            sys_disk = SYS_BLOCK / loop.name
            children = [sys_disk, *sys_disk.glob(loop.name + "p[0-9]*")]
            if any(any((child / "holders").iterdir()) for child in children):
                raise RuntimeError(f"{loop} still has active holders; keeping {root}")
            sh(["losetup", "-d", str(loop)])
    sh(["udevadm", "settle", "--timeout=5"])
    if _owned_loops(root) or _workspace_mounts(root):
        raise RuntimeError(f"loop devices or mounts still active; keeping {root}")
    _discard_workdir(root, pool)


def main() -> int:
    """Execute 9-phase TranscendRAID kernel loopback E2E suite."""
    foreign_array = foreign_md0_identity()
    workdir = tempfile.mkdtemp(prefix="transcend-e2e-", dir="/var/tmp")
    state_dir = os.path.join(workdir, "state")
    mnt_dir = os.path.join(workdir, "mnt")
    pool = f"trtest_{os.getpid()}"
    try:
        imgs, loops, res_a, manifest = _phase_a_init(workdir, state_dir, mnt_dir, pool)
        res_b = _phase_b_reprotect(state_dir, mnt_dir, pool, loops, imgs, res_a, manifest)
        res_c = _phase_c_add(workdir, state_dir, mnt_dir, pool, imgs, loops, res_b, manifest)
        res_d = _phase_d_replace(workdir, state_dir, mnt_dir, pool, imgs, loops, res_c, manifest)
        res_e = _phase_e_ddr_double_fail(workdir, state_dir, mnt_dir, pool, imgs, loops, manifest)
        res_f = _phase_f_monitor_scrub(state_dir, mnt_dir, pool, imgs, loops, res_e, manifest)
        res_i = _phase_i_online_remove(state_dir, mnt_dir, pool, res_f, manifest)
        _phase_g_assemble_and_bare_recovery(state_dir, mnt_dir, pool, imgs, loops, res_i, manifest)
    finally:
        _cleanup(workdir, mnt_dir, pool)
        if foreign_md0_identity() != foreign_array:
            raise RuntimeError("foreign array md0 changed during the test")
    print("PHASE_H PASS: test mounts, arrays and loops released; workspace removed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
