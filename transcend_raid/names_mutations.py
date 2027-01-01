"""Fault arms for test_names_taken.py: a disk of an earlier pool with the same name brings arrays that have the names of this pool's zones."""

OPS, EXT, ALIAS, OLD, ASM, DESTROY, SYS, RELAYOUT, CLI, SUCCESSOR = (
    "transcend_ops.py", "transcend_ops_ext.py", "transcend_rebuild_alias.py", "transcend_old_arrays.py", "transcend_assemble.py", "transcend_destroy.py",
    "transcend_sys.py", "transcend_relayout_run.py", "transcendraid.py", "transcend_recovery_successor.py")
CONSENT = "if array and array.members and not array.runs}"
LINK = "os.path.realpath(path) if os.path.lexists(path) else None"

STOPPED = '        live = {"present": False}\n    if not live["present"]:'
FREED = '    if start and live["present"] and not aside and _free_name(zone, live["real_dev"], name, uuid, start):\n        live = {"present": False}\n'
NAMES_MUTATIONS = [
    # What assemble stops before it starts the pool's arrays.
    ("names_are_freed_by_assemble", OPS, "    warnings.extend(old_arrays.free_names(pool, state_dir))\n", "", True),
    ("names_an_array_that_runs_is_not_stopped", OLD, CONSENT, "if array and array.members}", True),
    ("names_an_array_without_members_is_not_stopped", OLD, CONSENT, "if array and not array.runs}", True),
    ("names_of_zones_that_the_pool_can_get", OLD, "_z[0-9]+\")}", "_z[0-1]\")}", True),
    ("names_of_this_pool_only", OLD, 'rf"/dev/md/{re.escape(pool)}_z[0-9]+"', 'r"/dev/md/.+_z[0-9]+"', True),
    ("names_that_only_begin_alike_do_not_count", ALIAS, "if re.fullmatch(pattern, row[-1])})", "if re.match(pattern, row[-1])})", True),
    ("names_pool_files_are_read_only_beside_an_old_array", OLD, "    if not idle:\n        return\n", "", True),
    ("names_a_slice_on_record_keeps_its_array", OLD, "if not any(_records(\"/dev/\" + name, saved) for name in array.members)}", "}", True),
    ("names_one_slice_on_record_is_enough", OLD, "if not any(_records(", "if not all(_records(", True),
    ("names_late_starts_are_cancelled_first", OLD, "        storage.cancel_late_start(device)  # all of them first, as in release\n", "        pass\n", True),
    ("names_a_changed_array_is_not_stopped", OLD, "        if _array(device) == array:\n", "        if True:\n", True),
    ("names_old_arrays_are_stopped", OLD, "        if _array(device) == array:\n            storage.stop_md_zone(device)\n", "        if _array(device) == array:\n", True),
    ("names_a_failure_does_not_keep_the_pool_from_starting", OLD, "    except TranscendSysError as error:\n        trouble = [", "    except KeyError as error:\n        trouble = [", True),
    ("names_what_was_stopped_is_told_after_a_failure", OLD, "        trouble = [f\"old arrays may keep", "        return [f\"old arrays may keep", True),

    # The zone's array by its slices.
    ("names_the_zones_array_is_found_by_its_slices", ASM, '    aside = _under_another_name(name, verified, live["real_dev"])\n', "    aside = None\n", True),
    ("names_an_array_under_its_own_name_is_no_other", ASM, "    if not running or named in running:\n", "    if not running:\n", True),
    ("names_slices_in_two_arrays_are_refused", ASM, "    if len(running) > 1:\n", "    if False:\n", True),
    ("names_an_array_that_runs_is_not_started_again", ASM, STOPPED, STOPPED.replace('not live["present"]', "True"), True),
    ("names_an_array_that_was_stopped_meanwhile_is_started", ASM, STOPPED, STOPPED.replace('not live["present"]', 'not aside and not live["present"]'), True),
    ("names_the_array_found_is_the_one_used", ASM, "        live = read_md_state(aside)\n", "        pass\n", True),
    ("names_the_zones_array_gets_the_name", ASM, "    if aside:\n        _give_name(zone, device, uuid, start)\n", "", True),
    ("names_an_array_that_has_its_name_is_left_as_it_is", ASM, "    if aside:\n        _give_name(zone, device, uuid, start)\n", "    _give_name(zone, device, uuid, start)\n", True),
    ("names_what_is_in_the_way_is_told", ASM, "    if trouble and start:\n", "    if False:\n", True),
    ("names_no_trouble_is_no_note", ASM, "    if trouble and start:\n", "    if start:\n", True),
    ("names_a_caller_may_take_no_notes", ASM, "    if trouble and start:\n", "    if trouble:\n", True),
    ("names_notes_reach_the_user", OPS, "_save_parts(state_dir, pool, state), alias_warnings)", "_save_parts(state_dir, pool, state), [])", True),
    ("names_follow_their_arrays_to_other_numbers", ALIAS, "os.symlink(by_uuid if os.path.realpath(by_uuid) == device else device, path)", "os.symlink(device, path)", True),
    ("names_lead_to_the_array_without_a_link_for_its_uuid", ALIAS, "os.symlink(by_uuid if os.path.realpath(by_uuid) == device else device, path)", "os.symlink(by_uuid, path)", True),
    ("names_of_rebuilt_zones_follow_their_arrays_as_well", ALIAS, "_bind_name(path, device, uuid)\n    return refused", "_bind_name(path, device, \"\")\n    return refused", True),
    ("names_a_link_that_is_taken_is_explained", ALIAS, "        return strange_array(zone) or f\"{path} does not lead", "        return f\"{path} does not lead", True),
    ("names_a_link_that_cannot_be_made_is_told", ALIAS, "    except (OSError, TranscendSysError) as error:\n        return strange", "    except TranscendSysError as error:\n        return strange", True),
    ("names_a_reservation_is_told", ALIAS, "    others = [other for other in reserved_for(re.escape(path)) if other != device]\n", "    others = []\n", True),
    ("names_the_zones_own_reservation_is_none", ALIAS, "reserved_for(re.escape(path)) if other != device]", "reserved_for(re.escape(path))]", True),

    # An old half of this pool's own that has the name of a zone whose array does not run.
    ("names_an_old_half_does_not_keep_a_zone_from_starting", ASM, FREED, "", True),
    ("names_only_a_start_stops_an_old_half", ASM, FREED, FREED.replace("start and ", ""), True),
    ("names_an_array_that_runs_with_the_slices_is_no_old_half", ASM, FREED, FREED.replace("not aside and ", ""), True),
    ("names_nor_does_one_beside_a_failed_array", ASM, 'read_md_state(path) if aside else {"present": False}', '{"present": False}', True),
    ("names_the_zones_own_array_is_no_old_half", ASM, '    if _md_identity("--detail", device, name) == uuid:\n        return False\n    import', "    import", True),
    ("names_an_old_half_that_runs_is_stopped", ASM, 'free_names(start.state, [zone["md_path"]])', 'free_names(start.state, [zone["md_path"]], waiting=True)', True),
    ("names_an_old_half_in_use_goes_on", ASM, "    with suppress(TranscendSysError):\n        rebuild_alias.free_names(", "    with suppress(ZeroDivisionError):\n        rebuild_alias.free_names(", True),
    ("names_nothing_is_started_while_it_does", ASM, '    return not read_md_state(zone["md_path"])["present"]\n', "    return True\n", True),

    # A name that the tool has set, while its array is stopped.
    ("names_of_a_stopped_array_are_nobodys", ALIAS, "    return None if target and target.startswith(MD_BY_UUID) else target\n", "    return target\n", True),
    ("names_that_lead_to_an_array_are_that_arrays", ALIAS, "    return None if target and target.startswith(MD_BY_UUID) else target\n", "    return None\n", True),
    ("names_of_a_stopped_array_do_not_keep_it_from_starting", ALIAS, "    link = _linked(path)\n    device, mapped", f"    link = {LINK}\n    device, mapped", True),
    ("names_of_a_stopped_array_are_no_second_holder", ALIAS, "_mapped_name_holder(path)[0], _linked(path)\n", f"_mapped_name_holder(path)[0], {LINK}\n", True),
    ("names_of_a_stopped_array_are_not_in_the_way_of_a_rebuilt_one", ALIAS, "    link = _linked(path) or device\n", f"    link = {LINK} or device\n", True),
    ("names_of_a_stopped_array_are_free_for_a_new_zone", ALIAS, "(re.escape(path)), _linked(path)} - {None}", f"(re.escape(path)), {LINK}}} - {{None}}", True),

    # What status and the other commands say.
    ("names_an_old_array_is_strange", ALIAS, "    if not held or not {", "    if True or not {", True),
    ("names_an_array_with_a_slice_of_the_zone_is_not_strange", ALIAS, ".isdisjoint(held):\n", ".isdisjoint(()):\n", True),
    ("names_slices_count_by_their_nodes", ALIAS, 'not {os.path.realpath(m["part_path"]) for m in zone["members"]}.isdisjoint(held)', 'not {m["part_path"] for m in zone["members"]}.isdisjoint(held)', True),
    ("names_status_sees_an_old_array", ALIAS, "    if strange:\n        return strange\n    own", "    own", True),
    ("names_status_sees_the_zones_array_elsewhere", ALIAS, "    own = running_arrays_holding([m[\"part_path\"] for m in zone[\"members\"]])\n", "    own = []\n", True),
    ("names_status_accepts_the_zones_own_name", ALIAS, " or os.path.realpath(zone[\"md_path\"]) in own or ", " or ", True),
    ("names_a_zone_with_a_wrong_name_is_missing", OPS, "    if error or rezone._parked(", "    if rezone._parked(", True),
    ("names_status_tells_why", OPS, "        error = st.get(\"identity_error\") or (recovery_names", "        error = (recovery_names", True),
    ("names_the_command_line_tells_why", CLI, 'for note in ("identity_error", "failure"):', 'for note in ("failure",):', True),
    ("names_a_command_that_changes_the_pool_refuses", OPS, "    if strange and not rebuild_alias._owner_journal(state, zone):\n", "    if False:\n", True),
    ("names_a_command_that_finishes_a_repair_goes_on", OPS, "    if strange and not rebuild_alias._owner_journal(state, zone):\n", "    if strange:\n", True),
    ("names_status_leaves_the_zone_of_a_repair_to_its_journal", ALIAS, "    if _owner_journal(state, zone):\n        return None\n", "", True),
    ("names_a_command_that_only_reads_goes_on", OPS, "    for zone in [] if read_only else state[\"zones\"]:\n", "    for zone in state[\"zones\"]:\n", True),

    # The names of zones that a command opens.
    ("names_of_new_zones_are_checked_by_add", OPS, "    rebuild_alias.require_unused_names(pool, unlock_zones)\n", "", True),
    ("names_of_new_zones_are_checked_by_replace", EXT, '    rebuild_alias.require_unused_names(pool, plan["unlock_zones"])\n', "", True),
    ("names_of_new_zones_are_checked_by_set_redundancy", OPS, "            rebuild_alias.require_unused_names(pool, _upper_zones(dict(state, redundancy=target), surviving_ids))\n", "", True),
    ("names_are_looked_at_in_every_run", OPS, "        if not passes:  #", "        if not state.get(convert.KEY):  #", True),
    ("names_are_looked_at_once_in_a_run", OPS, "        if not passes:  #", "        if True:  #", True),
    ("names_of_new_zones_at_the_new_redundancy", OPS, "_upper_zones(dict(state, redundancy=target), surviving_ids)", "_upper_zones(state, surviving_ids)", True),
    ("names_of_new_zones_are_checked_by_relayout", RELAYOUT, '    helpers["require_unused_names"](pool, pieces)\n', "", True),
    ("names_of_new_zones_that_an_array_runs_under", ALIAS, "(re.escape(path)), _linked(path)} - {None}", "(re.escape(path))}", True),
    ("names_of_new_zones_that_are_reserved", ALIAS, "        others = {*reserved_for(re.escape(path)), ", "        others = {", True),

    # Names that are too long for md, in the pools of earlier versions.
    ("names_of_new_zones_may_have_any_length", ALIAS, "        if len(os.path.basename(path)) > 32:\n", "        if False:\n", True),
    ("names_of_new_zones_may_have_32_characters", ALIAS, "len(os.path.basename(path)) > 32", "len(os.path.basename(path)) > 31", True),
    ("names_that_mdadm_has_cut_count", SYS, " in (name, name[:31])", " == name", True),
    ("names_that_mdadm_has_not_cut_count", SYS, " in (name, name[:31])", " == name[:31]", True),
    ("names_are_cut_after_31_characters", SYS, "name[:31]", "name[:32]", True),
    ("names_are_not_cut_before_31_characters", SYS, "name[:31]", "name[:30]", True),
    ("names_can_have_a_host_in_front", SYS, 'shown.rsplit(":", 1)[-1]', "shown", True),
    ("names_assemble_knows_a_cut_one", ASM, 'not same_name(fields.get("MD_NAME", ""), name)', 'fields.get("MD_NAME", "").rsplit(":", 1)[-1] != name', True),
    ("names_assemble_refuses_another_one", ASM, 'not same_name(fields.get("MD_NAME", ""), name) or ', "", True),
    ("names_slices_are_found_by_a_cut_one", OPS, "same_name(names[0], f\"{pool}_z{z['zone_idx']}\")", "names[0].rsplit(\":\", 1)[-1] == f\"{pool}_z{z['zone_idx']}\"", True),
    ("names_slices_are_found_by_their_name", OPS, "len(names) == 1 and same_name(names[0], f\"{pool}_z{z['zone_idx']}\")", "len(names) == 1", True),
    ("names_a_repair_goes_on_with_a_cut_one", SUCCESSOR, 'not same_name(info.get("MD_NAME", ""), os.path.basename(zone["md_path"]))',
     'info.get("MD_NAME", "").rsplit(":", 1)[-1] != os.path.basename(zone["md_path"])', True),
    ("names_a_repair_refuses_another_one", SUCCESSOR, ' or not same_name(info.get("MD_NAME", ""), os.path.basename(zone["md_path"]))', "", True),

    # destroy goes by the pool's partitions.
    ("names_destroy_leaves_an_old_array_alone", DESTROY, "            if not strange_array(zone):\n", "            if True:\n", True),
    ("names_destroy_stops_the_arrays_on_its_partitions", DESTROY, "    for device in running_arrays_holding(all_pdevs):\n", "    for device in []:\n", True),
    ("names_destroy_stops_them_before_it_wipes", DESTROY, "    for device in running_arrays_holding(all_pdevs):\n", "    for device in running_arrays_holding(all_pdevs[:2]):\n", True),
    # Another disk gets a drive's name while destroy works.
    ("names_destroy_looks_again_before_it_clears", DESTROY, "            if _still_owned(pool, drive, pnum):\n", "            if True:\n", True),
    ("names_destroy_looks_again_before_it_deletes", DESTROY, "        if not _still_owned(pool, drive, pnum):\n            break\n", "", True),
    ("names_destroy_looks_again_before_each_try", DESTROY, "        if not _still_owned(pool, drive, pnum):\n            break\n", "        if not attempt and not _still_owned(pool, drive, pnum):\n            break\n", True),
    ("names_destroy_looks_after_it_has_waited_for_udev", DESTROY,
     "        run_cmd([\"udevadm\", \"settle\", \"--timeout=10\"], check=False)\n        if not _still_owned(pool, drive, pnum):\n            break\n",
     "        if not _still_owned(pool, drive, pnum):\n            break\n        run_cmd([\"udevadm\", \"settle\", \"--timeout=10\"], check=False)\n", True),
    ("names_destroy_goes_on_beside_a_disk_without_a_table", DESTROY, "    except TranscendSysError:\n        return False  # the drive is gone", "    except KeyError:\n        return False  # the drive is gone", True),
    ("names_destroy_says_which_drive_was_exchanged", DESTROY, "        (released if done else detached).append(", "        (released if drive_present(drive.get(\"path\") or \"\") else detached).append(", True),
    ("names_destroy_deletes_every_partition", DESTROY, "for pnum, _pdev in pairs)\n", "for pnum, _pdev in pairs[:1])\n", True),

    # Members.
    ("names_a_member_that_is_gone_does_not_count", SYS, "(md / \"slaves\").iterdir() if link.exists()}", "(md / \"slaves\").iterdir()}", True),
    ("names_running_and_inactive_arrays_are_told_apart", SYS, "    return _arrays_holding(parts, inactive=False)\n", "    return _arrays_holding(parts, inactive=True)\n", True),
    ("names_an_inactive_array_has_no_members_that_count", SYS, "os.path.basename(os.path.realpath(device)), inactive=False))", "os.path.basename(os.path.realpath(device)), inactive=True))", True),
]
