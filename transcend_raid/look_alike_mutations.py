"""Fault arms for test_look_alike.py: a disk of an earlier pool whose partitions have the labels of one of this pool's drives."""

SYS, OPS, REBIND, RESUME, LATE, CLI = ("transcend_sys.py", "transcend_ops.py", "transcend_rebind.py", "transcend_remove_resume.py", "transcend_late_drives.py",
                                       "transcendraid.py")
WRITE = "transcend_last_write.py"
KNOWN = "(guids_on_record(state) or None) if known else None"
STRANGE = "    return bool(found and own is not None and found.lower() not in own)\n"
LINK = 'GUIDS / part["partuuid"].lower() if part.get("partuuid") else LABELS'
AWAY = 'if d.get("status") not in ("removed", "replaced", "failed") and not os.path.exists(d["path"])}'
AGE = "            if any(shortly(moment, when) for when in others):\n                return \"current\"\n            age = \"old\" if others else age\n"

LOOK_ALIKE_MUTATIONS = [
    # How the pool's own partitions are told.
    ("look_alike_another_partuuid_is_strange", SYS, STRANGE, "    return False\n", True),
    ("look_alike_nothing_on_record_proves_nothing", SYS, STRANGE, "    return bool(found and found.lower() not in (own or ()))\n", True),
    ("look_alike_nothing_reported_proves_nothing", SYS, STRANGE, "    return bool(own is not None and (found or '').lower() not in own)\n", True),
    ("look_alike_letters_of_what_is_found", SYS, STRANGE, "    return bool(found and own is not None and found not in own)\n", True),
    ("look_alike_letters_of_what_is_saved", SYS, "json.dumps(state, default=str).lower()", "json.dumps(state, default=str)", True),
    ("look_alike_what_an_operation_planned_counts", SYS, "json.dumps(state, default=str).lower()", 'json.dumps(state["drives"], default=str).lower()', True),
    ("look_alike_a_partition_saved_without_goes_by_its_label", SYS, KNOWN, "guids_on_record(state) or None", True),
    ("look_alike_only_that_partition_counts", SYS, 'for part in drive.get("partitions", []) if part.get("part_num") == part_num]', 'for part in drive.get("partitions", [])]', True),
    ("look_alike_a_record_that_is_no_partuuid_does_not_count", SYS, KNOWN, "guids_on_record(state) if known else None", True),
    ("look_alike_the_listing_has_the_partuuids", SYS, '"PATH,PARTLABEL,PARTUUID"', '"PATH,PARTLABEL"', True),
    ("look_alike_the_node_of_udevs_link_is_judged_as_well", SYS, "found = {path for path in found.union(guids) if", "found = {path for path in guids if", True),

    # Loading the saved state.
    ("look_alike_load_reads_the_partuuids", REBIND, '"PATH,PKNAME,TYPE,PARTLABEL,PARTUUID,SERIAL"', '"PATH,PKNAME,TYPE,PARTLABEL,SERIAL"', True),
    ("look_alike_load_passes_a_strange_partition_over", REBIND, 'if key is None or is_strange(row.get("partuuid"), own):', "if key is None:", True),
    ("look_alike_load_goes_by_the_label_where_none_was_saved", REBIND, '(d["drive_id"], p["part_num"]), known if p.get("partuuid") else None)', '(d["drive_id"], p["part_num"]), known)', True),

    ("look_alike_load_a_record_that_is_no_partuuid_does_not_count", REBIND, "    known = guids_on_record(state) or None\n", "    known = guids_on_record(state)\n", True),

    # A copy of a drive that got other PARTUUIDs.
    ("look_alike_load_adopts_a_copy", REBIND, "    adopt_copies(state, rows)\n", "", True),
    ("look_alike_a_start_adopts_a_copy", OPS, "    rebind.adopt_copies(state, rows := rebind._partition_inventory())\n", "    rows = rebind._partition_inventory()\n", True),
    ("look_alike_a_copy_is_told_by_the_uuid_of_its_array", WRITE, 'get("MD_UUID", "")', 'get("MD_NAME", "")', True),
    ("look_alike_two_that_are_in_no_array_are_no_copies", REBIND, "for array, _, when in beside if uuid and array == uuid]", "for array, _, when in beside if array == uuid]", True),
    ("look_alike_a_copy_shares_an_array_with_the_pool", REBIND, "for array, _, when in beside if uuid and array == uuid]", "for array, _, when in beside if uuid]", True),
    ("look_alike_only_another_partuuid_makes_a_copy", REBIND, "        if key and is_strange(row.get(\"partuuid\"), known):\n", "        if key and key in own:\n", True),
    ("look_alike_every_array_is_compared", REBIND, '    for zone in state.get("zones", []):\n        members = ', '    for zone in state.get("zones", [])[:1]:\n        members = ', True),
    ("look_alike_every_member_is_compared", REBIND, "for key in members if key in own} if copied", "for key in members[:1] if key in own} if copied", True),
    ("look_alike_a_copy_beside_the_drive_is_refused", REBIND, "            if key in there:\n                raise", "            if False:\n                raise", True),
    ("look_alike_a_second_copy_is_refused", REBIND, "            there[key] = row\n", "", True),
    ("look_alike_the_partuuids_of_a_copy_are_saved", REBIND, 'records[key]["partuuid"] = row["partuuid"]', 'state.setdefault("copies", []).append(row["partuuid"])', True),
    ("look_alike_a_copy_that_the_pool_was_used_without_is_old", REBIND, AGE, AGE.replace("any(shortly(moment, when) for when in others)", "others"), True),
    ("look_alike_one_current_slice_is_enough", REBIND, AGE, AGE.replace('return "current"', 'age = "current"').replace('            age = "old" if others else age', '            elif others:\n                age = "old"'), True),
    ("look_alike_one_member_with_the_same_write_is_enough", REBIND, AGE, AGE.replace("if any(", "if others and all("), True),
    ("look_alike_a_disk_in_no_array_of_the_pool_is_no_old_copy", REBIND, AGE, AGE.replace("if others else age", ""), True),
    ("look_alike_a_few_minutes_before", WRITE, "abs(int(one) - int(other)) <= SHORTLY_S\n", "int(one) - int(other) <= SHORTLY_S\n", True),
    ("look_alike_a_few_minutes_after", WRITE, "abs(int(one) - int(other)) <= SHORTLY_S\n", "int(other) - int(one) <= SHORTLY_S\n", True),
    ("look_alike_a_time_that_is_not_shown", WRITE, "return one.isdigit() and other.isdigit() and", "return other.isdigit() and", True),
    ("look_alike_another_time_that_is_not_shown", WRITE, "return one.isdigit() and other.isdigit() and", "return one.isdigit() and", True),
    ("look_alike_the_number_of_the_write_counts", WRITE, 'fields.get("MD_EVENTS", "")', '""', True),
    ("look_alike_the_time_of_the_write_counts", WRITE, 'fields.get("MD_UPDATE_TIME", "")', '""', True),
    ("look_alike_an_old_copy_is_not_taken", REBIND, '            if age == "current":\n', "            if age:\n", True),
    ("look_alike_an_old_copy_beside_the_drive_is_refused", REBIND, "in slices.items() if age else ():", 'in slices.items() if age == "current" else ():', True),

    # Every other lookup.
    ("look_alike_member_of_a_zone", OPS, "        by_lbl = partlabel_path(label, own)\n", "        by_lbl = partlabel_path(label)\n", True),
    ("look_alike_member_at_a_node_that_was_saved", OPS, " or is_strange(_partuuid_of(path), own) or", " or", True),
    ("look_alike_planned_partition", OPS, 'partlabel_path(*own_label(state, m["drive_id"], m["part_num"]))', 'partlabel_path(own_label(state, m["drive_id"], m["part_num"])[0])', True),
    ("look_alike_slice_of_a_disk_that_is_being_added", "transcend_replace_journal.py", "find_label(*own_label(state, did, num))", "find_label(own_label(state, did, num)[0])", True),
    ("look_alike_identity_before_a_write", RESUME, "partlabel_path(label, {identifier.lower()})", "partlabel_path(label)", True),
    ("look_alike_identity_letters", RESUME, "{identifier.lower()}", "{identifier}", True),
    ("look_alike_identity_goes_by_the_label_too", RESUME, "    if partlabel_path(label, {identifier.lower()}) != os.path.realpath(path):\n", "    if False:\n", True),
    ("look_alike_identity_needs_a_partuuid", RESUME, "    if not identifier or len(identifier.split()) != 1:\n", "    if False:\n", True),
    ("look_alike_slice_that_a_repair_binds", "transcend_zone_rebuild.py", 'partlabel_path(*own_label(state, member["drive_id"], member["part_num"]))',
     'partlabel_path(own_label(state, member["drive_id"], member["part_num"])[0])', True),
    ("look_alike_slice_that_was_left_over", "transcend_zone_rebuild.py", 'partlabel_path(*own_label(state, drive["drive_id"], part["part_num"]))',
     'partlabel_path(own_label(state, drive["drive_id"], part["part_num"])[0])', True),
    ("look_alike_slice_of_a_drive_that_left", "transcend_quarantine.py", 'partlabel_path(*own_label(state, drive["drive_id"], part["part_num"]))',
     'partlabel_path(own_label(state, drive["drive_id"], part["part_num"])[0])', True),
    ("look_alike_sibling_of_a_recovery", "transcend_recovery_identity.py", 'partlabel_path(*own_label(state, did, member["part_num"]))',
     'partlabel_path(own_label(state, did, member["part_num"])[0])', True),
    ("look_alike_component_of_a_recovery", "transcend_recovery_successor.py", "removal.partlabel_path(label, own)", "removal.partlabel_path(label)", True),
    ("look_alike_claim_on_a_name", "transcend_rebuild_alias.py", 'partlabel_path(*own_label(state, drive["drive_id"], part["part_num"]))',
     'partlabel_path(own_label(state, drive["drive_id"], part["part_num"])[0])', True),

    # The wait at a start.
    ("look_alike_the_wait_goes_by_the_partuuid", LATE, LINK, "LABELS", True),
    ("look_alike_the_wait_goes_by_the_label_where_none_was_saved", LATE, LINK, 'GUIDS / str(part.get("partuuid")).lower() if True else LABELS', True),
    ("look_alike_udevs_links_are_in_lower_case", LATE, 'GUIDS / part["partuuid"].lower()', 'GUIDS / part["partuuid"]', True),

    # What the user is told.
    ("look_alike_status_names_the_disk", OPS, "    _note_drives(state, zone_views, drive_views, mounted)\n", "", True),
    ("look_alike_the_command_line_names_the_disk", CLI, '("look_alike", "left_out")', '("left_out",)', True),
    ("look_alike_a_start_that_fails_names_the_disk", OPS, '[*warnings, *_look_alikes_at_a_start(state)]', "warnings", True),
    ("look_alike_status_asks_only_for_missing_drives", REBIND, ' if view["status"] == "missing"})', "})", True),
    ("look_alike_status_says_that_a_copy_is_old", REBIND, "if _copy_age(state, slices, own) else (", "if False else (", True),
    ("look_alike_nothing_is_said_of_a_drive_that_is_there", REBIND, AWAY, 'if d.get("status") not in ("removed", "replaced", "failed")}', True),
    ("look_alike_nothing_is_said_of_a_drive_that_has_left", REBIND, AWAY, 'if not os.path.exists(d["path"])}', True),
    ("look_alike_the_first_disk_is_named", REBIND, "& away - set(found)):", "& away):", True),
]
