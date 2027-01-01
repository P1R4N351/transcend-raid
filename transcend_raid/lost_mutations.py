"""Fault arms for test_drive_lost_meanwhile.py: another drive is lost while a replace or an add is unfinished. The last value says that the arm has to be noticed."""

OPS, EXT, JOURNAL = "transcend_ops.py", "transcend_ops_ext.py", "transcend_replace_journal.py"
AWAY = """    away = {d["drive_id"] for d in state["drives"] if d.get("status", "online") != "online" or not present(d["path"])}\n"""
USED = """            used |= {m["drive_id"] for m in zone["members"] if os.path.realpath(m["part_path"]) in active}\n"""
BUILT = """    if widen.get("path") == "recreate" and (widen["phase"] != "decided" or not read_md_state(real_md)["present"]):\n"""
GROWN = """    if widen.get("path") == "grow" and read_md_state(real_md)["raid_disks"] == widen["width"]:\n"""
FOUND = "    lost = next((m for m in z[\"members\"] if os.path.realpath(m[\"part_path\"]) not in active), None)\n"
MIRROR = """    if z["raid_level"] == "raid1" and read_md_state(real_md)["level"] != "raid1":\n"""
FILL = """    leave_zone(state, z["zone_idx"], lost, helpers["drive_present"])\n    journal["new_tails"] = []"""
GIVEN = """    state["zones"] = [z for z in state["zones"] if z["zone_idx"] != step["zone_idx"]]\n"""
IN_USE = """    if progress.get("phase") == "wiped" and registered(state["mountpoint"], md_dev_path(state["pool"], step["zone_idx"])):\n        return\n    lost = """
OWN = """    lost = (set(step["member_ids"]) - own) & dropped_out("""
PLAN = """        progress.update(md_uuid=fresh_md_uuid(), tails={did: plan for did, plan in progress["tails"].items() if did not in lost},\n"""
BACK = """                        phase="planned" if progress["phase"] == "planned" else "partitioned")\n"""
OPENED = """        if (step.get("open") or {}).get("phase") == "wiped":\n"""
FILESYSTEM = """        fsid = _create_filesystem(pool, mountpoint, [z["real_dev"] for z in zone_recs])\n"""
FAILS = """        except BaseException:\n            # No saved pool knows these arrays: the next init on these disks would be refused as long as they run.\n"""
STOPS = """            stop_unused_arrays([part["part_path"] for drive in drive_recs for part in drive["partitions"]])\n"""
OUT = """    lost = [m for m in z["members"] if m["drive_id"] in out or _put_out(m["part_path"], real_md)]\n"""
FAULTY = """    return role == "faulty"\n"""
APART = """    apart = taken_apart(state, journal, read_md_state) | {replacing.emptied_zone(state), emptied} if journal else set()\n"""
WHOLE = """    wait_md_idle(device)\n    return "planned" if all(md_member_role(device, part) == "in_sync" for part in planned) else None\n"""
SECOND = """    if md_member_role(real_md, new_part) == "spare":\n        run_cmd(["mdadm", "--manage", real_md, *names])\n"""
GOES = """    if md_member_role(real_md, old_part) == "in_sync":\n        _do_without(state, z, old_part)\n"""
ATTACHED = """        if own in there and needs_member(real_md, part) and _role_afresh(real_md, own) is None:\n            _add_slice(state, real_md, own, check=False)\n            wait_md_idle(real_md)\n"""
AT_THE_LOAD = """        rebuild_alias.free_names(state, [zone["md_path"] for zone in state["zones"] if rebuild_alias._owner_journal(state, zone)])\n"""
AT_WORK = """    at_work = idx in replacing.rebuilt_zones(state, "decided", "wiped") or rebuild_alias._owner_journal(state, zone)\n"""
LAST_STEP = """        return bool(at_work) and _is_mounted(mountpoint) and not _registered(mountpoint, zone["md_path"]) and not nameless(state)\n"""
CANNOT_TELL = "    except TranscendSysError:\n        return False\n"
NEW_ARRAY = """        if "failure" in view and _emptied(state, zone):\n"""
VERIFIED = """    if live["degraded"] or active_members(live["real_dev"], strict=True) != {m["part_path"] for m in target["members"]}:\n"""
SHAPE = """    if (live["level"], live["raid_disks"], live["sync_action"]) != (target["raid_level"], target["raid_devices"], "idle"):\n"""
PLACE = """    if not live["present"] or live["sync_action"] != "idle" or any(m.get("quarantined_slot") for m in z["members"]):\n"""
LACKS = """, strict=True) < {os.path.realpath(m["part_path"]) for m in z["members"]}\n"""
PULLED = """            _tell_md(os.path.realpath(zone["md_path"]))\n"""
RETURNS = """        _tell_md(real_md)\n        wait_md_idle(real_md)\n        if _role_afresh(real_md, part) is None:\n            _add_slice(state, real_md, part, check=False)\n        wait_md_idle(real_md)\n"""
ADDS = """    _clear_former(state, real_md, part)\n    return run_cmd(["mdadm", "--manage", real_md, "--add", part, *names], check=check)\n"""
SPARES = """            if uncertain:\n                _grow_add("""
GROWN_ALREADY = """        if not uncertain or read_md_state(real_md)["raid_disks"] != progress["width"]:\n"""
SLICES = """    if lost or md_member_role(real_md, new_part) in (None, "faulty"):\n"""
LEVEL = """    if progress["phase"] == "decided" or uncertain and progress["phase"] != "grown":\n        _grow_convert("""
WIDENS = """        if new_drive_id in partners and len(partners) >= min_req and room >= 1 and not converting:\n"""
CLEARED = """        if drive["drive_id"] in lost | set(journal["previous_ids"]) and present(drive["path"]):\n"""
GEOMETRY = """    progress.update(level=level, width=width)\n    plan_another_array(state, progress, "evacuated")  # one that was created already is not used
    target.update(members=members, raid_level=level, raid_devices=width)\n    save()\n"""
RECEIPTS = """        progress["transition"]["new_uuid"] = progress["new_uuid"]\n"""
MOVED = """            plan_another_array(state, progress, "decided" if progress["phase"] == "decided" else "evacuated")\n"""
MOVED_OPENING = """        progress.update(new_id=new_id, md_uuid=fresh_md_uuid(), phase="partitioned", **replacing.made_again(state))  # another UUID, as in plan_another_array\n"""
LEFT = """    members = [m for m in target["members"] if m not in lost]\n"""
TAILS = """        if (tail["drive_id"], tail.get("part_num")) in gone:\n"""
FAILED = """        drive["status"] = "failed" if there else "removed"\n"""
SPARE = """    if online and not shared and md_member_role(real_md, new_part) == "spare" and md_member_role(real_md, old_part) == "in_sync":\n"""
NEEDED = """    if old_role == "in_sync":\n        _do_without(state, z, old_part)\n"""
BESIDE = """             if part.get("left_zone") == zone_idx or drive.get("status") == "replaced" or drive["drive_id"] in own and part["part_num"] in nums]\n"""
UNUSED = """    stop_zone_arrays(state, step["zone_idx"], md_dev_path(state["pool"], step["zone_idx"]), [part["part_path"] for _, part in slices])\n"""
SYS = "transcend_sys.py"
RUNNING = "*(running_arrays_holding(parts) if running else ())]"
SHOWS = "            flags = set(fh.readline().strip().split(\",\"))"
FILLED = """    wait_md_idle(real_md)\n    if md_member_role(real_md, part) != "in_sync":\n        _require_enough(real_md)\n"""
FORMER = """    if md_member_role(real_md, part) not in (None, "faulty"):\n        raise TranscendSysError(f"{part} is still in service"""
REFUSED = """    if md_member_role(real_md, new_part) in (None, "faulty"):\n        raise TranscendSysError(f"mdadm could not give"""

NAMELESS = """    if journal and not read_only and _is_mounted(state["mountpoint"]) and (others := nameless(state)):\n"""
NAMES = """    names = [zone["md_path"] for zone in state["zones"]] + [md_dev_path(state["pool"], step["zone_idx"]) for step in steps]\n"""
LABEL = """row.get("partlabel") in (None, "", f"{state['pool']}_{drive['drive_id']}_p{part['part_num']}")\n"""
GUID = "(found == saved or not saved or not is_strange(found, guids_on_record(state)))"
RETIRED = "transcend_retired.py"
STARTED = """    complete = len(paths) == len(devices) and (paths == set(started) or """
LOOK = "require_names(state)\n"
CLEAR = "    require_names(state, [part])\n"
GIVEN_UP = "    for part in parts:\n        _clear_slice(state, part)\n"
UNUSED = """    for drive, part in slices:
        if drive["drive_id"] in lost:
            part["left_zone"] = step["zone_idx"]
        if drive["drive_id"] in lost | set(journal["previous_ids"]) and present(drive["path"]):
            _clear_slice(state, part["part_path"])
"""
# The slices are cleared without a look at their names, and with one look at all of them.
CLEARS = tuple((whose, text, text.replace(f"_clear_slice(state, {part})", f"""run_cmd(["mdadm", "--zero-superblock", "--force", {part}], check=False)"""), all_of_them)
               for whose, text, part, all_of_them in (("of_a_zone_that_is_given_up", GIVEN_UP, "part", "parts"), ("of_an_unused_array", UNUSED, 'part["part_path"]', '[part["part_path"] for _, part in slices]')))
LOOKS = ((EXT, "before_a_zone_is_given_up", "    " + LOOK + "    stop_zone_arrays"),
         (OPS, "before_a_slice_is_added_to_an_array_that_grows", "        " + LOOK + "        if uncertain:\n"),
         (EXT, "before_each_step", "        _give_back(state, new_id, tried)\n        " + LOOK),
         (OPS, "before_a_wider_array_is_made", """    real_md = os.path.realpath(z["md_path"])\n    """ + LOOK + "    state.get(service.KEY"))

ALIAS, REMOVE, REBIND = "transcend_rebuild_alias.py", "transcend_remove_resume.py", "transcend_rebind.py"
UNUSED_ARRAY = "        if _deserted(device) or held and held <= (own if idle else left) and (idle or not waiting):\n"
BY_ASSEMBLE = """                free_names(state, [zone["md_path"]], waiting=True)\n"""

LOST_MUTATIONS = [
    # mdadm keeps a zone's name for an old array that never started, too: that of a drive which was lost or replaced and is attached again.
    ("kept_the_name_is_free_when_the_array_is_made", EXT, "    free_names(state, [md_path])\n", "", True),
    ("kept_and_before_the_zone_is_emptied", ALIAS, "    free_names(state, paths)\n", "", True),
    ("kept_for_remove_as_well", REMOVE, """        free_names(state, [old["md_path"]])\n""", "", True),
    ("kept_by_anything_else_it_is_not_freed", ALIAS, UNUSED_ARRAY, "        if held:\n", True),
    ("kept_by_an_array_that_nobody_can_look_into", ALIAS, UNUSED_ARRAY, UNUSED_ARRAY.replace("held and held", "held"), True),
    ("kept_by_what_is_left_of_the_zone_itself", ALIAS, UNUSED_ARRAY, UNUSED_ARRAY.replace("(own if idle else left)", "left"), True),
    ("kept_by_one_that_runs_with_a_slice_that_is_listed", ALIAS, UNUSED_ARRAY, UNUSED_ARRAY.replace("(own if idle else left)", "own"), True),
    ("kept_by_a_slice_that_a_zone_lists", REBIND, """ if (drive["drive_id"], part["part_num"]) not in listed])""", "])", True),
    ("kept_by_a_slice_of_another_pool", REBIND, """ in labels and not is_strange(row.get("partuuid"), labels[row["partlabel"]][1])}\n""", " in labels}\n", True),
    ("kept_by_nobody_there_is_nothing_to_look_for", ALIAS, "    if not named:\n        return\n    rows = rebind", "    rows = rebind", True),
    ("kept_by_an_array_whose_disks_are_gone", ALIAS, UNUSED_ARRAY, UNUSED_ARRAY.replace("_deserted(device) or ", ""), True),
    ("kept_by_one_that_runs_assemble_leaves_it_alone", ALIAS, UNUSED_ARRAY, UNUSED_ARRAY.replace(" and (idle or not waiting)", ""), True),
    ("kept_by_one_that_waits_assemble_frees_the_name", ALIAS, BY_ASSEMBLE, "", True),
    ("kept_by_one_that_runs_assemble_asks_for_that", ALIAS, BY_ASSEMBLE, BY_ASSEMBLE.replace(", waiting=True", ""), True),
    ("kept_by_one_that_runs_the_command_is_told", ALIAS, "                strange = strange_array(zone)\n", "                strange = None\n", True),
    ("kept_from_an_array_with_another_name", ALIAS, "        if state:\n            free_names(", "        if False:\n            free_names(", True),
    ("kept_or_not_only_what_waits_is_stopped_then", ALIAS, "            free_names(state, [path], waiting=True)\n", "            free_names(state, [path])\n", True),
    ("kept_or_not_the_start_knows_the_pool", "transcend_assemble.py", "take_name(zone, device, uuid, start and start.state)", "take_name(zone, device, uuid)", True),
    ("kept_for_a_repair_as_well", "transcend_zone_rebuild.py", """    rebuild_alias.free_names(state, [zone["md_path"]])\n    for other in sorted(""", "    for other in sorted(", True),
    ("kept_by_an_old_half_whose_disk_is_gone", ALIAS, "        elif _deserted(device, waiting=False):\n", "        elif False:\n", True),
    ("kept_or_not_what_is_in_use_goes_on", ALIAS, "            with suppress(TranscendSysError):  # Btrfs", "            with suppress():  # Btrfs", True),
    ("kept_by_an_old_half_that_runs_also_with_names_on_record", OPS, "{rebuild_alias.strange_array(replacing.with_joining(state, zone)) or error}", "{error}", True),
    ("kept_by_one_before_a_command_looks_at_the_zones", OPS, "    if not read_only:\n        rebuild_alias.stop_deserted(pool)\n", "    if not read_only:\n", True),
    ("kept_or_not_status_changes_nothing", OPS, "    if not read_only:\n        rebuild_alias.stop_deserted(pool)\n", "    if True:\n        rebuild_alias.stop_deserted(pool)\n", True),
    ("kept_by_an_old_half_that_runs_when_a_remove_goes_on", OPS, AT_THE_LOAD, "", True),
    ("kept_by_one_of_a_zone_in_service_the_user_decides", OPS, AT_THE_LOAD, AT_THE_LOAD.replace(" if rebuild_alias._owner_journal(state, zone)", ""), True),
    ("kept_by_one_when_the_pool_starts", "transcend_old_arrays.py", "        stop_deserted(pool)\n", "", True),
    ("kept_by_one_that_runs_without_its_disks", ALIAS, " and (waits(device) or not waiting)\n", "\n", True),
    ("kept_by_one_that_gets_its_first_member", ALIAS, "    return bool(links) and not any(", "    return not any(", True),
    ("kept_by_one_that_still_has_a_member", ALIAS, " and not any(link.exists() for link in links) and", " and", True),
    ("kept_by_a_slice_whose_disk_is_gone", ALIAS, """/ "slaves").glob("*") if entry.exists()}\n""", """/ "slaves").glob("*")}\n""", True),
    ("kept_from_starting_by_a_disk_that_was_unplugged", "transcend_sys.py", """ / "slaves").iterdir() if link.exists())\n        except FileNotFoundError:\n""",
     """ / "slaves").iterdir())\n        except FileNotFoundError:\n""", True),
    ("kept_from_being_wiped_by_a_disk_that_was_unplugged", "transcend_old_arrays.py", """(md / "slaves").iterdir() if link.exists())""", """(md / "slaves").iterdir())""", True),
    ("kept_or_not_an_emptied_zone_has_its_array_built_again", ALIAS, """ in own or zone["zone_idx"] == replacing.emptied_zone(state):\n""", " in own:\n", True),
    ("kept_or_not_it_needs_no_name", ALIAS, "        if idx in bindings and idx != replacing.emptied_zone(state):\n", "        if idx in bindings:\n", True),
    # The name of a zone can lead to an old array, or nowhere, while the zone's own array runs under another name.
    ("named_an_array_that_btrfs_uses_must_have_a_name", OPS, NAMELESS, NAMELESS.replace("if journal", "if False and journal"), True),
    ("named_only_a_pool_that_is_mounted_can_tell", OPS, NAMELESS, NAMELESS.replace("""_is_mounted(state["mountpoint"]) and """, ""), True),
    ("named_only_an_unfinished_command_goes_by_the_names", OPS, NAMELESS, NAMELESS.replace("if journal and not read_only", "if not read_only"), True),
    ("named_a_view_of_the_pool_is_not_refused", OPS, NAMELESS, NAMELESS.replace("not read_only and ", ""), True),
    ("named_a_zone_is_not_taken_for_emptied_then", OPS, LAST_STEP, LAST_STEP.replace(" and not nameless(state)", ""), True),
    ("named_the_zones_that_are_opened_as_well", EXT, NAMES, NAMES.replace(""" + [md_dev_path(state["pool"], step["zone_idx"]) for step in steps]""", ""), True),
    *((f"named_{number}_says_what_to_do", where, text + ". {NAMES_ADVICE}", text, True) for number, (where, text) in enumerate((
        (REMOVE, "changed at zone {idx}"), (REMOVE, "during removal: {additional}"), ("transcend_relayout_run.py", "are not the Btrfs devices this split recorded"),
        ("transcend_relayout_run.py", "during the split of zone {idx}: {extra}")))),
    # A drive is missing at a start, and the disk of another one of the pool has its name.
    ("lost_the_disk_at_its_name_can_be_another_drives", OPS, " or rebind.is_another(state, path, label):\n", ":\n", True),
    ("lost_the_disk_at_its_name_can_be_its_own", "transcend_rebind.py", """    others = _labels(state, state["drives"]).keys() - {label}\n""", """    others = _labels(state, state["drives"]).keys()\n""", True),
    ("lost_other_partitions_of_the_pool_are_there_too", "transcend_rebind.py", """row["path"] == path and row.get("partlabel") in others""", """row.get("partlabel") in others""", True),
    # Names of partitions can change while md and Btrfs work.
    ("named_a_slice_by_its_label", EXT, LABEL, "True\n", True),
    ("named_a_label_that_cannot_be_read_proves_nothing", EXT, LABEL, LABEL.replace("(None, ", "("), True),
    ("named_an_empty_label_proves_nothing", EXT, LABEL, LABEL.replace('(None, "", ', "(None, "), True),
    ("named_one_without_a_label_by_its_partuuid", EXT, GUID, "True", True),
    ("named_one_that_was_saved_without_a_partuuid", EXT, GUID, GUID.replace("not saved or ", ""), True),
    ("named_one_with_the_partuuid_that_was_planned", EXT, GUID, GUID.replace("not is_strange(found, guids_on_record(state))", "not found"), True),
    ("named_a_drive_that_has_left_does_not_count", EXT, """        left = drive.get("status") in ("removed", "replaced")\n""", "        left = False\n", True),
    ("named_unless_its_slice_is_cleared_next", EXT, """ if not left or part["part_path"] in cleared):\n""", " if not left):\n", True),
    ("named_afresh_before_a_slice_is_cleared", EXT, CLEAR, "", True),
    ("named_whatever_has_become_of_the_drive", EXT, CLEAR, "    require_names(state)\n", True),
    *((f"named_afresh_before_the_slices_{whose}_are_cleared", EXT, text, blind, True) for whose, text, blind, _ in CLEARS),
    *((f"named_afresh_before_each_one_{whose}", EXT, text, f"    require_names(state, {slices})\n{blind}", True) for whose, text, blind, slices in CLEARS),
    *((f"named_afresh_{when}", where, text, text.replace(LOOK, "pass\n"), True) for where, when, text in LOOKS),
    ("named_afresh_when_the_old_arrays_are_stopped", OPS, "    require_names(state)  # once more", "    pass  # once more", True),
    ("named_afresh_when_a_new_zone_is_partitioned", EXT, "        require_names(state)  # udev", "        pass  # udev", True),
    # The names that assemble gives back while a step is unfinished.
    ("named_while_a_zone_is_empty", OPS, "_active_md_members, devices))", "_active_md_members))", True),
    ("named_by_the_arrays_that_were_started", RETIRED, STARTED, STARTED.replace("paths == set(started) or ", ""), True),
    ("named_only_when_all_of_them_are_mounted", RETIRED, STARTED, STARTED.replace("paths == set(started)", "paths <= set(started)"), True),
    ("named_only_when_nothing_else_is_mounted", RETIRED, STARTED, STARTED.replace("paths == set(started)", "started and paths >= set(started)"), True),
    ("named_when_each_is_mounted_once", RETIRED, STARTED, STARTED.replace("len(paths) == len(devices) and ", ""), True),
    ("named_when_they_are_looked_at_again", "transcend_returning_alias.py", "_mounted_members(state, actual, mounted)", "_mounted_members(state, actual)", True),
    ("named_with_what_restore_was_told", "transcend_rebuild_alias.py", "_mounted_members(state, actual, started)", "_mounted_members(state, actual)", True),
    ("named_a_zone_that_md_could_not_fill", EXT, "        if md_member_role(real_md, part) != \"in_sync\":\n            print(", "        if False:\n            print(", True),
    # Which drives are lost.
    ("lost_a_drive_that_is_away", EXT, AWAY, AWAY.replace(""" or not present(d["path"])""", ""), True),
    ("lost_a_drive_that_the_pool_does_not_count_any_more", EXT, AWAY, AWAY.replace("""d.get("status", "online") != "online" or """, ""), True),
    ("lost_a_drive_that_md_uses_nowhere", EXT, "    return away | listed - used\n", "    return away\n", True),
    ("lost_not_one_that_has_a_bad_slice", EXT, USED, USED.replace("used |= ", "used &= "), True),
    ("lost_an_array_that_does_not_run_says_nothing", EXT, "        if active:\n            listed |= ", "        if True:\n            listed |= ", True),
    ("lost_nor_does_one_that_was_emptied", EXT, APART, APART.replace("replacing.emptied_zone(state), ", ""), True),
    ("lost_whoever_builds_it_again_knows_that", EXT, APART, APART.replace(", emptied}", "}"), True),
    ("lost_the_zone_that_is_built_again_is_told", OPS, """dropped_out(state, _active_md_members, _drive_present, z["zone_idx"])""", "dropped_out(state, _active_md_members, _drive_present)", True),
    ("lost_nor_does_one_that_is_built_again", EXT, """        active = set() if zone["zone_idx"] in apart else active_members(""", """        active = active_members(""", True),

    # A drive that a zone goes on without.
    ("lost_its_slice_is_in_no_zone", EXT, "            part.update(zone_idx=None, left_zone=zone_idx)\n", "            part.update(left_zone=zone_idx)\n", True),
    ("lost_its_slice_tells_where_it_was", EXT, "            part.update(zone_idx=None, left_zone=zone_idx)\n", "            part.update(zone_idx=None)\n", True),
    ("lost_only_the_slice_of_that_zone", EXT, """        if part["part_num"] == member["part_num"]:\n            part.update(""", """        if True:\n            part.update(""", True),
    ("lost_a_slice_that_md_put_out_is_not_used_again", EXT, """                part["reclaim_failed"] = True  # md""", """                pass  # md""", True),
    ("lost_one_that_is_away_can_be_used_again", EXT, """            if there:\n                part["reclaim_failed"]""", """            if True:\n                part["reclaim_failed"]""", True),
    ("lost_a_drive_in_no_zone_is_no_part_of_the_pool", EXT, FAILED, "        pass\n", True),
    ("lost_one_that_is_there_has_failed", EXT, FAILED, """        drive["status"] = "removed"\n""", True),
    ("lost_one_that_is_away_was_removed", EXT, FAILED, """        drive["status"] = "failed"\n""", True),
    ("lost_one_in_another_zone_stays", EXT, """    if all(m["drive_id"] != drive["drive_id"] for zone in state["zones"] for m in zone["members"]):\n""", "    if True:\n", True),

    # In a zone that is to get a further drive, the new disk takes the place of the lost one.
    ("lost_the_new_disk_takes_its_place", EXT, FOUND, "    lost = None\n", True),
    ("lost_not_in_an_array_that_is_built_again", EXT, BUILT, BUILT.replace("""widen["phase"] != "decided" or """, ""), True),
    ("lost_nor_when_it_is_gone", EXT, BUILT, BUILT.replace(""" or not read_md_state(real_md)["present"]""", ""), True),
    ("lost_nor_when_it_grows", EXT, GROWN, """    if False:\n""", True),
    ("lost_nor_when_the_data_has_left", EXT, """        return lost if registered(state["mountpoint"], real_md) else None\n""", "        return lost\n", True),
    ("lost_btrfs_must_not_be_at_work_on_it", EXT, """        removal._verify_recovery_fs_idle(state, {})\n        return lost if""", """        return lost if""", True),
    ("lost_a_mirror_is_a_mirror_again", EXT, MIRROR, "    if False:\n", True),
    ("lost_only_a_mirror", EXT, MIRROR, """    if read_md_state(real_md)["level"] != "raid1":\n""", True),
    ("lost_not_when_it_still_is_one", EXT, MIRROR, """    if z["raid_level"] == "raid1":\n""", True),
    ("lost_the_zone_has_left_the_drive", EXT, FILL, """    journal["new_tails"] = []""", True),
    ("lost_the_planned_tails_do_not_count", EXT, """    journal["new_tails"] = []  # planned for the end, with what""", """    pass  # planned for the end, with what""", True),
    ("lost_receipts_get_the_new_disk", EXT, """    receipts = recovery_names.begin_replace(state, z, {"drive_id": journal["new_id"], "part_path": new_part, "part_num": step["part_num"]})\n""", "    receipts = None\n", True),

    # A zone that is emptied and built again.
    ("lost_the_new_array_is_built_without_it", OPS, "        again = _leave_out_lost(state, z, target, progress, redundancy, save) or again", "        pass", True),
    ("lost_it_was_put_out_of_this_array_only", OPS, OUT, OUT.replace(""" or _put_out(m["part_path"], real_md)""", ""), True),
    ("lost_a_faulty_slice_was_put_out", OPS, FAULTY, "    return False\n", True),
    ("lost_one_that_the_array_lacks_was_not", OPS, FAULTY, """    return role in ("faulty", None)\n""", True),
    ("lost_one_that_cannot_be_read_was_put_out", OPS, "        except TranscendSysError:\n            return True\n" + FAULTY, "        except TranscendSysError:\n            pass\n" + FAULTY, True),
    ("lost_one_that_md_uses_need_not_be_read", OPS, "    if role is None:\n        try:\n            removal._member_md", "    if True:\n        try:\n            removal._member_md", True),
    ("lost_btrfs_gets_a_new_array_when_md_has_built_it", EXT, WHOLE, """    return "planned"\n""", True),
    ("lost_md_is_given_time_to_build_it", EXT, WHOLE, WHOLE.replace("    wait_md_idle(device)\n", ""), True),
    ("lost_an_array_that_lacks_a_member_then_is_built_again", EXT, WHOLE, """    wait_md_idle(device)\n    return "planned"\n""", True),
    ("lost_a_disk_can_fail_while_md_builds_the_array", SYS, " not in there]:\n        done = f\"md built", " is None]:\n        done = f\"md built", True),
    ("lost_a_disk_can_take_no_write_when_the_array_is_made", SYS, """        if "Failed to write metadata" not in str(error):\n            raise\n""", "        raise\n", True),
    ("lost_every_other_error_of_mdadm_is_passed_on", SYS, """        if "Failed to write metadata" not in str(error):\n            raise\n""", "", True),
    ("lost_an_array_with_nobody_in_service_was_not_built", SYS, """without {', '.join(lacking)}" if there else f"md could""", """without {', '.join(lacking)}" if True else f"md could""", True),
    ("lost_an_array_that_does_not_run_lacks_all", SYS, "    there = members_in_service(real_md) or set()\n", "    there = members_in_service(real_md) or {os.path.basename(p) for p in parts}\n", True),
    ("lost_what_a_given_up_zone_had_is_free", EXT, "    replacing.commit(state, journal, drive_rec)\n    removal.account_free_partitions(state)\n", "    replacing.commit(state, journal, drive_rec)\n", True),
    ("lost_replace_tells_that_its_new_disk_has_died", EXT, """        require_new_disk(state, drive_rec, "replace")\n""", "", True),
    ("lost_add_tells_that_its_new_disk_has_died", OPS, """        require_new_disk(state, drive_rec, "add")\n""", "", True),
    ("lost_add_is_saved_before_it_tells_that", OPS, """        save_state(state_dir, pool, state)\n        require_new_disk(state, drive_rec, "add")\n""",
     """        require_new_disk(state, drive_rec, "add")\n        save_state(state_dir, pool, state)\n""", True),
    ("lost_replace_is_saved_before_it_tells_that", EXT, """        helpers["save_state"](state_dir, pool, state)\n        require_new_disk(state, drive_rec, "replace")\n""",
     """        require_new_disk(state, drive_rec, "replace")\n        helpers["save_state"](state_dir, pool, state)\n""", True),
    ("lost_an_array_that_does_not_run_says_nothing_of_the_new_disk", EXT, "if in_service is not None and not slices <= in_service:", "if not slices <= (in_service or set()):", True),
    ("lost_only_the_new_disk_is_told", EXT, """if m["drive_id"] == drive_rec["drive_id"]}\n        if in_service""", "}\n        if in_service", True),
    ("lost_no_zone_is_emptied_for_a_dead_disk", OPS, """    if progress["new_id"] in dropped_out(state, _active_md_members, _drive_present):\n""", "    if False:\n", True),
    ("lost_one_that_has_failed_is_built_again", OPS, "    if (strange or failed) and _emptied(state, zone):\n", "    if False:\n", True),
    ("lost_it_can_have_slices_of_a_lost_drive_only", OPS, "        failed, beside = False, [", "        failed, beside = False, [] and [", True),
    ("lost_but_not_those_of_another_pool", OPS, "        strange = strange and rebuild_alias.strange_array(dict(zone, members=beside))\n", "        strange = None\n", True),
    ("lost_its_own_slices_are_no_strange_ones", OPS, "        strange = strange and rebuild_alias.", "        strange = rebuild_alias.", True),
    ("lost_btrfs_can_have_the_new_array_already", OPS, LAST_STEP, "        return bool(at_work)\n", True),
    ("lost_a_remove_or_a_repair_empties_zones_too", OPS, AT_WORK, AT_WORK.replace(" or rebuild_alias._owner_journal(state, zone)", ""), True),
    ("lost_only_a_command_empties_a_zone", OPS, LAST_STEP, LAST_STEP.replace("bool(at_work) and ", ""), True),
    ("lost_btrfs_cannot_tell_when_it_lacks_a_device", OPS, LAST_STEP + CANNOT_TELL, LAST_STEP + "    except TranscendSysError:\n        return True\n", True),
    ("lost_that_is_no_error", OPS, "    try:\n" + LAST_STEP + CANNOT_TELL, LAST_STEP[4:], True),
    ("lost_in_the_middle_the_journal_says_so", OPS, "    if idx == replacing.emptied_zone(state):\n        return True\n" + AT_WORK, AT_WORK, True),
    ("lost_the_health_check_has_such_a_zone_repaired", OPS, NEW_ARRAY, "        if False:\n", True),
    ("lost_a_zone_with_data_has_failed_for_it_too", OPS, NEW_ARRAY, """        if "failure" in view:\n""", True),
    ("lost_remove_does_not_use_an_array_that_md_calls_degraded", REMOVE, VERIFIED, VERIFIED.replace("""live["degraded"] or """, ""), True),
    ("lost_nor_one_with_other_members", REMOVE, VERIFIED, """    if live["degraded"]:\n""", True),
    ("lost_nor_one_of_another_shape", REMOVE, SHAPE, "    if False:\n", True),
    ("lost_a_failed_init_stops_its_arrays", OPS, STOPS, "", True),
    ("lost_also_when_the_filesystem_cannot_be_made", OPS, "    " + FILESYSTEM + FAILS + STOPS + "            raise\n", FAILS + STOPS + "            raise\n" + FILESYSTEM, True),
    ("lost_it_can_be_empty_already", OPS, AT_WORK, AT_WORK.replace('"decided", ', ""), True),
    ("lost_it_need_not_be_the_first_of_them", OPS, AT_WORK, AT_WORK.replace('"wiped")', '"wiped")[:1]'), True),
    ("lost_the_old_array_then_has_more_slices", OPS, "        again = _leave_out_lost(state, z, target, progress, redundancy, save) or again", "        _leave_out_lost(state, z, target, progress, redundancy, save)", True),
    ("lost_or_not_yet", OPS, LAST_STEP, "        return False\n", True),
    ("lost_btrfs_cannot_be_asked_when_the_pool_is_not_mounted", OPS, LAST_STEP, LAST_STEP.replace(" and _is_mounted(mountpoint)", ""), True),
    ("lost_nothing_is_noted_of_an_emptied_zone", "transcend_service_record.py", """        if zone["zone_idx"] == replacing.emptied_zone(state):\n            continue\n""", "", True),
    ("lost_nothing_is_on_record_of_a_new_array", OPS, """    state.get(service.KEY, {}).pop(str(z["zone_idx"]), None)  # the pool never ran with the new array\n""", "", True),
    ("lost_the_zone_is_written_down_without_it", OPS, """    z["members"] = [m for m in z["members"] if m not in lost]\n    for member in lost:\n""", "    for member in lost:\n", True),
    ("lost_the_drive_has_left_the_zone", OPS, """    for member in lost:\n        leave_zone(state, z["zone_idx"], member, _drive_present)\n""", "", True),
    ("lost_the_plan_fits_the_drives_that_are_left", OPS, GEOMETRY, GEOMETRY.replace("    progress.update(level=level, width=width)\n", ""), True),
    ("lost_the_new_array_is_another_one", EXT, "    progress.update(new_uuid=fresh_md_uuid(), phase=phase, **", "    progress.update(phase=phase, **", True),
    ("lost_the_new_array_has_no_slice_of_an_earlier_disk", EXT, "phase=phase, **replacing.made_again(state))\n", "phase=phase)\n", True),
    ("lost_an_opened_one_has_none_either", EXT, MOVED_OPENING, MOVED_OPENING.replace(", **replacing.made_again(state)", ""), True),
    ("lost_assemble_does_not_offer_it", JOURNAL, """ and did in _have_slices(journal, step) else None\n""", " else None\n", True),
    ("lost_it_has_no_place_in_the_array", JOURNAL, """ - set(progress.get("made_without", ()))\n""", "\n", True),
    ("lost_also_when_the_new_disk_is_another_one", EXT, MOVED, "            pass\n", True),
    ("lost_then_the_zone_can_still_be_in_use", EXT, MOVED, """            plan_another_array(state, progress, "evacuated")\n""", True),
    ("lost_an_array_to_be_opened_is_another_one_then_as_well", EXT, MOVED_OPENING, MOVED_OPENING.replace(" md_uuid=fresh_md_uuid(),", ""), True),
    ("lost_and_has_to_be_created", EXT, MOVED_OPENING, MOVED_OPENING.replace(""", phase="partitioned",""", ","), True),
    ("lost_the_target_fits_the_plan", OPS, GEOMETRY, GEOMETRY.replace(", raid_level=level, raid_devices=width", ""), True),
    ("lost_the_target_is_without_it", OPS, LEFT, """    members = target["members"]\n""", True),
    ("lost_receipts_get_the_new_uuid", EXT, RECEIPTS, "        pass\n", True),
    ("lost_the_old_array_is_not_taken_for_the_new_one", OPS, GEOMETRY, GEOMETRY.replace('"evacuated"', 'progress["phase"]'), True),
    ("lost_the_new_plan_is_saved_first", OPS, GEOMETRY, GEOMETRY.replace("    save()\n", ""), True),
    ("lost_too_few_are_left_for_the_zone", OPS, """        if progress["level"] is None:\n            return None\n        real_new""", "        real_new", True),
    ("lost_receipts_end_with_the_zone", OPS, """                recovery_names.finish_rebuild(state, z, None, progress["transition"])\n            return False\n""", "                pass\n            return False\n", True),

    # A zone that cannot be built, because too few drives are left for it.
    ("lost_the_zone_is_given_up", EXT, "    if not built:\n", "    if False:\n", True),
    ("lost_it_is_not_in_the_pool_any_more", EXT, GIVEN, "    pass\n", True),
    ("lost_its_arrays_are_stopped", EXT, """    stop_zone_arrays(state, step["zone_idx"], md_path, parts)\n""", "", True),
    ("lost_its_slices_are_no_members_any_more", EXT, """    for part in parts:\n        _clear_slice(state, part)\n    for record""", "    for record", True),
    ("lost_its_slices_are_free", EXT, """        record["zone_idx"] = None\n    state["zones"] =""", """        pass\n    state["zones"] =""", True),
    ("lost_only_its_own_slices", EXT, """ if os.path.realpath(p["part_path"]) in taken):\n        record""", """):\n        record""", True),
    ("lost_the_new_disks_slice_is_free_as_well", EXT, """["zone_idx"] = step["zone_idx"] if zone is not None else None\n""", """["zone_idx"] = step["zone_idx"]\n""", True),

    # What an unfinished array of a zone can hold after a restart, and under which name it can run.
    ("lost_also_those_with_a_slice_of_a_lost_drive", EXT, "    beside = left_beside(state, zone_idx)\n", "    beside = []\n", True),
    ("lost_what_has_the_zones_name_is_stopped", EXT, "    stop_md_zone(md_path)\n    stop_leftovers(parts, beside, running=True)\n", "    stop_leftovers(parts, beside, running=True)\n", True),
    ("lost_and_what_runs_under_another_name", EXT, "    stop_leftovers(parts, beside, running=True)\n", "", True),
    ("lost_one_that_runs_is_found", SYS, RUNNING, "]", True),
    ("lost_one_that_runs_is_stopped_only_where_that_is_asked_for", SYS, RUNNING, "*running_arrays_holding(parts)]", True),
    ("lost_nothing_is_cleared_under_an_array_that_runs", SYS, "    if held := running_arrays_holding(parts):\n", "    if held := []:\n", True),
    ("lost_a_leftover_can_hold_these_as_well", "transcend_sys.py", "for p in (*parts, *beside)}\n", "for p in parts}\n", True),
    ("lost_the_slices_of_a_lost_drive", EXT, BESIDE, BESIDE.replace("""part.get("left_zone") == zone_idx or """, ""), True),
    ("lost_the_slices_of_each_disk_of_the_command", EXT, BESIDE, BESIDE.replace(""" or drive["drive_id"] in own and part["part_num"] in nums""", ""), True),
    ("lost_those_of_disks_that_were_replaced_before", EXT, BESIDE, BESIDE.replace(""" or drive.get("status") == "replaced\"""", ""), True),
    ("lost_a_dead_disk_in_a_leftover_does_not_count", "transcend_sys.py", """{name for name in held if os.path.exists(f"/dev/{name}")} - wanted\n""", "set(held) - wanted\n", True),
    ("lost_only_those_of_this_zone", EXT, BESIDE, BESIDE.replace(""" and part["part_num"] in nums""", ""), True),

    # A zone that was to be opened.
    ("lost_the_zone_is_opened_without_it", EXT, "    _open_without_lost(state, step, journal, helpers, save)\n", "", True),
    ("lost_not_when_btrfs_uses_it", EXT, IN_USE, "    lost = ", True),
    ("lost_but_until_then", EXT, IN_USE, IN_USE.replace(""" and registered(state["mountpoint"], md_dev_path(state["pool"], step["zone_idx"]))""", ""), True),
    ("lost_an_earlier_disk_of_the_command_is_not_lost", EXT, OWN, OWN.replace("(set(step[\"member_ids\"]) - own)", "set(step[\"member_ids\"])"), True),
    ("lost_the_new_plan_is_saved_before_the_array_is_built", EXT, """ else "partitioned")\n        save()\n""", """ else "partitioned")\n""", True),
    ("lost_the_zone_has_the_others", EXT, """    step["member_ids"] = [did for did in step["member_ids"] if did not in lost]\n""", "", True),
    ("lost_the_planned_tails_do_not_count_there", EXT, """    journal["new_tails"] = []  # planned for the end, with this""", """    pass  # planned for the end, with this""", True),
    ("lost_the_opened_array_is_another_one", EXT, PLAN, PLAN.replace("md_uuid=fresh_md_uuid(), ", ""), True),
    ("lost_the_plan_has_no_slice_of_it", EXT, PLAN, PLAN.replace(" if did not in lost}", "}"), True),
    ("lost_the_array_is_built_again", EXT, BACK, BACK.replace("""\"planned\" if progress["phase"] == "planned" else "partitioned\"""", """progress["phase"]"""), True),
    ("lost_the_other_slices_are_cut_first", EXT, BACK, BACK.replace("""\"planned\" if progress["phase"] == "planned" else "partitioned\"""", """\"partitioned\""""), True),
    ("lost_what_was_to_be_deleted_can_be_gone", EXT, """    if progress:\n        _forget_deleted(""", """    if progress:\n        _forget_deleted(state, set()) if True else _forget_deleted(""", True),
    ("lost_its_space_stays_free", EXT, TAILS, "        if False:\n", True),
    ("lost_not_the_space_of_others", EXT, TAILS, "        if True:\n", True),
    ("lost_the_unused_array_is_forgotten", EXT, """        if progress["phase"] != "planned":\n            _leave_unused(""", """        if False:\n            _leave_unused(""", True),
    ("lost_there_is_none_as_long_as_it_is_planned", EXT, """        if progress["phase"] != "planned":\n            _leave_unused(""", """        if True:\n            _leave_unused(""", True),
    ("lost_the_unused_array_is_stopped", EXT, UNUSED, "", True),
    ("lost_it_holds_the_new_disk_as_well", EXT, """    planned |= {(did, step["part_num"]) for did in (journal["new_id"], *journal["previous_ids"])}\n""", "", True),
    ("lost_the_unused_slice_tells_where_it_was", EXT, """            part["left_zone"] = step["zone_idx"]\n""" + CLEARED, "            pass\n" + CLEARED, True),
    ("lost_the_unused_slice_is_no_member_any_more", EXT, CLEARED, "        if False:\n", True),
    ("lost_nor_that_of_an_earlier_disk", EXT, CLEARED, CLEARED.replace(""" | set(journal["previous_ids"])""", ""), True),
    ("lost_only_a_drive_that_is_there_is_written_to", EXT, CLEARED, CLEARED.replace(""" and present(drive["path"])""", ""), True),
    ("lost_only_lost_drives", EXT, """        if drive["drive_id"] in lost:\n            part["left_zone"]""", """        if True:\n            part["left_zone"]""", True),
    ("lost_too_few_are_left_to_open_it", EXT, "    if not enough:\n        give_up_zone(", "    if False:\n        give_up_zone(", True),
    ("lost_no_plan_for_too_few", EXT, "    if not uncertain and enough:\n", "    if not uncertain:\n", True),

    # Two lost drives: the new disk of one can take the other one's place in a zone that it widens.
    ("lost_each_of_two_can_be_replaced", EXT, """if not _has_a_place(z, read_md_state_fn, active_md_members_fn)]\n""", "]\n", True),
    ("lost_the_zone_must_be_idle", EXT, PLACE, PLACE.replace(""" or live["sync_action"] != "idle\"""", ""), True),
    ("lost_and_run", EXT, PLACE, PLACE.replace("""not live["present"] or """, ""), True),
    ("lost_a_reserved_place_is_not_taken", EXT, PLACE, PLACE.replace(""" or any(m.get("quarantined_slot") for m in z["members"])""", ""), True),
    ("lost_it_lacks_a_slice", EXT, LACKS, LACKS.replace(") < {", ") <= {"), True),
    ("lost_and_has_no_other_one", EXT, LACKS, LACKS.replace(") < {", ") != {"), True),
    ("lost_a_zone_that_was_given_up_has_no_step", EXT, """            journal["steps"].remove(step)""", """            journal["done"].append(step["zone_idx"])""", True),

    # What else can be wrong when the command goes on.
    ("lost_md_is_told_of_a_disk_that_was_pulled", EXT, PULLED, "", True),
    ("lost_a_run_that_was_cut_off_does_not_look_for_the_old_array", OPS, "_create_widened(state, z, target, progress, again)\n", "_create_widened(state, z, target, progress, uncertain)\n", True),
    ("lost_a_band_that_the_new_disk_does_not_reach_stays_closed", OPS, WIDENS, WIDENS.replace("new_drive_id in partners and ", ""), True),

    # md fills the new disk's slice, and the disk can fail meanwhile. The zone lists the slice when it is filled, and the former one is cleared when it is out.
    ("lost_the_new_slice_must_be_filled", EXT, FILLED, FILLED.replace("""md_member_role(real_md, part) != "in_sync\"""", "False"), True),
    ("lost_the_new_disk_is_not_to_blame_when_the_others_are_gone", EXT, FILLED, FILLED.replace("        _require_enough(real_md)\n", ""), True),
    ("lost_md_is_given_time_for_it", EXT, FILLED, FILLED.replace("    wait_md_idle(real_md)\n", ""), True),
    ("lost_also_one_in_an_empty_place", EXT, "        _wait_filled(real_md, new_part)\n    if old_online", "        wait_md_idle(real_md)\n    if old_online", True),
    ("lost_also_one_of_an_exchange", EXT, "        return _wait_filled(real_md, new_part)\n", "        return wait_md_idle(real_md)\n", True),
    ("lost_also_when_md_was_at_work", EXT, SECOND + "    _wait_filled(real_md, new_part)\n", SECOND + "    wait_md_idle(real_md)\n", True),
    ("lost_the_exchange_is_made_when_md_has_ended_that", EXT, SECOND, "", True),
    ("lost_not_when_the_new_slice_has_filled_a_place", EXT, SECOND, "    run_cmd([\"mdadm\", \"--manage\", real_md, *names])\n", True),
    ("lost_then_the_old_one_has_to_leave", EXT, GOES, GOES.replace("""== "in_sync\"""", """== "nothing\""""), True),
    ("lost_not_when_its_zone_needs_it", EXT, GOES, GOES.replace("        _do_without(state, z, old_part)\n", ""), True),
    ("lost_a_drive_that_is_back_takes_its_place", EXT, ATTACHED, "        pass\n", True),
    ("lost_only_one_that_is_attached", EXT, ATTACHED, ATTACHED.replace("own in there and ", ""), True),
    ("lost_no_more_than_it_takes", EXT, ATTACHED, ATTACHED.replace("needs_member(real_md, part) and ", ""), True),
    ("lost_not_one_that_is_in_service", EXT, ATTACHED, ATTACHED.replace(" and _role_afresh(real_md, own) is None", ""), True),
    ("lost_the_next_one_when_md_refuses_it", EXT, ATTACHED, ATTACHED.replace(", check=False", ""), True),
    ("lost_and_md_has_to_fill_it", EXT, ATTACHED, ATTACHED.replace("            wait_md_idle(real_md)\n", ""), True),
    ("lost_a_slice_that_md_put_out_is_not_in_the_array", EXT, REFUSED, REFUSED.replace(""" in (None, "faulty")""", " is None"), True),
    ("lost_nor_one_that_it_did_not_take", EXT, REFUSED, REFUSED.replace(""" in (None, "faulty")""", """ == "faulty\""""), True),
    ("lost_a_former_slice_in_service_is_not_cleared", EXT, FORMER, FORMER.replace("""md_member_role(real_md, part) not in (None, "faulty")""", "False"), True),
    ("lost_one_that_md_put_out_is_cleared", EXT, FORMER, FORMER.replace("""not in (None, "faulty")""", "is not None"), True),
    ("lost_a_state_is_read_at_once", SYS, SHOWS, SHOWS.replace("readline", "read"), True),
    ("lost_and_the_words_of_a_member", SYS, "            return set(fh.readline().strip()", "            return set(fh.read().strip()", True),

    # The new disk was away for a moment, and the command goes on with it.
    ("away_the_zones_get_it_back_before_the_next_one_is_emptied", EXT, "            continue\n        _give_back(state, new_id, tried)\n", "            continue\n", True),
    ("away_and_at_the_end", EXT, "    _give_back(state, new_id, tried)\n\n\n", "\n\n", True),
    ("away_md_gets_one_try_in_each", EXT, """ or zone["zone_idx"] in tried or """, " or ", True),
    ("away_a_slice_in_service_stays", EXT, """ in tried or md_member_role(real_md, part) == "in_sync":\n""", " in tried:\n", True),
    ("away_md_is_told_that_the_disk_was_gone", EXT, RETURNS, RETURNS.replace("        _tell_md(real_md)\n", ""), True),
    ("away_md_is_idle_when_it_is_told_to_add", EXT, RETURNS, RETURNS.replace("        wait_md_idle(real_md)\n        if", "        if"), True),
    ("away_a_slice_that_md_fills_is_not_added_again", EXT, RETURNS, RETURNS.replace("if _role_afresh(real_md, part) is None:", "if True:"), True),
    ("away_md_is_given_time_to_fill_it", EXT, RETURNS, RETURNS.removesuffix("        wait_md_idle(real_md)\n"), True),
    ("away_a_slice_that_cannot_be_added_does_not_stop_the_command", EXT, RETURNS, RETURNS.replace(", check=False", ""), True),
    ("away_a_former_slice_is_cleared_first", EXT, ADDS, ADDS.replace("    _clear_former(state, real_md, part)\n", ""), True),
    ("away_not_when_the_array_has_failed", EXT, "    if has_failed(real_md):\n", "    if False:\n", True),
    ("away_an_array_that_is_to_grow_gets_its_spare_back", OPS, SPARES, SPARES.replace("uncertain", "False"), True),
    ("away_not_once_it_grows", OPS, GROWN_ALREADY, "        if True:\n", True),
    ("away_no_reshape_without_all_slices", OPS, SLICES, "    if False:\n", True),
    ("away_no_reshape_without_a_drive", OPS, SLICES, SLICES.replace("lost or ", ""), True),
    ("away_no_reshape_without_the_new_disk", OPS, SLICES, "    if lost:\n", True),
    ("away_a_new_slice_that_failed_is_no_spare", OPS, SLICES, SLICES.replace('in (None, "faulty")', "is None"), True),
    ("away_the_look_comes_in_the_first_run_too", OPS, GROWN_ALREADY, GROWN_ALREADY.replace("not uncertain or", "uncertain and"), True),
    ("away_a_level_on_record_is_looked_at_again", OPS, LEVEL, '    if progress["phase"] == "decided":\n        _grow_convert(', True),
    ("away_not_when_the_command_goes_on", OPS, LEVEL, LEVEL.replace("uncertain and ", ""), True),
    ("away_not_when_the_array_has_grown", OPS, LEVEL, LEVEL.replace(' and progress["phase"] != "grown"', ""), True),
    ("away_that_spare_is_cleared_too", OPS, """            run_cmd(["mdadm", "--zero-superblock", "--force", new_part], check=False)  # it can have""", "            pass  # it can have", True),

    # A zone that was once built again after a recovery.
    ("lost_a_recovered_zone_ends_without_it", "transcend_recovery_names.py", """    if os.path.realpath(zone["md_path"]) != device or removal._mounted""",
     """    if os.path.realpath(zone["md_path"]) != device or removal.read_md_state(device).get("degraded") != 0 or removal._mounted""", True),

    # The exchange of a slice that is in service.
    ("lost_one_command_names_the_slice_that_leaves", EXT, "_add_slice(state, real_md, new_part, *names, check=False)", "_add_slice(state, real_md, new_part, check=False)", True),
    ("lost_a_spare_is_exchanged_later", EXT, SPARE, "    if False:\n", True),
    ("lost_the_size_that_is_needed_is_right", EXT, "        needed = -(-(end + GPT_TAIL_BYTES) // 1024 ** 2)\n", "        needed = -(-end // 1024 ** 2)\n", True),
    ("lost_a_slice_that_is_needed_stays", EXT, NEEDED, "", True),
    ("lost_a_zone_that_was_opened_shows_its_drive", EXT, OPENED, "        if False:\n", True),
    # Another drive is out of a zone that needs the one which fails.
    ("lost_the_advice_says_when_not_to_unplug", SYS, 'unplug that drive first. " + NOT_TOO_MANY)', 'unplug that drive first")', True),
]
