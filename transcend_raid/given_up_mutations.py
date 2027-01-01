"""Planted faults for slices that the pool goes on without (test_given_up.py), and for arrays that were started before all their slices were there."""

HERE, OPS, WRITE, ASSEMBLE = "transcend_given_up.py", "transcend_ops.py", "transcend_last_write.py", "transcend_assemble.py"
RETIRED = ' if drive.get("status") in rebuild_alias.RETIRED_STATUSES}'
OLD_ARRAYS = "    if start:\n        _stop_old_arrays(useless)\n"
WAITS = "    for device in storage.inactive_arrays_holding([path]):\n        storage.stop_md_zone(device)\n"
LOOKS = "            with suppress(TranscendSysError):\n                start.look_at(others - set(storage.running_members(device)))\n"
STOPS = "            with suppress(TranscendSysError):\n                storage.stop_md_zone(device)\n                continue\n"
OUT = "            if path not in storage.running_members(device):\n                break\n"
SAME = "now[dirty.SLICE] == before[dirty.SLICE] and "
ONE_BY_ONE = "        with suppress(TranscendSysError):\n            _take_out(path, start, "
OTHERS = "unused - gone, held=not start)"
HELD = "storage.inactive_arrays_holding([path]) or storage.running_arrays_holding([path])"
COMMAND, START = "        given_up.keep_out(state, loop_only)\n    for zone in [] if", "    warnings.extend(given_up.keep_out(state, loop_only, rows, start=start))\n"
CHECK, FREE = "    if not busy:\n        _keep_out_given_up(pool, state_dir, loop_only)\n", '        if free and _is_mounted(state["mountpoint"]):\n            given_up'
NO_POOL = "    if not os.path.exists(state_file_path(state_dir, pool)):\n        return  # and leave no lock file for a pool that does not exist\n"
EARLY = "os.path.realpath(path) not in (device, path) or "
WHOLE = "    if set(slices) <= members or not _unwritten(device):\n"
NEWEST = '        if zone["zone_idx"] in behind:\n            _require_newest('
LATE = "        start.look_at(set(current) - set(running_members(device)))\n"
IN_USE = "    with suppress(TranscendSysError):\n" + LATE
DIRTY, SYS = "transcend_dirty_start.py", "transcend_sys.py"
BITS = "if head[HEAD + number // 8] >> number % 8 & 1)"
AGAIN = "    if start and (places := sorted({place for part in members for place in start.late.pop(part, ())})):\n        start.notes += "
ONE = "        if len(current) == 1:\n            start.with_one(current[0])\n"

GIVEN_UP_MUTATIONS = [
    # Which slices.
    ("given_up_a_drive_that_was_replaced", HERE, RETIRED, " if False}", True),
    ("given_up_a_drive_in_service_is_none", HERE, RETIRED, "}", True),
    ("given_up_a_disk_that_was_tried_before", HERE, ".union(tried)", "", True),
    ("given_up_costs_other_pools_no_look", HERE, "    if not unused:\n        return []\n", "", True),
    ("given_up_a_slice_that_a_zone_lists_is_none", HERE, '["partitions"]} - used\n', '["partitions"]}\n', True),
    ("given_up_nor_one_that_is_joining", HERE, 'replacing.with_joining(state, zone)["members"]', 'zone["members"]', True),
    ("given_up_only_loop_devices_with_loop_only", HERE, ' if not loop_only or row["path"].startswith("/dev/loop")', "", True),
    ("given_up_all_disks_without_it", HERE, "if not loop_only or row", "if row", True),
    ("given_up_the_start_has_looked_already", HERE, "rebind._partition_inventory() if rows is None else rows", "rebind._partition_inventory()", True),
    ("given_up_only_superblocks_of_md", HERE, " if block[dirty.MAGIC] == dirty.MD_MAGIC", "", True),
    # Those of drives that the pool still uses.
    ("still_used_their_slices_count_too", HERE, f"_attached(state, rows, {OTHERS}", "{}", True),
    ("still_used_only_in_the_arrays_of_the_zones", HERE, " if block[dirty.ARRAY] in arrays})", "})", True),
    ("still_used_no_disk_has_to_read", HERE, OTHERS, "unused - gone)", True),
    ("still_used_at_a_start_all_count", HERE, OTHERS, "unused - gone, held=True)", True),
    ("still_used_in_an_array_that_runs", HERE, HELD, "storage.inactive_arrays_holding([path])", True),
    ("still_used_in_an_array_that_waits", HERE, HELD, "storage.running_arrays_holding([path])", True),
    ("still_used_those_given_up_always_count", HERE, "_attached(state, rows, gone)", "_attached(state, rows, gone, held=not start)", True),
    # What md had not finished.
    ("given_up_a_spare_is_unfinished", HERE, "number not in members or ", "", True),
    ("given_up_one_that_md_was_filling_is_unfinished", HERE, "(dirty.FILLING | REPLACING)", "REPLACING", True),
    ("given_up_one_that_was_to_replace_another_is_unfinished", HERE, "(dirty.FILLING | REPLACING)", "dirty.FILLING", True),
    ("given_up_a_complete_slice_is_never_cleared", HERE, " and _unfinished(now)", "", True),
    ("given_up_only_the_slice_that_was_seen_is_cleared", HERE, SAME, "", True),
    ("given_up_never_by_force", HERE, '"--zero-superblock", path]', '"--zero-superblock", "--force", path]', True),
    ("given_up_a_slice_of_an_old_array_is_not_cleared", HERE, "for path in useless if left[path][dirty.ARRAY] in arrays)", "for path in useless)", True),
    # What a complete slice has.
    ("given_up_a_complete_slice_is_taken_out", HERE, " or _others_have_it(block, own.values())", "", True),
    ("given_up_one_that_has_more_is_left", HERE, " or _others_have_it(block, own.values())", " or True", True),
    ("given_up_its_own_number_shows_nothing", HERE, " - {number}", "", True),
    ("given_up_only_those_that_it_shows_in_service", HERE, "members & there - {number}", "there - {number}", True),
    ("given_up_only_those_that_are_there", HERE, "members & there - {number}", "members - {number}", True),
    ("given_up_only_those_that_md_had_finished", HERE, " and not _unfinished(other)", "", True),
    ("given_up_only_those_of_the_same_array", HERE, "if other[dirty.ARRAY] == block[dirty.ARRAY] and", "if", True),
    ("given_up_with_parity_one_is_not_enough", HERE, 'storage.members_needed(f"raid{level}", width)', "1", True),
    ("given_up_as_many_as_the_array_needs", HERE, ">= storage.members_needed", "> storage.members_needed", True),
    # Arrays that have nothing else.
    ("given_up_old_arrays_are_stopped", HERE, OLD_ARRAYS, "", True),
    ("given_up_old_arrays_only_at_a_start", HERE, OLD_ARRAYS, "    _stop_old_arrays(useless)\n", True),
    ("given_up_an_array_with_anything_else_is_left", HERE, "if rebuild_alias.members_of(device) <= slices:", "if True:", True),
    ("given_up_old_arrays_that_wait", HERE, "[*storage.inactive_arrays_holding(slices), *", "[*", True),
    ("given_up_old_arrays_that_run", HERE, ", *storage.running_arrays_holding(slices)]:", "]:", True),
    ("given_up_an_old_array_in_use_ends_nothing", HERE, "            with suppress(TranscendSysError):\n                storage.stop_md_zone(device)\n\n",
     "            storage.stop_md_zone(device)\n\n", True),
    # The array of the zone.
    ("given_up_an_array_that_waits_is_stopped", HERE, WAITS, "", True),
    ("given_up_at_a_start_the_array_is_stopped", HERE, STOPS, "", True),
    ("given_up_while_the_pool_runs_it_is_not", HERE, STOPS, STOPS.replace("\n    ", "\n").replace("    ", "", 1), True),
    ("given_up_one_in_use_goes_on_without_it", HERE, STOPS, "            storage.stop_md_zone(device)\n            continue\n", True),
    ("given_up_what_came_too_late_is_read_before", HERE, LOOKS, "", True),
    ("given_up_only_what_came_too_late", HERE, "others - set(storage.running_members(device))", "others", True),
    ("given_up_only_what_belongs_to_the_array", HERE, " if block[dirty.ARRAY] == left[path][dirty.ARRAY]})", "})", True),
    ("given_up_also_when_that_cannot_be_read", HERE, LOOKS, "            start.look_at(others - set(storage.running_members(device)))\n", True),
    ("given_up_a_stopped_array_needs_no_more", HERE, "                continue\n        if storage", "        if storage", True),
    ("given_up_one_that_the_array_needs_stays", HERE, "        if storage.needs_member(device, path):\n            continue\n", "", True),
    ("given_up_md_lets_go_of_a_failed_member_only", HERE, '        run_cmd(["mdadm", "--manage", device, "--fail", path], check=False)\n', "", True),
    ("given_up_md_can_need_a_while", HERE, "TRIES, PAUSE_S = 20, 0.5", "TRIES, PAUSE_S = 1, 0.5", True),
    ("given_up_until_it_is_out", HERE, OUT, "", True),
    ("given_up_with_a_pause", HERE, "            time.sleep(PAUSE_S)\n", "", True),
    ("given_up_one_that_stays_does_not_end_it", HERE, ONE_BY_ONE, "        if True:\n            _take_out(path, start, ", True),
    ("given_up_the_user_is_told", HERE, '"] if joined else []', '"][:0]', True),
    ("given_up_every_one_is_named", HERE, "{', '.join(joined)}", "{joined[0]}", True),
    ("given_up_as_many_as_there_are", HERE, "{'it' if len(joined) == 1 else 'them'}", "it", True),
    ("given_up_only_of_what_was_in_an_array", HERE, "for path in ours if storage.running_arrays_holding([path])]", "for path in ours]", True),
    # Who asks for it.
    ("given_up_a_command_that_changes_the_pool", OPS, COMMAND, "    for zone in [] if", True),
    ("given_up_a_command_that_only_reads_does_not", OPS, COMMAND, "    given_up.keep_out(state, loop_only)\n    for zone in [] if", True),
    ("given_up_the_start", OPS, START, "", True),
    ("given_up_the_start_tells", OPS, START, "    given_up.keep_out(state, loop_only, rows, start=start)\n", True),
    ("given_up_the_start_stops_arrays", OPS, START, START.replace(", start=start", ""), True),
    ("given_up_the_health_check", OPS, CHECK, "", True),
    ("given_up_the_health_check_not_beside_a_command", OPS, CHECK, "    _keep_out_given_up(pool, state_dir, loop_only)\n", True),
    ("given_up_the_health_check_with_the_lock", OPS, FREE, FREE.replace("free and ", ""), True),
    ("given_up_the_health_check_of_a_mounted_pool", OPS, FREE, "        if free:\n            given_up", True),
    ("given_up_the_health_check_leaves_no_lock_file", OPS, NO_POOL, "", True),
    ("given_up_the_health_check_goes_on_after_an_error", OPS, "with suppress(TranscendSysError, OSError), pool_lock(", "with suppress(OSError), pool_lock(", True),
    ("given_up_the_health_check_goes_on_without_a_disk", OPS, "with suppress(TranscendSysError, OSError), pool_lock(", "with suppress(TranscendSysError), pool_lock(", True),
    # Arrays that were started before all their slices were there.
    ("early_the_array_is_started_again", ASSEMBLE, ' or _stop_early(path, live["real_dev"], verified, start)', "", True),
    ("early_not_when_another_has_the_name", ASSEMBLE, EARLY, "", True),
    ("early_also_when_no_link_leads_to_it", ASSEMBLE, EARLY, "os.path.realpath(path) != device or ", True),
    ("early_an_outdated_slice_is_not_missing", ASSEMBLE, "    current = [part for part in verified if part not in start.old]\n", "    current = [*verified]\n", True),
    ("early_one_in_use_goes_on", ASSEMBLE, IN_USE, "    if True:\n" + LATE, True),
    ("early_one_in_use_is_not_started_again", ASSEMBLE, "        return True\n    return False\n", "        return True\n    return True\n", True),
    ("early_a_whole_array_costs_no_look", WRITE, WHOLE, "    if not _unwritten(device):\n", True),
    ("early_not_after_md_has_written", WRITE, WHOLE, "    if set(slices) <= members:\n", True),
    ("early_only_a_current_slice_is_missing", WRITE, "_array(0, writes).current for writes in", "writes for writes in", True),
    ("early_only_one_of_the_same_array", WRITE, "rows.keys() - members and rows.keys() & members", "rows.keys() - members", True),
    # Where the slices can differ since the power failed.
    ("again_md_is_told_the_places", ASSEMBLE, AGAIN + "compare_again(device, places)\n", "", True),
    ("again_only_when_there_are_some", ASSEMBLE, AGAIN, AGAIN.replace(")})):", ")})) is not None:"), True),
    ("again_those_of_the_late_slices", ASSEMBLE, LATE, "        start.look_at(set(current))\n", True),
    ("again_only_of_slices_that_the_array_has", ASSEMBLE, AGAIN, AGAIN.replace("part in members", "part in [*start.late]"), True),
    ("again_each_slice_counts_once", ASSEMBLE, "start.late.pop(part, ())", "start.late.get(part, ())", True),
    ("again_a_slice_that_cannot_be_read_stays_out", ASSEMBLE, IN_USE, LATE.replace("        start", "    start") + "    with suppress(TranscendSysError):\n", True),
    ("again_the_bits_follow_the_head", DIRTY, BITS, BITS.replace("HEAD + ", ""), True),
    ("again_every_place_has_one_bit", DIRTY, BITS, BITS.replace(" >> number % 8 & 1", ""), True),
    ("again_the_lowest_bit_is_the_first", DIRTY, BITS, BITS.replace("number % 8", "7 - number % 8"), True),
    ("again_only_places_that_exist", DIRTY, "for number in range(_places(head))", "for number in range(8 * _parts(_places(head), 8))", True),
    ("again_an_array_can_be_without_a_bitmap", DIRTY, "        if len(block) > SUPERBLOCK:\n            head", "        if True:\n            head", True),
    ("again_the_superblock_says_where_it_is", DIRTY, 'head = block[int.from_bytes(block[BITMAP], "little") * 512:]', "head = block[SUPERBLOCK:]", True),
    ("again_a_gap_ends_a_row", SYS, "if runs and place == runs[-1][1] + 1:", "if runs and place > runs[-1][1]:", True),
    ("again_places_in_a_row_are_one", SYS, "if runs and place == runs[-1][1] + 1:", "if False:", True),
    ("again_all_rows", SYS, "range(0, len(runs), 100)", "range(0, 1)", True),
    ("again_a_page_at_a_time", SYS, "in runs[at:at + 100]), encoding", "in runs[at:]), encoding", True),
    ("again_an_error_is_told", SYS, '    except OSError as error:\n        return [f"the members of', '    except ZeroDivisionError as error:\n        return [f"the members of', True),
    ("again_the_user_sees_it", ASSEMBLE, "        start.notes += compare_again(", "        compare_again(", True),
    ("half_a_mirror_is_remembered", ASSEMBLE, ONE, "", True),
    ("half_a_mirror_and_not_a_whole_one", ASSEMBLE, ONE, ONE.replace("len(current) == 1", "True"), True),
    ("half_a_mirror_beside_an_outdated_slice", ASSEMBLE, ONE, ONE.replace("len(current)", "len(verified)"), True),
    ("half_a_mirror_only_at_a_start", ASSEMBLE, "    if start:\n        start.same(current)\n" + ONE, "    start and start.same(current)\n" + ONE.replace("    if", "if").replace("    start", "start"), True),
    ("half_a_mirror_is_put_back", DIRTY, ", *((_put_back, *row) for row in self.halves)]:", "]:", True),
    ("half_a_mirror_that_was_being_written_to", DIRTY, "            if before[part][EQUAL] != EVERYWHERE:\n", "            if True:\n", True),
    ("half_a_mirror_that_cannot_be_read_is_no_error", DIRTY, "        with suppress(TranscendSysError):  # md cannot use this slice either\n", "        if True:\n", True),
    # The slice with the newest state.
    ("newest_state_on_a_slice_that_looks_old", WRITE, "if why == OLD_COPY]:", "if False]:", True),
    ("newest_state_only_on_such_a_slice", WRITE, "if why == OLD_COPY]:", "]:", True),
    ("newest_state_only_of_a_mirror", WRITE, "if level == 1 and (", "if (", True),
    ("newest_state_where_the_array_begins", WRITE, "_saved_state(slices[did], start * 512)", "_saved_state(slices[did])", True),
    ("newest_state_can_be_one_behind", WRITE, "start * 512) or 0) >= newest:", "start * 512) or 0) > newest:", True),
    ("newest_state_only_when_the_zone_is_behind", WRITE, NEWEST, "        if True:\n            _require_newest(", True),
]
