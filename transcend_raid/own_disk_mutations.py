"""Fault arms for test_own_disk_back.py: the disk of a missing drive comes back with nothing of the pool on it, with its old slices, or while a copy has
the drive's place."""

OPS, EXT, REBIND, OLD, CLI = "transcend_ops.py", "transcend_ops_ext.py", "transcend_rebind.py", "transcend_old_arrays.py", "transcendraid.py"
SAME = "    if old_active if own_disk else old_same_hw:\n"
LEAVES = "_leave_own_disk(state, old_drive, real_new)\n"
PUT_OUT = """return array.runs and here <= array.failed and all({row.user for row in _records("/dev/" + name, saved)} == {given_up} for name in here)"""
SYS = "transcend_sys.py"
WORDS = 'return set(fh.readline().strip().split(","))'
SERVES = 'if member_words(member) & {"in_sync", "faulty"} == {"in_sync"} and (member / "block" / "dev").exists()}'
SERIALS = "known.isdisjoint(replacing.disk_partuuids(real_new).values())"
ASKED = 'asked = mounted and not any(name.startswith("pending_") and value for name, value in state.items())'
OUT = 'out = view["status"] == "online" and slices or view["status"] == "failed" and _drive_present(path)'
IDLE = """idle = all(active.get(idx) and os.path.realpath(m["part_path"]) not in active[idx] for idx, m in slices.items())"""

OWN_DISK_MUTATIONS = [
    ("own_disk_of_a_missing_drive_is_taken", EXT, 'attached = "#detached-" not in old_drive["path"]', "attached = True", True),
    ("own_disk_of_an_attached_drive_is_refused", EXT, 'attached = "#detached-" not in old_drive["path"]', "attached = False", True),
    ("own_disk_of_a_drive_whose_copy_serves_is_free", REBIND, "    _note_serials(used, resolved, rows)\n", "", True),
    ("own_disk_the_listing_has_the_serials", REBIND, 'PARTUUID,SERIAL"', 'PARTUUID"', True),
    ("own_disk_a_disk_that_shows_no_serial_changes_nothing", REBIND, 'for row in rows if row.get("serial")}', 'for row in rows if "serial" in row}', True),
    ("own_disk_add_points_to_replace", OPS, '            if "#detached-" in d["path"]:\n                way =', '            if False:\n                way =', True),
    ("own_disk_add_says_only_of_a_missing_drive_that_it_is", OPS, '            if "#detached-" in d["path"]:\n                way =', '            if True:\n                way =', True),
    ("own_disk_add_says_how_an_attached_drive_is_built_again", OPS, '            elif d["path"] == real:\n', "            elif False:\n", True),
    ("own_disk_add_says_it_only_of_the_drives_own_node", OPS, '            elif d["path"] == real:\n', "            else:\n", True),
    ("own_disk_add_says_it_before_it_looks_at_the_disk", OPS, '    _refuse_disk_of_pool(state, os.path.realpath(device), "", pool)\n', "", True),
    ("own_disk_add_knows_the_disk_by_its_serial_number", OPS, "    _refuse_disk_of_pool(state, real, serial, pool)\n", "", True),

    # The drive was away while the pool was used, and has its old slices.
    ("own_disk_in_service_is_refused", EXT, SAME, "    if False if own_disk else old_same_hw:\n", True),
    ("own_disk_that_no_zone_uses_is_taken", EXT, SAME, "    if True if own_disk else old_same_hw:\n", True),
    ("own_disk_another_one_with_its_serial_number_is_refused", EXT, SAME, "    if own_disk and old_active:\n", True),
    ("own_disk_is_wiped_only_with_consent", EXT, "    if own_disk and not force_wipe:\n", "    if False:\n", True),
    ("own_disk_consent_reaches_the_check", EXT, 'pool, helpers["active_md_members"], force_wipe)\n    old_online', 'pool, helpers["active_md_members"])\n    old_online', True),
    ("own_disk_consent_reaches_the_check_of_a_moved_replace", EXT, 'pool, helpers["active_md_members"], force_wipe)\n    end =', 'pool, helpers["active_md_members"])\n    end =', True),
    ("own_disk_the_drive_counts_as_away", EXT, "    " + LEAVES + "    previous_status", "    previous_status", True),
    ("own_disk_the_drive_counts_as_away_in_a_moved_replace", EXT, "        " + LEAVES, "        pass\n", True),
    ("own_disk_only_that_drive_counts_as_away", REBIND, 'if ref["drive_id"] == drive_id]\n    drive["path"]', ']\n    drive["path"]', True),
    ("own_disk_the_path_of_the_drive", REBIND, '    drive["path"] = _detached(drive["path"], drive_id)\n', "", True),
    ("own_disk_the_paths_of_its_partitions", REBIND, '    for ref in (*drive["partitions"], *slices):\n', "    for ref in slices:\n", True),
    ("own_disk_the_paths_of_its_slices", REBIND, '    for ref in (*drive["partitions"], *slices):\n', '    for ref in drive["partitions"]:\n', True),
    ("own_disk_the_paths_of_its_tails", REBIND, ', *state["unprotected_tails"]) if ref["drive_id"] == drive_id]\n', ',) if ref["drive_id"] == drive_id]\n', True),
    ("own_disk_the_first_look_is_told", EXT, "_look_at_target(state, old_target, new_device, **asked)", "_look_at_target(state, None, new_device, **asked)", True),
    ("own_disk_release_is_told", EXT, "_free_target(state, old_target, real_new, **asked)", "_free_target(state, None, real_new, **asked)", True),
    ("own_disk_the_first_look_is_told_in_a_moved_replace", EXT, '_look_at_target(state, journal["old_id"], new_device, **asked)', "_look_at_target(state, None, new_device, **asked)", True),
    ("own_disk_release_is_told_in_a_moved_replace", EXT, '_free_target(state, journal["old_id"], real_new, **asked)', "_free_target(state, None, real_new, **asked)", True),
    ("own_disk_the_drive_can_be_named_by_its_path", EXT, 'if wanted in (d["drive_id"], d["path"]) and', 'if wanted == d["drive_id"] and', True),
    ("own_disk_a_drive_that_has_left_is_not_given_up", EXT, """ and d.get("status") not in ("removed", "replaced")]\n    return old_arrays.GivenUp""", "]\n    return old_arrays.GivenUp", True),
    ("own_disk_the_given_up_drive_may_have_slices", OLD, "if row.in_service and row.user != given_up:", "if row.in_service:", True),
    ("own_disk_not_while_an_array_runs_with_them", OLD, "if row.listed and os.path.basename(node) in running:", "if False:", True),
    ("own_disk_an_old_array_that_was_started_does_not_count", OLD, "if row.listed and os.path.basename(node) in running:", "if os.path.basename(node) in running:", True),
    ("own_disk_that_serves_a_zone_names_the_ways_back", OLD, "is still in use by {row.user}. {SERVES}", "is still in use by {row.user}; remove the drive from that pool", True),
    ("own_disk_ways_back_only_for_the_replaced_drive", OLD, "if row.in_service and row.user != given_up:", "if row.in_service and row.user != given_up and not given_up:", True),
    ("own_disk_that_a_zone_needs_is_not_to_be_detached", OLD, "if row.in_service and needed:", "if row.in_service and needed and os.path.basename(node) not in running:", True),
    ("own_disk_an_array_that_never_started_does_not_count", OLD, "for array in arrays.values() if array.runs for name", "for array in arrays.values() for name", True),
    # Some USB bridges give all their disks the same serial number.
    ("own_disk_a_partition_on_record_proves_it", EXT, SERIALS, "True", True),
    ("own_disk_without_one_the_serial_number_counts", EXT, SERIALS, "False", True),
    ("own_disk_a_partition_without_a_record_proves_nothing", EXT, 'for p in old_drive.get("partitions", []) if p.get("partuuid")}', 'for p in old_drive.get("partitions", [])}', True),
    ("own_disk_the_guid_in_any_case", EXT, 'known = {str(p["partuuid"]).lower()', 'known = {str(p["partuuid"])', True),
    ("own_disk_of_a_drive_that_is_attached_elsewhere_is_no_other_ones", EXT, "    if any(_drive_is_bound_to_target(d, real_new) for d in others) or (\n", "    if (\n", True),
    ("own_disk_of_another_drive_is_refused_before_a_removal_is_settled", EXT, "    _refuse_disk_of_another_drive(state, _find_drive_record(state, old_target), real_new, serial, pool)\n", "", True),

    # No zone may need it. Another drive can be out as well.
    ("own_disk_a_zone_may_need_it", OLD, "why_needed(*given_up)) if given_up", '"") if given_up', True),
    ("own_disk_that_a_zone_needs_is_refused", OLD, "            if row.in_service and needed:\n", "            if False:\n", True),
    ("own_disk_only_slices_that_the_pool_uses_are_needed", OLD, "            if row.in_service and needed:\n", "            if needed:\n", True),
    ("needed_its_own_slices_do_not_count", OLD, 'for m in zone["members"] if m["drive_id"] != drive_id}', 'for m in zone["members"]}', True),
    ("needed_only_zones_that_list_the_drive", OLD, 'if len(others) < len(zone["members"]) and len(there)', "if len(there)", True),
    ("needed_only_slices_of_the_zone_count", OLD, "there = others & (storage", "there = (storage", True),
    ("needed_as_many_as_the_level_asks_for", OLD, "len(there) < storage.members_needed", "len(there) <= storage.members_needed", True),
    ("needed_of_a_mirror", SYS, '{"raid1": 1, "raid5"', '{"raid1": 2, "raid5"', True),
    ("needed_of_a_raid5", SYS, '"raid5": width - 1, "raid6"', '"raid5": width - 2, "raid6"', True),
    ("needed_of_a_raid6", SYS, '"raid6": width - 2}', '"raid6": width - 1}', True),
    ("needed_of_an_unknown_level", SYS, '"raid6": width - 2}.get(level, width)', '"raid6": width - 2}.get(level, 1)', True),
    ("in_service_the_link_of_the_zone_is_followed", SYS, 'md = MD_SYSFS / os.path.basename(os.path.realpath(device)) / "md"\n    try:\n        state', 'md = MD_SYSFS / os.path.basename(device) / "md"\n    try:\n        state', True),
    ("in_service_in_no_array", SYS, '        state = (md / "array_state").read_text().strip()\n    except OSError:\n        return None\n    if state in',
     '        state = (md / "array_state").read_text().strip()\n    except KeyError:\n        return None\n    if state in', True),
    ("in_service_not_in_an_array_that_never_started", SYS, '    if state in ("clear", "inactive"):\n', '    if state == "clear":\n', True),
    ("in_service_not_in_an_array_that_was_taken_down", SYS, '    if state in ("clear", "inactive"):\n', '    if state == "inactive":\n', True),
    ("in_service_not_in_an_array_that_has_failed", SYS, '    if state == "broken":', "    if False:", True),
    ("in_service_not_what_was_put_out", SYS, SERVES, SERVES.replace('member_words(member) & {"in_sync", "faulty"} == {"in_sync"}', '"in_sync" in member_words(member)'), True),
    ("in_service_not_a_spare", SYS, SERVES, SERVES.replace('member_words(member) & {"in_sync", "faulty"} == {"in_sync"}', '"faulty" not in member_words(member)'), True),
    ("in_service_not_a_disk_that_is_gone", SYS, SERVES, SERVES.replace(' and (member / "block" / "dev").exists()', ""), True),
    ("in_service_a_member_that_is_going_away", SYS, WORDS + "  # one read, as in md_member_role\n    except OSError:", WORDS + "\n    except KeyError:", True),

    # md has put the drive out after errors.
    ("put_out_slices_are_not_in_service", OLD, "for name in array.members - array.failed}", "for name in array.members}", True),
    ("put_out_is_read_from_every_member", OLD, 'if "faulty" in storage.member_words(md / "md" / f"dev-{name}"))', "if False)", True),
    ("put_out_among_other_words", SYS, WORDS, 'return {fh.readline().strip()}', True),
    ("put_out_is_a_word_of_its_own", OLD, 'if "faulty" in storage.member_words(md / "md" / f"dev-{name}"))', 'if "in_sync" not in storage.member_words(md / "md" / f"dev-{name}"))', True),
    ("put_out_slices_are_taken_out", OLD, PUT_OUT, "return False", True),
    ("put_out_all_that_the_array_has_on_the_disk", OLD, PUT_OUT, PUT_OUT.replace("here <= array.failed", "here & array.failed"), True),
    ("put_out_only_of_the_given_up_drive", OLD, PUT_OUT, "return array.runs and here <= array.failed", True),
    ("put_out_only_from_an_array_that_runs", OLD, PUT_OUT, PUT_OUT.replace("array.runs and ", ""), True),
    ("put_out_what_is_on_the_array_does_not_matter", SYS, 'for child in node.get("children") or [] if os.path.realpath(child["path"]) not in left)', 'for child in node.get("children") or [])', True),
    ("put_out_the_check_is_told", OLD, "released=old, left=going_on)", "released=old | going_on)", True),
    ("put_out_after_the_other_checks", OLD, "    mounted = storage._read_mounts()\n    for disk in disks:\n",
     "    mounted = storage._read_mounts()\n    for device in going_on:\n        storage.run_cmd([\"mdadm\", \"--manage\", device, \"--remove\", *sorted(\"/dev/\" + name for name in arrays[device].members & nodes)])\n    for disk in disks:\n", True),
    ("put_out_the_array_goes_on", OLD, "        if device in judged.going_on:\n", "        if False:\n", True),
    ("put_out_only_the_slices_on_the_disk", OLD, 'for name in now.members & judged.nodes)', "for name in now.members)", True),
    ("put_out_replace_knows_a_disk_that_an_array_goes_on_without", EXT, "        if judged.old or judged.going_on:\n", "        if judged.old:\n", True),
    ("own_disk_the_name_has_the_pool", OLD, '    return f"{drive_id} of pool {pool}"\n', '    return f"{drive_id} of pool media"\n', True),

    # What status says.
    ("left_out_is_said", OPS, ") if asked and idle and out else None", ") if False else None", True),
    ("left_out_a_disk_that_a_zone_may_need_is_not_to_be_wiped", OPS, 'way = f"Do not wipe its disk: {needed}" if needed else (', 'way = f"Do not wipe its disk: {needed}" if False else (', True),
    ("left_out_a_name_that_lasts", OPS, 'f"If the disk is sound, replace --old {did} --new {lasting_name(path)} --force-wipe', 'f"If the disk is sound, replace --old {did} --new {path} --force-wipe', True),
    ("lasting_name_of_this_disk", SYS, 'for link in DISK_NAMES.glob("*") if os.path.realpath(link) == disk), default', 'for link in DISK_NAMES.glob("*")), default', True),
    ("lasting_name_always_the_same", SYS, "return min((str(link) for link in DISK_NAMES", "return max((str(link) for link in DISK_NAMES", True),
    ("lasting_name_or_the_node", SYS, "== disk), default=disk)", '== disk), default="")', True),
    ("own_disk_add_names_a_lasting_name_for_a_missing_drive", OPS, "use replace --old {d['drive_id']} --new {lasting_name(real)}", "use replace --old {d['drive_id']} --new {real}", True),
    ("own_disk_add_names_a_lasting_name_for_an_attached_drive", OPS, "any more, replace --old {d['drive_id']} --new {lasting_name(real)}", "any more, replace --old {d['drive_id']} --new {real}", True),
    ("left_out_only_of_a_mounted_pool", OPS, ASKED, ASKED.replace("mounted and ", ""), True),
    ("left_out_not_while_an_operation_is_unfinished", OPS, ASKED, "asked = mounted", True),
    ("left_out_a_record_that_is_empty_is_none", OPS, ASKED, ASKED.replace(" and value", ""), True),
    ("left_out_only_arrays_that_lack_something_are_asked", OPS, 'if asked and view["degraded"] > 0}', 'if asked and view["degraded"] >= 0}', True),
    ("left_out_an_array_that_could_not_be_asked_says_nothing", OPS, IDLE, IDLE.replace("active.get(idx) and", "idx in active and"), True),
    ("left_out_no_array_has_a_slice", OPS, IDLE, IDLE.replace("all(", "any(") + " or not slices", True),
    ("left_out_every_zone_was_asked", OPS, IDLE, IDLE.replace("active.get(idx) and ", "").replace("active[idx]", "active.get(idx, ())"), True),
    ("left_out_an_online_drive_has_slices", OPS, OUT, OUT.replace(" and slices", ""), True),
    ("left_out_a_drive_that_the_repair_left_out", OPS, OUT, 'out = view["status"] == "online" and slices', True),
    ("left_out_a_failed_drive_must_be_attached", OPS, OUT, OUT.replace(" and _drive_present(path)", ""), True),
    ("left_out_the_look_alikes_are_still_named", OPS, "    rebind.name_look_alikes(state, drive_views)\n    asked", "    asked", True),
    ("left_out_the_command_line_shows_it", CLI, '("look_alike", "left_out")', '("look_alike",)', True),
]
