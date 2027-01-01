"""Kill reprotect after each simulated kernel effect, reload the durable state and run it again."""
from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from subprocess import TimeoutExpired
import os
import pathlib
import re
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import transcend_ops as ops
import transcend_ops_ext as ops_ext
import transcend_quarantine as quarantine
import transcend_rebuild_alias as alias
import transcend_remove_resume as resume
import transcend_retired as retired
import transcend_sys as storage
import transcend_zone_rebuild as rezone
from transcend_math import GPT_HEAD_BYTES, GPT_TAIL_BYTES
from transcend_sys import TranscendSysError

MIB = 1024 ** 2
POOL = "trtestrestart"
FSID = "fsid-restart"
LAYOUT = {0: (0, 1, 2, 3), 1: (0, 1, 2, 3), 2: (1, 2, 3)}
REAL_STATUS = ops.cmd_status
REAL_FLAGS = rezone._member_flags
REAL_PROBE = rezone._probe_write
REAL_IS_MD = rezone._is_md
SDR = {0: ("raid5", ["d0", "d1", "d3"]), 1: ("raid5", ["d0", "d1", "d3"]), 2: ("raid1", ["d1", "d3"])}
DDR = {0: ("raid1", ["d0", "d1", "d3"]), 1: ("raid1", ["d0", "d1", "d3"])}
DDR_TAILS = (("d1", 3), ("d3", 3))


class PowerLoss(Exception):
    """The last effect reached the kernel or the disk, but the tool never returned."""


def md(idx):
    return f"/dev/md/{POOL}_z{idx}"


def parked_dev(idx):
    return f"/dev/md9{idx}"


def stale_dev(idx):
    return f"/dev/md8{idx}"


def zone_of(path):
    """(zone index, True for an inactive container: one a boot left behind, or old metadata that holds the name)."""
    for prefix in ("/dev/md9", "/dev/md8"):
        if path.startswith(prefix):
            return int(path[len(prefix):]), True
    return int(path.rsplit("_z", 1)[1]), False


def slice_path(drive, idx):
    return f"/dev/loop{drive}p{idx + 1}"


def slice_zone(path):
    return int(path.rsplit("p", 1)[1]) - 1


def drive_bytes(drive):
    """A drive that its bands fill: an unpartitioned end would be reported as a tail."""
    last = max(idx for idx, drives in LAYOUT.items() if drive in drives)
    return GPT_HEAD_BYTES + (last + 1) * 64 * MIB + GPT_TAIL_BYTES


def make_state(redundancy):
    level, minimum = ("raid5", 3) if redundancy == "sdr" else ("raid6", 4)
    zones = []
    for idx, drives in LAYOUT.items():
        width = len(drives)
        zones.append({"zone_idx": idx, "md_path": md(idx), "real_dev": md(idx), "start_byte": (4 + 64 * idx) * MIB,
                      "span_bytes": 64 * MIB, "raid_level": level if width >= minimum else "raid1", "raid_devices": width,
                      "usable_bytes": 64 * MIB,
                      "members": [{"drive_id": f"d{d}", "part_num": idx + 1, "part_path": slice_path(d, idx)} for d in drives]})
    drives = [{"drive_id": f"d{d}", "path": f"/dev/loop{d}", "size_bytes": drive_bytes(d), "serial": "", "status": "online",
               "partitions": [{"part_num": idx + 1, "part_path": slice_path(d, idx), "start_byte": (4 + 64 * idx) * MIB,
                               "partuuid": f"GPT-loop{d}p{idx + 1}", "span_bytes": 64 * MIB, "zone_idx": idx}
                              for idx, members in LAYOUT.items() if d in members]}
              for d in range(4)]
    return {"schema": ops.STATE_SCHEMA, "pool": POOL, "mountpoint": "/mock", "redundancy": redundancy,
            "min_zone_bytes": 64 * MIB, "btrfs_uuid": FSID, "drives": drives, "zones": zones, "unprotected_tails": []}


class World(ExitStack):
    """Four drives, three zones, d2 detached. Arrays, signatures, holders and Btrfs membership live apart from
    the saved state, and every simulated command checks what the journal on disk allowed at that moment."""

    def __init__(self, kill_after=None, redundancy="sdr"):
        super().__init__()
        self.kill_after = kill_after
        self.effects = []
        self.detached = {2}
        self._init_faults()
        self._init_identity()
        self.saved = make_state(redundancy)
        self.shapes = {f"old-{z['zone_idx']}": (z["raid_level"], z["raid_devices"]) for z in self.saved["zones"]}
        self.arrays = {z["zone_idx"]: {"uuid": f"old-{z['zone_idx']}", "level": z["raid_level"], "width": z["raid_devices"],
                                       "members": {m["part_path"] for m in z["members"] if m["drive_id"] != "d2"},
                                       "faulty": set(), "building": False}
                       for z in self.saved["zones"]}
        self.parked = {idx: None for idx in LAYOUT}
        self.signs = {slice_path(d, idx): f"old-{idx}" for idx, drives in LAYOUT.items() for d in drives}
        self.registered = {idx + 1: md(idx) for idx in LAYOUT}
        self.next_devid = len(LAYOUT) + 1
        self._install()

    def _init_faults(self):
        self.no_space = set()
        self.fails_after_removal = set()
        self.sham_removal = set()
        self.busy = "none"
        self.sysfs_node = True
        self.devinfo = True
        self.timeout_zone = None
        self.missing_device = False
        self.build_loses = set()
        self.idles = set()
        self.glitches = {}
        self.glitch_after = {}
        self.id_glitch_after = {}
        self.slow = set()
        self.busy_slices = set()
        self.metadata_fails = set()
        self.timeout_lingers = False
        self.unwritable = set()
        self.unreadable = set()
        self.examine_fails = set()
        self.vanishing = set()
        self.rdev_calls = {}
        self.paused_balance = False
        self.other_signature = set()
        self.unlabelled = set()
        self.replaced_parts = set()
        self.forbidden = set()
        self.sticky = set()
        self.stale = {}
        self.unsynced = set()
        self.hooks = {}
        self.unbuilt = set()
        self.udev_stuck = False

    def _init_identity(self):
        self.serials = {}  # node -> serial of the disk now at that node, where it differs from the saved one
        self.lingering_labels = set()  # slices whose label link outlives their drive
        self.held_open = set()  # signed slices that another process keeps open: mdadm cannot open them, every time
        self.node_taken = set()  # drives that left and whose node another disk was given
        self.replaced_after = {}  # slice -> identity reads after which it is another partition

    def _install(self):
        put = lambda module, name, **kw: self.enter_context(patch.object(module, name, **kw))
        self._install_tool(put)
        self._install_journal(put)

    def _install_tool(self, put):
        """The command layer and the shared helpers: state file, mount, md map, labels, Btrfs listing."""
        put(storage, "MD_SYSFS", new=pathlib.Path("/dev/null"))  # never the arrays of the machine that runs the tests
        put(ops, "pool_lock", return_value=nullcontext())
        put(ops, "load_state", side_effect=lambda *_: deepcopy(self.saved))
        put(ops, "save_state", side_effect=self.save)
        put(ops, "refresh_device_paths")
        put(ops, "_is_mounted", return_value=True)
        put(ops, "_check_shrink_headroom")
        put(ops, "btrfs_usage", return_value={"device_size_bytes": 512 * MIB, "used_bytes": MIB, "free_est_bytes": 256 * MIB})
        put(ops, "cmd_status", side_effect=lambda **_: {"pending_reprotect": self.saved.get(rezone.KEY)})
        put(ops, "btrfs_device_count", side_effect=lambda _: len(self.registered))
        put(ops, "run_cmd", side_effect=AssertionError("reprotect issues its commands through the journal module"))
        for module in (ops, resume, rezone):
            put(module, "read_md_state", side_effect=self.health)
        put(ops, "_drive_present", side_effect=self.attached)
        put(ops, "_active_md_members", side_effect=self.active)
        put(os.path, "exists", side_effect=self.attached)
        for module in (resume, rezone):
            put(module, "partlabel_path", side_effect=self.label)
        put(resume, "_shared_fsid", return_value=FSID)
        put(resume, "_mounted_fsid", return_value=FSID)
        put(resume, "_verify_recovery_fs_idle", side_effect=self.idle)
        put(resume, "btrfs_device_list", side_effect=lambda *a, **k: sorted(self.registered.items()))
        put(resume, "_partition_id", side_effect=self.partition_id)
        put(resume, "_member_md", side_effect=self.sign)
        put(resume, "array_uuid", side_effect=self.uuid)
        put(resume, "verify_remove_zone", side_effect=self.verify)
        put(resume, "evacuate_btrfs_device", side_effect=self.evacuate)
        put(retired, "_mounted_members", side_effect=self.mounted_members)
        put(quarantine, "_holders", side_effect=self.holders)
        put(alias, "_rebuild_name_holder", side_effect=self.name_holder)

    def _install_journal(self, put):
        """The reprotect journal's own view of slices, arrays and the kernel."""
        put(rezone, "_holder_device", side_effect=lambda name: {"md1": md, "md9": parked_dev, "md8": stale_dev}[name[:3]](
            int(name[3:])) if name[:3] in ("md1", "md9", "md8") else "/dev/" + name)
        put(rezone, "_is_md", side_effect=lambda name: name.startswith("md"))
        put(rezone, "_array_state", side_effect=self.array_state)
        put(rezone, "_slaves", side_effect=self.slaves)
        put(rezone, "_member_flags", side_effect=self.member_flags)
        put(rezone, "_probe_write", side_effect=self.probe_write)
        put(rezone, "_pinned", side_effect=lambda members: nullcontext({m["part_path"]: self.rdev(m["part_path"])
                                                                       for m in members}))
        put(rezone, "_held", side_effect=self.held)
        put(rezone, "_disk_serial", side_effect=self.serial_of)
        put(rezone, "_rdev", side_effect=self.rdev)
        put(rezone, "_exclusive_operation", side_effect=lambda fsid: self.busy if self.sysfs_node else None)
        # The kernel removes a device inside the caller's ioctl: a removal runs exactly as long as its process.
        put(rezone, "_remove_process", side_effect=lambda: "4242" if self.busy == "device remove" else None)
        put(rezone, "_devinfo", side_effect=lambda fsid: self.devinfo)
        put(rezone, "_device_total", side_effect=lambda mountpoint: len(self.registered) + self.missing_device)
        put(rezone, "_read_mounts", return_value=set())
        put(rezone, "wait_md_idle", side_effect=self.wait)
        put(rezone, "stop_md_zone", side_effect=self.stop)
        put(rezone, "create_md_zone", side_effect=self.create)
        put(rezone, "run_cmd", side_effect=self.command)

    # Probes -------------------------------------------------------------------------------------------------------
    def journal(self):
        return self.saved.get(rezone.KEY) or {}

    def allowed(self):
        journal = self.journal()
        return ({journal.get("uuid"), journal.get("recovery_uuid")} | set(journal.get("superseded") or [])) - {None}

    def group(self, path):
        """The array, the parked container or the stale name holder behind an md node."""
        idx, inactive = zone_of(path)
        if path.startswith("/dev/md8"):
            return self.stale.get(idx)
        return self.parked.get(idx) if inactive else self.arrays.get(idx)

    def attached(self, path):
        if "#detached-" in path:
            return False  # the spelling a load gives a drive none of whose labels it found: no such node exists
        if path.startswith("/dev/loop"):
            rest = path[len("/dev/loop"):]
            drive = int(rest.split("p")[0])
            if "p" not in rest and drive in self.node_taken:
                return True  # another disk now has the node of the drive that left
            return drive not in self.detached
        return path.startswith("/dev/md") and self.group(path) is not None

    def label(self, name, _own=None):
        drive, part = name[len(POOL) + 1:].split("_p")
        path = f"/dev/loop{drive[1:]}p{part}"
        if path in self.lingering_labels:
            return path  # a link udev has not removed yet; the node behind it is gone
        return path if self.attached(path) and path not in self.unlabelled else None

    def held(self, path):
        """The device number held for a slice while it is identified and written; a slice whose drive is gone
        cannot be opened."""
        if not self.attached(path):
            raise rezone._Finding("absent", f"cannot hold {path}: [Errno 2] No such file or directory", "pin")
        return nullcontext(self.rdev(path))

    def serial_of(self, node):
        drive = next(d for d in self.saved["drives"] if d["path"].split("#detached-", 1)[0] == node)
        return self.serials.get(node, drive.get("serial", ""))

    def partition_id(self, pool, member):
        if member["part_path"] in self.forbidden:
            raise AssertionError(f"identified a slice outside the roster: {member['part_path']}")
        later = self.id_glitch_after.get(member["part_path"])
        if later is not None:
            self.id_glitch_after[member["part_path"]] = later - 1
            if later == 0:
                raise TranscendSysError(f"ambiguous or absent PARTUUID at {member['part_path']}")
        swap = self.replaced_after.get(member["part_path"])
        if swap is not None:
            self.replaced_after[member["part_path"]] = swap - 1
            if swap == 0:
                self.replaced_parts.add(member["part_path"])
        return ("gpt-other-" if member["part_path"] in self.replaced_parts else "gpt-") + os.path.basename(member["part_path"])

    def sign(self, path):
        if path in self.forbidden:
            raise AssertionError(f"read a slice outside the roster: {path}")
        if path in self.replaced_parts:
            raise AssertionError(f"read a partition that is not the journaled one any more: {path}")
        if path in self.other_signature:
            raise TranscendSysError(f"unexpected partition signatures at {path}: {{'ext4'}}")
        later = self.glitch_after.get(path)
        if later is not None:
            self.glitch_after[path] = later - 1
        if path in self.unreadable or self.glitches.get(path, 0) > 0 or later == 0:
            self.glitches[path] = self.glitches.get(path, 0) - 1
            raise TranscendSysError(f"command failed (rc=1): wipefs --no-act {path}\nstderr: Input/output error")
        if path in self.examine_fails and self.signs[path]:
            # wipefs found the md signature; mdadm itself did not answer, as with a host whose mdadm is broken.
            raise TranscendSysError(f"command failed (rc=127): mdadm --examine --export {path}\nstderr: error while loading "
                                    "shared libraries")
        return self.signs[path]

    def rdev(self, path):
        """The device number behind a node: a slice whose drive goes away answers differently each time."""
        calls = self.rdev_calls.get(path, 0)
        self.rdev_calls[path] = calls + 1
        return (path, calls) if path in self.vanishing else (path, 0)

    def holders(self, path):
        if not path.startswith("/dev/loop"):
            return set()
        idx = slice_zone(path)
        array, parked, stale = self.arrays.get(idx), self.parked.get(idx), self.stale.get(idx)
        if array and path in array["members"] | array["faulty"]:
            return {f"md1{idx}"}
        if stale and path in stale["members"]:
            return {f"md8{idx}"}
        return {f"md9{idx}"} if parked and path in parked["members"] else set()

    def name_holder(self, path):
        idx = zone_of(path)[0]
        if self.arrays.get(idx):
            return path, None
        if self.stale.get(idx) and self.stale[idx].get("named", True):
            return stale_dev(idx), None
        return (parked_dev(idx), None) if self.parked.get(idx) else (None, None)

    def array_state(self, device):
        if not device.startswith("/dev/md"):
            raise TranscendSysError(f"cannot inspect {device}: [Errno 2] No such file or directory")
        if device.startswith("/dev/md8"):
            return "clean" if self.stale[zone_of(device)[0]].get("running") else "inactive"
        return "inactive" if zone_of(device)[1] else "clean"

    def slaves(self, device):
        return {os.path.basename(path) for path in self.group(device)["members"]}

    def member_flags(self, device, path):
        """md's per-member state: a member that is neither in service nor faulty is a spare."""
        array = self.group(device)
        if array is None or path not in array["members"] | array["faulty"] | array.get("spare", set()):
            return set()
        return {"faulty"} if path in array["faulty"] else {"spare"} if path in array.get("spare", set()) else {"in_sync"}

    def probe_write(self, path, passed=None, device=None):
        journal = self.journal()
        if (journal.get("phase") != "clear" or slice_zone(path) != journal["zone_idx"] or self.holders(path)
                or self.signs[path] is not None or path in self.forbidden or path in self.replaced_parts
                or "gpt-" + os.path.basename(path) not in journal["parts"].values()):
            raise AssertionError(f"probed a slice that is held, signed, foreign or outside the journal: {path}")
        if path in self.busy_slices:
            self.busy_slices.discard(path)
            raise rezone._Finding("busy", f"cannot open {path} for writing: [Errno 16] Device or resource busy", "open")
        if path in self.unwritable:
            reason = "absent" if path in self.vanishing else "unwritable"
            raise rezone._Finding(reason, f"cannot write to {path}: [Errno 5] Input/output error", "write")
        if passed is not None:
            passed.update({"open", "read", "write"})
        self.effect("probe", path)

    def mounted_members(self, state, recovered=None):
        """Complete only while the kernel lists exactly the saved zones other than the journaled one."""
        if not self.devinfo:
            raise FileNotFoundError("/sys/fs/btrfs/fsid-restart/devinfo")
        if state.get("btrfs_uuid") != FSID:
            return None
        owner = (state.get(rezone.KEY) or state.get("pending_remove") or {}).get("zone_idx")
        expected = {z["md_path"] for z in state["zones"] if z["zone_idx"] != owner}
        return {1: ("a", "b")} if set(self.registered.values()) == expected and not self.missing_device else None

    def uuid(self, operation, path):
        array = self.group(path)
        if operation != "--detail" or array is None:
            raise TranscendSysError(f"cannot verify md UUID at {path}")
        return array["uuid"]

    def health(self, path):
        array = self.arrays.get(zone_of(path)[0])
        if array is None:
            return {"present": False, "real_dev": path, "degraded": -1, "raid_disks": 0, "level": "", "sync_action": "missing"}
        return {"present": True, "real_dev": path, "level": array["level"], "raid_disks": array["width"],
                "degraded": array["width"] - len(array["members"]), "sync_action": "resync" if array["building"] else "idle"}

    def active(self, path, strict=True):
        array = self.arrays.get(zone_of(path)[0])
        return set(array["members"]) if array else set()

    def idle(self, state, pending):
        if self.sysfs_node and self.busy != "none":
            raise TranscendSysError(f"filesystem operation in progress ({self.busy}); retry after it finishes")

    def verify(self, zone, mountpoint, active):
        array = self.arrays.get(zone["zone_idx"])
        paths = {m["part_path"] for m in zone["members"]}
        if (array is None or array["members"] != paths or array["width"] != zone["raid_devices"]
                or array["level"] != zone["raid_level"] or zone["md_path"] not in self.registered.values()):
            raise TranscendSysError(f"cannot remove a drive: live members differ for {zone['md_path']}")
        return array["uuid"]

    # Effects ------------------------------------------------------------------------------------------------------
    def effect(self, *what):
        self.effects.append(what)
        self.hooks.pop(what, lambda: None)()
        if self.kill_after is not None and len(self.effects) > self.kill_after:
            self.kill_after = None
            raise PowerLoss(what)

    def save(self, directory, pool, state):
        self.saved = deepcopy(state)
        self.effect("save", self.journal().get("zone_idx"), self.journal().get("phase"))

    def evacuate(self, device, mountpoint):
        idx = zone_of(device)[0]
        journal, array = self.journal(), self.arrays.get(idx)
        if (journal.get("zone_idx") != idx or journal.get("phase") != "evacuate" or array is None
                or array["uuid"] != journal.get("uuid") or device not in self.registered.values()):
            raise AssertionError("evacuation without a saved journal for this registered original array")
        if self.busy != "none":
            # btrfs-progs v6.14 with the kernel's report covered (probe P, fifth pass); with the report visible it
            # says "unable to start device remove, another exclusive operation 'device remove' in progress".
            raise TranscendSysError(f"command failed (rc=1): btrfs device remove {device} {mountpoint}\nstderr: ERROR: error "
                                    f"removing device '{device}': add/delete/balance/replace/resize operation in progress")
        if idx == self.timeout_zone:
            # run_cmd kills the command and waits for it, and a killed removal is cancelled (kernel probe P3):
            # by the time the timeout is reported nothing runs. The lingering variant is a kernel that still
            # reports the removal for a moment.
            self.busy = "device remove" if self.timeout_lingers else "none"
            raise TranscendSysError("timed out after 1s: btrfs device remove") from TimeoutExpired("btrfs", 1)
        if idx in self.no_space:
            raise TranscendSysError(f"command failed (rc=1): btrfs device remove {device} {mountpoint}\n"
                                    f"stderr: ERROR: error removing device '{device}': No space left on device")
        if idx in self.sham_removal:
            return
        self.registered = {devid: path for devid, path in self.registered.items() if path != device}
        if idx in self.fails_after_removal:
            raise TranscendSysError("command failed (rc=1): btrfs device remove\nstderr: ERROR: lost the reply")
        self.effect("evacuate", idx)

    def stop_stale(self, idx):
        """Two things may be stopped: an array of this journal that is not in the filesystem, and an inactive
        array of the pool's old metadata on partitions that no zone uses or that this journal left out."""
        stale = self.stale.get(idx)
        journal = self.journal()
        out = {slice_path(int(d[1:]), idx) for d in journal.get("excluded") or {}}
        enrolled = {m["part_path"] for z in self.saved["zones"] for m in z["members"]} - out
        ours = stale is not None and stale["uuid"] in self.allowed() and stale_dev(idx) not in self.registered.values()
        leftover = (stale is not None and not stale.get("running") and not stale["members"] & enrolled
                    and all(p.startswith("/dev/loop") for p in stale["members"]))
        if journal.get("zone_idx") != idx or journal.get("phase") not in ("clear", "add") or not (ours or leftover):
            raise AssertionError("stopped an array that is neither this journal's nor an inactive leftover of the pool")
        self.stale[idx] = None
        self.effect("unpark-stale", idx)

    def stop(self, path):
        idx, parked = zone_of(path)
        if path.startswith("/dev/md8"):
            return self.stop_stale(idx)
        array = self.parked.get(idx) if parked else self.arrays.get(idx)
        phases = ("clear", "add") if parked else ("clear",)
        if (self.journal().get("zone_idx") != idx or self.journal().get("phase") not in phases or array is None
                or array["uuid"] not in self.allowed() or path in self.registered.values()):
            raise AssertionError("stopped an array that is registered, foreign, or not yet proven evacuated on disk")
        if parked:
            self.parked[idx] = None
        else:
            self.arrays[idx] = None
        self.effect("unpark" if parked else "stop", idx)

    def create(self, path, level, parts, *, md_uuid, members_cleared=False, **kwargs):
        idx = zone_of(path)[0]
        journal = self.journal()
        recorded = [slice_path(int(d[1:]), idx) for d in journal.get("recovery_member_ids", [])]
        if (journal.get("zone_idx") != idx or journal.get("phase") != "clear" or journal.get("recovery_uuid") != md_uuid
                or not members_cleared or self.arrays.get(idx) is not None or any(self.holders(p) for p in parts)
                or any(self.signs[p] for p in parts) or parts != recorded):
            raise AssertionError("creation without a saved checkpoint, on a live array or on uncleared or held slices")
        if set(parts) & self.unwritable:
            raise TranscendSysError(f"command failed (rc=1): mdadm --create {path}\nstderr: mdadm: failed to write superblock")
        bad = set(parts) & self.metadata_fails
        if bad:
            # mdadm wrote the superblocks, the kernel started the array, and a later metadata write failed.
            for part in parts:
                self.signs[part] = md_uuid
            self.shapes[md_uuid] = (level, len(parts))
            self.arrays[idx] = {"uuid": md_uuid, "level": level, "width": len(parts), "members": set(parts) - bad,
                                "faulty": bad, "building": False}
            self.effect("create-failed", idx)
            raise TranscendSysError(f"command failed (rc=1): mdadm --create {path}\nstderr: mdadm: failed to write bitmap")
        self.shapes[md_uuid] = (level, len(parts))
        self.unbuilt.add(md_uuid)
        for part in parts:
            self.signs[part] = md_uuid
            self.effect("signed", part)
        self.arrays[idx] = {"uuid": md_uuid, "level": level, "width": len(parts), "members": set(parts),
                            "faulty": set(), "building": True}
        self.effect("create", idx)
        self.build(idx)
        return path

    def build(self, idx):
        array = self.arrays[idx]
        lost = array["members"] & self.build_loses
        idle = (array["members"] & self.idles) if lost else set()
        array["members"] -= lost | idle
        array["faulty"] |= lost
        array["spare"] = idle  # the target of a recovery that another member's failure cut short
        array["building"] = False
        self.unbuilt.discard(array["uuid"])
        self.effect("built", idx)

    def wait(self, device):
        array = self.arrays.get(zone_of(device)[0])
        if array is None:
            # wait_md_idle reads /sys/block/<md>/md/sync_action and turns the missing file into this error.
            raise TranscendSysError(f"cannot verify {os.path.basename(device)} recovery state: [Errno 2] No such file or directory")
        if array.pop("owes_resync", False):
            array["building"] = True  # wait_md_idle wakes the array first, and md begins
        if array["building"]:
            self.build(zone_of(device)[0])

    def command(self, argv, **kwargs):
        journal = self.journal()
        if argv[:2] == ["mdadm", "--manage"] and argv[3:] == ["--remove", "detached"]:
            if kwargs != {"check": False} or journal.get("phase") != "evacuate" or zone_of(argv[2])[0] != journal["zone_idx"]:
                raise AssertionError(f"dropped detached slots outside a saved journal: {argv}")
            if self.sysfs_node and self.busy != "none":
                raise AssertionError("a command ran although the kernel reported a running filesystem operation")
        elif argv[:2] == ["mdadm", "--zero-superblock"] and len(argv) == 3:
            self.zero(argv[2], journal)
        elif argv[:3] == ["mdadm", "--assemble", "--run"]:
            self.assemble(argv, journal, kwargs)
        elif argv[:2] == ["wipefs", "-a"] or argv[:3] == ["btrfs", "device", "add"]:
            self.enrol(argv, journal)
        elif argv[:4] == ["blkid", "-p", "-o", "export"] and kwargs == {"check": False}:
            # The superblock is on the array once an add has reached the disk, not from the moment the kernel lists it.
            on_disk = argv[4] in self.registered.values() and zone_of(argv[4])[0] not in self.unsynced
            return MagicMock(returncode=0 if on_disk else 2, stdout=f"TYPE=btrfs\nLABEL={POOL}\nUUID={FSID}\n" if on_disk else "")
        elif argv[:3] == ["btrfs", "balance", "status"] and kwargs == {"check": False}:
            if self.sysfs_node:
                raise AssertionError("asked btrfs balance status although the kernel's report exists")
            # btrfs-progs cmd_balance_status: rc=1 and "is paused" for a paused balance, rc=0 when there is none.
            if self.paused_balance:
                return MagicMock(returncode=1, stdout=f"Balance on '{argv[3]}' is paused\n", stderr="")
            return MagicMock(returncode=0, stdout=f"No balance found on '{argv[3]}'\n", stderr="")
        elif argv[0] != "udevadm":
            raise AssertionError(f"unexpected command {argv}")
        elif self.udev_stuck:
            # udevadm settle returns 1 when its timeout passes with events still queued.
            return MagicMock(returncode=1, stdout="", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    def zero(self, path, journal):
        if (journal.get("phase") not in ("clear", "add") or slice_zone(path) != journal["zone_idx"] or self.holders(path)
                or self.signs[path] not in self.allowed() or path in self.forbidden
                or "gpt-" + os.path.basename(path) not in journal["parts"].values()):
            raise AssertionError(f"cleared a slice that is held, blank, foreign or outside the journal: {path}")
        if path in self.slow:
            self.slow.discard(path)
            raise TranscendSysError(f"timed out after 120s: mdadm --zero-superblock {path}; inspect live storage state before retrying")
        # mdadm v4.4 as measured (busy-signed): a slice that another process holds, and a write-protected one.
        if path in self.held_open:
            raise TranscendSysError(f"command failed (rc=2): mdadm --zero-superblock {path}\n"
                                    f"stderr: mdadm: Couldn't open {path} for write - not zeroing")
        if path in self.busy_slices:
            self.busy_slices.discard(path)
            raise TranscendSysError(f"command failed (rc=2): mdadm --zero-superblock {path}\n"
                                    f"stderr: mdadm: Couldn't open {path} for write - not zeroing")
        if path in self.unwritable:
            raise TranscendSysError(f"command failed (rc=1): mdadm --zero-superblock {path}\n"
                                    f"stderr: mdadm: Could not zero superblock on {path}")
        if path in self.sticky:
            return
        self.signs[path] = None
        self.effect("clear", path)

    def assemble(self, argv, journal, kwargs):
        uuid, path, parts = argv[3][len("--uuid="):], argv[4], argv[5:]
        idx = zone_of(path)[0]
        if (kwargs != {"check": False} or journal.get("phase") != "clear" or uuid != journal.get("recovery_uuid")
                or idx != journal["zone_idx"]):
            raise AssertionError(f"assembled something other than the journal's recovery array: {argv}")
        if any(not self.attached(p) or self.signs[p] != uuid for p in parts):
            raise AssertionError(f"asked md to start an array from slices that do not all carry it: {argv}")
        free = {p for p in parts if self.attached(p) and self.signs[p] == uuid and not self.holders(p)}
        if self.arrays.get(idx) is None and not self.parked.get(idx) and len(free) == len(parts) == self.shapes[uuid][1]:
            self.arrays[idx] = {"uuid": uuid, "level": self.shapes[uuid][0], "width": len(parts), "members": free,
                                "faulty": set(), "building": uuid in self.unbuilt}
            self.effect("assemble", idx)

    def enrol(self, argv, journal):
        device = argv[2] if argv[0] == "wipefs" else argv[-2]
        idx = zone_of(device)[0]
        array = self.arrays.get(idx)
        if (idx != journal.get("zone_idx") or journal.get("phase") != "add" or array is None or array["building"]
                or array["uuid"] != journal.get("recovery_uuid") or len(array["members"]) != array["width"]
                or device in self.registered.values()):
            raise AssertionError(f"wiped or added a device that is not this journal's complete new array: {argv}")
        if array.get("owes_resync"):
            # Seen on devices with start_ro=1: the resync begins under this write, and the readback finds the zone syncing.
            raise AssertionError(f"wrote to an array that a boot left read-only before md did the resync that it owes: {argv}")
        if argv[0] == "btrfs":
            self.registered[self.next_devid] = device
            self.next_devid += 1
        self.effect("wipe" if argv[0] == "wipefs" else "add", idx)

    # Driver and invariants ----------------------------------------------------------------------------------------
    def reboot(self):
        """Power returns. Every array is stopped; udev starts what it can and parks an unstartable rest."""
        self.busy = "none"
        for idx, drives in LAYOUT.items():
            before = self.arrays.get(idx)
            self.arrays[idx] = self.parked[idx] = None
            groups = {}
            for path in (slice_path(d, idx) for d in drives):
                if self.attached(path) and self.signs[path]:
                    groups.setdefault(self.signs[path], set()).add(path)
            for uuid, slices in sorted(groups.items()):
                level, width = self.shapes[uuid]
                usable = slices - (before["faulty"] if before and before["uuid"] == uuid else set())
                need = {"raid1": 1, "raid5": width - 1, "raid6": width - 2}[level]
                dirty = uuid in self.unbuilt
                # Probe P6: md refused to start a raid6 that lost a member during its initial resync (dirty and
                # degraded), and started a raid5 that lost one during its initial recovery. A mirror starts.
                refused = dirty and len(usable) < width and level == "raid6"
                if self.arrays[idx] is None and len(usable) >= need and not refused:
                    self.arrays[idx] = {"uuid": uuid, "level": level, "width": width, "members": usable,
                                        "faulty": set(), "building": dirty}
                else:
                    self.parked[idx] = {"uuid": uuid, "members": slices}

    def reprotect(self):
        return ops.cmd_reprotect(pool=POOL, state_dir="/mock", loop_only=True)

    def unsaved_changes(self):
        """Zones whose kernel array differs from the saved record although no journal covers them."""
        owner = self.journal().get("zone_idx")
        wrong = []
        for zone in self.saved["zones"]:
            idx, array = zone["zone_idx"], self.arrays.get(zone["zone_idx"])
            paths = {m["part_path"] for m in zone["members"] if self.attached(m["part_path"])}
            if idx != owner and (array is None or array["members"] != paths or array["width"] != zone["raid_devices"]
                                 or zone["md_path"] not in self.registered.values()):
                wrong.append(idx)
        saved = {z["zone_idx"] for z in self.saved["zones"]}
        wrong.extend(idx for idx, array in self.arrays.items() if array is not None and idx not in saved)
        return wrong


def status_of(world, drive_id):
    return next(d for d in world.saved["drives"] if d["drive_id"] == drive_id)["status"]


def fail_in_place(world, drive):
    """The drive stays attached, md has dropped every slice of it, and nothing may read or write it."""
    slices = {p for p in world.signs if p.startswith(f"/dev/loop{drive}p")}
    world.detached.discard(drive)
    world.forbidden |= slices
    for array in filter(None, world.arrays.values()):
        array["members"] -= slices
        array["faulty"] |= slices


def geometry(world):
    return {z["zone_idx"]: (z["raid_level"], [m["drive_id"] for m in z["members"]]) for z in world.saved["zones"]}


def clean_run(redundancy="sdr"):
    with World(redundancy=redundancy) as world:
        world.reprotect()
        return list(world.effects)


class RestartCase(unittest.TestCase):
    def finish(self, world, attempts=4, reboot=False):
        for _ in range(attempts):
            try:
                world.reprotect()
            except PowerLoss:
                if reboot:
                    world.reboot()
                continue
            return
        self.fail("reprotect did not finish")

    def assert_repaired(self, world, expected, tails=()):
        self.assertNotIn(rezone.KEY, world.saved)
        self.assertEqual(geometry(world), expected)
        self.assertEqual(world.unsaved_changes(), [])
        self.assertEqual(sorted((t["drive_id"], t["part_num"]) for t in world.saved["unprotected_tails"]), sorted(tails))
        live = {array["uuid"] for array in world.arrays.values() if array}
        self.assertFalse({p for p in world.signs if world.attached(p) and world.signs[p] and world.signs[p] not in live})
        self.assertFalse(any(u.startswith("old-") for u in live))
        self.assertFalse(any(world.parked.values()))
        for tail in world.saved["unprotected_tails"]:
            drive = next(d for d in world.saved["drives"] if d["drive_id"] == tail["drive_id"])
            self.assertIsNone(next(p for p in drive["partitions"] if p["part_num"] == tail["part_num"])["zone_idx"])
        claims = {(d["drive_id"], p["zone_idx"]) for d in world.saved["drives"] for p in d["partitions"] if p["zone_idx"] is not None}
        listed = {(m["drive_id"], z["zone_idx"]) for z in world.saved["zones"] for m in z["members"]}
        self.assertEqual({claim for claim in claims if claim[0] != "d2"}, listed)

    def killed_at(self, stack, step, redundancy="sdr"):
        """A world whose reprotect lost power right after the given effect of an otherwise clean run."""
        world = stack.enter_context(World(clean_run(redundancy).index(step), redundancy))
        with self.assertRaises(PowerLoss):
            world.reprotect()
        world.effects.clear()
        return world

    def count_absence(self, world, did="d3", idx=1):
        """A roster drive that is away in phase clear is counted on one run and left out on the next, each run
        stopping with nothing changed but the journal; the run after that goes on without it."""
        effects = len(world.effects)
        with self.assertRaisesRegex(TranscendSysError, rf"^zone {idx}: the slice of {did} is left out if that goes on \(its "
                                                       rf"drive was not attached\); run reprotect again$"):
            world.reprotect()
        with self.assertRaisesRegex(TranscendSysError, rf"^zone {idx}: it is rebuilt without the slice of {did} \(its drive "
                                                       rf"was not attached\); run reprotect again$"):
            world.reprotect()
        self.assertEqual([e for e in world.effects[effects:] if e[0] != "save"], [])
        self.assertEqual(world.journal()["excluded"].get(did), "absent")


class ReprotectRestartTests(RestartCase):
    def test_uninterrupted_run_orders_every_step_behind_the_save_that_allows_it(self):
        with World() as world:
            world.reprotect()
            self.assert_repaired(world, SDR)
            for idx in (2, 1, 0):
                order = [world.effects.index(step) for step in (
                    ("save", idx, "evacuate"), ("evacuate", idx), ("save", idx, "clear"), ("stop", idx), ("create", idx),
                    ("built", idx), ("save", idx, "add"), ("wipe", idx), ("add", idx))]
                self.assertEqual(order, sorted(order))
                self.assertEqual(world.effects[order[-1] + 1], ("save", None, None))
            self.assertEqual([e for e in world.effects if e[0] == "evacuate"], [("evacuate", 2), ("evacuate", 1), ("evacuate", 0)])

    def test_kill_after_every_effect_leaves_no_unjournaled_change_and_the_rerun_completes(self):
        for redundancy, expected, tails in (("sdr", SDR, ()), ("ddr", DDR, DDR_TAILS)):
            total = len(clean_run(redundancy))
            self.assertGreater(total, 40)
            for point in range(total):
                for reboot in (False, True):
                    with self.subTest(redundancy=redundancy, point=point, reboot=reboot), World(point, redundancy) as world:
                        with self.assertRaises(PowerLoss):
                            world.reprotect()
                        self.assertEqual(world.unsaved_changes(), [])
                        if reboot:
                            world.reboot()
                        self.finish(world, reboot=reboot)
                        self.assert_repaired(world, expected, tails)

    FAULTS = {
        "md drops a member": lambda w: setattr(w, "build_loses", {slice_path(3, 1)}),
        "a slice takes no write": lambda w: setattr(w, "unwritable", {slice_path(0, 1)}),
        "a source fails and the target is left idle": lambda w: (setattr(w, "build_loses", {slice_path(0, 1)}),
                                                                setattr(w, "idles", {slice_path(3, 1)})),
        "a probe fails once": lambda w: setattr(w, "glitch_after", {slice_path(3, 1): 1}),
    }

    def run_to_end(self, world, reboot=False, limit=14):
        """Run reprotect until it returns, through a power cut and through the one-time reports about a slice."""
        for _ in range(limit):
            try:
                world.reprotect()
                return
            except PowerLoss:
                if reboot:
                    world.reboot()
            except TranscendSysError as error:
                self.assertRegex(str(error), "rebuilt without the slice|left out if that goes on")
        self.fail("reprotect did not finish")

    def test_kill_after_every_effect_of_a_run_that_meets_a_failing_slice_ends_like_the_unkilled_run(self):
        for name, fault in self.FAULTS.items():
            with World() as reference:
                fault(reference)
                self.run_to_end(reference)
                expected, total = geometry(reference), len(reference.effects)
                statuses = {d["drive_id"]: d["status"] for d in reference.saved["drives"]}
            self.assertGreater(total, 40)
            for point in range(total):
                for reboot in (False, True):
                    with self.subTest(fault=name, point=point, reboot=reboot), World(point) as world:
                        fault(world)
                        self.run_to_end(world, reboot=reboot)
                        self.assertNotIn(rezone.KEY, world.saved)
                        self.assertEqual(world.unsaved_changes(), [])
                        self.assertEqual(geometry(world), expected)
                        self.assertEqual({d["drive_id"]: d["status"] for d in world.saved["drives"]}, statuses)
                        quarantined = {slice_path(int(d["drive_id"][1:]), p["part_num"] - 1) for d in world.saved["drives"]
                                       for p in d["partitions"] if p.get("reclaim_failed")}
                        for parked in filter(None, world.parked.values()):
                            # Only a slice that was left out and could not be cleared may still be parked by a boot.
                            self.assertLessEqual(parked["members"], quarantined)

    def test_two_kills_close_together_still_complete(self):
        total = len(clean_run())
        for first in range(0, total, 2):
            for second in (0, 1, 2):
                with self.subTest(first=first, second=second), World(first) as world:
                    with self.assertRaises(PowerLoss):
                        world.reprotect()
                    world.reboot()
                    world.effects.clear()
                    world.kill_after = second
                    try:
                        world.reprotect()
                    except PowerLoss:
                        self.assertEqual(world.unsaved_changes(), [])
                        self.finish(world)
                    self.assert_repaired(world, SDR)

    def test_journal_saves_keep_drive_statuses_until_the_final_save(self):
        effects = clean_run()
        with World(effects.index(("stop", 1))) as world:
            with self.assertRaises(PowerLoss):
                world.reprotect()
            self.assertEqual(world.journal()["zone_idx"], 1)
            self.assertEqual({d["drive_id"]: d["status"] for d in world.saved["drives"]},
                             {"d0": "online", "d1": "online", "d2": "online", "d3": "online"})
            self.assertEqual(geometry(world)[2], ("raid1", ["d1", "d3"]))
            self.finish(world)
            self.assertEqual(next(d for d in world.saved["drives"] if d["drive_id"] == "d2")["status"], "removed")

    def test_failed_evacuation_keeps_finished_zones_and_withdraws_the_journal(self):
        with World() as world:
            world.no_space = {0}
            for _ in range(2):
                with self.assertRaisesRegex(TranscendSysError, "No space left on device"):
                    world.reprotect()
                self.assertNotIn(rezone.KEY, world.saved)
                self.assertEqual(geometry(world), {**SDR, 0: ("raid5", ["d0", "d1", "d2", "d3"])})
                self.assertEqual(world.unsaved_changes(), [])
                self.assertEqual(world.arrays[0]["uuid"], "old-0")
            self.assertEqual([e for e in world.effects if e[0] in ("stop", "clear") and e[1] in (0, "/dev/loop0p1")], [])
            ops._load_operational_state("/mock", POOL, True)
            world.no_space = set()
            world.reprotect()
            self.assert_repaired(world, SDR)

    def test_failed_evacuation_keeps_the_journal_unless_nothing_provably_changed(self):
        with World() as world:
            # A kernel that does not report exclusive operations cannot show that an earlier removal has ended.
            world.sysfs_node, world.busy = False, "device remove"
            with self.assertRaisesRegex(TranscendSysError, "operation in progress"):
                world.reprotect()
            self.assertEqual((world.journal()["zone_idx"], world.journal()["phase"]), (2, "evacuate"))
            self.assertEqual([e for e in world.effects if e[0] != "save"], [])
            world.busy = "none"
            world.reprotect()
            self.assert_repaired(world, SDR)
        for refusal in ("space", "headroom"):
            with self.subTest(refusal=refusal), World() as world:
                # The same kernel, a journal this run began and a failure that is no timeout: nothing can be running.
                world.sysfs_node = False
                world.no_space = {2} if refusal == "space" else set()
                with patch.object(ops, "_check_shrink_headroom", side_effect=[None, TranscendSysError("insufficient evacuation headroom")]
                                  if refusal == "headroom" else None):
                    with self.assertRaisesRegex(TranscendSysError, "No space left|insufficient evacuation headroom"):
                        world.reprotect()
                self.assertNotIn(rezone.KEY, world.saved)
                self.assertEqual(world.unsaved_changes(), [])
                ops._load_operational_state("/mock", POOL, True)
        with World() as world:
            world.fails_after_removal = {2}
            with self.assertRaisesRegex(TranscendSysError, "lost the reply"):
                world.reprotect()
            self.assertEqual((world.journal()["zone_idx"], world.journal()["phase"]), (2, "evacuate"))
            world.reprotect()
            self.assert_repaired(world, SDR)

    def test_refused_headroom_withdraws_the_journal_of_the_untouched_zone(self):
        with World() as world:
            calls = []
            def headroom(**_):
                calls.append(1)
                if len(calls) > 1:
                    raise TranscendSysError("insufficient evacuation headroom")
            with patch.object(ops, "_check_shrink_headroom", side_effect=headroom):
                with self.assertRaisesRegex(TranscendSysError, "insufficient evacuation headroom"):
                    world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual([e for e in world.effects if e[0] != "save"], [])

    def test_timed_out_evacuation_keeps_the_journal_while_the_kernel_still_reports_the_removal(self):
        with World() as world:
            world.timeout_zone, world.timeout_lingers = 2, True
            with self.assertRaisesRegex(TranscendSysError, "timed out"):
                world.reprotect()
            self.assertEqual(world.journal()["zone_idx"], 2)
            with self.assertRaisesRegex(TranscendSysError, "operation in progress"):
                world.reprotect()
            self.assertEqual([e for e in world.effects if e[0] != "save"], [])
            world.timeout_zone, world.busy = None, "none"
            world.registered = {devid: path for devid, path in world.registered.items() if path != md(2)}
            world.reprotect()
            self.assert_repaired(world, SDR)
            self.assertNotIn(("evacuate", 2), world.effects)

    def test_timed_out_evacuation_is_withdrawn_once_its_removal_has_ended(self):
        for report in (True, False):
            with self.subTest(report=report), World() as world:
                world.timeout_zone, world.sysfs_node = 2, report
                with self.assertRaisesRegex(TranscendSysError, "timed out"):
                    world.reprotect()
                # The command was killed and waited for; the removal is over and the zone is still registered.
                self.assertNotIn(rezone.KEY, world.saved)
                self.assertEqual(world.unsaved_changes(), [])
                world.timeout_zone = None
                world.reprotect()
                self.assert_repaired(world, SDR)

    def test_missing_filesystem_device_is_not_taken_for_an_evacuation(self):
        with World(clean_run().index(("save", 2, "evacuate"))) as world:
            with self.assertRaises(PowerLoss):
                world.reprotect()
            world.registered = {devid: path for devid, path in world.registered.items() if path != md(2)}
            world.missing_device = True
            for _ in range(2):
                with self.assertRaisesRegex(TranscendSysError, "cannot prove the evacuation of zone 2"):
                    world.reprotect()
            self.assertEqual(world.journal()["phase"], "evacuate")
            self.assertEqual(world.arrays[2]["uuid"], "old-2")
            self.assertEqual([e for e in world.effects if e[0] in ("stop", "clear", "unpark")], [])
            # Without the kernel's per-device report the filesystem's own device count gives the same answer.
            world.devinfo = False
            with self.assertRaisesRegex(TranscendSysError, "cannot prove the evacuation of zone 2"):
                world.reprotect()
            self.assertEqual(world.journal()["phase"], "evacuate")
            world.missing_device = False
            world.reprotect()
            self.assert_repaired(world, SDR)

    def test_kernel_without_device_and_operation_reports_still_completes_and_survives_kills(self):
        with World() as world:
            world.devinfo = world.sysfs_node = False
            world.reprotect()
            self.assert_repaired(world, SDR)
        total = len(clean_run())
        for point in range(0, total, 3):
            with self.subTest(point=point), World(point) as world:
                world.devinfo = world.sysfs_node = False
                with self.assertRaises(PowerLoss):
                    world.reprotect()
                world.reboot()
                self.finish(world, reboot=True)
                self.assert_repaired(world, SDR)

    def test_other_commands_refuse_while_a_zone_rebuild_is_journaled(self):
        with World(kill_after=4) as world:
            with self.assertRaises(PowerLoss):
                world.reprotect()
            self.assertIn(rezone.KEY, world.saved)
            for allow in ({}, {"allow_removal": True}, {"allow_removal": True, "allow_reclaim": True}):
                with self.subTest(allow=allow), self.assertRaisesRegex(TranscendSysError, "run reprotect first"):
                    ops._load_operational_state("/mock", POOL, True, **allow)
            with self.assertRaisesRegex(TranscendSysError, "pending zone reprotection; run reprotect first"):
                ops.cmd_scrub(pool=POOL, state_dir="/mock", loop_only=True)
            common = {"pool": POOL, "state_dir": "/mock", "loop_only": True}
            commands = {"add": lambda: ops.cmd_add(device="/dev/loop7", force_wipe=False, **common),
                        "remove": lambda: ops.cmd_remove(target="d1", **common),
                        "set-redundancy": lambda: ops.cmd_set_redundancy(target_redundancy="ddr", **common),
                        "replace": lambda: ops.cmd_replace(old_target="d2", new_device="/dev/loop7", force_wipe=False, **common)}
            world.effects.clear()
            with patch.object(ops, "validate_target_device", return_value=("/dev/loop7", 256 * MIB, "")), \
                 patch.object(ops_ext, "validate_target_device", return_value=("/dev/loop7", 256 * MIB, "")):
                for name, command in commands.items():
                    with self.subTest(command=name), self.assertRaisesRegex(TranscendSysError, "^pending zone reprotection"):
                        command()
            self.assertEqual([e for e in world.effects if e[0] != "save"], [])
            self.assertEqual(ops._load_operational_state("/mock", POOL, True, allow_reprotect=True)[rezone.KEY]["zone_idx"], 2)

    def test_refused_zone_is_reported_and_the_other_zones_are_still_repaired(self):
        with World() as world:
            world.signs[slice_path(1, 1)] = "someone-else"
            with self.assertRaisesRegex(TranscendSysError, "zones left degraded: z1: foreign md signature"):
                world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(geometry(world), {**SDR, 1: ("raid5", ["d0", "d1", "d2", "d3"])})
            self.assertEqual(world.arrays[1]["uuid"], "old-1")
            self.assertEqual(world.unsaved_changes(), [])
            self.assertEqual([e for e in world.effects if e[0] != "save" and e[1] in (1, slice_path(1, 1))], [])

    def test_refusal_is_still_reported_when_a_later_zone_fails(self):
        with World() as world:
            world.signs[slice_path(1, 2)] = "someone-else"
            world.no_space = {1}
            with self.assertRaisesRegex(TranscendSysError, "No space left on device.*; zones left degraded: z2: foreign md signature"):
                world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
        with World() as world:
            world.signs[slice_path(1, 2)] = "someone-else"
            world.registered = {1: md(0)}
            with self.assertRaisesRegex(TranscendSysError, "zones left degraded: z2: .*; z1: .*< 2 devices; z0: .*< 2 devices"):
                world.reprotect()
            self.assertEqual([e for e in world.effects if e[0] != "save"], [])

    def test_begin_refusals_change_nothing(self):
        cases = {
            "foreign md signature": lambda w: w.signs.__setitem__(slice_path(1, 2), "someone-else"),
            "not registered in the filesystem": lambda w: setattr(w, "registered", {1: md(0), 2: md(1)}),
            "are not its surviving slices": lambda w: w.arrays[2]["members"].add("/dev/loop9p3"),
            "has no member in service; inspect the array": lambda w: w.arrays[2]["members"].clear(),
            "differs from its saved record": lambda w: w.arrays[2].__setitem__("width", 4),
            "not the partition this pool created": lambda w: w.saved["drives"][3]["partitions"][2].__setitem__("partuuid", "other"),
            "no array and no reprotect journal": lambda w: (w.arrays.__setitem__(2, None), w.detached.add(9)),
            "operation in progress": lambda w: setattr(w, "busy", "balance"),
        }
        for message, damage in cases.items():
            with self.subTest(message=message), World() as world:
                damage(world)
                with patch.object(ops, "_surviving_ids_and_degraded", return_value=({"d0", "d1", "d3"}, {2})):
                    with self.assertRaisesRegex(TranscendSysError, message):
                        world.reprotect()
                self.assertEqual([e for e in world.effects if e[0] != "save"], [])
                self.assertNotIn(rezone.KEY, world.saved)

    def test_begin_refuses_while_another_journal_is_open(self):
        with World() as world:
            state = deepcopy(world.saved)
            for key in ("pending_remove", "pending_reclaim", "pending_relayout", "pending_add", "pending_replace", rezone.KEY):
                with self.subTest(key=key), self.assertRaisesRegex(TranscendSysError, "another zone transaction is pending"):
                    rezone.begin(dict(state, **{key: {"zone_idx": 0}}), state["zones"][2], {"d1", "d3"}, world.active, MagicMock())

    def test_foreign_array_under_the_zone_name_is_neither_stopped_nor_cleared(self):
        with World(clean_run().index(("save", 2, "clear"))) as world:
            with self.assertRaises(PowerLoss):
                world.reprotect()
            world.arrays[2]["uuid"] = "someone-else"
            with self.assertRaisesRegex(TranscendSysError, "cannot be released"):
                world.reprotect()
            self.assertNotIn(("stop", 2), world.effects)
            self.assertFalse([e for e in world.effects if e[0] == "clear"])
            self.assertEqual(world.journal()["phase"], "clear")

    def test_placeholder_and_failed_drive_slices_are_never_read_or_written(self):
        with World() as world:
            zone = next(z for z in world.saved["zones"] if z["zone_idx"] == 1)
            next(m for m in zone["members"] if m["drive_id"] == "d0")["quarantined_slot"] = True
            world.arrays[1]["members"].discard(slice_path(0, 1))
            world.detached.discard(2)
            for array in world.arrays.values():
                array["faulty"] |= {p for p in world.signs if p.startswith("/dev/loop2p")}
            world.forbidden = {slice_path(0, 1)} | {p for p in world.signs if p.startswith("/dev/loop2p")}
            world.signs[slice_path(0, 1)] = "someone-else"
            world.reprotect()
            self.assertEqual(world.signs[slice_path(0, 1)], "someone-else")
            self.assertEqual(geometry(world), {**SDR, 1: ("raid1", ["d1", "d3"])})
            self.assertEqual({world.signs[p] for p in world.signs if p.startswith("/dev/loop2p")}, {"old-0", "old-1", "old-2"})
            self.assertEqual(next(d for d in world.saved["drives"] if d["drive_id"] == "d2")["status"], "failed")

    def test_registered_recovery_array_that_lost_a_member_is_adopted_and_repaired_in_a_new_journal(self):
        with World(clean_run().index(("add", 1))) as world:
            with self.assertRaises(PowerLoss):
                world.reprotect()
            self.assertEqual((world.journal()["zone_idx"], world.journal()["phase"]), (1, "add"))
            world.detached.add(0)
            for array in world.arrays.values():
                array["members"] = {p for p in array["members"] if not p.startswith("/dev/loop0p")}
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(geometry(world), {0: ("raid1", ["d1", "d3"]), 1: ("raid1", ["d1", "d3"]), 2: ("raid1", ["d1", "d3"])})
            self.assertEqual(world.unsaved_changes(), [])

    def test_member_that_md_drops_during_the_build_is_left_out_and_the_zone_is_rebuilt_without_it(self):
        with World() as world:
            world.build_loses = {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, r"zone 1: it is rebuilt without the slice of d3 \(md marked it faulty in "
                                                           r"the recovery array\); run reprotect again"):
                world.reprotect()
            journal = world.journal()
            first = journal["recovery_uuid"]
            self.assertEqual((journal["zone_idx"], journal["phase"], journal["excluded"]), (1, "clear", {"d3": "dropped"}))
            self.assertNotIn(md(1), world.registered.values())
            self.assertNotIn(("add", 1), world.effects)
            self.assertEqual(geometry(world)[2], ("raid1", ["d1", "d3"]))
            # The drive stays attached and keeps failing in that slice. The next run does not use the slice again.
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(geometry(world), {**SDR, 1: ("raid1", ["d0", "d1"])})
            self.assertEqual(world.unsaved_changes(), [])
            self.assertNotEqual(world.arrays[1]["uuid"], first)
            self.assertIsNone(world.signs[slice_path(3, 1)])
            part = next(p for p in world.saved["drives"][3]["partitions"] if p["part_num"] == 2)
            self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, True))
            self.assertEqual(status_of(world, "d3"), "online")
            self.assertEqual([e for e in world.effects if e[0] == "create" and e[1] == 1], [("create", 1), ("create", 1)])
            self.assertEqual(ops._load_operational_state("/mock", POOL, True)["unprotected_tails"], [])

    def test_drive_left_out_of_its_last_zone_is_retired_as_failed(self):
        with World() as world:
            world.build_loses = {slice_path(0, 1), slice_path(0, 0)}
            for zone in (1, 0):
                with self.assertRaisesRegex(TranscendSysError, f"zone {zone}: it is rebuilt without the slice of d0"):
                    world.reprotect()
                self.assertEqual(status_of(world, "d0"), "online")
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(geometry(world), {idx: ("raid1", ["d1", "d3"]) for idx in LAYOUT})
            self.assertEqual((status_of(world, "d0"), status_of(world, "d2")), ("failed", "removed"))
            self.assertFalse([t for t in world.saved["unprotected_tails"] if t["drive_id"] == "d0"])
            self.assertEqual(world.unsaved_changes(), [])

    def test_every_member_dropped_ends_with_the_zone_released_not_with_a_loop(self):
        with World() as world:
            world.build_loses = {slice_path(1, 2), slice_path(3, 2)}
            with self.assertRaisesRegex(TranscendSysError, "rebuilt without the slice of d1 .*rebuilt without the slice of d3 "):
                world.reprotect()
            world.build_loses = set()
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(geometry(world), {0: SDR[0], 1: SDR[1]})
            self.assertEqual(world.unsaved_changes(), [])
            self.assertEqual(world.saved["unprotected_tails"], [])

    def test_source_that_fails_during_the_build_does_not_cost_the_idle_recovery_target(self):
        with World() as world:
            # md fails d0 while it rebuilds onto d3: the recovery stops and d3 is left as a spare, not faulty.
            world.build_loses, world.idles = {slice_path(0, 1)}, {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, "zone 1: it is rebuilt without the slice of d0 "):
                world.reprotect()
            self.assertEqual(world.journal()["excluded"], {"d0": "dropped"})
            world.reprotect()
            self.assertEqual(geometry(world), {**SDR, 1: ("raid1", ["d1", "d3"])})
            self.assertEqual(world.unsaved_changes(), [])

    def test_member_whose_drive_goes_away_during_the_build_is_not_blamed(self):
        with World() as world:
            def unplug():
                world.detached.add(3)
                world.build_loses = {slice_path(3, 1)}
            world.hooks[("create", 1)] = unplug
            with self.assertRaisesRegex(TranscendSysError, "recovery array of zone 1 is incomplete after its build"):
                world.reprotect()
            self.assertNotIn("excluded", world.journal())
            # The drive is back and healthy: the zone is built on all three again. When its device went away,
            # udev's `mdadm -If` took the member out of every array, so no array still lists it as faulty.
            world.detached.discard(3)
            world.build_loses = set()
            for array in world.arrays.values():
                if array:
                    array["faulty"] = {p for p in array["faulty"] if not p.startswith("/dev/loop3p")}
            for array in world.arrays.values():
                if array and array["uuid"].startswith("old-"):
                    array["members"] |= {p for p in world.signs if p.startswith("/dev/loop3p") and world.signs[p] == array["uuid"]}
            world.reprotect()
            self.assert_repaired(world, SDR)
            self.assertEqual(status_of(world, "d3"), "online")

    def test_blank_slice_that_takes_no_write_is_found_before_md_fails_on_it(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("clear", slice_path(3, 1)))
            self.assertEqual({world.signs[slice_path(d, 1)] for d in (0, 1, 3)}, {None})
            world.unwritable = {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, r"zone 1: it is rebuilt without the slice of d3 \(a write to it failed\)"):
                world.reprotect()
            self.assertEqual([e for e in world.effects if e[0] in ("probe", "create")],
                             [("probe", slice_path(0, 1)), ("probe", slice_path(1, 1))])
            world.reprotect()
            self.assertEqual(geometry(world), {**SDR, 1: ("raid1", ["d0", "d1"])})
            self.assertEqual(world.unsaved_changes(), [])

    def test_slice_that_cannot_be_read_twice_is_left_out_and_never_written(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.unreadable = {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, r"zone 1: the slice of d3 is left out if that goes on "
                                                           r"\(its metadata could not be read\); run reprotect again"):
                world.reprotect()
            self.assertEqual(world.effects, [("save", 1, "clear")])
            self.assertEqual((world.journal()["suspected"], world.journal()["excluded"]), ({"d3": 1}, {}))
            with self.assertRaisesRegex(TranscendSysError, r"zone 1: it is rebuilt without the slice of d3 \(its metadata could not"):
                world.reprotect()
            self.assertEqual((world.journal()["suspected"], world.journal()["excluded"]), ({}, {"d3": "unreadable"}))
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(geometry(world)[1], ("raid1", ["d0", "d1"]))
            self.assertEqual(world.signs[slice_path(3, 1)], "old-1")
            self.assertNotIn(("clear", slice_path(3, 1)), world.effects)
            part = next(p for p in world.saved["drives"][3]["partitions"] if p["part_num"] == 2)
            self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, True))

    def test_another_filesystem_on_a_roster_slice_is_evidence_at_once(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("stop", 1))
            world.other_signature = {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, r"zone 1: it is rebuilt without the slice of d3 \(it is another partition"):
                world.reprotect()
            self.assertEqual(world.journal()["excluded"], {"d3": "foreign"})
            self.assertEqual(world.effects, [("save", 1, "clear")])

    def test_probe_that_fails_once_costs_a_run_and_no_slice(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.glitches = {slice_path(3, 1): 1}
            with self.assertRaisesRegex(TranscendSysError, "the slice of d3 is left out if that goes on"):
                world.reprotect()
            world.hooks[("save", 1, "add")] = lambda: self.assertNotIn("suspected", world.journal())
            world.reprotect()
            self.assertNotIn(("save", 1, "add"), world.hooks)
            self.assert_repaired(world, SDR)

    def test_failure_that_changes_its_kind_or_is_not_consecutive_still_counts_for_the_same_drive(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.glitches = {slice_path(3, 1): 1}
            with self.assertRaisesRegex(TranscendSysError, "left out if that goes on"):
                world.reprotect()
            def power_cut():
                raise PowerLoss("after the stop")
            world.hooks[("stop", 1)] = power_cut
            with self.assertRaises(PowerLoss):
                world.reprotect()
            self.assertEqual(world.journal()["suspected"], {"d3": 1})
            # The second failure is of another kind, and a run without one lies between: it is the same drive.
            real = world.partition_id
            def lookup(pool, member):
                if member["part_path"] == slice_path(3, 1):
                    raise TranscendSysError("ambiguous or absent PARTUUID")
                return real(pool, member)
            with patch.object(resume, "_partition_id", side_effect=lookup):
                with self.assertRaisesRegex(TranscendSysError, "rebuilt without the slice of d3 .its partition identity"):
                    world.reprotect()
            self.assertEqual(world.journal()["excluded"], {"d3": "unidentified"})

    def test_failed_read_or_slow_answer_while_clearing_is_no_evidence(self):
        for knob, value, reason in (("glitch_after", {slice_path(3, 1): 1}, "its metadata could not be read"),
                                    ("id_glitch_after", {slice_path(3, 1): 1}, "its partition identity could not be read"),
                                    ("slow", {slice_path(3, 1)}, "it was in use, could not be opened for writing, or did not answer in time")):
            with self.subTest(knob=knob), ExitStack() as stack:
                # The first read of the run succeeds; the failure comes when the slice is about to be cleared.
                world = self.killed_at(stack, ("save", 1, "clear"))
                setattr(world, knob, value)
                with self.assertRaisesRegex(TranscendSysError, f"the slice of d3 is left out if that goes on .{reason}"):
                    world.reprotect()
                self.assertEqual((world.journal()["suspected"], world.journal()["excluded"]), ({"d3": 1}, {}))
                self.assertEqual(world.signs[slice_path(3, 1)], "old-1")
                world.reprotect()
                self.assert_repaired(world, SDR)
        with World() as world:
            # udev parks a slice again while the others are being cleared. That is a holder for the moment, not
            # another owner: the run stops, and the next one releases the container and goes on.
            world.hooks[("clear", slice_path(0, 1))] = lambda: world.parked.__setitem__(
                1, {"uuid": "old-1", "members": {slice_path(3, 1)}})
            with self.assertRaisesRegex(TranscendSysError, "the slice of d3 is left out if that goes on .it was in use"):
                world.reprotect()
            self.assertEqual(world.signs[slice_path(3, 1)], "old-1")
            world.reprotect()
            self.assert_repaired(world, SDR)
        with ExitStack() as stack:
            world = self.killed_at(stack, ("clear", slice_path(3, 1)))
            world.busy_slices = {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, "the slice of d3 is left out if that goes on .it was in use"):
                world.reprotect()
            world.reprotect()
            self.assert_repaired(world, SDR)
        with ExitStack() as stack:
            # A slice that still carries the old metadata and that another process has open: mdadm would only
            # say that it did not clear it. The tool asks first, and the answer is no evidence against the drive.
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.busy_slices = {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, "the slice of d3 is left out if that goes on .it was in use"):
                world.reprotect()
            self.assertEqual((world.signs[slice_path(3, 1)], world.journal()["excluded"]), ("old-1", {}))
            world.reprotect()
            self.assert_repaired(world, SDR)

    def test_member_that_md_marks_faulty_in_a_failed_or_resumed_build_is_left_out(self):
        with World() as world:
            # mdadm --create itself fails, but the kernel array exists and names the member it could not write.
            world.metadata_fails = {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, r"zone 1: it is rebuilt without the slice of d3 \(md marked it faulty"):
                world.reprotect()
            self.assertEqual(world.journal()["excluded"], {"d3": "dropped"})
            world.reprotect()
            self.assertEqual(geometry(world), {**SDR, 1: ("raid1", ["d0", "d1"])})
            self.assertEqual(world.unsaved_changes(), [])
        with ExitStack() as stack:
            # The run was cut during the build. The next run watches the build to its end and reads md's verdict
            # from the array it resumed: it does not build once more on the same slices first.
            world = self.killed_at(stack, ("create", 1))
            world.build_loses = {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, "zone 1: it is rebuilt without the slice of d3 "):
                world.reprotect()
            self.assertNotIn(("create", 1), world.effects)
            self.assertEqual(world.journal()["excluded"], {"d3": "dropped"})

    def test_absent_roster_drive_is_counted_and_left_out_on_its_second_absence(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.detached.add(3)
            for array in world.arrays.values():
                array["members"] = {p for p in array["members"] if not p.startswith("/dev/loop3p")}
            with self.assertRaisesRegex(TranscendSysError, r"^zone 1: the slice of d3 is left out if that goes on \(its drive was not "
                                                           r"attached\); run reprotect again$"):
                world.reprotect()
            self.assertEqual([e for e in world.effects if e[0] != "save"], [])
            with self.assertRaisesRegex(TranscendSysError, r"^zone 1: it is rebuilt without the slice of d3 \(its drive was not "
                                                           r"attached\); run reprotect again$"):
                world.reprotect()
            def after_zone_1():
                # Left out with nothing against the slice itself: it is quarantined all the same, with the record that
                # assemble and the cleanup after mount use, since d3's old metadata could not be cleared while it was away.
                part = next(p for p in world.saved["drives"][3]["partitions"] if p["part_num"] == 2)
                self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, True))
                self.assertEqual({k: part["quarantine_cleanup"][k] for k in ("md_uuid", "zone_idx", "part_num")},
                                 {"md_uuid": "old-1", "zone_idx": 1, "part_num": 2})
                self.assertEqual(alias._records(world.saved, world.saved["zones"][1])[0][0]["drive_id"], "d3")
            world.hooks[("save", 2, "evacuate")] = after_zone_1
            world.reprotect()
            self.assertNotIn(("save", 2, "evacuate"), world.hooks)
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(geometry(world)[1], ("raid1", ["d0", "d1"]))
            self.assertEqual(status_of(world, "d3"), "removed")
        with ExitStack() as stack:
            # Back on the next run: the zone waited one run and is built with it.
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.detached.add(3)
            with self.assertRaisesRegex(TranscendSysError, r"the slice of d3 is left out if that goes on \(its drive was not attached\)"):
                world.reprotect()
            world.detached.discard(3)
            world.reprotect()
            self.assert_repaired(world, SDR)

    def test_recovery_array_gets_a_new_uuid_when_its_members_change(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("create", 1))
            first = world.journal()["recovery_uuid"]
            world.detached.add(3)
            for array in world.arrays.values():
                array["members"] = {p for p in array["members"] if not p.startswith("/dev/loop3p")}
            world.kill_after = world.effects.index(("create", 1)) if ("create", 1) in world.effects else None
            world.hooks[("create", 1)] = lambda: self.assertEqual(world.journal()["superseded"], [first])
            self.count_absence(world)
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(geometry(world)[1], ("raid1", ["d0", "d1"]))
            self.assertNotEqual(world.arrays[1]["uuid"], first)
            # The slice of the drive that went away still carries the first array's UUID, which no array has now.
            self.assertEqual(world.signs[slice_path(3, 1)], first)
            self.assertNotIn(first, {array["uuid"] for array in world.arrays.values() if array})
        with ExitStack() as stack:
            # The same members again keep the recorded UUID: the interrupted build is cleared and built anew under it.
            world = self.killed_at(stack, ("signed", slice_path(0, 1)))
            first = world.journal()["recovery_uuid"]
            world.reprotect()
            self.assertEqual((world.arrays[1]["uuid"], world.shapes[first]), (first, ("raid5", 3)))
            self.assert_repaired(world, SDR)

    def test_slice_that_returns_with_a_superseded_array_is_this_journals_own_and_is_cleared(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("create", 1))
            first = world.journal()["recovery_uuid"]
            world.detached.add(3)
            for array in world.arrays.values():
                array["members"] = {p for p in array["members"] if not p.startswith("/dev/loop3p")}
            def power_cut():
                raise PowerLoss("after the narrower array was created")
            world.hooks[("create", 1)] = power_cut
            self.count_absence(world)
            with self.assertRaises(PowerLoss):
                world.reprotect()
            journal = world.journal()
            self.assertEqual((journal["superseded"], journal["recovery_member_ids"]), ([first], ["d0", "d1"]))
            # d3 comes back. Its slice carries the array that was given up: this journal's own metadata.
            world.detached.discard(3)
            self.assertEqual(world.signs[slice_path(3, 1)], first)
            world.effects.clear()
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(geometry(world)[1], ("raid1", ["d0", "d1"]))
            self.assertNotIn(("create", 1), world.effects)
            self.assertIsNone(world.signs[slice_path(3, 1)])
            self.assertIsNone(next(p for p in world.saved["drives"][3]["partitions"] if p["part_num"] == 2)["zone_idx"])

    def test_container_that_only_holds_a_left_out_slice_is_released_and_the_slice_cleared(self):
        with World() as world:
            world.build_loses = {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, "zone 1: it is rebuilt without the slice of d3 "):
                world.reprotect()
            first = world.journal()["recovery_uuid"]
            # Power loss. The two healthy slices restart the array degraded; the dropped one is parked by itself.
            world.reboot()
            self.assertEqual(world.arrays[1]["members"], {slice_path(0, 1), slice_path(1, 1)})
            world.parked[1] = {"uuid": first, "members": {slice_path(3, 1)}}
            world.effects.clear()
            world.reprotect()
            # The sweep runs before the new array is built, so that the old metadata cannot take the zone's name
            # at a boot in between; it runs again right before the commit.
            order = [world.effects.index(e) for e in (("unpark", 1), ("clear", slice_path(3, 1)), ("create", 1), ("add", 1),
                                                      ("save", None, None))]
            self.assertEqual(order, sorted(order))
            self.assertEqual(geometry(world), {**SDR, 1: ("raid1", ["d0", "d1"])})
            self.assertFalse(any(world.parked.values()))
            self.assertIsNone(world.signs[slice_path(3, 1)])

    def test_slice_that_returns_in_phase_add_is_cleared_before_the_commit(self):
        for registered in (False, True):
            with self.subTest(registered=registered), ExitStack() as stack:
                world = self.killed_at(stack, ("create", 1))
                first = world.journal()["recovery_uuid"]
                world.detached.add(3)
                for array in world.arrays.values():
                    array["members"] = {p for p in array["members"] if not p.startswith("/dev/loop3p")}
                def power_cut():
                    raise PowerLoss("phase add reached")
                world.hooks[("add", 1) if registered else ("save", 1, "add")] = power_cut
                self.count_absence(world)
                with self.assertRaises(PowerLoss):
                    world.reprotect()
                self.assertEqual((world.journal()["phase"], world.journal()["superseded"]), ("add", [first]))
                # d3 comes back; udev parks its slice, which still carries the array that was given up.
                world.detached.discard(3)
                world.parked[1] = {"uuid": first, "members": {slice_path(3, 1)}}
                world.effects.clear()
                world.reprotect()
                self.assertNotIn(rezone.KEY, world.saved)
                self.assertIsNone(world.signs[slice_path(3, 1)])
                self.assertFalse(any(world.parked.values()))
                self.assertEqual(geometry(world)[1], ("raid1", ["d0", "d1"]))

    def test_sweep_never_stops_the_commit_and_never_touches_what_is_not_the_journals(self):
        with World() as world:
            world.build_loses = {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, "zone 1: it is rebuilt without the slice of d3 "):
                world.reprotect()
            # A foreign array has taken the left-out slice, and its node cannot even be inspected.
            world.build_loses = set()
            world.effects.clear()
            real = world.uuid
            def uuid(operation, device):
                if device == stale_dev(1):
                    raise TranscendSysError("cannot verify md UUID")
                return real(operation, device)
            with patch.object(resume, "array_uuid", side_effect=uuid):
                world.hooks[("stop", 1)] = lambda: world.stale.__setitem__(
                    1, {"uuid": "someone-else", "members": {slice_path(3, 1)}, "named": False})
                world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertIsNotNone(world.stale[1])
            self.assertNotIn(("clear", slice_path(3, 1)), world.effects)

    def test_sweep_stops_the_given_up_array_that_runs_again_and_clears_its_slice(self):
        with World() as world:
            world.build_loses = {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, "zone 1: it is rebuilt without the slice of d3 "):
                world.reprotect()
            first = world.journal()["recovery_uuid"]
            # The given-up array runs again on the left-out slice alone, started by a late udev rule. It is this
            # journal's and it is not in the filesystem: the sweep stops it and clears the slice.
            world.build_loses = set()
            world.hooks[("stop", 1)] = lambda: world.stale.__setitem__(
                1, {"uuid": first, "members": {slice_path(3, 1)}, "running": True, "named": False})
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertIsNone(world.stale[1])
            self.assertIsNone(world.signs[slice_path(3, 1)])

    def test_slice_that_came_back_but_cannot_be_cleared_is_no_free_space(self):
        with ExitStack() as stack:
            # A slice that came back, healthy, but whose old metadata cannot be removed: it is no free space.
            world = self.killed_at(stack, ("create", 1))
            world.detached.add(3)
            for array in world.arrays.values():
                array["members"] = {p for p in array["members"] if not p.startswith("/dev/loop3p")}
            def back():
                world.detached.discard(3)
                world.unwritable = {slice_path(3, 1)}
            world.hooks[("add", 1)] = back
            self.count_absence(world)
            world.reprotect()
            part = next(p for p in world.saved["drives"][3]["partitions"] if p["part_num"] == 2)
            self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, True))
            self.assertIsNotNone(world.signs[slice_path(3, 1)])

    def test_sweep_stops_nothing_that_the_filesystem_uses_or_may_use(self):
        def given_up_array_runs_again(world):
            world.build_loses = {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, "zone 1: it is rebuilt without the slice of d3 "):
                world.reprotect()
            first = world.journal()["recovery_uuid"]
            world.build_loses = set()
            world.hooks[("stop", 1)] = lambda: world.stale.__setitem__(
                1, {"uuid": first, "members": {slice_path(3, 1)}, "running": True, "named": False})
            return first
        with World() as world:
            first = given_up_array_runs_again(world)
            # Before the build the array is in use, so the first sweep leaves it alone. When the zone is committed,
            # what the filesystem uses cannot be read, and a running array is not stopped then either: the commit
            # goes through and the slice keeps its metadata. It was left out on evidence (md dropped it), so it is
            # no free space.
            def mounts():
                if world.journal().get("phase") == "add":
                    raise OSError(5, "Input/output error")
                return {stale_dev(1)}
            with patch.object(rezone, "_read_mounts", side_effect=mounts):
                world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual((world.stale[1]["uuid"], world.signs[slice_path(3, 1)]), (first, first))
            part = next(p for p in world.saved["drives"][3]["partitions"] if p["part_num"] == 2)
            self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, True))
        with World() as world:
            first = given_up_array_runs_again(world)
            # The array is mounted somewhere: it is in use, whatever its UUID says.
            with patch.object(rezone, "_read_mounts", return_value={stale_dev(1)}):
                world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual((world.stale[1]["uuid"], world.signs[slice_path(3, 1)]), (first, first))

    def test_recovery_array_that_md_will_not_start_is_built_again(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("create", 1))
            world.arrays[1] = None  # a power loss; at the next boot md starts nothing from these slices
            # md may refuse to start it (probe P6 measured that for a raid6 that lost a member during its initial
            # resync). The slices still carry the recovery array's metadata, so the tool asks md for it, gets no
            # array, and builds the zone anew.
            stack.enter_context(patch.object(world, "assemble", side_effect=lambda argv, journal, kwargs: None))
            world.reprotect()
            self.assert_repaired(world, SDR)
            self.assertNotIn(("assemble", 1), world.effects)

    def test_present_drive_whose_label_does_not_resolve_is_a_finding_not_an_absence(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.unlabelled = {slice_path(3, 1)}  # d3 is attached, and its label leads nowhere for a moment
            with self.assertRaisesRegex(TranscendSysError, r"zone 1: the slice of d3 is left out if that goes on \(its label did not "
                                                           r"lead to it while its drive is attached\)"):
                world.reprotect()
            self.assertEqual([e for e in world.effects if e[0] != "save"], [])
            world.unlabelled = set()
            world.reprotect()
            self.assert_repaired(world, SDR)
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.unlabelled = {slice_path(3, 1)}
            for message in ("left out if that goes on", "it is rebuilt without the slice of d3 .its label did not lead"):
                with self.assertRaisesRegex(TranscendSysError, message):
                    world.reprotect()
            world.reprotect()
            self.assertEqual(geometry(world)[1], ("raid1", ["d0", "d1"]))
        with ExitStack() as stack:
            # A drive whose node is gone too is absent, which is counted the same way.
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.detached.add(3)
            for array in world.arrays.values():
                if array:
                    array["members"] = {p for p in array["members"] if not p.startswith("/dev/loop3p")}
            with self.assertRaisesRegex(TranscendSysError, r"the slice of d3 is left out if that goes on \(its drive was not attached\)"):
                world.reprotect()
        with ExitStack() as stack:
            # A load that found none of d3's labels spells its node /dev/loop3#detached-d3. The node itself is there,
            # so d3 is attached and its label is what failed.
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.unlabelled = {slice_path(3, 1)}
            stack.enter_context(patch.object(ops, "refresh_device_paths", side_effect=lambda state, *a, **k: next(
                d for d in state["drives"] if d["drive_id"] == "d3").update(path="/dev/loop3#detached-d3")))
            with self.assertRaisesRegex(TranscendSysError, r"the slice of d3 is left out if that goes on \(its label did not lead"):
                world.reprotect()

    def test_slices_are_identified_again_right_before_they_are_read_or_written(self):
        for kill, label, moment in ((("clear", slice_path(3, 1)), "blank", ("probe", slice_path(1, 1))),
                                    (("save", 1, "clear"), "signed", ("stop", 1))):
            with self.subTest(slice=label), ExitStack() as stack:
                world = self.killed_at(stack, kill)
                # Another partition takes d3's node after the slices were examined and before d3's is written.
                world.hooks[moment] = lambda: world.replaced_parts.add(slice_path(3, 1))
                with self.assertRaisesRegex(TranscendSysError, r"zone 1: it is rebuilt without the slice of d3 \(it is another partition"):
                    world.reprotect()
                self.assertNotIn(("probe", slice_path(3, 1)), world.effects)
                self.assertNotIn(("clear", slice_path(3, 1)), world.effects)
        with ExitStack() as stack:
            # Right before mdadm --create: another partition at a member's node is evidence.
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.hooks[("clear", slice_path(3, 1))] = lambda: world.replaced_parts.add(slice_path(1, 1))
            with self.assertRaisesRegex(TranscendSysError, r"zone 1: it is rebuilt without the slice of d1 \(it is another partition"):
                world.reprotect()
            self.assertEqual(world.journal()["excluded"], {"d1": "foreign"})
            self.assertNotIn(("create", 1), world.effects)
        with ExitStack() as stack:
            # Right before mdadm --create: a member whose identity does not answer stops the run softly.
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.hooks[("clear", slice_path(3, 1))] = lambda: world.id_glitch_after.__setitem__(slice_path(1, 1), 0)
            with self.assertRaisesRegex(TranscendSysError, r"zone 1: the slice of d1 is left out if that goes on \(its partition identity"):
                world.reprotect()
            self.assertNotIn(("create", 1), world.effects)
            world.reprotect()
            self.assert_repaired(world, SDR)

    def test_whole_zone_again_before_its_evacuation_withdraws_the_journal(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 2, "evacuate"))
            # d2 comes back and md takes its slices back into every array.
            world.detached.discard(2)
            for idx, array in world.arrays.items():
                array["members"].add(slice_path(2, idx))
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual([e for e in world.effects if e[0] != "save"], [])
            self.assertEqual(geometry(world), {idx: (z["raid_level"], [m["drive_id"] for m in z["members"]])
                                               for idx, z in ((z["zone_idx"], z) for z in make_state("sdr")["zones"])})
            self.assertEqual(status_of(world, "d2"), "online")
        with ExitStack() as stack:
            # Not whole: a member is still missing, so the evacuation goes on.
            world = self.killed_at(stack, ("save", 2, "evacuate"))
            world.reprotect()
            self.assert_repaired(world, SDR)
        with ExitStack() as stack:
            # Complete by count, but md took another partition in d2's place: not the recorded members.
            world = self.killed_at(stack, ("save", 2, "evacuate"))
            world.arrays[2]["members"].add("/dev/loop9p3")
            world.reprotect()
            self.assertIn(("evacuate", 2), world.effects)
            self.assertNotIn(rezone.KEY, world.saved)
        with ExitStack() as stack:
            # Whole again, but a removal may still run (here: a kernel without the report, and a removal process):
            # the journal is kept, and the error says why.
            world = self.killed_at(stack, ("save", 2, "evacuate"))
            world.detached.discard(2)
            for idx, array in world.arrays.items():
                array["members"].add(slice_path(2, idx))
            world.sysfs_node, world.busy = False, "device remove"
            with self.assertRaisesRegex(TranscendSysError, "the reprotect journal was kept"):
                world.reprotect()
            self.assertEqual(world.journal()["phase"], "evacuate")

    def test_drive_that_blinks_during_an_evacuation_is_not_saved_as_removed(self):
        with World() as world:
            world.hooks[("save", 2, "evacuate")] = lambda: world.detached.add(3)
            world.hooks[("evacuate", 2)] = lambda: world.detached.discard(3)
            world.reprotect()
            self.assertNotIn(("save", 2, "evacuate"), world.hooks)
            self.assert_repaired(world, SDR)
            self.assertEqual(status_of(world, "d3"), "online")

    def test_member_that_md_failed_is_left_out_before_the_wait_and_after_a_wait_that_fails(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("create", 1))
            world.arrays[1]["members"].discard(slice_path(3, 1))
            world.arrays[1]["faulty"].add(slice_path(3, 1))
            with self.assertRaisesRegex(TranscendSysError, r"zone 1: it is rebuilt without the slice of d3 \(md marked it faulty"):
                world.reprotect()
            self.assertNotIn(("built", 1), world.effects)
            world.reprotect()
            self.assertEqual(geometry(world)[1], ("raid1", ["d0", "d1"]))
        with ExitStack() as stack:
            world = self.killed_at(stack, ("create", 1))
            def wait(device):
                world.arrays[1]["members"].discard(slice_path(3, 1))
                world.arrays[1]["faulty"].add(slice_path(3, 1))
                raise TranscendSysError("md127 did not finish recovery in time")
            stack.enter_context(patch.object(rezone, "wait_md_idle", side_effect=wait))
            with self.assertRaisesRegex(TranscendSysError, r"zone 1: it is rebuilt without the slice of d3 \(md marked it faulty"):
                world.reprotect()

    def test_verified_array_that_md_checks_before_registration_is_waited_for_not_rebuilt(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "add"))
            world.arrays[1]["building"] = True  # a check, repair or resync runs on the verified array
            world.reprotect()
            self.assert_repaired(world, SDR)
            self.assertFalse({("stop", 1), ("create", 1)} & set(world.effects))

    def test_verified_array_that_a_boot_left_read_only_is_woken_before_registration(self):
        """md's start_ro=1, as on Debian: the array of a boot says idle and begins the resync that it owes at its first
        write. No boot wakes this one, because the filesystem does not count it yet."""
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "add"))
            world.arrays[1]["owes_resync"] = True
            world.reprotect()
            self.assert_repaired(world, SDR)
            self.assertFalse({("stop", 1), ("create", 1)} & set(world.effects))
            self.assertLess(world.effects.index(("built", 1)), world.effects.index(("wipe", 1)))

    def test_kept_journal_is_explained_in_the_error(self):
        with World() as world:
            world.sysfs_node = False
            world.no_space = {2}
            stack_message = re.escape("No space left on device; the reprotect journal was kept (a btrfs device removal runs on "
                                      "this host (pid 77)); run reprotect again")
            with patch.object(rezone, "_remove_process", return_value="77"):
                with self.assertRaisesRegex(TranscendSysError, stack_message):
                    world.reprotect()
            self.assertEqual(world.journal()["phase"], "evacuate")
            world.no_space = set()
            world.reprotect()
            self.assert_repaired(world, SDR)

    def test_paused_balance_is_named_with_its_way_out(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 2, "evacuate"))
            world.busy = "balance paused"
            with self.assertRaisesRegex(TranscendSysError, "a balance of the pool is paused; resume it with btrfs balance resume or "
                                                           "end it with btrfs balance cancel"):
                world.reprotect()
            self.assertEqual(world.effects, [])
            self.assertEqual(world.journal()["phase"], "evacuate")

    def test_every_claim_on_a_committed_zone_that_its_record_does_not_list_is_given_up(self):
        with World() as world:
            def after_zone_2():
                # d2 is lost and still listed in zones 0 and 1, so it is not retired yet. Its slice of zone 2 gives
                # up the claim; nothing was found against it, so it is no quarantined slice either.
                part = next(p for p in world.saved["drives"][2]["partitions"] if p["part_num"] == 3)
                self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, None))
            world.hooks[("save", 1, "evacuate")] = after_zone_2
            world.reprotect()
            self.assertNotIn(("save", 1, "evacuate"), world.hooks)
            self.assert_repaired(world, SDR)
        with ExitStack() as stack:
            # A slice left out on evidence stays quarantined although its drive is absent at the commit.
            world = stack.enter_context(World())
            world.build_loses = {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, "zone 1: it is rebuilt without the slice of d3 "):
                world.reprotect()
            world.build_loses = set()
            world.detached.add(3)
            for array in world.arrays.values():
                if array:
                    array["members"] = {p for p in array["members"] if not p.startswith("/dev/loop3p")}
            world.hooks[("save", 0, "evacuate")] = lambda: self.assertEqual(
                [(p["zone_idx"], p.get("reclaim_failed")) for p in world.saved["drives"][3]["partitions"] if p["part_num"] == 2],
                [(None, True)])
            world.reprotect()
            self.assertNotIn(("save", 0, "evacuate"), world.hooks)

    def test_slice_that_could_not_be_cleared_for_a_passing_reason_is_free_space_not_quarantined(self):
        with ExitStack() as stack:
            # No array can be built on zone 2 without d3's slice, so the zone is dropped. The read of d1's old metadata
            # fails once as it is cleared: d1's slice keeps that metadata, as a lost drive's slice does, until its
            # space is used again.
            world = self.killed_at(stack, ("save", 2, "clear"))
            world.saved[rezone.KEY]["excluded"] = {"d3": "unwritable"}
            world.glitch_after = {slice_path(1, 2): 0}
            world.reprotect()
            self.assertNotIn(2, geometry(world))
            part = next(p for p in world.saved["drives"][1]["partitions"] if p["part_num"] == 3)
            self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, None))
            self.assertIn(("d1", 3), [(t["drive_id"], t["part_num"]) for t in world.saved["unprotected_tails"]])
            self.assertEqual(world.signs[slice_path(1, 2)], "old-2")
            # The slice with evidence against it is no free space.
            part = next(p for p in world.saved["drives"][3]["partitions"] if p["part_num"] == 3)
            self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, True))

    def test_slice_that_came_back_as_another_partition_is_neither_read_nor_free_space(self):
        with ExitStack() as stack:
            # Another partition sits at the label of the slice that came back: evidence. It is neither read nor
            # written, and the slice of the record is no free space.
            world = self.killed_at(stack, ("create", 1))
            world.detached.add(3)
            world.arrays[1]["members"] = {p for p in world.arrays[1]["members"] if not p.startswith("/dev/loop3p")}
            def replaced():
                world.detached.discard(3)
                world.replaced_parts.add(slice_path(3, 1))
            world.hooks[("add", 1)] = replaced
            self.count_absence(world)
            world.reprotect()
            part = next(p for p in world.saved["drives"][3]["partitions"] if p["part_num"] == 2)
            self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, True))
            self.assertNotIn(("clear", slice_path(3, 1)), world.effects)

    def test_inactive_array_of_the_journal_is_stopped_when_the_filesystem_cannot_be_read(self):
        with ExitStack() as stack:
            # What the filesystem uses cannot be read at the commit: an inactive array of this journal serves no
            # filesystem, so it is stopped all the same and the slice is cleared.
            world = self.killed_at(stack, ("create", 1))
            first = world.journal()["recovery_uuid"]
            world.detached.add(3)
            world.arrays[1]["members"] = {p for p in world.arrays[1]["members"] if not p.startswith("/dev/loop3p")}
            def parked_back():
                world.detached.discard(3)
                world.parked[1] = {"uuid": first, "members": {slice_path(3, 1)}}
            world.hooks[("add", 1)] = parked_back
            def mounts():
                if world.journal().get("phase") == "add":
                    raise OSError(5, "Input/output error")
                return set()
            stack.enter_context(patch.object(rezone, "_read_mounts", side_effect=mounts))
            self.count_absence(world)
            world.reprotect()
            self.assertFalse(any(world.parked.values()))
            self.assertIsNone(world.signs[slice_path(3, 1)])

    def test_registered_recovery_array_that_is_gone_stops_the_run(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("add", 1))
            world.arrays[1] = None  # the filesystem lists the array, and the array is gone
            with self.assertRaisesRegex(TranscendSysError, "recovery array of the pending reprotect zone is unavailable; run "
                                                           "assemble to start it, then run reprotect again"):
                world.reprotect()
            self.assertEqual((world.journal()["zone_idx"], world.journal()["phase"]), (1, "add"))

    def test_dropped_members_are_those_md_marked_faulty_in_a_finished_build_while_still_attached(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("built", 1))
            state = deepcopy(world.saved)
            zone = next(z for z in state["zones"] if z["zone_idx"] == 1)
            journal = state[rezone.KEY]
            target = rezone._checkpoint(state, zone, journal)
            live = world.health(md(1))
            self.assertEqual(rezone._dropped(journal, target, live), {})
            world.arrays[1]["members"] -= {slice_path(3, 1), slice_path(0, 1)}
            world.arrays[1]["faulty"] = {slice_path(3, 1)}
            world.arrays[1]["spare"] = {slice_path(0, 1)}
            live = world.health(md(1))
            # The faulty member is dropped; the spare whose recovery was cut short is not.
            self.assertEqual(rezone._dropped(journal, target, live), {"d3": ("dropped", "md")})
            self.assertEqual(rezone._dropped(journal, target, dict(live, present=False)), {})
            # md's verdict on a member stands whether or not the rest of the array is still syncing.
            self.assertEqual(rezone._dropped(journal, target, dict(live, sync_action="resync")), {"d3": ("dropped", "md")})
            self.assertEqual(rezone._dropped(dict(journal, recovery_uuid="other"), target, live), {})
            world.detached.add(3)
            self.assertEqual(rezone._dropped(journal, target, live), {})

    def test_member_flags_come_from_mds_own_state_file(self):
        with tempfile.TemporaryDirectory() as root, patch.object(rezone, "MD_SYSFS", pathlib.Path(root)):
            node = pathlib.Path(root) / "md125" / "md" / "dev-loop3p2"
            node.mkdir(parents=True)
            (node / "state").write_text("faulty,write_error\n")
            self.assertEqual(REAL_FLAGS("/dev/md125", "/dev/loop3p2"), {"faulty", "write_error"})
            self.assertEqual(REAL_FLAGS("/dev/md125", "/dev/loop9p2"), set())

    def test_write_probe_changes_nothing_and_says_what_failed(self):
        with tempfile.TemporaryDirectory() as root:
            good = pathlib.Path(root) / "slice"
            good.write_bytes(bytes(range(256)) * 2048)
            before = good.read_bytes()
            calls = []
            real_pwrite, real_fsync = os.pwrite, os.fsync
            with patch.object(os, "pwrite", side_effect=lambda *a: calls.append(("pwrite", len(a[1]), a[2])) or real_pwrite(*a)), \
                 patch.object(os, "fsync", side_effect=lambda fd: calls.append(("fsync",)) or real_fsync(fd)):
                REAL_PROBE(str(good))
            self.assertEqual(good.read_bytes(), before)
            self.assertEqual(calls, [("pwrite", rezone.PROBE_BYTES, 4096), ("fsync",)])
            def reason(**faults):
                with ExitStack() as stack:
                    for name, error in faults.items():
                        stack.enter_context(patch.object(os, name, side_effect=error))
                    with self.assertRaises(rezone._Finding) as caught:
                        REAL_PROBE(str(good))
                    return caught.exception.reason
            failed = OSError(5, "Input/output error")
            self.assertEqual(reason(pwrite=failed), "unwritable")
            self.assertEqual(reason(fsync=failed), "unwritable")
            self.assertEqual(reason(pwrite=lambda *a: 512), "unwritable")
            self.assertEqual(reason(pread=failed), "unreadable")
            # A refused open is no evidence: a slice in use and a host that does not let this process write look
            # alike. A write-protected slice opens and then fails the write (measured with blockdev --setro).
            self.assertEqual(reason(open=OSError(16, "Device or resource busy")), "busy")
            self.assertEqual(reason(open=OSError(13, "Permission denied")), "busy")
            self.assertEqual(reason(open=OSError(1, "Operation not permitted")), "busy")
            self.assertEqual(reason(open=OSError(30, "Read-only file system")), "busy")
            self.assertEqual(reason(open=OSError(2, "No such file or directory")), "unreadable")
            short = pathlib.Path(root) / "short"
            short.write_bytes(b"x" * 5000)
            with self.assertRaises(rezone._Finding) as caught:
                REAL_PROBE(str(short))
            self.assertEqual(caught.exception.reason, "unreadable")
            flags = []
            real_open = os.open
            with patch.object(os, "open", side_effect=lambda p, f: flags.append(f) or real_open(p, f)):
                REAL_PROBE(str(good))
            self.assertEqual(flags, [os.O_RDWR | os.O_EXCL])

    def test_md_holder_is_recognised_by_its_sysfs_directory_whatever_its_name(self):
        with tempfile.TemporaryDirectory() as root, patch.object(rezone, "SYS_BLOCK", root):
            for name, has_md in (("md127", True), ("md_pool_z1", True), ("dm-3", False), ("mdfoo", False)):
                os.makedirs(f"{root}/{name}/md" if has_md else f"{root}/{name}")
            self.assertEqual([REAL_IS_MD(name) for name in ("md127", "md_pool_z1", "dm-3", "mdfoo", "gone")],
                             [True, True, False, False, False])

    def test_roster_drive_that_leaves_with_its_last_zone_gets_the_status_that_fits(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            state = deepcopy(world.saved)
            zone = next(z for z in state["zones"] if z["zone_idx"] == 1)
            journal = state[rezone.KEY]
            rebuilt = dict(zone, members=[m for m in zone["members"] if m["drive_id"] != "d3"])
            gone = lambda path: path != "/dev/loop3"
            self.assertEqual(rezone._leaving(state, zone, journal, rebuilt, lambda path: True), {"d3": None})
            left_out = dict(journal, excluded={"d3": "dropped"})
            self.assertEqual(rezone._leaving(state, zone, left_out, rebuilt, lambda path: True), {"d3": "failed"})
            # A drive whose node and label are both gone is removed, whatever was found about its slice before.
            world.detached.add(3)
            self.assertEqual(rezone._leaving(state, zone, journal, rebuilt, gone), {"d3": "removed"})
            self.assertEqual(rezone._leaving(state, zone, left_out, rebuilt, gone), {"d3": "removed"})
            # A drive that came back under another node is present by its label.
            world.detached.discard(3)
            self.assertEqual(rezone._leaving(state, zone, journal, rebuilt, gone), {"d3": None})
            world.detached.add(0)
            self.assertEqual(rezone._leaving(state, zone, left_out, None, lambda path: path != "/dev/loop0"),
                             {"d0": "removed", "d1": None, "d3": "failed"})

    def test_verified_array_that_changes_before_registration_is_rebuilt(self):
        with World(clean_run().index(("save", 0, "add"))) as world:
            with self.assertRaises(PowerLoss):
                world.reprotect()
            self.assertEqual(world.journal()["phase"], "add")
            # The array lost a member without md blaming it, for example by a hand-made `mdadm --remove`.
            world.arrays[0]["members"].discard(slice_path(0, 0))
            world.effects.clear()
            world.reprotect()
            self.assertEqual(world.effects[0], ("save", 0, "clear"))
            self.assertLess(world.effects.index(("stop", 0)), world.effects.index(("create", 0)))
            self.assert_repaired(world, SDR)
        with World(clean_run().index(("save", 0, "add"))) as world:
            with self.assertRaises(PowerLoss):
                world.reprotect()
            # md marked a member faulty after the array was verified: that is md's verdict on the slice.
            world.arrays[0]["members"].discard(slice_path(0, 0))
            world.arrays[0]["faulty"].add(slice_path(0, 0))
            with self.assertRaisesRegex(TranscendSysError, r"zone 0: it is rebuilt without the slice of d0 \(md marked it faulty"):
                world.reprotect()
            self.assertEqual((world.journal()["phase"], world.journal()["excluded"]), ("clear", {"d0": "dropped"}))
            world.reprotect()
            self.assertEqual(geometry(world), {**SDR, 0: ("raid1", ["d1", "d3"])})

    def test_slice_that_cannot_be_cleared_is_left_out_and_the_zone_is_rebuilt_without_it(self):
        with World() as world:
            world.unwritable = {slice_path(0, 1)}
            with self.assertRaisesRegex(TranscendSysError, r"zone 1: it is rebuilt without the slice of d0 \(a write to it failed\); "
                                                           r"run reprotect again"):
                world.reprotect()
            self.assertEqual((world.journal()["zone_idx"], world.journal()["phase"]), (1, "clear"))
            self.assertEqual(world.journal()["excluded"], {"d0": "unwritable"})
            self.assertFalse([e for e in world.effects if e[0] in ("create", "signed") and e[1] in (1, slice_path(1, 1))])
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(geometry(world), {**SDR, 1: ("raid1", ["d1", "d3"])})
            self.assertEqual(world.signs[slice_path(0, 1)], "old-1")
            self.assertEqual(world.unsaved_changes(), [])

    def test_old_metadata_that_holds_the_zone_name_is_stopped_only_if_it_is_the_pools_own_leftover(self):
        def parked_after_boot(stack):
            # The zone's own slices are blank, so only the stale container can hold the name.
            return self.killed_at(stack, ("clear", slice_path(3, 2)))
        with ExitStack() as stack:
            # d2 came back with metadata of an older generation of zone 2, and a boot gave its container the name.
            world = parked_after_boot(stack)
            world.detached.discard(2)
            world.forbidden = {slice_path(2, 2)}
            world.signs[slice_path(2, 2)] = "ancient-2"
            world.stale[2] = {"uuid": "ancient-2", "members": {slice_path(2, 2)}}
            world.reprotect()
            self.assertLess(world.effects.index(("unpark-stale", 2)), world.effects.index(("create", 2)))
            self.assertEqual(world.signs[slice_path(2, 2)], "ancient-2")
            self.assertEqual(geometry(world)[2], ("raid1", ["d1", "d3"]))
            self.assertNotIn(rezone.KEY, world.saved)
        with ExitStack() as stack:
            # The same holder of the name, but its metadata cannot be read any more, and the slice it sits on is
            # one this journal left out: it is still an inactive array of nothing the zone uses.
            world = self.killed_at(stack, ("clear", slice_path(3, 2)))
            world.saved[rezone.KEY]["excluded"] = {"d3": "unreadable"}
            world.stale[2] = {"uuid": "unreadable", "members": {slice_path(3, 2)}}
            real = world.uuid
            def uuid(operation, device):
                if device == stale_dev(2):
                    raise TranscendSysError("cannot verify md UUID")
                return real(operation, device)
            with patch.object(resume, "array_uuid", side_effect=uuid):
                world.reprotect()
            self.assertIn(("unpark-stale", 2), world.effects)
            self.assertNotIn(rezone.KEY, world.saved)
        for name, stale in (("other disks", {"uuid": "ancient-2", "members": {"/dev/sdz3"}}),
                            ("a zone member", {"uuid": "ancient-2", "members": {slice_path(1, 1)}}),
                            ("running", {"uuid": "ancient-2", "members": {slice_path(2, 2)}, "running": True})):
            with self.subTest(name=name), ExitStack() as stack:
                world = parked_after_boot(stack)
                world.detached.discard(2)
                world.stale[2] = stale
                with self.assertRaisesRegex(TranscendSysError, "cannot be released; inspect it. Stop it if it belongs to this pool"):
                    world.reprotect()
                self.assertNotIn(("unpark-stale", 2), world.effects)
                self.assertFalse([e for e in world.effects if e[0] in ("clear", "create")])

    def test_parked_leftover_of_a_lost_drive_that_reserves_the_zone_name_is_released(self):
        with World(clean_run().index(("clear", slice_path(3, 2)))) as world:
            with self.assertRaises(PowerLoss):
                world.reprotect()
            world.detached.discard(2)
            world.forbidden = {slice_path(2, 2)}
            world.parked[2] = {"uuid": "old-2", "members": {slice_path(2, 2)}}
            world.reprotect()
            self.assertIn(("unpark", 2), world.effects)
            self.assertEqual(world.signs[slice_path(2, 2)], "old-2")
            self.assertEqual(geometry(world)[2], ("raid1", ["d1", "d3"]))

    def test_left_out_slice_without_a_zone_claim_is_quarantined_by_partition_number(self):
        # add can enroll an existing tail without changing its partition's zone_idx.
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            part = next(p for p in world.saved["drives"][0]["partitions"] if p["part_num"] == 2)
            part["zone_idx"] = None
            world.unwritable = {slice_path(0, 1)}
            with self.assertRaisesRegex(
                TranscendSysError,
                r"^zone 1: it is rebuilt without the slice of d0 \(a write to it failed\); run reprotect again$",
            ):
                world.reprotect()
            self.assertEqual(world.journal()["excluded"], {"d0": "unwritable"})
            self.finish(world)
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(geometry(world), dict(SDR, **{}) | {1: ("raid1", ["d1", "d3"])})
            part = next(p for p in world.saved["drives"][0]["partitions"] if p["part_num"] == 2)
            self.assertIsNone(part["zone_idx"])
            self.assertIs(part.get("reclaim_failed"), True)
            accounted = deepcopy(world.saved)
            ops.removal.account_free_partitions(accounted)
            self.assertNotIn(("d0", 2), [(t["drive_id"], t["part_num"]) for t in accounted["unprotected_tails"]])

    def test_quarantine_cleanup_is_recorded_only_when_journal_metadata_remains(self):
        for stays_unwritable in (True, False):
            with self.subTest(stays_unwritable=stays_unwritable), ExitStack() as stack:
                # A hard failure excludes the slice; a later successful sweep needs no cleanup record.
                world = self.killed_at(stack, ("save", 1, "clear"))
                parts = deepcopy(world.journal()["parts"])
                world.unwritable = {slice_path(0, 1)}
                with self.assertRaisesRegex(
                    TranscendSysError,
                    r"^zone 1: it is rebuilt without the slice of d0 \(a write to it failed\); run reprotect again$",
                ):
                    world.reprotect()
                if not stays_unwritable:
                    world.unwritable.clear()
                self.finish(world)
                self.assertNotIn(rezone.KEY, world.saved)
                self.assertEqual(geometry(world)[1], ("raid1", ["d1", "d3"]))
                part = next(p for p in world.saved["drives"][0]["partitions"] if p["part_num"] == 2)
                self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, True))
                zone = next(z for z in world.saved["zones"] if z["zone_idx"] == 1)
                if stays_unwritable:
                    self.assertEqual(world.signs[slice_path(0, 1)], "old-1")
                    self.assertEqual(
                        part.get("quarantine_cleanup"),
                        {"md_uuid": "old-1", "parts": parts, "zone_idx": 1, "part_num": 2},
                    )
                    self.assertIn("d0", [record[0]["drive_id"] for record in alias._records(world.saved, zone)])
                else:
                    self.assertIsNone(world.signs[slice_path(0, 1)])
                    self.assertNotIn("quarantine_cleanup", part)
                    self.assertEqual(alias._records(world.saved, zone), [])

    def test_unbuildable_zone_drops_in_one_run_and_quarantines_only_evidence(self):
        for replaced in (False, True):
            with self.subTest(replaced=replaced), ExitStack() as stack:
                # One remaining slice cannot form an array, whether its reads fail or its identity changed.
                world = self.killed_at(stack, ("save", 2, "clear"))
                world.saved[rezone.KEY]["excluded"] = {"d3": "unwritable"}
                path = slice_path(1, 2)
                if replaced:
                    world.replaced_parts.add(path)
                else:
                    world.unreadable.add(path)
                world.reprotect()
                self.assertNotIn(rezone.KEY, world.saved)
                self.assertEqual(geometry(world), {idx: SDR[idx] for idx in (0, 1)})
                part = next(p for p in world.saved["drives"][1]["partitions"] if p["part_num"] == 3)
                self.assertIsNone(part["zone_idx"])
                self.assertEqual(part.get("reclaim_failed"), True if replaced else None)
                tails = [(t["drive_id"], t["part_num"]) for t in world.saved["unprotected_tails"]]
                self.assertEqual(("d1", 3) in tails, not replaced)
                self.assertNotIn(("clear", path), world.effects)
                self.assertEqual(world.signs[path], "old-2")
                self.assertFalse(any(e[0] == "probe" and slice_zone(e[1]) == 2 for e in world.effects))
                part = next(p for p in world.saved["drives"][3]["partitions"] if p["part_num"] == 3)
                self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, True))
                self.assertNotIn(("d3", 3), tails)

    def away_runs(self, world, before):
        """Every run before the AWAY_RUNS-th finds zone 2 away and changes nothing but its journal."""
        for run in range(1, rezone.AWAY_RUNS):
            left = rezone.AWAY_RUNS - run
            message = (
                "zone 2: the slice of d1 could not be checked (its drive was not attached); "
                "the slice of d3 could not be checked (its drive was not attached); "
                "no slice of the zone is attached, so none is counted. The zone's data has been moved off it; "
                f"if its drives are still away for {left} more run{'s' if left > 1 else ''}, "
                "their slices are left out and the zone is dropped. Other degraded zones wait for this one; "
                "run reprotect again"
            )
            with self.assertRaisesRegex(TranscendSysError, "^" + re.escape(message) + "$"):
                world.reprotect()
            expected = deepcopy(before)
            expected[rezone.KEY].update(away=run, suspected={}, excluded={})
            self.assertEqual(world.saved, expected)
            self.assertEqual([e for e in world.effects if e[0] != "save"], [])

    @staticmethod
    def lower_zone_refusals():
        """What reprotect says of zones 1 and 0 while md still lists the slices of d1 and d3 in them."""
        refusals = []
        for idx in (1, 0):
            others = " ".join(sorted((slice_path(1, idx), slice_path(3, idx))))
            refusals.append(
                f"z{idx}: active members of {md(idx)} are not its surviving slices ({others}); "
                "remove the others from the array with mdadm --manage --fail and --remove, or detach their drives, "
                "then run reprotect again"
            )
        return "zones left degraded: " + "; ".join(refusals)

    def test_entire_roster_away_times_out_then_drops_before_other_zone_refusals(self):
        # Labels disappear while md still reports its old active members in the lower zones.
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 2, "clear"))
            world.detached.update({1, 3})
            before = deepcopy(world.saved)
            parts = deepcopy(world.journal()["parts"])
            self.away_runs(world, before)
            with self.assertRaisesRegex(
                TranscendSysError,
                r"^zone 2: it is rebuilt without the slice of d1 \(its drive was not attached\); "
                r"it is rebuilt without the slice of d3 \(its drive was not attached\); run reprotect again$",
            ):
                world.reprotect()
            self.assertEqual(world.journal()["excluded"], {"d1": "absent", "d3": "absent"})
            self.assertEqual(world.journal()["suspected"], {})
            self.assertNotIn("away", world.journal())
            self.assertEqual([e for e in world.effects if e[0] != "save"], [])
            with self.assertRaisesRegex(TranscendSysError, "^" + re.escape(self.lower_zone_refusals()) + "$"):
                world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertNotIn(2, geometry(world))
            self.assertEqual(world.saved["zones"], before["zones"][:2])
            for drive in (1, 3):
                part = next(p for p in world.saved["drives"][drive]["partitions"] if p["part_num"] == 3)
                self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, True))
                self.assertEqual(
                    part.get("quarantine_cleanup"),
                    {"md_uuid": "old-2", "parts": parts, "zone_idx": 2, "part_num": 3},
                )
            self.assertNotIn(("save", 1, "evacuate"), world.effects)
            self.assertNotIn(("save", 0, "evacuate"), world.effects)

    def test_drive_away_during_attachment_check_costs_one_run_not_its_slice(self):
        with ExitStack() as stack:
            # A USB re-enumeration hides d3 during _attached, then it returns as the finding is saved.
            world = self.killed_at(stack, ("save", 1, "clear"))
            before = deepcopy(world.saved)
            arrays, signs, registered = deepcopy((world.arrays, world.signs, world.registered))

            def identify(pool, member):
                if member["part_path"] == slice_path(1, 1):
                    world.detached.add(3)
                return world.partition_id(pool, member)

            world.hooks[("save", 1, "clear")] = lambda: world.detached.discard(3)
            message = ("zone 1: the slice of d3 is left out if that goes on (its drive was not attached); "
                       "run reprotect again")
            with patch.object(resume, "_partition_id", side_effect=identify):
                with self.assertRaisesRegex(TranscendSysError, "^" + re.escape(message) + "$"):
                    world.reprotect()

            expected = deepcopy(before)
            expected[rezone.KEY].update(suspected={"d3": 1}, excluded={})
            # Only the journal changed: the zone records are those of the killed run.
            self.assertEqual((world.journal(), world.saved["zones"]), (expected[rezone.KEY], before["zones"]))
            self.assertEqual(world.effects, [("save", 1, "clear")])
            self.assertEqual((world.arrays, world.signs, world.registered), (arrays, signs, registered))
            self.assertNotIn(3, world.detached)
            self.assertNotIn(("save", 1, "clear"), world.hooks)

            self.finish(world)
            self.assert_repaired(world, SDR)
            self.assertIn("d3", geometry(world)[1][1])

    def test_host_examine_failure_does_not_count_signed_slices_beside_a_blank_slice(self):
        with ExitStack() as stack:
            # Power failed after d0 was cleared; only the signed slices now need the broken mdadm command.
            world = self.killed_at(stack, ("clear", slice_path(0, 1)))
            self.assertIsNone(world.signs[slice_path(0, 1)])
            for drive in (1, 3):
                self.assertEqual(world.signs[slice_path(drive, 1)], "old-1")
            world.examine_fails = {slice_path(1, 1), slice_path(3, 1)}
            before = deepcopy(world.saved)
            arrays, signs, registered = deepcopy((world.arrays, world.signs, world.registered))
            message = (
                "zone 1: the slice of d1 could not be checked (its metadata could not be read); "
                "the slice of d3 could not be checked (its metadata could not be read); "
                "no other slice of the zone passed that step, so none is counted: check the host. "
                "The zone's data has been moved off it, and other degraded zones wait for this one; run reprotect again"
            )
            expected = deepcopy(before)
            expected[rezone.KEY].update(suspected={}, excluded={})
            for attempt in range(4):
                with self.subTest(attempt=attempt):
                    with self.assertRaisesRegex(TranscendSysError, "^" + re.escape(message) + "$"):
                        world.reprotect()
                    self.assertEqual((world.journal(), world.saved["zones"]), (expected[rezone.KEY], before["zones"]))
                    self.assertEqual(world.journal()["suspected"], {})
                    self.assertEqual(world.journal()["excluded"], {})
                    self.assertNotIn("away", world.journal())
                    self.assertEqual(world.effects, [("save", 1, "clear")] * (attempt + 1))
                    self.assertEqual((world.arrays, world.signs, world.registered), (arrays, signs, registered))

            world.examine_fails.clear()
            self.finish(world)
            self.assert_repaired(world, SDR)

    def test_examine_failure_counts_when_another_signed_slice_passes_examine(self):
        with ExitStack() as stack:
            # All three slices are signed, so d0 and d1 provide successful examine peers for failing d3.
            world = self.killed_at(stack, ("save", 1, "clear"))
            for drive in (0, 1, 3):
                self.assertEqual(world.signs[slice_path(drive, 1)], "old-1")
            world.examine_fails = {slice_path(3, 1)}
            arrays, signs, registered = deepcopy((world.arrays, world.signs, world.registered))
            message = ("zone 1: the slice of d3 is left out if that goes on (its metadata could not be read); "
                       "run reprotect again")
            with self.assertRaisesRegex(TranscendSysError, "^" + re.escape(message) + "$"):
                world.reprotect()
            self.assertEqual(world.journal()["suspected"], {"d3": 1})
            self.assertEqual(world.journal()["excluded"], {})
            self.assertEqual(world.journal()["phase"], "clear")

            message = ("zone 1: it is rebuilt without the slice of d3 (its metadata could not be read); "
                       "run reprotect again")
            with self.assertRaisesRegex(TranscendSysError, "^" + re.escape(message) + "$"):
                world.reprotect()
            self.assertEqual(world.journal()["suspected"], {})
            self.assertEqual(world.journal()["excluded"], {"d3": "unreadable"})
            self.assertEqual(world.journal()["phase"], "clear")
            self.assertEqual(world.effects, [("save", 1, "clear")] * 2)
            self.assertEqual((world.arrays, world.signs, world.registered), (arrays, signs, registered))

            self.finish(world)
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(geometry(world), dict(SDR, **{}) | {1: ("raid1", ["d0", "d1"])})
            self.assertEqual(world.arrays[1]["members"], {slice_path(0, 1), slice_path(1, 1)})
            part = next(p for p in world.saved["drives"][3]["partitions"] if p["part_num"] == 2)
            self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, True))

    def test_removal_ending_during_whole_again_check_keeps_the_zone_journaled(self):
        with ExitStack() as stack:
            # md took d2 back, but the earlier removal finishes as withdrawal checks whether it still runs.
            world = self.killed_at(stack, ("save", 2, "evacuate"))
            world.detached.discard(2)
            for idx, array in world.arrays.items():
                array["members"].add(slice_path(2, idx))
            world.sysfs_node, world.busy = False, "device remove"
            real_running = rezone._removal_running

            def removal_ends(journal, error):
                world.busy = "none"
                world.registered = {devid: path for devid, path in world.registered.items() if path != md(2)}
                return real_running(journal, error)

            running = stack.enter_context(patch.object(rezone, "_removal_running", side_effect=removal_ends))
            self.finish(world)
            running.assert_called_once()
            self.assertIn(("save", 2, "clear"), world.effects)
            self.assertIn(("add", 2), world.effects)
            self.assertNotIn(("evacuate", 2), world.effects)
            self.assertLess(world.effects.index(("save", 2, "clear")), world.effects.index(("save", None, None)))
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(world.unsaved_changes(), [])

    def test_drive_absent_at_resumed_headroom_returns_for_the_other_zones(self):
        with ExitStack() as stack:
            # A reset hides d3's node and labels during headroom; udev removes its lower-zone members.
            world = self.killed_at(stack, ("save", 2, "evacuate"))
            blinked = False
            hidden = False

            def present(path):
                nonlocal blinked, hidden
                if path == "/dev/loop3" and not blinked:
                    blinked = hidden = True
                    for idx in (0, 1):
                        world.arrays[idx]["members"].discard(slice_path(3, idx))
                    return False
                return world.attached(path)

            def label(name, _own=None):
                return None if hidden and name.startswith(f"{POOL}_d3_p") else world.label(name)

            def headroom(**kwargs):
                nonlocal hidden
                hidden = False

            stack.enter_context(patch.object(ops, "_drive_present", side_effect=present))
            stack.enter_context(patch.object(rezone, "partlabel_path", side_effect=label))
            stack.enter_context(patch.object(ops, "_check_shrink_headroom", side_effect=headroom))
            self.finish(world)
            self.assertTrue(blinked)
            self.assert_repaired(world, SDR)
            self.assertEqual(status_of(world, "d3"), "online")
            for idx in (0, 1):
                self.assertIn(slice_path(3, idx), world.arrays[idx]["members"])

    def test_observe_restores_durable_status_before_deriving_survivors_again(self):
        with World() as world:
            # Two observations in one command see an absent drive and then the same drive back.
            state = deepcopy(world.saved)
            saves = []
            save = rezone.journal_saver(state, lambda: saves.append(deepcopy(state)))
            world.detached.add(3)
            first, _ = save.observe(ops._surviving_ids_and_degraded)
            self.assertNotIn("d3", first)
            self.assertEqual(state["drives"][3]["status"], "removed")
            save()
            self.assertEqual(saves[-1]["drives"][3]["status"], "online")
            self.assertEqual(state["drives"][3]["status"], "removed")
            world.detached.remove(3)
            second, _ = save.observe(ops._surviving_ids_and_degraded)
            self.assertIn("d3", second)
            self.assertEqual(state["drives"][3]["status"], "online")
            save.plain()
            self.assertEqual(saves[-1]["drives"][3]["status"], "online")

    def test_detached_load_spelling_and_moved_node_do_not_hide_a_survivor(self):
        for path in ("/dev/loop3#detached-d3", "/dev/loop99"):
            with self.subTest(path=path), World() as world:
                # A detached spelling uses the saved node; a moved node is found through a partition label.
                state = deepcopy(world.saved)
                state["drives"][3]["path"] = path
                world.detached.add(99)
                with patch.object(rezone, "partlabel_path", side_effect=world.label) as labels:
                    surviving, degraded = ops._surviving_ids_and_degraded(state)
                self.assertEqual(surviving, {"d0", "d1", "d3"})
                self.assertEqual(degraded, {0, 1, 2})
                self.assertEqual(state["drives"][3]["status"], "online")
                if path == "/dev/loop99":
                    self.assertIn(f"{POOL}_d3_p1", [call.args[0] for call in labels.call_args_list])

    def test_paused_balance_without_report_refuses_begin_without_saving(self):
        with World() as world:
            # Older kernels need balance status before any new journal is saved.
            world.sysfs_node = False
            world.paused_balance = True
            before = deepcopy(world.saved)
            message = (
                "a balance of the pool is paused; resume it with btrfs balance resume or end it with "
                "btrfs balance cancel, then run reprotect again"
            )
            with self.assertRaisesRegex(TranscendSysError, re.escape(message)):
                world.reprotect()
            self.assertEqual(world.saved, before)
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(world.effects, [])

    def test_paused_balance_without_report_stops_resumed_evacuation(self):
        with ExitStack() as stack:
            # A paused balance also blocks a journal already saved by an interrupted command.
            world = self.killed_at(stack, ("save", 2, "evacuate"))
            world.sysfs_node = False
            world.paused_balance = True
            before = deepcopy(world.saved)
            message = (
                "a balance of the pool is paused; resume it with btrfs balance resume or end it with "
                "btrfs balance cancel, then run reprotect again"
            )
            with self.assertRaisesRegex(TranscendSysError, "^" + re.escape(message) + "$"):
                world.reprotect()
            self.assertEqual(world.saved, before)
            self.assertEqual(world.journal()["phase"], "evacuate")
            self.assertEqual(world.effects, [])
            world.paused_balance = False
            self.finish(world)
            self.assert_repaired(world, SDR)

    def test_balance_status_is_only_queried_when_the_kernel_report_is_missing(self):
        for report in (True, False):
            with self.subTest(report=report), World() as world:
                # An idle pool completes on either kernel; the report replaces the fallback command.
                world.sysfs_node = report
                with patch.object(rezone, "run_cmd", side_effect=world.command) as commands:
                    self.finish(world)
                probes = [call for call in commands.call_args_list
                          if call.args[0][:3] == ["btrfs", "balance", "status"]]
                self.assertEqual(bool(probes), not report)
                for call in probes:
                    self.assertEqual(call.args, (["btrfs", "balance", "status", "/mock"],))
                    self.assertEqual(call.kwargs, {"check": False})
                self.assert_repaired(world, SDR)

    def test_blank_slice_vanishing_during_probe_is_counted_and_returns_to_the_pool(self):
        # Power failed after clearing d3; its next write probe loses the device temporarily.
        with ExitStack() as stack:
            path = slice_path(3, 1)
            world = self.killed_at(stack, ("clear", path))
            self.assertIsNone(world.signs[path])
            world.unwritable.add(path)
            world.vanishing.add(path)
            with self.assertRaisesRegex(
                TranscendSysError,
                r"^zone 1: the slice of d3 is left out if that goes on \(its drive was not attached\); run reprotect again$",
            ):
                world.reprotect()
            self.assertEqual(world.journal()["phase"], "clear")
            self.assertEqual(world.journal()["suspected"], {"d3": 1})
            self.assertEqual(world.journal()["excluded"], {})
            self.assertNotIn(("create", 1), world.effects)
            world.unwritable.clear()
            world.vanishing.clear()
            self.finish(world)
            self.assert_repaired(world, SDR)

    def test_signed_slice_vanishing_during_zero_is_counted_and_returns_to_the_pool(self):
        # mdadm fails its write after the signed slice's device number changes.
        with ExitStack() as stack:
            path = slice_path(3, 1)
            world = self.killed_at(stack, ("save", 1, "clear"))
            self.assertEqual(world.signs[path], "old-1")
            world.unwritable.add(path)
            world.vanishing.add(path)
            with self.assertRaisesRegex(
                TranscendSysError,
                r"^zone 1: the slice of d3 is left out if that goes on \(its drive was not attached\); run reprotect again$",
            ):
                world.reprotect()
            self.assertEqual(world.rdev_calls[path], 2)
            self.assertEqual(world.signs[path], "old-1")
            self.assertEqual(world.journal()["phase"], "clear")
            self.assertEqual(world.journal()["suspected"], {"d3": 1})
            self.assertEqual(world.journal()["excluded"], {})
            self.assertNotIn(("create", 1), world.effects)
            world.unwritable.clear()
            world.vanishing.clear()
            self.finish(world)
            self.assert_repaired(world, SDR)

    def test_write_probe_distinguishes_failed_writes_from_a_vanished_device(self):
        # The same EIO is evidence only while the path still names the opened device.
        with tempfile.TemporaryDirectory() as root:
            path = pathlib.Path(root) / "slice"
            before = bytes(range(256)) * 2048
            path.write_bytes(before)
            number = os.stat(path).st_rdev
            for operation in ("pwrite", "fsync"):
                for gone in (False, True):
                    with self.subTest(operation=operation, gone=gone):
                        passed = set()
                        error = OSError(rezone.errno.EIO, "Input/output error")
                        message = f"cannot write to {path}: {error}"
                        with patch.object(os, operation, side_effect=error), \
                             patch.object(rezone, "_rdev", return_value=number + 1 if gone else number):
                            with self.assertRaisesRegex(rezone._Finding, "^" + re.escape(message) + "$") as caught:
                                REAL_PROBE(str(path), passed)
                        self.assertEqual(
                            (caught.exception.reason, caught.exception.step),
                            ("absent" if gone else "unwritable", "write"),
                        )
                        self.assertEqual(passed, set())
                        self.assertEqual(path.read_bytes(), before)

    def test_write_probe_preserves_bytes_and_reports_a_short_read_without_writing(self):
        # A successful probe records all three steps; insufficient metadata is a read failure.
        with tempfile.TemporaryDirectory() as root:
            path = pathlib.Path(root) / "slice"
            before = bytes(range(256)) * 2048
            path.write_bytes(before)
            passed = set()
            REAL_PROBE(str(path), passed)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(passed, {"open", "read", "write"})
            path.write_bytes(b"x" * 5000)
            passed = set()
            message = f"cannot read {path}: short read"
            with patch.object(os, "pwrite") as write:
                with self.assertRaisesRegex(rezone._Finding, "^" + re.escape(message) + "$") as caught:
                    REAL_PROBE(str(path), passed)
            write.assert_not_called()
            self.assertEqual((caught.exception.reason, caught.exception.step), ("unreadable", "read"))
            self.assertEqual(passed, set())
            self.assertEqual(path.read_bytes(), b"x" * 5000)

    def test_zero_distinguishes_write_failure_device_loss_and_refused_open(self):
        # Only a failed write on an unchanged device is hard evidence against the slice.
        path = slice_path(3, 1)
        member = {"drive_id": "d3", "part_num": 2, "part_path": path}
        journal = {"uuid": "old-1"}
        # The node is checked against the held device before mdadm runs, and once more after a failed write. A
        # refused open is mdadm's exclusive open for writing: the step a blank slice's write probe passes too.
        cases = (
            ("Could not zero superblock", [17, 17], ("unwritable", "zero")),
            ("Could not zero superblock", [17, 18], ("absent", "zero")),
            (f"Couldn't open {path} for write - not zeroing", [17], ("busy", "open")),
        )
        for message, numbers, expected in cases:
            with self.subTest(reason=expected[0]), ExitStack() as stack:
                stack.enter_context(patch.object(rezone, "_held", side_effect=lambda _: nullcontext(17)))
                stack.enter_context(patch.object(rezone, "_identity", return_value="same"))
                stack.enter_context(patch.object(resume, "_member_md", return_value="old-1"))
                stack.enter_context(patch.object(quarantine, "_holders", return_value=set()))
                device = stack.enter_context(patch.object(rezone, "_rdev", side_effect=numbers))
                command = stack.enter_context(
                    patch.object(rezone, "run_cmd", side_effect=TranscendSysError(message))
                )
                passed = set()
                with self.assertRaisesRegex(rezone._Finding, "^" + re.escape(message) + "$") as caught:
                    rezone._zero({}, journal, member, probe=True, passed=passed)
                self.assertEqual((caught.exception.reason, caught.exception.step), expected)
                self.assertEqual(passed, {"pin", "identity", "wipefs", "examine", "holders"})
                self.assertEqual(device.call_count, len(numbers))
                command.assert_called_once_with(["mdadm", "--zero-superblock", path])

    @staticmethod
    def trace_commands(stack, world, events):
        """Record zone 1's commands and identity reads in their order."""
        real_identity = rezone._identity

        def command(argv, **kwargs):
            if world.journal().get("zone_idx") == 1:
                events.append(("command", tuple(argv)))
            return world.command(argv, **kwargs)

        def identity(state, journal, member):
            if journal["zone_idx"] == 1:
                events.append(("identity", member["part_path"]))
            return real_identity(state, journal, member)

        stack.enter_context(patch.object(rezone, "run_cmd", side_effect=command))
        stack.enter_context(patch.object(rezone, "_identity", side_effect=identity))

    def trace_pins(self, stack, world, events, held):
        """Record when zone 1's members are held, confirmed and built on, and check that they are held meanwhile."""
        real_confirm = rezone._confirm

        @contextmanager
        def pinned(members):
            self.assertEqual(held, [])
            held.extend(m["part_path"] for m in members)
            if world.journal()["zone_idx"] == 1:
                events.append(("pin",))
            try:
                yield {m["part_path"]: world.rdev(m["part_path"]) for m in members}
            finally:
                if world.journal()["zone_idx"] == 1:
                    events.append(("unpin",))
                held.clear()

        def confirm(state, zone, journal, members, save, devices):
            self.assertEqual(held, [m["part_path"] for m in members])
            self.assertEqual(sorted(devices), sorted(held))
            if zone["zone_idx"] == 1:
                events.append(("confirm",))
            return real_confirm(state, zone, journal, members, save, devices)

        def create(path, level, parts, **kwargs):
            self.assertEqual(held, parts)
            if path == md(1):
                events.append(("create",))
            return world.create(path, level, parts, **kwargs)

        stack.enter_context(patch.object(rezone, "_pinned", side_effect=pinned))
        stack.enter_context(patch.object(rezone, "_confirm", side_effect=confirm))
        stack.enter_context(patch.object(rezone, "create_md_zone", side_effect=create))

    def test_udev_settles_before_clear_and_confirmation_and_build_stays_pinned(self):
        # Trace one resumed zone: each final identity pass follows settle, and creation stays pinned.
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            events, held = [], []
            self.trace_commands(stack, world, events)
            self.trace_pins(stack, world, events, held)
            self.finish(world)
            self.assert_repaired(world, SDR)
            settle = ("command", ("udevadm", "settle", "--timeout=90"))
            settles = [i for i, event in enumerate(events) if event == settle]
            self.assertEqual(len(settles), 2)
            zeros = [i for i, event in enumerate(events)
                     if event[0] == "command" and event[1][:2] == ("mdadm", "--zero-superblock")]
            self.assertEqual(len(zeros), 3)
            self.assertLess(settles[0], zeros[0])
            self.assertEqual(events[settles[0] + 1], ("identity", slice_path(0, 1)))
            order = [zeros[-1], events.index(("pin",)), events.index(("confirm",)), settles[1],
                     events.index(("create",)), events.index(("unpin",))]
            self.assertEqual(order, sorted(order))
            self.assertEqual(
                events[settles[1] + 1:events.index(("create",))],
                [("identity", slice_path(d, 1)) for d in (0, 1, 3)],
            )
            self.assertEqual(held, [])

    def test_pinned_holds_every_member_read_only_and_closes_them_after_the_build(self):
        # Real regular files exercise descriptor lifetime without touching device nodes.
        with tempfile.TemporaryDirectory() as root:
            paths = [str(pathlib.Path(root) / name) for name in ("first", "second")]
            for path in paths:
                pathlib.Path(path).write_bytes(b"member")
            members = [{"part_path": path} for path in paths]
            opened = []
            real_open = os.open

            def open_member(path, flags):
                handle = real_open(path, flags)
                opened.append((path, flags, handle))
                return handle

            with patch.object(os, "open", side_effect=open_member), \
                 patch.object(os, "close", wraps=os.close) as close:
                with rezone._pinned(members) as held:
                    self.assertEqual([(p, f) for p, f, _ in opened], [(p, os.O_RDONLY) for p in paths])
                    self.assertEqual(held, {p: os.fstat(fd).st_rdev for p, _, fd in opened})
                    close.assert_not_called()
                    for path, _, handle in opened:
                        self.assertEqual(os.fstat(handle).st_ino, os.stat(path).st_ino)
                        self.assertEqual(os.read(handle, 6), b"member")
                self.assertEqual([call.args for call in close.call_args_list], [(fd,) for _, _, fd in opened])
            for _, _, handle in opened:
                with self.assertRaises(OSError):
                    os.fstat(handle)

    def test_pinned_closes_earlier_members_when_a_later_member_cannot_be_opened(self):
        # A missing second member prevents the body from running and releases the first reference.
        with tempfile.TemporaryDirectory() as root:
            first = str(pathlib.Path(root) / "first")
            missing = str(pathlib.Path(root) / "missing")
            pathlib.Path(first).write_bytes(b"member")
            error = OSError(rezone.errno.ENOENT, "No such file or directory", missing)
            message = f"cannot hold {missing} before the build: {error}; run reprotect again"
            opened = []
            real_open = os.open

            def open_member(path, flags):
                self.assertEqual(flags, os.O_RDONLY)
                if path == missing:
                    raise error
                handle = real_open(path, flags)
                opened.append(handle)
                return handle

            with patch.object(os, "open", side_effect=open_member), \
                 patch.object(os, "close", wraps=os.close) as close:
                with self.assertRaisesRegex(TranscendSysError, "^" + re.escape(message) + "$"):
                    with rezone._pinned([{"part_path": first}, {"part_path": missing}]):
                        self.fail("build ran without every member pinned")
                self.assertEqual(len(opened), 1)
                close.assert_called_once_with(opened[0])
            with self.assertRaises(OSError):
                os.fstat(opened[0])


class GuardTests(RestartCase):
    def test_running_filesystem_operation_stops_every_phase_before_any_command(self):
        for step in (("save", 2, "evacuate"), ("save", 2, "clear"), ("built", 2), ("save", 2, "add"), ("add", 2)):
            with self.subTest(step=step), ExitStack() as stack:
                world = self.killed_at(stack, step)
                world.busy = "device add"
                with self.assertRaisesRegex(TranscendSysError, "operation in progress"):
                    world.reprotect()
                self.assertEqual(world.effects, [])

    def test_foreign_array_registered_under_the_zone_name_is_not_evacuated(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 2, "evacuate"))
            world.arrays[2]["uuid"] = "someone-else"
            with self.assertRaisesRegex(TranscendSysError, "is not the journaled one"):
                world.reprotect()
            self.assertEqual(world.effects, [])
            self.assertEqual(world.journal()["phase"], "evacuate")

    def test_zone_record_is_narrowed_to_the_roster_with_the_evacuation_proof(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 2, "clear"))
            self.assertEqual(geometry(world)[2], ("raid5", ["d1", "d3"]))
            self.assertEqual(world.journal()["roster"], ["d1", "d3"])
            self.assertEqual(geometry(world)[1], ("raid5", ["d0", "d1", "d2", "d3"]))

    def test_array_that_is_in_use_elsewhere_is_never_stopped(self):
        def uses(world):
            return {
                "registered": (patch.object(rezone.removal, "_membership", return_value=False),
                               patch.object(resume, "btrfs_device_list", return_value=[(1, md(0)), (2, md(1)), (9, md(2))])),
                "mounted": (patch.object(rezone, "_read_mounts", return_value={md(2)}),),
                "held": (patch.object(quarantine, "_holders",
                                      side_effect=lambda path: {"dm-3"} if path == md(2) else world.holders(path)),),
            }
        for name in ("registered", "mounted", "held"):
            with self.subTest(name=name), ExitStack() as stack:
                world = self.killed_at(stack, ("save", 2, "clear"))
                for use in uses(world)[name]:
                    stack.enter_context(use)
                with self.assertRaisesRegex(TranscendSysError, "cannot be released"):
                    world.reprotect()
                self.assertEqual(world.effects, [])

    def test_holder_that_is_not_an_md_array_is_refused(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("stop", 2))
            stack.enter_context(patch.object(
                quarantine, "_holders", side_effect=lambda path: {"dm-3"} if path == slice_path(1, 2) else world.holders(path)))
            with self.assertRaisesRegex(TranscendSysError, "zone 2: it is rebuilt without the slice of d1 "):
                world.reprotect()
            self.assertEqual(world.effects, [("save", 2, "clear")])
            self.assertEqual(world.journal()["excluded"], {"d1": "foreign"})
            world.reprotect()
            self.assertEqual(world.signs[slice_path(1, 2)], "old-2")
            self.assertNotIn(2, geometry(world))
            part = next(p for p in world.saved["drives"][1]["partitions"] if p["part_num"] == 3)
            self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, True))
            # The slice that was left out is no tail: nothing may be built on it later.
            self.assertEqual([(t["drive_id"], t["part_num"]) for t in ops._load_operational_state("/mock", POOL, True)["unprotected_tails"]],
                             [("d3", 3)])

    def test_finished_or_running_build_is_adopted_not_rebuilt(self):
        for step in (("signed", slice_path(3, 1)), ("create", 1), ("built", 1)):
            for reboot in (False, True):
                with self.subTest(step=step, reboot=reboot), ExitStack() as stack:
                    world = self.killed_at(stack, step)
                    if reboot:
                        world.reboot()
                    world.reprotect()
                    again = [e for e in world.effects if e[0] in ("stop", "create", "signed", "clear")
                             and e[1] in (1, slice_path(0, 1), slice_path(1, 1), slice_path(3, 1))]
                    self.assertEqual(again, [])
                    self.assertIn(("add", 1), world.effects)
                    self.assert_repaired(world, SDR)

    def test_slice_that_changes_after_the_stop_is_not_cleared(self):
        with World() as world:
            world.hooks[("stop", 2)] = lambda: world.signs.__setitem__(slice_path(3, 2), "someone-else")
            with self.assertRaisesRegex(TranscendSysError, "zone 2: it is rebuilt without the slice of d3 "):
                world.reprotect()
            self.assertEqual(world.signs[slice_path(3, 2)], "someone-else")
            self.assertEqual((world.journal()["phase"], world.journal()["excluded"]), ("clear", {"d3": "foreign"}))
            world.reprotect()
            self.assertEqual(world.signs[slice_path(3, 2)], "someone-else")
            self.assertNotIn(("clear", slice_path(3, 2)), world.effects)
            self.assertEqual(geometry(world), {0: SDR[0], 1: SDR[1]})
            self.assertEqual([(t["drive_id"], t["part_num"]) for t in world.saved["unprotected_tails"]], [("d1", 3)])

    def test_clear_reads_every_slice_back(self):
        with World() as world:
            world.sticky = {slice_path(1, 2)}
            with self.assertRaisesRegex(TranscendSysError, r"zone 2: it is rebuilt without the slice of d1 \(a write to it failed\)"):
                world.reprotect()
            self.assertFalse([e for e in world.effects if e[0] in ("create", "signed")])
            with self.assertRaisesRegex(TranscendSysError, "old md signature remains"):
                rezone._zero(deepcopy(world.saved), world.journal(), dict(drive_id="d1", part_num=3, part_path=slice_path(1, 2)),
                             probe=True)

    def test_foreign_signature_on_a_roster_slice_stops_the_rebuild(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("stop", 2))
            world.signs[slice_path(1, 2)] = "someone-else"
            with self.assertRaisesRegex(TranscendSysError, r"zone 2: it is rebuilt without the slice of d1 \(it is another partition "
                                                           r"now, carries another array's metadata, or is in use by something else\)"):
                world.reprotect()
            self.assertEqual(world.effects, [("save", 2, "clear")])
            world.stale[2] = {"uuid": "someone-else", "members": {slice_path(1, 2)}, "running": True, "named": False}
            world.reprotect()
            self.assertEqual(world.signs[slice_path(1, 2)], "someone-else")
            self.assertNotIn(("clear", slice_path(1, 2)), world.effects)
            self.assertIsNotNone(world.stale[2])
            self.assertNotIn(rezone.KEY, world.saved)

    def test_zone_registered_during_phase_clear_is_refused(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 2, "clear"))
            world.registered[9] = md(2)
            with self.assertRaisesRegex(TranscendSysError, "registered before its recovery array was verified"):
                world.reprotect()
            self.assertEqual(world.effects, [])

    def test_registered_array_must_be_the_recorded_recovery_array(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("add", 2))
            world.arrays[2]["uuid"] = "someone-else"
            with self.assertRaisesRegex(TranscendSysError, "is not its recovery array"):
                world.reprotect()
            self.assertEqual(world.journal()["phase"], "add")
            self.assertEqual(world.effects, [])
        for name, damage in (("member", lambda w: w.arrays[2]["members"].add("/dev/loop9p3")),
                             ("width", lambda w: w.arrays[2].__setitem__("width", 5)),
                             ("empty", lambda w: w.arrays[2]["members"].clear())):
            with self.subTest(name=name), ExitStack() as stack:
                world = self.killed_at(stack, ("add", 2))
                damage(world)
                with self.assertRaisesRegex(TranscendSysError, "is not its recovery array"):
                    world.reprotect()
                self.assertEqual(world.effects, [])

    def test_array_that_the_filesystem_lists_but_that_does_not_carry_it_is_not_adopted(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("add", 2))
            world.unsynced = {2}
            for _ in range(2):
                with self.assertRaisesRegex(TranscendSysError, "its array does not carry the filesystem; unmount the pool"):
                    world.reprotect()
            self.assertEqual((world.effects, world.journal()["phase"]), ([], "add"))
            # After the next mount the filesystem does not know the array: the add is simply done again.
            world.registered = {devid: path for devid, path in world.registered.items() if path != md(2)}
            world.unsynced = set()
            world.reprotect()
            self.assertEqual([e for e in world.effects if e[1] == 2 and e[0] in ("wipe", "add")], [("wipe", 2), ("add", 2)])
            self.assert_repaired(world, SDR)

    def test_registration_verifies_the_array_itself(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 0, "add"))
            world.arrays[0]["members"].discard(slice_path(0, 0))
            state = deepcopy(world.saved)
            zone = next(z for z in state["zones"] if z["zone_idx"] == 0)
            with self.assertRaisesRegex(TranscendSysError, "changed before its registration"):
                rezone._register(state, zone, state[rezone.KEY], world.active)
            self.assertEqual(world.effects, [])

    def test_complete_requires_identity_geometry_health_and_exact_members(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("built", 1))
            state = deepcopy(world.saved)
            zone = next(z for z in state["zones"] if z["zone_idx"] == 1)
            journal = state[rezone.KEY]
            target = rezone._checkpoint(state, zone, journal)
            good = world.health(md(1))
            self.assertTrue(rezone._complete(journal, target, good, world.active))
            for change in ({"present": False}, {"degraded": 1}, {"sync_action": "resync"}, {"level": "raid1"}, {"raid_disks": 4}):
                with self.subTest(change=change):
                    self.assertFalse(rezone._complete(journal, target, dict(good, **change), world.active))
            self.assertFalse(rezone._complete(dict(journal, recovery_uuid="other"), target, good, world.active))
            more = lambda device, strict: world.active(device) | {"/dev/loop9p2"}
            fewer = lambda device, strict: set(sorted(world.active(device))[:2])
            self.assertFalse(rezone._complete(journal, target, good, more))
            self.assertFalse(rezone._complete(journal, target, good, fewer))

    def test_checkpoint_outside_the_roster_is_not_a_checkpoint(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("built", 1))
            state = deepcopy(world.saved)
            zone = next(z for z in state["zones"] if z["zone_idx"] == 1)
            journal = state[rezone.KEY]
            self.assertEqual([m["drive_id"] for m in rezone._checkpoint(state, zone, journal)["members"]], ["d0", "d1", "d3"])
            for ids in ([], ["d0", "d0", "d1"], ["d0", "d1", "d2"]):
                with self.subTest(ids=ids):
                    self.assertIsNone(rezone._checkpoint(state, zone, dict(journal, recovery_member_ids=ids)))
            self.assertIsNone(rezone._checkpoint(state, zone, dict(journal, recovery_uuid="")))


    def test_withdrawal_needs_an_idle_kernel_and_the_registered_original(self):
        def attempt(damage):
            with World(clean_run().index(("save", 2, "evacuate"))) as world:
                with self.assertRaises(PowerLoss):
                    world.reprotect()
                damage(world)
                state = deepcopy(world.saved)
                saved = MagicMock()
                rezone._withdraw(state, state["zones"][2], state[rezone.KEY], saved, TranscendSysError("No space left on device"))
                return rezone.KEY not in state, saved.call_count
        self.assertEqual(attempt(lambda w: None), (True, 1))
        def blind(world):
            # No report from the kernel, and a process table that cannot be read: nothing is proven.
            world.sysfs_node = False
            world.enter_context(patch.object(rezone, "_remove_process", side_effect=OSError(13, "Permission denied")))
        self.assertEqual(attempt(blind), (False, 0))
        for name, damage in (("removal running", lambda w: setattr(w, "busy", "device remove")),
                             ("another operation running", lambda w: setattr(w, "busy", "balance")),
                             ("no longer registered", lambda w: setattr(w, "registered", {1: md(0), 2: md(1)})),
                             ("another array", lambda w: w.arrays[2].__setitem__("uuid", "someone-else")),
                             ("array gone", lambda w: w.arrays.__setitem__(2, None))):
            with self.subTest(name=name):
                self.assertEqual(attempt(damage), (False, 0))

    def test_without_the_kernels_report_a_process_or_the_kernels_own_refusal_keeps_the_journal(self):
        def attempt(busy, error="command failed (rc=1): btrfs device remove\nstderr: ERROR: No space left on device"):
            with World(clean_run().index(("save", 2, "evacuate"))) as world:
                with self.assertRaises(PowerLoss):
                    world.reprotect()
                world.sysfs_node, world.busy = False, busy
                state = deepcopy(world.saved)
                rezone._withdraw(state, state["zones"][2], state[rezone.KEY], MagicMock(), TranscendSysError(error))
                return rezone.KEY not in state
        self.assertTrue(attempt("none"))
        self.assertFalse(attempt("device remove"))
        # A removal that the process table does not show, for example one started in another namespace, still
        # makes the kernel refuse this run's own removal. That refusal alone keeps the journal.
        self.assertFalse(attempt("none", "command failed (rc=1): btrfs device remove /dev/md125 /mock\nstderr: ERROR: error removing "
                                         "device '/dev/md125': add/delete/balance/replace/resize operation in progress"))
        self.assertTrue(attempt("balance"))

    def test_removal_process_is_any_btrfs_command_line_that_removes_a_device(self):
        with tempfile.TemporaryDirectory() as proc, patch.object(rezone, "PROC", proc):
            def process(pid, comm, *argv):
                os.makedirs(f"{proc}/{pid}", exist_ok=True)
                pathlib.Path(f"{proc}/{pid}/comm").write_bytes(comm.encode() + b"\n")
                pathlib.Path(f"{proc}/{pid}/cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
            os.makedirs(f"{proc}/self")
            os.makedirs(f"{proc}/77")  # a process that is gone before it can be read
            process(10, "python3", "python3", "transcendraid.py", "device", "remove")
            process(11, "btrfs", "btrfs", "balance", "start", "/mnt/pool")
            process(12, "btrfs", "btrfs", "device", "add", "/dev/md125", "/mnt/pool")
            process(13, "btrfs", "btrfs", "device", "stats", "/dev/remote")
            process(14, "btrfs", "btrfs", "filesystem", "show", "dev")  # the last word, with nothing behind it
            process(15, "btrfs", "btrfs", "subvolume", "delete", "/mnt/pool/snapshot")
            process(16, "btrfs", "btrfs", "subvolume", "delete", "dev")  # the two words in the wrong order
            self.assertFalse(rezone._remove_process())
            # btrfs takes any unambiguous prefix of a command word (btrfs-progs v6.14: `btrfs d d --help` and
            # `btrfs d rem --help` print the usage of device delete and device remove).
            for pid, comm, argv in ((20, "btrfs", ("btrfs", "device", "remove", "/dev/md125", "/mnt/pool")),
                                    (21, "btrfs", ("/usr/bin/btrfs", "dev", "del", "7", "/mnt/pool/")),
                                    (22, "btrfs.static", ("btrfs.static", "-q", "device", "delete", "/dev/md125", ".")),
                                    (23, "btrfs", ("btrfs", "d", "d", "7", "/mnt/pool")),
                                    (24, "btrfs", ("btrfs", "de", "rem", "/dev/md125", "/mnt/pool"))):
                with self.subTest(argv=argv):
                    process(pid, comm, *argv)
                    self.assertTrue(rezone._remove_process())
                    os.unlink(f"{proc}/{pid}/cmdline")
                    self.assertFalse(rezone._remove_process())

    def test_resumed_journal_without_the_kernels_report_is_withdrawn_when_nothing_runs(self):
        for refusal in ("insufficient evacuation headroom in pool", "cannot shrink/reprotect pool: only 1 surviving drives (< 2)"):
            with self.subTest(refusal=refusal), World(clean_run().index(("save", 2, "evacuate"))) as world:
                world.sysfs_node = False
                with self.assertRaises(PowerLoss):
                    world.reprotect()
                with patch.object(ops, "_check_shrink_headroom", side_effect=TranscendSysError(refusal)):
                    with self.assertRaisesRegex(TranscendSysError, refusal[:24]):
                        world.reprotect()
                self.assertNotIn(rezone.KEY, world.saved)
                ops._load_operational_state("/mock", POOL, True)

    def test_resumed_journal_on_a_silent_kernel_is_withdrawn_after_its_own_removal_fails(self):
        with World(clean_run().index(("save", 2, "evacuate"))) as world:
            world.sysfs_node = False
            with self.assertRaises(PowerLoss):
                world.reprotect()
            world.no_space = {2}
            with self.assertRaisesRegex(TranscendSysError, "No space left on device"):
                world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(world.unsaved_changes(), [])

    def test_removal_that_leaves_the_zone_registered_is_not_an_evacuation(self):
        with World() as world:
            world.sham_removal = {2}
            with self.assertRaisesRegex(TranscendSysError, "still registered after evacuation"):
                world.reprotect()
            self.assertEqual((world.journal()["zone_idx"], world.journal()["phase"]), (2, "evacuate"))
            self.assertEqual([e for e in world.effects if e[0] != "save"], [])

    def test_slices_must_be_free_after_the_stop(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 2, "clear"))
            stack.enter_context(patch.object(rezone, "stop_md_zone"))
            with self.assertRaisesRegex(TranscendSysError, "still held after the stop"):
                world.reprotect()
            self.assertEqual(world.effects, [])

    def test_parked_leftover_does_not_cost_a_signed_recovery_array(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("signed", slice_path(3, 1)))
            world.detached.discard(2)
            world.forbidden = {p for p in world.signs if p.startswith("/dev/loop2p")}
            world.parked[1] = {"uuid": "old-1", "members": {slice_path(2, 1)}}
            world.reprotect()
            zone1 = [e for e in world.effects if e[1] in (1, slice_path(0, 1), slice_path(1, 1), slice_path(3, 1))]
            self.assertEqual(zone1[:4], [("unpark", 1), ("assemble", 1), ("built", 1), ("save", 1, "add")])
            self.assertFalse([e for e in zone1 if e[0] in ("create", "clear", "signed", "stop")])

    def test_journal_that_does_not_match_the_state_is_refused(self):
        for name, damage in (("unknown phase", lambda journal: journal.__setitem__("phase", "rebuild")),
                             ("unknown zone", lambda journal: journal.__setitem__("zone_idx", 7))):
            with self.subTest(name=name), ExitStack() as stack:
                world = self.killed_at(stack, ("save", 2, "clear"))
                damage(world.saved[rezone.KEY])
                before = deepcopy(world.saved)
                with self.assertRaisesRegex(TranscendSysError, "does not match the saved pool state"):
                    world.reprotect()
                self.assertEqual((world.effects, world.saved), ([], before))

    def test_drive_retired_by_an_interrupted_run_stays_retired(self):
        for failed, verdict in ((False, "removed"), (True, "failed")):
            with self.subTest(verdict=verdict), ExitStack() as stack:
                world = stack.enter_context(World(clean_run().index(("stop", 0))))
                if failed:
                    fail_in_place(world, 2)
                # A free slice of d2: every load lists it as a tail again for as long as d2 is not retired.
                free = {"part_num": 9, "part_path": "/dev/loop2p9", "start_byte": 200 * MIB, "span_bytes": MIB, "zone_idx": None}
                world.saved["drives"][2]["partitions"].append(free)
                world.saved["unprotected_tails"].append(dict(free, drive_id="d2"))
                with self.assertRaises(PowerLoss):
                    world.reprotect()
                self.assertEqual((world.journal()["zone_idx"], world.journal()["retiring"]), (0, {"d2": verdict}))
                self.assertEqual(status_of(world, "d2"), "online")
                world.reprotect()
                self.assertEqual(status_of(world, "d2"), verdict)
                self.assertFalse([t for t in world.saved["unprotected_tails"] if t["drive_id"] == "d2"])
                self.assertEqual((geometry(world), world.unsaved_changes(), rezone.KEY in world.saved), (SDR, [], False))
                self.assertEqual({world.signs[p] for p in world.signs if p.startswith("/dev/loop2p")}, {"old-0", "old-1", "old-2"})

    def test_retirement_is_durable_with_the_commit_of_the_drives_last_zone(self):
        effects = clean_run()
        self.assertEqual(effects[-2:], [("save", None, None), ("save", None, None)])
        with World(len(effects) - 2) as world:
            with self.assertRaises(PowerLoss):
                world.reprotect()
            self.assertEqual(status_of(world, "d2"), "removed")
            self.assert_repaired(world, SDR)
        with World(effects.index(("save", 1, "evacuate")) - 1) as world:
            with self.assertRaises(PowerLoss):
                world.reprotect()
            self.assertEqual((geometry(world)[2], status_of(world, "d2")), (("raid1", ["d1", "d3"]), "online"))

    def test_refused_or_withdrawn_zone_does_not_retire_a_drive(self):
        with World() as world:
            world.no_space = {2, 1, 0}
            with self.assertRaisesRegex(TranscendSysError, "No space left on device"):
                world.reprotect()
            self.assertEqual(status_of(world, "d2"), "online")
            self.assertNotIn(rezone.KEY, world.saved)

    def test_begin_identifies_every_surviving_slice(self):
        with World() as world:
            state = deepcopy(world.saved)
            world.detached.add(3)
            with self.assertRaisesRegex(TranscendSysError, "surviving drive d3 has no labelled slice"):
                rezone._identify(state, state["zones"][2], "old-2", {"d1", "d3"})
            with self.assertRaisesRegex(TranscendSysError, "cannot identify the surviving slices of zone 2"):
                rezone._identify(state, state["zones"][2], "old-2", set())
        with World() as world, patch.object(resume, "_partition_id", return_value="one-for-all"):
            state = deepcopy(world.saved)
            for drive in state["drives"]:
                for part in drive["partitions"]:
                    del part["partuuid"]
            with self.assertRaisesRegex(TranscendSysError, "cannot identify the surviving slices of zone 2"):
                rezone._identify(state, state["zones"][2], "old-2", {"d1", "d3"})

    def test_attached_slices_are_identified_again_before_every_write(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 2, "clear"))
            world.replaced_parts = {slice_path(1, 2)}
            with self.assertRaisesRegex(TranscendSysError, r"zone 2: it is rebuilt without the slice of d1 \(it is another partition"):
                world.reprotect()
            self.assertEqual(world.effects, [("save", 2, "clear")])
            self.assertEqual(world.journal()["excluded"], {"d1": "foreign"})
            world.reprotect()
            # Another partition sits at the label now: it is neither released, nor read, nor cleared.
            self.assertEqual(world.signs[slice_path(1, 2)], "old-2")
            self.assertNotIn(("clear", slice_path(1, 2)), world.effects)
        with ExitStack() as stack:
            # An identity that cannot be read is no evidence: the first time it only makes the slices suspects.
            world = self.killed_at(stack, ("stop", 2))
            stack.enter_context(patch.object(resume, "_partition_id", side_effect=TranscendSysError("ambiguous or absent PARTUUID")))
            # When no slice answers, a fault they share is the likelier cause, as lsblk failing on this host: no run counts
            # against a drive, however many there are, and the message names no drive to detach.
            for _ in range(4):
                with self.assertRaisesRegex(TranscendSysError, r"^zone 2: the slice of d1 could not be checked \(its partition identity "
                                            r"could not be read\); the slice of d3 could not be checked \(.*\); no other slice of "
                                            r"the zone passed that step, so none is counted: check the host\. The zone's data has "
                                            r"been moved off it, and other degraded zones wait for this one; run reprotect again$"):
                    world.reprotect()
                self.assertEqual((world.journal()["suspected"], world.journal()["excluded"], "away" in world.journal()),
                                 ({}, {}, False))
            self.assertEqual([e for e in world.effects if e[0] != "save"], [])
        with ExitStack() as stack:
            # Once another slice answers, the same failure counts against the drive that still gives none.
            world = self.killed_at(stack, ("stop", 2))
            real = world.partition_id
            def lookup(pool, member):
                if member["drive_id"] == "d3":
                    raise TranscendSysError("ambiguous or absent PARTUUID")
                return real(pool, member)
            stack.enter_context(patch.object(resume, "_partition_id", side_effect=lookup))
            with self.assertRaisesRegex(TranscendSysError, r"zone 2: the slice of d3 is left out if that goes on \(.*\); run reprotect again$"):
                world.reprotect()
            with self.assertRaisesRegex(TranscendSysError, "zone 2: it is rebuilt without the slice of d3 .its partition identity"):
                world.reprotect()
            self.assertEqual((world.journal()["suspected"], world.journal()["excluded"]), ({}, {"d3": "unidentified"}))

    def test_soft_failure_counts_only_beside_a_slice_that_passed_the_same_step(self):
        zone, saves = {"zone_idx": 7}, []
        journal = {}
        save = lambda: saves.append(deepcopy(journal))
        # No other slice passed the step that failed: a fault of the host is the likelier cause, as an mdadm that no
        # longer runs. Nothing is counted however often it comes back, and no drive is named to be detached.
        for _ in range(rezone.AWAY_RUNS + 1):
            with self.assertRaisesRegex(TranscendSysError, r"^zone 7: the slice of d1 could not be checked \(its metadata could not "
                                                           r"be read\); no other slice of the zone passed that step, so none is "
                                                           r"counted: check the host\. The zone's data has been moved off it, and other "
                                                           r"degraded zones wait for this one; run reprotect again$"):
                rezone._exclude(zone, journal, {"d1": ("unreadable", "examine")}, save, {"wipefs"})
            self.assertEqual((journal["suspected"], journal["excluded"], "away" in journal), ({}, {}, False))
        # None of the zone's remaining slices is attached: their drives are gone or keep going. After AWAY_RUNS runs in
        # a row they are left out, since the zone holds no data and its journal holds up every other zone.
        away = {"d1": ("absent", "attach"), "d3": ("absent", "attach")}
        for left in ("2 more runs", "1 more run"):
            with self.assertRaisesRegex(TranscendSysError, rf"^zone 7: the slice of d1 could not be checked \(its drive was not "
                                                           rf"attached\); the slice of d3 could not be checked \(its drive was not "
                                                           rf"attached\); no slice of the zone is attached, so none is counted\. The "
                                                           rf"zone's data has been moved off it; if its drives are still away for "
                                                           rf"{left}, their slices are left out and the zone is dropped\. Other "
                                                           rf"degraded zones wait for this one; run reprotect again$"):
                rezone._exclude(zone, journal, away, save, set())
            self.assertEqual((journal["suspected"], journal["excluded"]), ({}, {}))
        self.assertEqual(saves[-1]["away"], 2)
        with self.assertRaisesRegex(TranscendSysError, r"^zone 7: it is rebuilt without the slice of d1 \(its drive was not "
                                                       r"attached\); it is rebuilt without the slice of d3 \(its drive was not "
                                                       r"attached\); run reprotect again$"):
            rezone._exclude(zone, journal, away, save, set())
        self.assertEqual((journal["excluded"], "away" in journal), ({"d1": "absent", "d3": "absent"}, False))
        self.assertNotIn("detach", str(saves))
        # A run in which anything else is found ends the series: only absence for AWAY_RUNS runs in a row counts.
        journal = {}
        for found in (away, {"d1": ("absent", "attach"), "d3": ("unlabelled", "attach")}, away, away):
            with self.assertRaises(TranscendSysError):
                rezone._exclude(zone, journal, found, save, set())
        self.assertEqual((journal["excluded"], journal["away"]), ({}, 2))
        with self.assertRaises(TranscendSysError):
            rezone._exclude(zone, journal, {"d1": ("unreadable", "examine")}, save, {"examine"})
        self.assertEqual((journal["suspected"], "away" in journal), ({"d1": 1}, False))
    def test_evidence_counts_at_once_and_a_slice_without_an_answer_needs_a_peer_that_passed(self):
        zone, saves = {"zone_idx": 7}, []
        journal = {}
        save = lambda: saves.append(deepcopy(journal))
        # Evidence against one slice and no answer from the others: the evidence counts, the rest does not, and the
        # run does not count for the zone either.
        with self.assertRaisesRegex(TranscendSysError, r"^zone 7: it is rebuilt without the slice of d0 \(a write to it failed\); the "
                                                       r"slice of d1 could not be checked \(its metadata could not be read\); the slice "
                                                       r"of d3 could not be checked \(it was in use, could not be opened for writing, or "
                                                       r"did not answer in time\); run reprotect again$"):
            rezone._exclude(zone, journal, {"d0": ("unwritable", "write"), "d1": ("unreadable", "wipefs"), "d3": ("busy", "open")},
                            save, set())
        self.assertEqual((journal["suspected"], journal["excluded"], "away" in journal), ({}, {"d0": "unwritable"}, False))
        self.assertEqual(saves[-1], journal)
        # Another slice passed both steps: now the two that gave no answer are counted.
        journal = {}
        with self.assertRaisesRegex(TranscendSysError, "the slice of d1 is left out if that goes on .*the slice of d3 is left out if"):
            rezone._exclude(zone, journal, {"d0": ("unwritable", "write"), "d1": ("unreadable", "wipefs"), "d3": ("busy", "open")},
                            save, {"wipefs", "open"})
        self.assertEqual((journal["suspected"], journal["excluded"]), ({"d1": 1, "d3": 1}, {"d0": "unwritable"}))
        # Only a step that another slice ran counts: mdadm --examine failing beside slices that only ran wipefs, as
        # blank ones do, is not counted.
        with self.assertRaisesRegex(TranscendSysError, "the slice of d1 could not be checked"):
            rezone._exclude(zone, journal, {"d1": ("unreadable", "examine")}, save, {"wipefs"})
        self.assertEqual(journal["suspected"], {"d1": 1, "d3": 1})
        # The second count leaves the slice out; a drive that is not in this run's findings keeps its count.
        with self.assertRaisesRegex(TranscendSysError, r"^zone 7: it is rebuilt without the slice of d1 \(its metadata could not "
                                                       r"be read\); run reprotect again$"):
            rezone._exclude(zone, journal, {"d1": ("unreadable", "wipefs")}, save, {"wipefs"})
        self.assertEqual((journal["suspected"], journal["excluded"]), ({"d3": 1}, {"d0": "unwritable", "d1": "unreadable"}))

    def test_registration_is_read_back(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 2, "add"))
            with patch.object(resume, "verify_remove_zone", return_value="someone-else"):
                with self.assertRaisesRegex(TranscendSysError, "readback verification failed"):
                    world.reprotect()
            self.assertEqual((world.journal()["zone_idx"], world.journal()["phase"]), (2, "add"))
            world.reprotect()
            self.assert_repaired(world, SDR)
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 2, "add"))
            busy = TranscendSysError(f"cannot remove a drive: zone {md(2)} is missing, degraded or syncing")
            with patch.object(resume, "verify_remove_zone", side_effect=busy):
                with self.assertRaises(TranscendSysError) as caught:
                    world.reprotect()
            self.assertEqual(str(caught.exception),
                             f"recovered Btrfs zone readback verification failed: zone {md(2)} is missing, degraded or syncing")
            world.reprotect()
            self.assert_repaired(world, SDR)

    def test_build_cut_by_power_loss_and_a_lost_member_is_started_over(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("create", 1), "ddr")
            world.detached.add(3)
            world.reboot()
            self.assertEqual(world.arrays[1]["members"], {slice_path(0, 1), slice_path(1, 1)})
            self.count_absence(world)
            with self.assertRaisesRegex(TranscendSysError, "zones left degraded: z0: .*btrfs pool has < 2 devices"):
                world.reprotect()
            self.assertIn(("stop", 1), world.effects)
            self.assertNotIn(("create", 1), world.effects)
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertNotIn(1, geometry(world))
            self.assertIn(("d0", 2), [(t["drive_id"], t["part_num"]) for t in world.saved["unprotected_tails"]])

    def test_begin_refuses_a_map_only_inactive_name_holder_without_saving(self):
        # Boot reserved the name in mdadm's map without creating a canonical device link.
        with World() as world:
            state = deepcopy(world.saved)
            zone = state["zones"][1]
            world.arrays[1] = None
            before = deepcopy(state)
            save = MagicMock()
            self.assertFalse(os.path.exists(zone["md_path"]))

            def array_state(device):
                if device == "/dev/md127":
                    return "inactive"
                raise TranscendSysError(f"cannot inspect {device}")

            with patch.object(alias, "_rebuild_name_holder", return_value=("/dev/md127", "uuid-of-old-metadata")), \
                 patch.object(rezone, "_array_state", side_effect=array_state) as inspect:
                with self.assertRaisesRegex(TranscendSysError, "^" + re.escape(rezone._displaced(zone["md_path"])) + "$"):
                    rezone.begin(state, zone, {"d0", "d1", "d3"}, world.active, save)
                inspect.assert_called_once_with("/dev/md127")
            save.assert_not_called()
            self.assertEqual(state, before)
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(world.effects, [])

    def test_begin_does_not_treat_an_active_holder_or_failed_lookup_as_displacement(self):
        # Neither an active holder nor an unreadable map proves an inactive name reservation.
        for lookup_fails in (False, True):
            with self.subTest(lookup_fails=lookup_fails), World() as world:
                state = deepcopy(world.saved)
                zone = state["zones"][1]
                before = deepcopy(state)
                save = MagicMock()
                lookup_error = TranscendSysError("cannot read mdadm map") if lookup_fails else None
                message = (
                    f"zone {zone['md_path']} has no array and no reprotect journal; inspect its slices before repairing"
                )
                with patch.object(alias, "_rebuild_name_holder",
                                  return_value=("/dev/md127", "uuid-of-old-metadata"), side_effect=lookup_error), \
                     patch.object(rezone, "_array_state", return_value="clean") as inspect, \
                     patch.object(rezone, "read_md_state", return_value={"present": False}) as read:
                    with self.assertRaisesRegex(TranscendSysError, "^" + re.escape(message) + "$"):
                        rezone.begin(state, zone, {"d0", "d1", "d3"}, world.active, save)
                    read.assert_called_once_with(zone["md_path"])
                    if lookup_fails:
                        inspect.assert_not_called()
                    else:
                        inspect.assert_called_once_with("/dev/md127")
                save.assert_not_called()
                self.assertEqual(state, before)
                self.assertEqual(world.effects, [])

    def test_registered_explains_only_an_unidentified_device_beside_an_inactive_holder(self):
        # An interrupted add can expose an unknown device; an unrelated membership refusal must stay unchanged.
        with ExitStack() as stack:
            world = self.killed_at(stack, ("add", 1))
            state = deepcopy(world.saved)
            zone = next(z for z in state["zones"] if z["zone_idx"] == 1)
            journal = state[rezone.KEY]
            before = deepcopy(state)
            self.assertEqual(journal["phase"], "add")

            def array_state(device):
                if device == "/dev/md127":
                    return "inactive"
                raise TranscendSysError(f"cannot inspect {device}")

            with patch.object(alias, "_rebuild_name_holder", return_value=("/dev/md127", "uuid-of-old-metadata")), \
                 patch.object(rezone, "_array_state", side_effect=array_state):
                for message, explained in (
                    ("unidentified Btrfs device during removal: ['/dev/md123']", True),
                    ("remaining Btrfs device 3 changed at zone 1", False),
                ):
                    with self.subTest(message=message):
                        error = TranscendSysError(message)
                        expected = message + "; " + rezone._displaced(zone["md_path"]) if explained else message
                        with patch.object(resume, "_membership", side_effect=error):
                            with self.assertRaisesRegex(TranscendSysError, "^" + re.escape(expected) + "$") as caught:
                                rezone._registered(state, zone, journal)
                        if explained:
                            self.assertIs(caught.exception.__cause__, error)
                        else:
                            self.assertIs(caught.exception, error)
            self.assertEqual(state, before)
            self.assertEqual(world.effects, [])

    def test_the_way_out_of_a_taken_name_is_assemble_and_never_clears_a_member(self):
        # The inactive array may be the zone's own one that lacks members, as after a boot without them.
        path = md(1)
        self.assertEqual(
            rezone._displaced(path),
            f"an inactive array holds the name {path} (see /run/mdadm/map). Run assemble: it stops an old array and gives its name "
            "to the zone's own; then run this command again. If an inactive array holds the name even then, inspect it. The zone's "
            "own array lacks members: do not clear them; bring its drives back and run assemble. An array of something else: stop it "
            "with mdadm --stop, or detach its disks, and run assemble",
        )


class StatusAndBootTests(unittest.TestCase):
    def test_status_reports_an_evacuated_stopped_zone_as_recovering_not_critical(self):
        effects = clean_run()
        for step, expected in ((("stop", 0), "RECOVERING"), (("stop", 2), "DEGRADED"), (("save", 2, "evacuate"), "DEGRADED")):
            with self.subTest(step=step), World(effects.index(step)) as world:
                with self.assertRaises(PowerLoss):
                    world.reprotect()
                status = REAL_STATUS(pool=POOL, state_dir="/mock", loop_only=True)
                self.assertEqual((status["state"], status["pending_reprotect"]["zone_idx"]), (expected, step[1]))
                self.assertEqual(status["missing_zones"], 1 if step[0] == "stop" else 0)
        with World() as world:
            world.arrays[2] = None
            world.saved[rezone.KEY] = {"zone_idx": 2, "phase": "evacuate"}
            self.assertEqual(REAL_STATUS(pool=POOL, state_dir="/mock", loop_only=True)["state"], "CRITICAL")
            world.saved[rezone.KEY] = {"zone_idx": 1, "phase": "clear"}
            self.assertEqual(REAL_STATUS(pool=POOL, state_dir="/mock", loop_only=True)["state"], "CRITICAL")

    def test_status_does_not_call_an_unregistered_recovery_array_that_failed_to_assemble_critical(self):
        def state_after(damage, mounted=True):
            with World(clean_run().index(("save", 0, "add"))) as world:
                with self.assertRaises(PowerLoss):
                    world.reprotect()
                world.arrays[0] = None
                damage(world)
                with patch.object(ops, "_is_mounted", return_value=mounted):
                    return REAL_STATUS(pool=POOL, state_dir="/mock", loop_only=True)["state"]
        self.assertEqual(state_after(lambda w: None), "RECOVERING")
        # One more device than the other zones account for: the recovery array may be registered and gone.
        self.assertEqual(state_after(lambda w: setattr(w, "missing_device", True)), "CRITICAL")
        self.assertEqual(state_after(lambda w: None, mounted=False), "CRITICAL")
        with patch.object(rezone, "_device_total", side_effect=TranscendSysError("cannot count")):
            self.assertFalse(rezone.holds_no_data({rezone.KEY: {"phase": "add", "remaining": {}}, "mountpoint": "/mock"}, True))
        self.assertFalse(rezone.holds_no_data({}, True))
        evacuating = {rezone.KEY: {"phase": "evacuate", "remaining": {}}, "mountpoint": "/mock"}
        with patch.object(rezone, "_device_total", return_value=0):
            # A removal that ended before its phase was saved: the filesystem consists of the other zones only.
            self.assertTrue(rezone.holds_no_data(evacuating, True))
            self.assertFalse(rezone.holds_no_data(evacuating, False))
        with patch.object(rezone, "_device_total", return_value=1):
            self.assertFalse(rezone.holds_no_data(evacuating, True))

    def test_status_counts_a_zone_whose_name_an_inactive_array_holds_as_missing(self):
        state = make_state("sdr")
        self.enterContext(patch.object(storage, "MD_SYSFS", pathlib.Path("/dev/null")))
        healthy = {"present": True, "real_dev": md(0), "level": "raid5", "raid_disks": 4, "degraded": 0, "sync_action": "idle"}
        def read(path):
            if path == md(1):
                raise TranscendSysError(f"MD state for {path} is incomplete or changed during inspection; retry")
            return dict(healthy, real_dev=path)
        # Every name leads to its own array, as a link does; the holder of z1's name is inactive.
        holder = patch.object(alias, "_rebuild_name_holder", side_effect=lambda path: (path, None))
        with holder, patch.object(rezone, "_array_state", side_effect=lambda dev: "inactive" if dev == md(1) else "clean"), \
             patch.object(ops, "read_md_state", side_effect=read):
            views, degraded, missing = ops._collect_zone_views(state["zones"])
        self.assertEqual((degraded, missing), (0, 1))
        self.assertEqual([v["sync_action"] for v in views], ["idle", "missing", "idle"])
        # Known to mdadm's map only, with no link: the same.
        holder = patch.object(alias, "_rebuild_name_holder", side_effect=lambda path: ("/dev/md127" if path == md(1) else path, None))
        with holder, patch.object(rezone, "_array_state", side_effect=lambda dev: "inactive" if dev == "/dev/md127" else "clean"), \
             patch.object(ops, "read_md_state", side_effect=read):
            self.assertEqual(ops._collect_zone_views(state["zones"])[1:], (0, 1))
        with patch.object(alias, "_rebuild_name_holder", side_effect=lambda path: (path, None)), \
             patch.object(rezone, "_array_state", side_effect=TranscendSysError("cannot inspect")), \
             patch.object(ops, "read_md_state", side_effect=read):
            with self.assertRaisesRegex(TranscendSysError, "incomplete or changed"):
                ops._collect_zone_views(state["zones"])

    def test_unknown_filesystem_device_beside_a_parked_zone_name_is_explained(self):
        state = make_state("sdr")
        zone, journal = state["zones"][1], {"zone_idx": 1}
        refusal = TranscendSysError("unidentified Btrfs device during removal: ['/dev/md123']")
        with patch.object(resume, "_membership", side_effect=refusal), \
             patch.object(alias, "_rebuild_name_holder", return_value=("/dev/md127", "uuid-of-old-metadata")):
            # The holder is known to mdadm's map only; no /dev/md link points at it (the stale-add device log).
            with patch.object(rezone, "_array_state", side_effect=lambda dev: "inactive" if dev == "/dev/md127" else "clean"):
                with self.assertRaisesRegex(TranscendSysError, r"unidentified Btrfs device during removal.*an inactive array holds the "
                                                               r"name /dev/md/trtestrestart_z1 .*\. Run assemble: it stops an old array and "
                                                               r"gives its name to the zone's own; .* and run assemble$"):
                    rezone._registered(state, zone, journal)
            with patch.object(rezone, "_array_state", return_value="clean"):
                with self.assertRaisesRegex(TranscendSysError, r"^unidentified Btrfs device during removal: \['/dev/md123'\]$"):
                    rezone._registered(state, zone, journal)
        with patch.object(resume, "_membership", side_effect=refusal), \
             patch.object(alias, "_rebuild_name_holder", side_effect=TranscendSysError("ambiguous mdadm rebuild-name reservation")):
            with self.assertRaisesRegex(TranscendSysError, r"^unidentified Btrfs device during removal: \['/dev/md123'\]$"):
                rezone._registered(state, zone, journal)

    def test_verified_array_is_not_read_through_a_name_that_an_inactive_array_holds(self):
        state = make_state("sdr")
        zone, journal = state["zones"][1], {"zone_idx": 1, "recovery_uuid": "new-1", "recovery_member_ids": ["d0", "d1"]}
        # The holder of the name is known to mdadm's map only, as after a boot made of old metadata.
        with patch.object(alias, "_rebuild_name_holder", return_value=("/dev/md127", "uuid-of-old-metadata")), \
             patch.object(rezone, "partlabel_path", return_value=None), \
             patch.object(rezone, "_array_state", side_effect=lambda dev: "inactive" if dev == "/dev/md127" else "clean"), \
             patch.object(rezone, "read_md_state", side_effect=AssertionError("read through a parked name")):
            self.assertFalse(rezone._ready(state, zone, journal, lambda *a, **k: set()))

    def test_verified_array_is_woken_and_waited_for_only_if_it_is_the_journals(self):
        state = make_state("sdr")
        zone, journal = state["zones"][1], {"zone_idx": 1, "recovery_uuid": "new-1", "recovery_member_ids": ["d0", "d1"]}
        target = {"members": [{"drive_id": d, "part_path": slice_path(int(d[1:]), 1)} for d in ("d0", "d1")],
                  "raid_level": "raid1", "raid_devices": 2}
        live = {"present": True, "real_dev": "/dev/md127", "level": "raid1", "raid_disks": 2, "degraded": 0, "sync_action": "idle"}
        active = lambda *a, **k: {os.path.realpath(m["part_path"]) for m in target["members"]}
        for uuid, waits, ready in (("new-1", 1, True), ("someone-else", 0, False)):
            with self.subTest(uuid=uuid), patch.object(rezone, "_checkpoint", return_value=target), \
                 patch.object(rezone, "_outdated", return_value=False), patch.object(rezone, "_parked", return_value=False), \
                 patch.object(rezone, "read_md_state", return_value=live), patch.object(resume, "array_uuid", return_value=uuid), \
                 patch.object(rezone, "wait_md_idle") as wait:
                # sync_action says idle here: an array that a boot left read-only does, whatever md owes it.
                self.assertEqual(rezone._ready(state, zone, journal, active), ready)
                self.assertEqual([call.args for call in wait.call_args_list], [("/dev/md127",)] * waits)

    def test_array_that_cannot_be_read_blames_nobody(self):
        target = {"members": [{"drive_id": "d0", "part_path": slice_path(0, 1)}]}
        with patch.object(rezone, "read_md_state", side_effect=TranscendSysError("MD state is incomplete; retry")), \
             patch.object(rezone, "_exclude", side_effect=AssertionError("blamed without a reading")):
            self.assertIsNone(rezone._blame({"zone_idx": 1, "md_path": md(1)}, {"recovery_uuid": "new-1"}, target, lambda: None))

    def test_mdadm_answer_says_whether_a_clear_was_refused_or_failed(self):
        # Measured with mdadm v4.4 (busy-signed): a held slice, and one made read-only with blockdev --setro.
        held = ("command failed (rc=2): mdadm --zero-superblock /dev/loop3p5\n"
                "stderr: mdadm: Couldn't open /dev/loop3p5 for write - not zeroing")
        protected = "command failed (rc=1): mdadm --zero-superblock /dev/loop1p5\nstderr: mdadm: Could not zero superblock on /dev/loop1p5"
        slow = "timed out after 120s: mdadm --zero-superblock /dev/loop1p5; inspect live storage state before retrying"
        other = "command failed (rc=1): mdadm --zero-superblock /dev/loop1p5\nstderr: mdadm: Unrecognised md component device"
        self.assertEqual([rezone._zero_failure(m) for m in (held, protected, slow, other)],
                         [("busy", "open"), ("unwritable", "zero"), ("busy", "zero"), ("unreadable", "zero")])

    def boot(self, phase, signs, **extra):
        state = make_state("sdr")
        zone = state["zones"][2]
        journal = {"zone_idx": 2, "uuid": "old-2", "phase": phase, "fsid": FSID, "remaining": {"0": 1, "1": 2},
                   "parts": {"d1": "gpt-loop1p3", "d3": "gpt-loop3p3"}, "roster": ["d1", "d3"], **extra}
        state[rezone.KEY] = journal
        if phase != "evacuate":
            zone["members"] = [m for m in zone["members"] if m["drive_id"] != "d2"]
        seen = {}
        def assemble(pool, target, owned, active, loop_only, start=None):
            seen.update(target=target, owned=owned)
            return "/dev/md127"
        def sign(path):
            if signs[path] == "unreadable":
                raise TranscendSysError("wipefs failed")
            return signs[path]
        blkid = MagicMock(returncode=0, stdout=f"TYPE=btrfs\nLABEL={POOL}\nUUID={FSID}\n")
        def label(name, _own=None):
            drive, part = name[len(POOL) + 1:].split("_p")
            return f"/dev/loop{drive[1:]}p{part}"
        with patch.object(rezone, "assemble_owned_zone", side_effect=assemble), patch.object(resume, "_member_md", side_effect=sign), \
             patch.object(os.path, "exists", return_value=True), patch.object(rezone, "run_cmd", return_value=blkid) as probe, \
             patch.object(rezone, "partlabel_path", side_effect=label), \
             patch.object(resume, "array_uuid", return_value=extra.get("live", "old-2")):
            parts = [m["part_path"] for m in state["zones"][2]["members"]]
            return rezone.boot_device(state, zone, parts, None, True), seen, probe

    def test_boot_offers_the_original_before_the_proof_and_the_recovery_array_only_in_phase_add(self):
        old = {slice_path(1, 2): "old-2", slice_path(2, 2): "unreadable", slice_path(3, 2): "old-2"}
        device, seen, _ = self.boot("evacuate", old)
        self.assertEqual((device, seen["owned"]), ("/dev/md127", [slice_path(1, 2), slice_path(3, 2)]))
        self.assertEqual(len(seen["target"]["members"]), 3)
        new = {slice_path(1, 2): "new-2", slice_path(3, 2): "new-2"}
        checkpoint = {"recovery_uuid": "new-2", "recovery_member_ids": ["d1", "d3"]}
        device, seen, probe = self.boot("clear", new, **checkpoint)
        self.assertEqual((device, seen), (None, {}))
        probe.assert_not_called()
        device, seen, _ = self.boot("add", new, live="new-2", **checkpoint)
        self.assertEqual((device, seen["owned"], seen["target"]["raid_level"]), ("/dev/md127", list(new), "raid1"))
        with self.assertRaisesRegex(TranscendSysError, "wrong md UUID on pending boot device"):
            self.boot("add", new, live="old-2", **checkpoint)
        with self.assertRaisesRegex(TranscendSysError, "lacks its recovery checkpoint"):
            self.boot("add", new)
        with self.assertRaisesRegex(TranscendSysError, "unknown pending reprotect phase"):
            self.boot("rebuild", new)

    def test_boot_never_offers_a_blank_or_foreign_array_for_mounting(self):
        state = {"pool": POOL}
        journal = {"fsid": FSID}
        for reply, expected in ((MagicMock(returncode=2, stdout=""), False),
                                (MagicMock(returncode=0, stdout=f"TYPE=btrfs\nLABEL={POOL}\nUUID={FSID}\n"), True)):
            with patch.object(rezone, "run_cmd", return_value=reply):
                self.assertIs(rezone._pool_filesystem(state, journal, "/dev/md127"), expected)
        # Bytes that only look like something else are no data of the pool and no reason to stop the boot.
        for reply in (MagicMock(returncode=0, stdout=f"TYPE=ext4\nLABEL={POOL}\n"),
                      MagicMock(returncode=0, stdout=f"TYPE=ext4\nLABEL={POOL}\nUUID={FSID}\n"),
                      MagicMock(returncode=0, stdout=f"TYPE=btrfs\nLABEL={POOL}\nUUID=other\n"),
                      MagicMock(returncode=0, stdout=f"TYPE=btrfs\nLABEL=elsewhere\nUUID={FSID}\n"),
                      MagicMock(returncode=8, stdout=f"TYPE=btrfs\nLABEL={POOL}\nUUID={FSID}\n")):
            with self.subTest(reply=reply.stdout), patch.object(rezone, "run_cmd", return_value=reply):
                self.assertIs(rezone._pool_filesystem(state, journal, "/dev/md127"), False)

    def test_device_count_reads_the_filesystems_own_total(self):
        # Measured with one of two devices missing (btrfs-progs v6.14, Linux 7.0.2-6-pve): the
        # missing device is counted, and it is listed without a path.
        shown = ("Label: 'trtest_showprobe'  uuid: 41c5e89c-85ad-476f-9b38-56e25218b1bf\n"
                 "\tTotal devices 2 FS bytes used 144.00KiB\n"
                 "\tdevid    1 size 300.00MiB used 104.00MiB path /dev/loop0\n"
                 "\tdevid    2 size 0 used 0 path  MISSING\n")
        with patch.object(rezone, "run_cmd", return_value=MagicMock(returncode=0, stdout=shown)) as show:
            self.assertEqual(rezone._device_total("/mnt"), 2)
        show.assert_called_once_with(["btrfs", "filesystem", "show", "/mnt"])
        # Not measured, for want of such a kernel: without the per-device report the listing is expected to leave
        # the missing device out and to say so in a last line. The total is read from the same line.
        older = ("Label: 'trtest'  uuid: 3d0c1a52-3bd9-4a7c-bb53-000000000001\n"
                 "\tTotal devices 3 FS bytes used 1.50GiB\n"
                 "\tdevid    1 size 255.00MiB used 88.00MiB path /dev/md127\n"
                 "\tdevid    2 size 255.00MiB used 88.00MiB path /dev/md126\n"
                 "\t*** Some devices missing\n")
        with patch.object(rezone, "run_cmd", return_value=MagicMock(returncode=0, stdout=older)):
            self.assertEqual(rezone._device_total("/mnt"), 3)
        for output in ("", shown + shown):
            with self.subTest(output=len(output)), patch.object(rezone, "run_cmd", return_value=MagicMock(stdout=output)):
                with self.assertRaisesRegex(TranscendSysError, "cannot count the devices"):
                    rezone._device_total("/mnt")

    def test_leftover_is_only_what_the_pool_made_and_no_zone_lists(self):
        state = make_state("sdr")
        state["zones"][2]["members"] = [m for m in state["zones"][2]["members"] if m["drive_id"] != "d2"]
        label = lambda name, _own=None: "/dev/loop" + name[len(POOL) + 2:].replace("_p", "p")
        zone = state["zones"][2]
        for slaves, expected in (({"loop2p3"}, True), ({"loop2p3", "loop1p3"}, False), ({"sdz3"}, False), (set(), False)):
            with self.subTest(slaves=slaves), patch.object(rezone, "_slaves", return_value=slaves), \
                 patch.object(rezone, "partlabel_path", side_effect=label):
                self.assertIs(rezone._pool_leftover(state, zone, {}, "/dev/md127"), expected)
        with patch.object(rezone, "_slaves", return_value={"loop2p3"}), patch.object(rezone, "partlabel_path", return_value=None):
            self.assertIs(rezone._pool_leftover(state, zone, {}, "/dev/md127"), False)
        # A slice that this journal left out of this zone is no longer something the zone uses; the same
        # drive's slice in another zone still is.
        with patch.object(rezone, "partlabel_path", side_effect=label):
            for slaves, expected in (({"loop1p3"}, True), ({"loop1p3", "loop2p3"}, True), ({"loop1p2"}, False), ({"loop3p3"}, False)):
                with self.subTest(left_out=slaves), patch.object(rezone, "_slaves", return_value=slaves):
                    self.assertIs(rezone._pool_leftover(state, zone, {"excluded": {"d1": "dropped"}}, "/dev/md127"), expected)


class JournalConsumerTests(unittest.TestCase):
    def state(self, phase="evacuate", **extra):
        state = make_state("sdr")
        journal = {"zone_idx": 2, "uuid": "old-2", "phase": phase, "fsid": FSID, "remaining": {"0": 1, "1": 2},
                   "parts": {"d1": "gpt-loop1p3", "d3": "gpt-loop3p3"}, "roster": ["d1", "d3"], **extra}
        state[rezone.KEY] = journal
        if phase != "evacuate":
            zone = state["zones"][2]
            zone["members"] = [m for m in zone["members"] if m["drive_id"] != "d2"]
        return state, state["zones"][2], journal

    def test_owner_lookup_and_roster_match_cover_every_phase(self):
        for phase in rezone.PHASES:
            with self.subTest(phase=phase):
                state, zone, journal = self.state(phase)
                self.assertIs(alias._owner_journal(state, zone), journal)
                self.assertEqual(alias._owner_journal(state, state["zones"][0]), {})
                self.assertTrue(alias._journal_matches_state(state, zone, journal))
                self.assertEqual(retired.zone_journals(state), [journal])
                short = dict(journal, roster=["d1"])
                self.assertFalse(alias._journal_matches_state(dict(state, pending_reprotect=short), zone, short))
                stranger = dict(journal, roster=["d1", "d3", "d9"], parts=dict(journal["parts"], d9="gpt-loop9p3"))
                self.assertFalse(alias._journal_matches_state(dict(state, pending_reprotect=stranger), zone, stranger))
                self.assertFalse(alias._journal_matches_state(dict(state, pending_remove={"drive_id": "d0"}), zone, journal))

    def test_roster_proof_accepts_the_evacuated_reprotect_zone_and_rejects_a_missing_device(self):
        # Whether the kernel has every listed device, and no other, is verify_btrfs_kernel_roster's to prove
        # (test_btrfs_missing_devices); here, that its refusal and the journal's own roster both decide.
        state, zone, journal = self.state("evacuate")
        with ExitStack() as stack:
            put = lambda module, name, **kw: stack.enter_context(patch.object(module, name, **kw))
            kernel = put(storage, "verify_btrfs_kernel_roster")
            put(resume, "_mounted_fsid", return_value=FSID)
            put(resume, "_verify_recovery_fs_idle")
            listed = put(resume, "btrfs_device_list", return_value=[(1, md(0)), (2, md(1))])
            put(resume, "array_uuid", side_effect=lambda operation, device: "uuid-of-" + device)
            self.assertEqual(sorted(retired._mounted_members(state, {})), [1, 2])
            kernel.assert_called_once_with(state["mountpoint"], FSID, [(1, md(0)), (2, md(1))])
            kernel.side_effect = TranscendSysError("a registered device is missing")
            self.assertIsNone(retired._mounted_members(state, {}))
            kernel.side_effect = None
            listed.return_value = [(1, md(0))]
            self.assertIsNone(retired._mounted_members(state, {}))
            listed.return_value = [(1, md(0)), (2, md(1))]
            self.assertIsNone(retired._mounted_members(dict(state, pending_remove=dict(journal)), {}))

    def test_retired_slice_cleanup_waits_for_the_journal(self):
        state, _, _ = self.state("clear")
        state["drives"][0]["partitions"][0]["quarantine_cleanup"] = {"md_uuid": "x"}
        with patch.object(retired, "_mounted_members", side_effect=AssertionError("cleanup ran beside an open journal")):
            retired.replay_retired(state)
        del state[rezone.KEY]
        with patch.object(retired, "_mounted_members", return_value=None) as roster:
            retired.replay_retired(state)
        roster.assert_called_once()

    def test_assemble_hands_the_journaled_zone_to_the_journal(self):
        state, zone, journal = self.state("clear")
        devices = {0: "/dev/md125", 1: "/dev/md126"}
        with ExitStack() as stack:
            put = lambda module, name, **kw: stack.enter_context(patch.object(module, name, **kw))
            put(ops, "pool_lock", return_value=nullcontext())
            put(ops, "load_state", return_value=state)
            for name in ("run_cmd", "refresh_device_paths", "save_state"):
                put(ops, name)
            put(ops, "_resolve_zone_parts", return_value=[])
            put(ops, "_locate_rebuilt_alias", return_value=None)
            put(ops.reclaim, "replay_quarantine")
            put(ops, "assemble_owned_zone", side_effect=lambda pool, target, *rest, **_: devices[target["zone_idx"]])
            boot = put(rezone, "boot_device", return_value=None)
            mount = put(ops, "_scan_and_mount_pool", return_value=FSID)
            put(ops.rebuild_alias, "restore", return_value=[])
            put(ops.retired, "replay_retired")
            put(ops, "cmd_status", return_value={})
            ops.cmd_assemble(pool=POOL, mountpoint="/mock", state_dir="/mock", loop_only=True)
            self.assertIs(boot.call_args.args[1], zone)
            self.assertEqual(mount.call_args.args[2], ["/dev/md125", "/dev/md126"])
            # In phase add the journal offers the registered recovery array, and the mount gets it.
            boot.return_value = "/dev/md127"
            ops.cmd_assemble(pool=POOL, mountpoint="/mock", state_dir="/mock", loop_only=True)
            self.assertEqual(mount.call_args.args[2], ["/dev/md125", "/dev/md126", "/dev/md127"])

    def test_monitor_resumes_a_journaled_zone_that_is_the_only_missing_one(self):
        base = {"pool": POOL, "mounted": True, "pending_remove": None, "pending_reclaim": None, "degraded_zones": 0}
        zones = [{"zone_idx": 1, "sync_action": "idle"}, {"zone_idx": 2, "sync_action": "missing"}]
        before = dict(base, missing_zones=1, zones=zones, pending_reprotect={"zone_idx": 2})
        after = dict(base, missing_zones=0, zones=zones, pending_reprotect=None)
        with patch.object(ops, "cmd_status", return_value=before), patch.object(ops, "cmd_reprotect", return_value=after) as repair:
            self.assertEqual(ops.cmd_monitor(pool=POOL, state_dir="/mock", loop_only=True)["action"], "auto_reprotected")
        repair.assert_called_once()
        other = dict(before, pending_reprotect={"zone_idx": 1})
        with patch.object(ops, "cmd_status", return_value=other), patch.object(ops, "cmd_reprotect") as repair:
            result = ops.cmd_monitor(pool=POOL, state_dir="/mock", loop_only=True)
        repair.assert_not_called()
        self.assertEqual((result["action"], result["critical_missing_zones"]), ("alert_only", 1))
        idle = dict(base, missing_zones=0, zones=zones[:1], pending_reprotect={"zone_idx": 1})
        with patch.object(ops, "cmd_status", return_value=idle), \
             patch.object(ops, "cmd_reprotect", side_effect=TranscendSysError("operation in progress")):
            result = ops.cmd_monitor(pool=POOL, state_dir="/mock", loop_only=True)
        self.assertEqual((result["action"], result["auto_reprotect_error"]), ("alert_only", "operation in progress"))
        # An open journal on a pool that is not mounted is an alert, although no zone is degraded or missing.
        unmounted = dict(idle, mounted=False)
        with patch.object(ops, "cmd_status", return_value=unmounted), patch.object(ops, "cmd_reprotect") as repair:
            result = ops.cmd_monitor(pool=POOL, state_dir="/mock", loop_only=True)
        repair.assert_not_called()
        self.assertEqual((result["action"], result["auto_reprotect_error"]),
                         ("alert_only", "The degraded pool must be mounted for reprotection"))

    def test_passing_absence_is_not_made_durable_by_any_save_of_a_run_whose_zones_are_refused(self):
        def prepare(state, zone, surviving_ids, active, save):
            save()  # a step of the same run that saves on its own, as the released-slice recovery does
            return False
        planned = {"drive_id": "d2", "part_num": None, "part_path": None, "start_byte": 220 * MIB, "span_bytes": 8 * MIB}
        with World() as world, patch.object(ops.reclaim, "prepare", side_effect=prepare):
            world.saved["unprotected_tails"].append(dict(planned))
            world.no_space = {2, 1, 0}
            with self.assertRaisesRegex(TranscendSysError, "No space left on device"):
                world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            # d2 was only found absent. Its zones still list it, so neither its status nor its planned tail changes.
            self.assertEqual(status_of(world, "d2"), "online")
            self.assertIn(planned, world.saved["unprotected_tails"])
            self.assertGreaterEqual(len([e for e in world.effects if e[0] == "save"]), 5)

    def test_journal_saver_makes_a_derived_status_durable_only_when_no_zone_lists_the_drive(self):
        state = make_state("sdr")
        writes = []
        saver = rezone.journal_saver(state, lambda: writes.append(({d["drive_id"]: d.get("status") for d in state["drives"]},
                                                                  [t["drive_id"] for t in state["unprotected_tails"]])))
        state["unprotected_tails"].append({"drive_id": "d1", "part_num": 9, "start_byte": 0, "span_bytes": 1})
        def derive(target):
            target["drives"][2]["status"] = "removed"
            target["drives"][0]["status"] = "failed"
            return "result"
        self.assertEqual(saver.observe(derive), "result")
        state["drives"][3]["status"] = "replaced"  # set on purpose by a step, not derived
        saver.plain()
        self.assertEqual(writes[-1][0], {"d0": "online", "d1": "online", "d2": "online", "d3": "replaced"})
        saver()
        self.assertEqual(writes[-1][0], {"d0": "online", "d1": "online", "d2": "online", "d3": "replaced"})
        self.assertEqual(state["drives"][2]["status"], "removed")
        # d0 leaves its last zone: now its derived status is a fact, for plain saves and journal saves alike.
        for zone in state["zones"]:
            zone["members"] = [m for m in zone["members"] if m["drive_id"] != "d0"]
        saver.plain()
        saver()
        self.assertEqual(writes[-1][0], {"d0": "failed", "d1": "online", "d2": "online", "d3": "replaced"})
        saver.settle({"d2": "removed"})
        saver()
        self.assertEqual(writes[-1][0]["d2"], "removed")
        self.assertEqual(writes[-1][1], ["d1"])

    def test_journal_saver_says_when_a_lost_drive_has_left_the_pool_and_that_is_not_saved(self):
        """The last save of a command is only for that. A drive that a zone still lists can be attached again."""
        state = {"zones": [{"members": [{"drive_id": "d0", "part_num": 1}]}], "drives": [{"drive_id": did, "status": "online"} for did in ("d0", "d1")], "unprotected_tails": []}
        saver = rezone.journal_saver(state, lambda: None)
        lost = lambda did: saver.observe(lambda view: next(d for d in view["drives"] if d["drive_id"] == did).update(status="removed"))
        said = [saver.gone()]
        for did in ("d0", "d1"):
            lost(did)
            said.append(saver.gone())
        saver.plain()
        self.assertEqual([*said, saver.gone()], [False, False, True, False])

    def test_journal_saver_keeps_each_tail_of_a_passing_absence_once_and_none_that_a_step_took(self):
        state = make_state("sdr")
        mine = {"drive_id": "d1", "part_num": 9, "start_byte": 0, "span_bytes": 1}
        taken = {"drive_id": "d1", "part_num": 3, "start_byte": 2, "span_bytes": 1}
        gone = {"drive_id": "d2", "part_num": 8, "start_byte": 4, "span_bytes": 1}
        state["unprotected_tails"] = [dict(mine), dict(taken), dict(gone)]
        writes = []
        saver = rezone.journal_saver(state, lambda: writes.append([dict(t) for t in state["unprotected_tails"]]))
        def derive(target):
            target["drives"][1]["status"] = target["drives"][2]["status"] = "removed"
            target["unprotected_tails"] = []
        saver.observe(derive)
        saver()
        # d1 part 3 is a zone member: a step of this run took that tail on purpose, and it stays taken.
        self.assertEqual(writes[-1], [mine, gone])
        saver()
        self.assertEqual(writes[-1], [mine, gone])
        saver.settle({"d2": "removed"})
        saver()
        self.assertEqual(writes[-1], [mine])
        state["unprotected_tails"] = [dict(mine)]
        saver.plain()
        saver()
        self.assertEqual(writes[-1], [mine])
        # A tail that a step of this run saved on purpose belongs to the baseline from then on.
        fresh = {"drive_id": "d3", "part_num": 7, "start_byte": 6, "span_bytes": 1}
        state["unprotected_tails"].append(dict(fresh))
        saver.plain()
        def lose_d3(target):
            target["drives"][3]["status"] = "removed"
            target["unprotected_tails"] = [t for t in target["unprotected_tails"] if t["drive_id"] != "d3"]
        saver.observe(lose_d3)
        saver()
        self.assertEqual(writes[-1], [mine, fresh])

    def test_statuses_saved_by_the_removal_step_survive_the_journal_saves_of_the_same_run(self):
        def reconcile(state, present, active, save):
            next(d for d in state["drives"] if d["drive_id"] == "d2")["status"] = "removed"
            state.pop("pending_remove")
            save()
        with World(kill_after=1) as world, patch.object(resume, "reconcile_degraded_pending_remove", side_effect=reconcile):
            world.saved["pending_remove"] = {"drive_id": "d2"}
            with self.assertRaises(PowerLoss):
                world.reprotect()
            self.assertEqual(world.effects, [("save", None, None), ("save", 2, "evacuate")])
            self.assertEqual(status_of(world, "d2"), "removed")
            self.assertNotIn("pending_remove", world.saved)


if __name__ == "__main__":
    unittest.main()
