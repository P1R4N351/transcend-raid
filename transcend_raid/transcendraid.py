#!/usr/bin/env python3
"""TranscendRAID CLI — BeyondRAID-style mixed-drive parity pooling on mdadm + btrfs."""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from transcend_math import DEFAULT_MIN_ZONE_BYTES, DEFAULT_REBUILD_MARGIN
from transcend_ops import (
    DEFAULT_STATE_DIR,
    cmd_add,
    cmd_destroy,
    cmd_assemble,
    cmd_init,
    cmd_monitor,
    cmd_plan,
    cmd_relayout,
    cmd_remove,
    cmd_replace,
    cmd_reprotect,
    cmd_scrub,
    cmd_set_redundancy,
    cmd_status,
)
from transcend_late_drives import wait_seconds
from transcend_sys import TranscendSysError, operation_timeout_seconds
from transcend_timers import start_pool_timers, stop_pool_timers
# Only a removal needs these two, in its middle. They are loaded now: by then the package can have been updated, and a part of another version does not fit the rest.
import transcend_partial_clear  # noqa: F401
import transcend_recovery_successor  # noqa: F401

BYTES_PER_GIB = 1024 ** 3
BYTES_PER_MIB = 1024 ** 2

SIZE_UNITS: tuple[tuple[str, int], ...] = (
    ("TIB", 1024 ** 4), ("TB", 1024 ** 4), ("T", 1024 ** 4),
    ("GIB", 1024 ** 3), ("GB", 1024 ** 3), ("G", 1024 ** 3),
    ("MIB", 1024 ** 2), ("MB", 1024 ** 2), ("M", 1024 ** 2),
    ("KIB", 1024), ("KB", 1024), ("K", 1024),
    ("B", 1),
)


def _parse_size_token(token: str) -> int:
    """Parse human capacity token (e.g. 4T, 4TB, 500G, 192MiB) into positive integer bytes."""
    assert isinstance(token, str), "size token must be a string"
    s = token.strip().upper()
    assert s, "size token cannot be empty"
    val = 0
    matched = False
    for suffix, mult in SIZE_UNITS:
        if s.endswith(suffix):
            val = int(float(s[: -len(suffix)]) * mult)
            matched = True
            break
    if not matched:
        val = int(s)
    if val <= 0:
        raise ValueError(f"drive size must be positive (got {token!r})")
    return val


def _fmt_gib(val: int) -> str:
    """Format byte count concisely in GiB or MiB."""
    return f"{val / BYTES_PER_GIB:.2f} GiB" if val >= BYTES_PER_GIB else f"{val / BYTES_PER_MIB:.1f} MiB"


def _print_plan(data: dict[str, Any]) -> None:
    """Render offline TranscendRAID layout comparison."""
    assert "zones" in data, "plan output missing zones"
    print(f"TranscendRAID plan ({data['redundancy'].upper()}, min_drives={data['min_drives']})")
    print(
        f"  Raw: {_fmt_gib(data['raw_bytes'])} | "
        f"Protected Usable: {_fmt_gib(data['protected_usable_bytes'])} | "
        f"Unprotected Tail: {_fmt_gib(data['unprotected_tail_bytes'])}"
    )
    print(
        f"  Comparison: plain-mdadm={_fmt_gib(data['plain_md_usable_bytes'])} | "
        f"btrfs-raid1={_fmt_gib(data['btrfs_raid1_usable_bytes'])} | "
        f"TranscendRAID={_fmt_gib(data['protected_usable_bytes'])}"
    )
    for z in data["zones"]:
        print(
            f"  z{z['zone_idx']:02d}: {z['raid_level']}x{z['raid_devices']} "
            f"span={_fmt_gib(z['span_bytes'])} usable={_fmt_gib(z['usable_bytes'])} "
            f"members={','.join(z['member_ids'])}"
        )


def _print_status(data: dict[str, Any]) -> None:
    """Render live TranscendRAID pool status."""
    assert "drives" in data and "zones" in data, "status output missing drives/zones"
    print(f"TranscendRAID {data['pool']} ({data['mountpoint']}) — {data['state']} ({data['redundancy'].upper()})")
    print(
        f"  Raw: {_fmt_gib(data['raw_bytes'])} | "
        f"Protected Usable: {_fmt_gib(data['protected_usable_bytes'])} | "
        f"Used: {_fmt_gib(data['used_bytes'])} | "
        f"Free(est): {_fmt_gib(data['free_est_bytes'])} | "
        f"Unprotected Tail: {_fmt_gib(data['unprotected_tail_bytes'])}"
    )
    if not data.get("mounted", True):
        print(f"  Not mounted. To start the pool: assemble --pool {data['pool']} --mountpoint {data['mountpoint']}")
    if data.get("removal_status"):
        print(f"  {data['removal_status']}")
    if data.get("replace_status"):
        print(f"  {data['replace_status']}")
    if data.get("add_status"):
        print(f"  {data['add_status']}")
    if data.get("relayout_status"):
        print(f"  {data['relayout_status']}")
    if data.get("conversion_status"):
        print(f"  {data['conversion_status']}")
    if data.get("scrub_due"):
        zones = data["scrub_due"]
        print(f"  run scrub: files in zone{'s' * (len(zones) > 1)} {', '.join(map(str, zones))} can be damaged, because the pool was started after a power failure or "
              "after too many drives had dropped out, or without a drive that can have newer data")
    for d in data["drives"]:
        print(f"  drive {d['drive_id']} {d['path']} size={_fmt_gib(d['size_bytes'])} {d['status']}")
        for note in ("look_alike", "left_out"):
            if d.get(note):
                print(f"    {d[note]}")
    for z in data["zones"]:
        print(
            f"  zone z{z['zone_idx']:02d} {z['md_path']} ({z['real_dev']}) "
            f"{z['raid_level']}x{z['raid_devices']} degraded={z['degraded']} sync={z['sync_action']}"
        )
        for note in ("identity_error", "failure"):
            if z.get(note):
                print(f"    {z[note]}")


def _add_drive_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register drive mutation subcommands (add, remove, replace, set-redundancy)."""
    assert sub is not None, "subparsers required"
    sp_add = sub.add_parser("add", help="Add a mixed-size drive online")
    sp_add.add_argument("--pool", required=True)
    sp_add.add_argument("--device", required=True)
    sp_add.add_argument("--force-wipe", action="store_true")

    sp_rem = sub.add_parser("remove", help="Cleanly evacuate and remove a drive from the pool")
    sp_rem.add_argument("--pool", required=True)
    sp_rem.add_argument("--device", required=True, help="Target drive_id (e.g. d0) or device path")
    sp_rem.add_argument("--margin", type=float, default=DEFAULT_REBUILD_MARGIN)

    sp_rep = sub.add_parser("replace", help="Replace an online or failed drive in-place")
    sp_rep.add_argument("--pool", required=True)
    sp_rep.add_argument("--old", required=True, help="Old drive_id (e.g. d0) or device path")
    sp_rep.add_argument("--new", required=True, help="Replacement device path")
    sp_rep.add_argument("--force-wipe", action="store_true")

    sp_sr = sub.add_parser("set-redundancy", help="Convert pool online between SDR and DDR, or finish or undo a conversion that was interrupted")
    sp_sr.add_argument("--pool", required=True)
    sp_sr.add_argument("--redundancy", choices=["sdr", "ddr"], required=True)
    sp_sr.add_argument("--margin", type=float, default=DEFAULT_REBUILD_MARGIN)


def _print_destroyed(data: dict[str, Any]) -> None:
    """Render the outcome of destroy."""
    assert data.get("destroyed") is True, "destroy output missing its outcome"
    print(f"TranscendRAID {data['pool']} destroyed (was mounted at {data['mountpoint']})")
    print(f"  Released: {', '.join(data['released_drives']) or 'no drive'}")
    if data["skipped_drives"]:
        print(f"  Not attached, partitions kept: {', '.join(data['skipped_drives'])}")


def _print_timers(data: dict[str, Any]) -> None:
    """Say what the command did with the pool's timers; a failure goes to stderr."""
    timers = data.get("timers")
    if not timers:
        return
    if timers["action"] == "failed":
        print(f"warning: {timers['error']}", file=sys.stderr)
    elif timers["action"] == "skipped":
        print(f"  Timers left alone: {timers['reason']}")
    else:
        print(f"  Timers {timers['action']}: {', '.join(timers['units'])}")


def _build_parser() -> argparse.ArgumentParser:
    """Build TranscendRAID CLI argument parser."""
    p = argparse.ArgumentParser(prog="transcendraid", description="BeyondRAID-style Linux mdadm+btrfs pool manager")
    p.add_argument("--state-dir", default=DEFAULT_STATE_DIR, help="Pool metadata state directory")
    p.add_argument("--loop-only", action="store_true", help="Restrict mutations to loopback test pools (trtest*)")
    p.add_argument("--json", action="store_true", help="Emit JSON output")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_plan = sub.add_parser("plan", help="Simulate mixed-drive zone layout")
    sp_plan.add_argument("--redundancy", choices=["sdr", "ddr"], default="sdr")
    sp_plan.add_argument("--sizes", required=True, help="Comma-separated sizes, e.g. 2T,4T,4T,8T")
    sp_plan.add_argument("--min-zone-mib", type=int, default=DEFAULT_MIN_ZONE_BYTES // BYTES_PER_MIB)

    sp_init = sub.add_parser("init", help="Initialize new TranscendRAID pool")
    sp_init.add_argument("--pool", required=True)
    sp_init.add_argument("--mountpoint", required=True)
    sp_init.add_argument("--redundancy", choices=["sdr", "ddr"], default="sdr")
    sp_init.add_argument("--min-zone-mib", type=int, default=DEFAULT_MIN_ZONE_BYTES // BYTES_PER_MIB)
    sp_init.add_argument("--force-wipe", action="store_true")
    sp_init.add_argument("--devices", nargs="+", required=True)

    for name in ("status", "reprotect", "relayout", "assemble", "scrub", "monitor"):
        sp = sub.add_parser(name, help=f"Run {name} on pool")
        sp.add_argument("--pool", required=True)
        if name == "assemble":
            sp.add_argument("--mountpoint", required=True)
            sp.add_argument("--without-missing", action="store_true", help="Do not wait for missing drives, and also start "
                            "zones whose newest data may be on them; what only they have is lost")
        if name in ("reprotect", "relayout"):
            sp.add_argument("--margin", type=float, default=DEFAULT_REBUILD_MARGIN)

    sp_rm_pool = sub.add_parser("destroy", help="Unmount, stop arrays, release verified partitions, and delete pool state")
    sp_rm_pool.add_argument("--pool", required=True)
    sp_rm_pool.add_argument("--yes", action="store_true", help="Confirm permanent removal of the pool")

    _add_drive_subparsers(sub)
    return p


def _dispatch(args: argparse.Namespace) -> dict[str, Any]:
    """Execute requested CLI subcommand."""
    assert getattr(args, "cmd", None), "subcommand missing"
    if args.cmd == "plan":
        sizes = [_parse_size_token(tok) for tok in args.sizes.split(",") if tok.strip()]
        return cmd_plan(sizes, args.redundancy, args.min_zone_mib * BYTES_PER_MIB)
    if args.cmd == "init":
        return cmd_init(
            pool=args.pool, mountpoint=args.mountpoint, devices=args.devices,
            redundancy=args.redundancy, min_zone_bytes=args.min_zone_mib * BYTES_PER_MIB,
            state_dir=args.state_dir, loop_only=args.loop_only, force_wipe=args.force_wipe,
        )
    if args.cmd == "status":
        return cmd_status(pool=args.pool, state_dir=args.state_dir, loop_only=args.loop_only)
    if args.cmd == "reprotect":
        return cmd_reprotect(pool=args.pool, state_dir=args.state_dir, loop_only=args.loop_only, margin=args.margin)
    if args.cmd == "relayout":
        return cmd_relayout(pool=args.pool, state_dir=args.state_dir, loop_only=args.loop_only, margin=args.margin)
    if args.cmd == "add":
        return cmd_add(pool=args.pool, device=args.device, state_dir=args.state_dir, loop_only=args.loop_only, force_wipe=args.force_wipe)
    if args.cmd == "remove":
        return cmd_remove(pool=args.pool, target=args.device, state_dir=args.state_dir, loop_only=args.loop_only, margin=args.margin)
    if args.cmd == "assemble":
        return cmd_assemble(pool=args.pool, mountpoint=args.mountpoint, state_dir=args.state_dir, loop_only=args.loop_only,
                            without_missing=args.without_missing, disk_wait=0 if args.without_missing else wait_seconds())
    if args.cmd == "scrub":
        return cmd_scrub(pool=args.pool, state_dir=args.state_dir, loop_only=args.loop_only)
    if args.cmd == "monitor":
        return cmd_monitor(pool=args.pool, state_dir=args.state_dir, loop_only=args.loop_only)
    if args.cmd == "replace":
        return cmd_replace(pool=args.pool, old_target=args.old, new_device=args.new, state_dir=args.state_dir, loop_only=args.loop_only, force_wipe=args.force_wipe)
    if args.cmd == "set-redundancy":
        return cmd_set_redundancy(pool=args.pool, target_redundancy=args.redundancy, state_dir=args.state_dir, loop_only=args.loop_only, margin=args.margin)
    if args.cmd == "destroy":
        return cmd_destroy(pool=args.pool, state_dir=args.state_dir, loop_only=args.loop_only, confirm=args.yes)
    raise TranscendSysError(f"unknown command: {args.cmd}")


def _manage_timers(args: argparse.Namespace, res: dict[str, Any]) -> None:
    """Start the pool's timers after init or assemble, and stop them after destroy."""
    if args.cmd in ("init", "assemble"):
        res["timers"] = start_pool_timers(args.pool, args.state_dir, args.loop_only)
    elif args.cmd == "destroy":
        res["timers"] = stop_pool_timers(args.pool, args.state_dir, args.loop_only)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        operation_timeout_seconds()
        res = _dispatch(args)
        _manage_timers(args, res)
    except (TranscendSysError, AssertionError, ValueError) as exc:
        print(f"transcendraid error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    elif args.cmd == "plan":
        _print_plan(res)
    elif args.cmd == "destroy":
        _print_destroyed(res)
    else:
        _print_status(res)
        for warning in [*res.get("power_cut_warnings", []), *res.get("alias_warnings", []), *filter(None, [res.get("record_error")])]:
            print(warning, file=sys.stderr)
    if not args.json:
        _print_timers(res)
    if args.cmd == "monitor" and res["action"] == "alert_only":
        if not args.json and res.get("auto_reprotect_error"):
            print(res["auto_reprotect_error"], file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
