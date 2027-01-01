"""Fault arms for test_full_pools.py: a zone on three drives of a nearly full pool that survives two failures gets a fourth drive, and what room a repair needs. The last value
says that the arm has to be noticed."""

OPS, EXT = "transcend_ops.py", "transcend_ops_ext.py"
GROWS = """    return z["raid_level"] != "raid1" or z["raid_devices"] == 2\n"""
MOST = """    most = int((usage["device_size_bytes"] - z["usable_bytes"]) * share)\n"""
SAYS = """{-(-missing // 1024 ** 2)} MiB more are free, then {again}")\n"""
AGAIN = """    again = f"run {replacing.kind(journal)} again. Until it has ended, the pool takes no other change" if journal else "run add again"\n"""
ALONE = """    if btrfs_device_count(mountpoint) < 2:\n        raise TranscendSysError(f"zone {z['zone_idx']} cannot take"""
SYNC = """    run_cmd(["btrfs", "filesystem", "sync", mountpoint], timeout=operation_timeout_seconds())\n"""
SPARE = "    missing = _bytes_to_free(z, mountpoint, 0.97)\n"
RECREATE = """    recreate = not _grows_in_place(z) or not _bytes_to_free(z, mountpoint, 0.90) and btrfs_device_count(mountpoint) >= 2\n"""
OLD_PLAN = """    if progress.get("phase") == "decided" and progress["path"] == "grow" and not _grows_in_place(z):\n"""
RAN_OUT = """        if not _grows_in_place(zone):\n            raise _too_full("""
MORE = """max(_bytes_to_free(zone, mountpoint, 0.90), zone["usable_bytes"] // 10)"""
BEGIN = """    if not unlock_zones:  # an opened zone gives room\n        _require_room(state, covered[0])\n"""
STEPS = """    return slots + [step for step in _add_steps(plan["covered"], plan["unlock_zones"]) if step["zone_idx"] not in old_idxs]\n"""

FULL = """        if not str(error).rstrip().casefold().endswith(": no space left on device"):\n            raise\n"""

BOUND = """    return replace(loss, post_reprotect_usable_bytes=min(loss.post_reprotect_usable_bytes, total), safe_reprotect_ceiling_bytes=min(loss.safe_reprotect_ceiling_bytes, room))\n"""
EMPTIED = """        if width < len(zone["members"]) or zone["zone_idx"] in emptied:\n"""
AS_IT_IS = """not in blocked for m in zone["members"]), zone["usable_bytes"]\n"""
TURNS = """    rows.sort(key=lambda row: (not row[1], -row[0]["zone_idx"]))\n"""

FULL_POOL_MUTATIONS = [
    ("room_is_that_of_the_zones_that_the_pool_has", OPS, BOUND, "    return loss\n", True),
    ("room_a_refusal_names_the_limit", OPS, "ceiling={int(loss_view.safe_reprotect_ceiling_bytes * margin)}", "ceiling={loss_view.safe_reprotect_ceiling_bytes}", True),
    ("room_a_zone_that_stays_is_not_emptied", OPS, EMPTIED, "        if True:\n", True),
    ("room_a_zone_that_stays_holds_what_it_does", OPS, AS_IT_IS,
     AS_IT_IS.replace("""zone["usable_bytes"]""", """compute_zone_usable(zone["span_bytes"], *select_zone_geometry(len(zone["members"]), state["redundancy"]))"""), True),
    ("room_a_zone_that_loses_a_slice_is_emptied", OPS, EMPTIED, EMPTIED.replace("""width < len(zone["members"]) or """, ""), True),
    ("room_and_one_that_lacks_a_slice_is_too", OPS, EMPTIED, EMPTIED.replace(""" or zone["zone_idx"] in emptied""", ""), True),
    ("room_zones_that_are_given_up_come_last", OPS, TURNS, TURNS.replace("not row[1], ", ""), True),
    ("room_the_highest_zone_comes_first", OPS, TURNS, TURNS.replace("-row", "row"), True),
    ("room_is_needed_on_the_way_and_not_only_at_the_end", OPS, "    room = convert.room(state, rows) if rows else total\n", "    room = total\n", True),
    ("room_a_conversion_leaves_a_margin_too", OPS, "int(convert.room(state, rows) * margin)", "convert.room(state, rows)", True),
    ("room_a_repair_names_the_zones_it_empties", OPS, "margin=margin, emptied=degraded_idxs)", "margin=margin)", True),
    ("room_and_again_before_each_zone", OPS, "margin=margin, emptied=idxs)", "margin=margin)", True),
    ("room_a_repair_that_a_conversion_ends_names_them", OPS, "margin=margin, emptied=degraded)", "margin=margin)", True),
    ("room_a_loss_comes_on_top_of_what_is_degraded_now", OPS, """{view["zone_idx"] for view in views if view["degraded"]}""", "set()", True),
    ("full_a_removal_says_what_to_do", "transcend_remove_resume.py", FULL, "        raise\n", True),
    ("full_a_removal_says_so_only_then", "transcend_remove_resume.py", FULL, "", True),
    ("full_a_mirror_of_three_is_emptied", OPS, GROWS, "    return True\n", True),
    ("full_a_mirror_of_two_grows_in_place", OPS, GROWS, """    return z["raid_level"] != "raid1"\n""", True),
    ("full_the_data_has_to_fit_in_the_other_zones", OPS, MOST, MOST.replace(""" - z["usable_bytes"]""", " - 0"), True),
    ("full_it_asks_for_enough", OPS, SAYS, SAYS.replace("-(-missing // 1024 ** 2)", "missing // 1024 ** 2"), True),
    ("full_it_names_the_command_to_run", OPS, AGAIN, AGAIN.replace("{replacing.kind(journal)}", "add"), True),
    ("full_it_says_that_a_repair_waits_too", OPS, AGAIN, AGAIN.replace(". Until it has ended, the pool takes no other change", ""), True),
    ("full_a_single_zone_cannot_be_emptied", OPS, ALONE, ALONE.replace("< 2", "< 1"), True),
    ("full_what_was_just_deleted_does_not_count", OPS, SYNC, "", True),
    ("full_a_busy_pool_gets_time_for_that", OPS, SYNC, SYNC.replace(", timeout=operation_timeout_seconds()", ""), True),
    ("full_a_little_room_is_enough", OPS, SPARE, SPARE.replace("0.97", "0.90"), True),
    ("full_but_some_is_needed", OPS, SPARE, SPARE.replace("0.97", "1.0"), True),
    ("full_it_never_plans_what_mdadm_refuses", OPS, RECREATE, RECREATE.replace("not _grows_in_place(z) or ", ""), True),
    ("full_a_plan_that_mdadm_refuses_is_made_anew", OPS, OLD_PLAN, OLD_PLAN.replace("if progress", "if False and progress"), True),
    ("full_no_other_plan_is_made_anew", OPS, OLD_PLAN, OLD_PLAN.replace(""" and progress["path"] == "grow\"""", ""), True),
    ("full_btrfs_ran_out_of_space", OPS, RAN_OUT, RAN_OUT.replace("if not", "if False and not"), True),
    ("full_it_asks_for_more_then", OPS, MORE, "_bytes_to_free(zone, mountpoint, 0.90)", True),
    ("full_and_for_as_much_as_a_zone_that_can_grow", OPS, MORE, """zone["usable_bytes"] // 10""", True),
    ("full_add_looks_before_it_begins", OPS, BEGIN, "", True),
    ("full_unless_it_opens_a_zone_first", OPS, BEGIN, BEGIN.replace("if not unlock_zones", "if True"), True),
    ("full_a_failing_drive_can_be_replaced_first", EXT, STEPS, STEPS.replace("return slots + [", "return [").replace("old_idxs]", "old_idxs] + slots"), True),
    ("full_opened_zones_come_before_the_others", EXT, STEPS, STEPS.replace("""in _add_steps(plan["covered"], plan["unlock_zones"])""",
                                                                         """in sorted(_add_steps(plan["covered"], plan["unlock_zones"]), key=lambda s: s["part_num"])"""), True),
]
