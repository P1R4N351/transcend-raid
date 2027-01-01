"""Fault arms for test_emptied_by_remove.py and test_remove_crash.py: a removal has emptied a zone and cannot build it again. The last value says that the arm has to be noticed."""

OPS, EXT, REMOVE, REZONE = "transcend_ops.py", "transcend_ops_ext.py", "transcend_remove_resume.py", "transcend_zone_rebuild.py"
CLEAR, RUN, NAMES, REBIND = "transcend_partial_clear.py", "transcend_relayout_run.py", "transcend_recovery_names.py", "transcend_rebind.py"
CAUGHT = "            except removal.NotRebuilt as error:\n"
LEFT = """_surviving_ids_and_degraded(state, state["pending_remove"]["zone_idx"])"""
KNOWN = "    if not parts or not all(parts.values()):\n"
MADE = """    earlier = [pending.get("new_uuid"), *(made["recovery_uuid"] for made in pending.get("superseded_recoveries") or [])]\n"""
LAST = "        journal.update(recovery_uuid=last, recovery_member_ids=list(ids), joined={did: last for did in ids if did in parts})\n"
FREED = """    removal._sync_orphan_partitions(state, pending["drive_id"], drive_present_fn)\n"""
NARROWED = """    state["zones"] = [dict(zone, members=_roster(zone, journal)) if z is zone else z for z in state["zones"]]\n"""
ASSEMBLED = """check=registered or pending["phase"] != "rebuild")\n"""
AGAIN = "    if expected in signatures.values() and (None in signatures.values() or not live[\"present\"]):\n"
LET_GO = "    stop_unused_arrays(paths)  # udev has"
STOPPED = """        if array_uuid("--detail", live["real_dev"]) != pending["uuid"] or active - expected:
"""
LET_GO_OLD = """    stop_unused_arrays([member["part_path"] for member in zone["members"]])  # after a"""
LOOKED = """    for member in members:\n        path, saved = """
OTHERS = "        if saved and now.get(path) != saved:\n"

EMPTIED_MUTATIONS = [
    # The parts that only a removal needs.
    ("loaded_before_the_command_what_clears_a_zone", "transcendraid.py", "import transcend_partial_clear  # noqa: F401\n", "", True),
    ("loaded_before_the_command_what_builds_it_again", "transcendraid.py", "import transcend_recovery_successor  # noqa: F401\n", "", True),
    # The removal's own repair cannot build the zone. The newer one goes on, without a drive that fails.
    ("emptied_reprotect_goes_on", OPS, CAUGHT, "            except removal.PlannedRemovalSync as error:\n", True),
    ("emptied_not_after_any_other_refusal", OPS, CAUGHT, "            except TranscendSysError as error:\n", True),
    ("emptied_whatever_the_repair_could_not_do", REMOVE, "            raise NotRebuilt(str(error)) from error\n", "            raise\n", True),
    ("emptied_the_zone_says_nothing_about_its_drives", OPS, """ if z["zone_idx"] != emptied and any(""", " if any(", True),
    ("emptied_and_that_is_told", OPS, LEFT, "_surviving_ids_and_degraded(state)", True),
    ("emptied_not_when_btrfs_has_the_zone_again", REZONE, "    if journal is None or removal._membership(state, zone, journal):\n        raise error\n",
     "    if journal is None:\n        raise error\n", True),
    ("emptied_not_while_a_device_is_missing", REZONE, """    state["btrfs_uuid"] = journal["fsid"]\n    _prove_evacuated(state, zone, journal)\n""", """    state["btrfs_uuid"] = journal["fsid"]\n""", True),
    ("emptied_the_filesystem_is_named_for_that", REZONE, """    state["btrfs_uuid"] = journal["fsid"]\n    _prove""", "    _prove", True),
    ("emptied_every_slice_that_is_left_is_known", REZONE, KNOWN, "    if not parts:\n", True),
    ("emptied_some_slice_is_left", REZONE, KNOWN, "    if not all(parts.values()):\n", True),
    ("emptied_a_slice_can_have_the_removals_new_array", REZONE, MADE, MADE.replace("""pending.get("new_uuid"), """, ""), True),
    ("emptied_or_one_that_its_repair_made", REZONE, MADE, """    earlier = [pending.get("new_uuid")]\n""", True),
    ("emptied_the_last_one_shows_which_slice_md_put_out", REZONE, "    if last:\n" + LAST, "", True),
    ("emptied_a_slice_that_cannot_be_read_belongs_to_the_last_one", REZONE, LAST, LAST.replace(", joined={did: last for did in ids if did in parts}", ""), True),
    ("emptied_a_slice_with_a_verdict_is_left_out", REZONE, """    _leave_out(journal, _note_faults(state, zone, None, pending["uuid"]))\n    return journal\n""", "    return journal\n", True),
    ("emptied_a_lost_drive_gets_its_status", OPS, "rezone.take_over(state, left, _drive_present, save, error)", "rezone.take_over(state, left, _drive_present, save_zone, error)", True),
    ("emptied_the_zones_that_the_drive_had_left_are_free", REZONE, FREED, "", True),
    ("emptied_not_yet_the_one_that_is_built", REZONE, FREED + NARROWED, NARROWED + FREED, True),
    ("emptied_the_lost_drive_leaves_the_zone", REZONE, NARROWED, "", True),
    ("emptied_the_removal_is_given_up", REZONE, """    del state["pending_remove"]\n    state[KEY] = journal\n""", "    state[KEY] = journal\n", True),
    ("emptied_and_that_is_said", REZONE, "The first try ended with: {error}\", file=sys.stderr, flush=True)\n", "The first try ended with: {error}\", file=sys.stdout, flush=True)\n", True),
    ("emptied_replace_names_the_repair", EXT, "    except NotRebuilt as error:\n", "    except AssertionError as error:\n", True),

    # The machine was started again before the zone's slices were cleared.
    ("emptied_its_old_array_is_let_go", REMOVE, LET_GO_OLD, "    pass  # after a", True),

    # The machine was started again while the zone's slices were cleared, and the disk of a drive that was replaced is attached again: its old slice has the same UUID.
    ("emptied_an_old_slice_can_wait_with_the_rest", CLEAR, """ or not there <= held | beside:\n""", " or not there <= held:\n", True),
    ("emptied_not_with_an_array_that_runs", CLEAR, """if array_state == "inactive" and there != held else""", "if there != held else", True),
    ("emptied_nor_with_anything_else", CLEAR, """ or not there <= held | beside:\n""", ":\n", True),
    ("emptied_all_that_the_zone_has_left_is_there", CLEAR, " or not held <= there or", " or", True),
    ("emptied_nobody_looks_for_old_slices_without_need", CLEAR, """ and there != held else""", " else", True),
    ("emptied_a_disk_that_was_unplugged_does_not_count", CLEAR, """.iterdir() if p.exists()}""", ".iterdir()}", True),
    ("emptied_the_same_goes_for_a_split", RUN, """        return helpers["waits"]("/dev/" + holder) and extra""", """        return False and extra""", True),
    ("emptied_a_split_does_not_stop_one_that_runs", RUN, """        return helpers["waits"]("/dev/" + holder) and extra""", "        return extra", True),
    ("emptied_nor_one_with_anything_else", RUN, """ and extra - gone <= {os.path.basename(path) for path in left_slices(state)}\n""", "\n", True),
    ("emptied_a_split_can_ask_whether_it_waits", OPS, """ "waits": rebuild_alias.waits,""", "", True),

    # What is there after a restart does not fit the removal's journal. Then nothing is cleared.
    ("emptied_not_while_btrfs_has_the_old_zone", REMOVE, "    if _membership(state, zone, pending):\n        raise TranscendSysError(\"original zone is", "    if False:\n        raise TranscendSysError(\"original zone is", True),
    ("emptied_the_array_with_the_name_is_the_old_one", REMOVE, STOPPED, STOPPED.replace("""array_uuid("--detail", live["real_dev"]) != pending["uuid"] or """, ""), True),
    ("emptied_and_it_has_no_others", REMOVE, STOPPED, STOPPED.replace(" or active - expected", ""), True),
    ("emptied_and_it_has_all_its_members", REMOVE, """        if active != expected:
            raise lacks_a_disk(""", """        if False:
            raise lacks_a_disk(""", True),
    ("emptied_a_half_cleared_one_that_lacks_a_disk_stays", CLEAR, """            raise removal.lacks_a_disk(zone["md_path"])
""", """            return
""", True),
    ("emptied_nor_what_btrfs_can_have_already", REMOVE, """    if registered or pending["phase"] != "rebuild":\n""", """    if pending["phase"] != "rebuild":\n""", True),
    ("emptied_nor_what_it_was_about_to_get", REMOVE, """    if registered or pending["phase"] != "rebuild":\n""", """    if registered:\n""", True),
    ("emptied_nor_a_slice_that_has_changed_since", REMOVE, """            if _member_md(m["part_path"]) != expected:\n""", """            if False:\n""", True),

    # What the removal's own repair leaves behind when it has ended.
    ("emptied_records_name_the_array_that_was_built", REMOVE, "    recovery_names.follow_repair(state, zone, updated)\n", "", True),
    ("emptied_records_of_this_zone_only", "transcend_recovery_names.py", """    parts = _receipt_parts(state, zone)
    if not parts:
        return
    if updated is None:
""", """    parts = [p for d in state["drives"] for p in d["partitions"] if p.get("recovery_name")]
    if not parts:
        return
    if updated is None:
""", True),
    ("emptied_records_with_the_number_in_btrfs", "transcend_recovery_names.py", """        part["recovery_name"].update(recovery_uuid=uuid, devid=devid)


def renew(""", """        part["recovery_name"].update(recovery_uuid=uuid)


def renew(""", True),
    ("emptied_no_records_of_a_zone_that_is_gone", "transcend_recovery_names.py", """    if updated is None:
        for part in parts:
            del part["recovery_name"]
        return
""", """    if updated is None:
        return
""", True),
    ("emptied_a_lost_drive_has_left_the_pool", OPS, " or degraded or save_zone.gone():", " or degraded:", True),
    ("emptied_not_one_that_a_zone_still_lists", REZONE, "if did in derived - _listed(state))", "if did in derived)", True),
    # A drive that was away for a moment, or is gone, after the removal was cut off.
    ("emptied_what_waits_can_lack_some_of_the_slices", CLEAR, """    if array_state == "inactive":
        return None""", """    if array_state == "inactive" and held == paths:
        return None""", True),
    ("emptied_a_drive_that_is_not_attached_is_named", REMOVE, """        if member["part_path"].endswith("#detached-" + did):""", """        if False:""", True),
    ("emptied_only_the_drive_itself_can_be_away", REMOVE, """        if member["part_path"].endswith("#detached-" + did):""", """        if "#detached-" in member["part_path"] or did:""", True),
    ("emptied_the_health_check_goes_on_without_a_lost_drive", OPS, """ or journal or lost) and explained""", """ or journal) and explained""", True),
    ("emptied_only_when_a_drive_is_gone", OPS, """    lost = any(drive["status"] == "missing" and drive["drive_id"] in needed for""", """    lost = any(drive["drive_id"] in needed for""", True),
    ("emptied_only_a_drive_that_the_zone_needs", OPS, """ and drive["drive_id"] in needed for""", " for", True),
    ("emptied_and_no_other_zone_says_so", OPS, """ if zone["zone_idx"] == emptied for did in""", """ for did in""", True),
    ("emptied_the_record_names_the_lost_drive", "transcend_reclaim_replace.py", """or slot is None and drive.get("status") not in ("removed", "failed"):""",
     """or drive.get("status") not in ("removed", "failed"):""", True),
    ("emptied_without_a_record_the_status_decides", "transcend_reclaim_replace.py", """or slot is None and drive.get("status") not in ("removed", "failed"):""", """or False:""", True),
    ("emptied_a_replace_is_named_only_while_it_can_help", "transcend_reclaim.py", """    if lost and fallback.get("phase", "evacuate") == "evacuate" and not (fallback.get("recovery_uuid") or state.get("pending_remove")):""", """    if lost:""", True),
    # md holds the build of the new array back after a restart. That is no drive that has failed.
    ("emptied_md_begins_with_the_build_before_it_is_judged", REMOVE, """                wake_array(live["real_dev"])  # after a restart""", "                pass  # after a restart", True),
    ("emptied_only_the_array_that_the_removal_makes", REMOVE, """ and array_uuid("--detail", live["real_dev"]) == pending.get("new_uuid"):""", ":", True),
    # An array of another pool has the name of the emptied zone.
    ("emptied_remove_names_an_array_of_another_pool", REMOVE, "    _require_own_name(zone)\n    if pending[", "    if pending[", True),
    ("emptied_and_so_does_the_repair", REMOVE, "            _require_own_name(zone)\n    fault", "            pass\n    fault", True),
    # A drive that can be read but takes no write.
    ("emptied_a_drive_that_takes_no_write_is_told", REMOVE, """            _clear_slice(member["part_path"])""", """            run_cmd(["mdadm", "--zero-superblock", member["part_path"]])""", True),
    ("emptied_also_when_the_new_array_is_made_again", REMOVE, """            _clear_slice(m["part_path"])""", """            run_cmd(["mdadm", "--zero-superblock", m["part_path"]])""", True),
    ("emptied_a_split_tells_it_too", RUN, """                raise takes_no_write(error, "run relayout again: it splits the zone without that drive") from error""", "                raise", True),
    ("emptied_the_advice_says_when_not_to_unplug", "transcend_sys.py", "unplug that drive and {way_on}. {NOT_TOO_MANY}", "unplug that drive and {way_on}", True),
    # Another drive dropped out after md had filled a slice that an earlier removal had released, and before the repair saved that.
    ("emptied_a_filled_slice_ends_that_repair", "transcend_reclaim.py", """        if path in active and quarantine._sync_slots(live["real_dev"], {path}, zone["raid_devices"]):\n            return _complete(state, claimant, save)\n""", "", True),
    ("emptied_one_that_md_still_fills_does_not", "transcend_reclaim.py", """        if path in active and quarantine._sync_slots(live["real_dev"], {path}, zone["raid_devices"]):\n""", "        if path in active:\n", True),
    ("emptied_and_one_that_is_out_neither", "transcend_reclaim.py", """        if path in active and quarantine._sync_slots(""", """        if quarantine._sync_slots(""", True),
    # Another drive dropped out before the repair takes a slice that an earlier removal has released.
    ("emptied_one_released_slice_is_not_enough_for_two", "transcend_reclaim.py", """    if live["degraded"] > 1:\n        return False""", """    if False:\n        return False""", True),
    ("emptied_a_drive_that_is_to_leave_can_be_away_too", REMOVE, """        if member["part_path"].endswith("#detached-" + did):""",
     """        if member["part_path"].endswith("#detached-" + did) and did != pending.get("drive_id"):""", True),
    ("emptied_no_replace_is_named_beside_a_removal", "transcend_reclaim.py", """(fallback.get("recovery_uuid") or state.get("pending_remove")):""", """fallback.get("recovery_uuid"):""", True),
    # The power failed while the repair of an emptied zone cleared its slices, or before it saved the zone that it had built.
    ("emptied_the_rest_of_the_slices_is_let_go_first", REMOVE, "    stop_unfinished_arrays(sorted(own), lambda part: part in own or part in left_slices(state))\n", "", True),
    ("emptied_also_with_a_replaced_drives_slice", REMOVE, "lambda part: part in own or part in left_slices(state))", "lambda part: part in own)", True),
    ("emptied_but_not_with_a_strange_one", REMOVE, "lambda part: part in own or part in left_slices(state))", "lambda part: True)", True),
    ("emptied_a_zone_needs_only_the_drives_it_is_built_on", REBIND, """if journal.get("recovery_member_ids")}""", "if False}", True),
    ("emptied_the_repair_after_a_reclaim_too", REBIND, """(state.get("pending_reclaim") or {}).get("fallback") or {})""", "{})", True),
    ("emptied_every_other_zone_needs_all_that_it_lists", REBIND, """built_on.get(zone["zone_idx"], [member["drive_id"]])""", """next(iter(built_on.values()), [member["drive_id"]])""", True),
    # An earlier version left what is on record of a loss with the UUID of the array before.
    ("emptied_assemble_puts_old_records_right", OPS, "        alias_warnings = recovery_names.renew(state, _active_md_members, alias_warnings)\n", "", True),
    ("emptied_and_saves_them", OPS, """        alias_warnings = recovery_names.renew(state, _active_md_members, alias_warnings)
        retired.replay_retired(state)
        save_state(state_dir, pool, state)
""", """        retired.replay_retired(state)
        save_state(state_dir, pool, state)
        alias_warnings = recovery_names.renew(state, _active_md_members, alias_warnings)
""", True),
    ("emptied_what_an_old_record_caused_is_no_warning_any_more", NAMES, """                warnings = [text for text in warnings if not""", """                _ = [text for text in warnings if not""", True),
    ("emptied_but_other_warnings_stay", NAMES, """text.startswith(f"zone {zone['zone_idx']} name binding deferred: ")]""", """text.startswith(f"zone {zone['zone_idx']}")]""", True),
    ("emptied_an_old_array_that_cannot_be_stopped_is_a_warning", "transcend_rebuild_alias.py", """            try:
                free_names(state, [zone["md_path"]], waiting=True)
""", """            free_names(state, [zone["md_path"]], waiting=True)
            try:
""", True),
    ("emptied_with_names_on_record_the_new_disk_is_no_stranger", OPS, "{rebuild_alias.strange_array(replacing.with_joining(state, zone)) or error}", "{rebuild_alias.strange_array(zone) or error}", True),
    ("emptied_old_records_of_a_foreign_array_stay", NAMES, "            if active and active <= {", "            if active or active <= {", True),
    ("emptied_old_records_of_an_array_without_members_stay", NAMES, "            if active and active <= {", "            if active <= {", True),
    ("emptied_old_records_of_another_shape_stay", NAMES, """ or (live["level"], live["raid_disks"]) != (zone["raid_level"], zone["raid_devices"]):
            continue
        try:""", ":\n            continue\n        try:", True),
    ("emptied_records_that_are_right_stay", NAMES, "        if not completed_identity_error(state, zone, live) or (", "        if (", True),
    ("emptied_old_records_that_stay_are_told", NAMES, """            warnings = [*warnings, f"zone {zone['zone_idx']}: what is on record""", """            _ = [*warnings, f"zone {zone['zone_idx']}: what is on record""", True),
    ("emptied_without_a_record_there_is_nothing_to_look_at", NAMES, """ if _receipt_parts(state, zone) else {"present": False}""", "", True),
    # The machine was started again while the removal built the zone.
    ("emptied_an_array_that_cannot_start_is_made_again", REMOVE, AGAIN, AGAIN.replace("""(None in signatures.values() or not live["present"])""", "None in signatures.values()"), True),
    ("emptied_that_is_no_error", REMOVE, ASSEMBLED, "check=True)\n", True),
    ("emptied_but_it_is_one_when_btrfs_can_have_it", REMOVE, ASSEMBLED, "check=False)\n", True),
    ("emptied_its_slices_are_let_go_first", REMOVE, LET_GO, "    pass  # udev has", True),
    ("emptied_those_of_one_that_was_half_made_too", REMOVE, "    stop_unused_arrays(paths)  # when the machine", "    pass  # when the machine", True),
    ("emptied_and_when_it_is_made_again", REMOVE, """signatures, live, registered)\n        _prepare_blank_rebuild(state, old, pending, signatures, registered)\n""", "signatures, live, registered)\n", True),
    # Another disk has got the name of a slice since that one was checked.
    ("emptied_all_slices_are_looked_at_before_the_array_is_made", REMOVE, """        _last_look(pending, target["members"])\n""", "", True),
    ("emptied_and_before_the_repair_makes_it", REMOVE, "    _last_look(pending, surv_members)\n", "", True),
    ("emptied_and_before_what_a_former_try_left_is_cleared", "transcend_recovery_successor.py",
     """            removal._last_look(pending, [{"drive_id": did, "part_path": path}])  # inspect() has looked at the others since\n""", "", True),
    ("emptied_not_only_the_first_one", REMOVE, LOOKED, LOOKED.replace("in members", "in members[:1]"), True),
    ("emptied_and_the_first_one_too", REMOVE, LOOKED, LOOKED.replace("in members", "in members[1:]"), True),
    ("emptied_what_is_not_reported_is_not_written_to", REMOVE, OTHERS, OTHERS.replace("!= saved", "not in (None, saved)"), True),
    ("emptied_without_identities_on_record_it_goes_on", REMOVE, OTHERS, OTHERS.replace("saved and ", ""), True),
]
