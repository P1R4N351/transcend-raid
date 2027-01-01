"""Fault arms for test_unfinished_replace.py: a replace or an add that was cut off, and that md went on with by itself. Also for the tests of a replace that is
then moved to another disk (MovedTests in test_replace_journal.py), and of an old copy that had been in the place of a drive (test_undone_start.py)."""

JOURNAL, RECORD, DIRTY, WRITE = "transcend_replace_journal.py", "transcend_service_record.py", "transcend_dirty_start.py", "transcend_last_write.py"
OPS, EXT, SYS, REBIND, ALIAS = "transcend_ops.py", "transcend_ops_ext.py", "transcend_sys.py", "transcend_rebind.py", "transcend_rebuild_alias.py"
STEP = """            if step["zone_idx"] == zone["zone_idx"] and step["zone_idx"] not in journal["done"] and (there or step["kind"] != "unlock"):\n"""
NEW = """    new = _have_slices(journal, step) - {member["drive_id"] for member in zone["members"]}\n"""
ORDER = """[journal.get("new_id"), *reversed(journal.get("previous_ids", [])), journal.get("old_id")]"""
WHOLE = """        elif view["degraded"] == 0 and len(members) == len(listed):\n"""
GONE = """                   if member in listed or filled(member["part_path"]) is not False} if active else before\n"""
FILLED = "    return block[MAGIC] == MD_MAGIC and number in members and not block[FEATURES] & FILLING\n"
KNOWN = "    possible = [did for did in possible if did not in known] or possible\n"
LEFT = """    return _number(block) >= _number(old) if block[TIME] == old[TIME] else _seconds(block) >= start["at"] and _number(block) >= _last_number(saved)\n"""
KEPT = """        drives = {os.path.realpath(member["part_path"]): member["drive_id"] for member in replacing.with_joining(self.state, zone)["members"]}\n"""
WAITED = """    drives = {os.path.realpath(m["part_path"]): m["drive_id"] for m in replacing.with_joining(policy.state, zone)["members"]}\n    away = """
AGAIN = """    drives = {os.path.realpath(m["part_path"]): m["drive_id"] for m in replacing.with_joining(policy.state, zone)["members"]}\n    found = """
ONES = "for ones in (service.on_record(state, zone), superseded(state, zone)))"
SIDES = """            question = _sides(zone["zone_idx"], rows, out - passed, drives) if choice else None\n"""
OTHERS = "            others = others - superseded(state, zone) or others\n"
OLD = """        if last and written <= last:\n"""
COMPARED = """_others(arrays[zone["zone_idx"]], drives, serials, superseded(state, zone), place)"""
NEEDED = "    return name in there and _too_few(device, there - {name})\n"
FIRST = """        if md_member_role(real_md, part) == "in_sync":\n            _fill_first(state, real_md, part, new_part)\n"""
WAIT = "    wait_md_idle(real_md)\n    if md_member_role(real_md, new_part) == \"spare\":\n        run_cmd([\"mdadm\", \"--manage\", real_md, \"--replace\", part"

UNFINISHED_MUTATIONS = [
    # Which slices such a command has for a zone.
    ("unfinished_the_new_disk_belongs_to_the_zone", JOURNAL, """    return dict(zone, members=[*zone["members"], *joining])\n""", "    return zone\n", True),
    ("unfinished_not_twice_when_it_is_listed", JOURNAL, NEW, NEW.replace(""" - {member["drive_id"] for member in zone["members"]}""", ""), True),
    ("unfinished_the_earlier_disks_as_well", JOURNAL, """    return {journal["new_id"], *journal.get("previous_ids", [])} - set(""", """    return {journal["new_id"]} - set(""", True),
    ("unfinished_only_the_slice_for_this_zone", JOURNAL, """ for part in drive["partitions"] if part["part_num"] == step["part_num"]]""", """ for part in drive["partitions"]]""", True),
    ("unfinished_only_its_own_step_counts", JOURNAL, STEP, STEP.replace("""step["zone_idx"] == zone["zone_idx"] and """, ""), True),
    ("unfinished_not_when_the_step_is_done", JOURNAL, STEP, STEP.replace(""" and step["zone_idx"] not in journal["done"]""", ""), True),
    ("unfinished_not_a_zone_that_is_opened", JOURNAL, STEP, STEP.replace(""" and (there or step["kind"] != "unlock")""", ""), True),
    ("unfinished_but_one_that_was_opened", JOURNAL, STEP, STEP.replace("""(there or step["kind"] != "unlock")""", """step["kind"] != "unlock\""""), True),
    ("unfinished_an_add_too", JOURNAL, "(state.get(key) for key in KEYS.values())):\n        for step", "(state.get(key) for key in [KEY])):\n        for step", True),
    ("unfinished_the_last_disk_comes_first", JOURNAL, ORDER, ORDER.replace("""reversed(journal.get("previous_ids", []))""", """journal.get("previous_ids", [])"""), True),
    ("unfinished_the_replaced_drive_comes_last", JOURNAL, ORDER, """[journal.get("old_id"), journal.get("new_id"), *reversed(journal.get("previous_ids", []))]""", True),

    # What the health check notes.
    ("unfinished_the_new_disk_can_be_on_record", RECORD, """for member in replacing.with_joining(state, zone)["members"])}""", """for member in zone["members"])}""", True),
    ("unfinished_a_whole_array_can_run_without_the_replaced_drive", RECORD, WHOLE, WHOLE.replace(" and len(members) == len(listed)", ""), True),
    ("unfinished_the_new_disk_is_noted_when_it_drops_out", RECORD, GONE, GONE.replace("""member in listed or filled(member["part_path"]) is not False""", "member in listed"), True),
    ("unfinished_not_one_that_was_never_filled", RECORD, GONE, GONE.replace("""member in listed or filled(member["part_path"]) is not False""", "True"), True),
    ("unfinished_a_listed_drive_is_not_asked_for_that", RECORD, GONE, GONE.replace("member in listed or ", ""), True),
    ("unfinished_one_that_cannot_be_read_can_have_been_filled", RECORD, GONE, GONE.replace("is not False}", "is True}"), True),
    ("unfinished_an_array_that_tells_nothing_keeps_the_record", RECORD, GONE, GONE.replace(" if active else before", ""), True),

    # Whether md has filled a slice, and which slices cannot have the newest data then.
    ("unfinished_of_a_slice_that_cannot_be_read_nothing_is_known", DIRTY, "    if block is None:\n        return None\n    number, members", "    if block is None:\n        return False\n    number, members", True),
    ("unfinished_a_partition_of_no_array_has_nothing", DIRTY, FILLED, FILLED.replace("block[MAGIC] == MD_MAGIC and ", ""), True),
    ("unfinished_a_spare_has_nothing", DIRTY, FILLED, FILLED.replace("number in members and ", ""), True),
    ("unfinished_nor_has_one_that_md_still_fills", DIRTY, FILLED, FILLED.replace(" and not block[FEATURES] & FILLING", ""), True),
    ("unfinished_a_bitmap_does_not_matter_for_that", DIRTY, FILLED, FILLED.replace("block[FEATURES] & FILLING", "block[FEATURES]"), True),
    ("unfinished_a_slice_that_is_not_filled_is_passed_over", DIRTY, "for did, there in place.items() if there is not False]", "for did, there in place.items()]", True),
    ("unfinished_one_that_is_away_can_have_more", DIRTY, "for did, there in place.items() if there is not False]", "for did, there in place.items() if there]", True),
    ("unfinished_the_pools_file_tells_more", DIRTY, KNOWN, "", True),
    ("unfinished_but_not_when_all_are_on_record", DIRTY, KNOWN, KNOWN.replace(" or possible", ""), True),
    ("unfinished_after_a_filled_one_nobody_gets_anything", DIRTY, "    return place.keys() - set(possible[:last])\n", "    return place.keys() - set(possible)\n", True),
    ("unfinished_one_that_is_away_comes_before_it", DIRTY, "enumerate(possible, start=1) if place[did]), len(possible))", "enumerate(possible, start=1)), len(possible))", True),

    # The questions, and what is saved of a start by force.
    ("unfinished_a_start_knows_the_new_disk", DIRTY, KEPT, KEPT.replace("replacing.with_joining(self.state, zone)", "zone"), True),
    ("unfinished_the_new_disk_is_waited_for", DIRTY, WAITED, WAITED.replace("replacing.with_joining(policy.state, zone)", "zone"), True),
    ("unfinished_nobody_waits_for_the_replaced_drive", DIRTY, "if part not in members} - superseded(policy.state, zone))\n    lacked", "if part not in members})\n    lacked", True),
    ("unfinished_the_new_disk_is_asked_for", DIRTY, AGAIN, AGAIN.replace("replacing.with_joining(policy.state, zone)", "zone"), True),
    ("unfinished_nobody_is_sent_for_the_replaced_drive", DIRTY, "headers.keys() | old | policy.aside} - passed))", "headers.keys() | old | policy.aside}))", True),
    ("unfinished_nor_for_a_slice_that_is_there_but_of_no_use", DIRTY, "headers.keys() | old | policy.aside}", "headers.keys() | policy.aside}", True),
    ("unfinished_the_start_is_not_without_the_replaced_drive", DIRTY, "if part not in members} - passed)\n    since", "if part not in members})\n    since", True),
    ("unfinished_a_replaced_slice_is_not_one_of_the_last", DIRTY, """kept.values()} and row["member"] in known and not row["rebuilding"]}\n""", """kept.values()} and not row["rebuilding"]}\n""", True),
    ("unfinished_the_old_slice_is_not_started_from", DIRTY, "for part, block in blocks.items() if part not in old}", "for part, block in blocks.items()}", True),
    ("unfinished_the_later_one_makes_it_needless", DIRTY, OLD, OLD.replace("<=", ">"), True),
    ("unfinished_the_first_one_has_nothing_to_be_compared_with", DIRTY, "    old, last, parts = set(), None, ", "    old, last, parts = set(), (1 << 40, 0), ", True),
    ("unfinished_the_same_moment_is_not_later", DIRTY, OLD, OLD.replace("<=", "<"), True),
    ("unfinished_only_one_that_has_the_data_makes_it_needless", DIRTY, "        elif filled(part):\n            last = written\n", "        else:\n            last = written\n", True),
    ("unfinished_the_time_goes_before_the_number", DIRTY, "        written = _seconds(blocks[part]), _number(blocks[part])\n", "        written = _number(blocks[part]), _seconds(blocks[part])\n", True),
    ("unfinished_within_a_second_the_number_tells", DIRTY, "        written = _seconds(blocks[part]), _number(blocks[part])\n", "        written = _seconds(blocks[part]), 0\n", True),
    ("unfinished_a_slice_of_another_array_is_not_compared", DIRTY, "    for part in (part for part in parts if part in blocks):\n", "    for part in parts:\n", True),
    ("unfinished_an_array_lacks_the_place_of_the_new_disk", DIRTY, """    whole = len(members) == headers[members[0]]["width"] and""", """    whole = len(members) == len(zone["members"]) and""", True),

    # An old copy in the place of a drive has slices with the same UUIDs.
    ("copy_its_notes_are_not_for_the_drive", DIRTY, "    return {path: old for path, old in found.items() if _left_by(start, saved, there[path])}\n", "    return found\n", True),
    ("copy_its_date_is_not_that_of_the_drive", DIRTY, "block = saved[uuid] if saved and _left_by(start, saved, block) else block", "block = saved[uuid] if saved else block", True),
    ("copy_md_wrote_at_another_time_before_the_start", DIRTY, LEFT, LEFT.replace("""_seconds(block) >= start["at"] and """, ""), True),
    ("copy_or_with_too_low_a_number", DIRTY, LEFT, LEFT.replace(" and _number(block) >= _last_number(saved)", ""), True),
    ("copy_what_md_wrote_since_the_start_is_left_by_it", DIRTY, LEFT, """    return _number(block) >= _number(old) and block[TIME] == old[TIME]\n""", True),

    # Slices that the pool ran without.
    ("unfinished_the_new_disk_can_be_one_of_them", WRITE, """for member in replacing.with_joining(state, zone)["members"]}\n        record, passed""", """for member in zone["members"]}\n        record, passed""", True),
    ("unfinished_the_replaced_drive_makes_no_second_state", WRITE, "    choice = _ran_together([head for path, head in unused.items() if path not in passed])\n", "    choice = _ran_together([*unused.values()])\n", True),
    ("unfinished_nobody_asks_with_a_drive_that_cannot_be_used", WRITE, SIDES, SIDES.replace("out - passed", "out"), True),
    ("unfinished_nor_is_it_one_of_the_others", WRITE, "            rows = {path: write for path, write in rows.items() if path not in out & passed}\n", "", True),
    ("unfinished_it_is_no_part_of_the_decision", WRITE, "for path in out - passed), _two_states([question])):\n", "for path in out), _two_states([question])):\n", True),
    ("unfinished_the_zone_tells_which_ones_cannot_be_used", WRITE, ONES, ONES.replace("superseded(state, zone)", "()"), True),
    ("unfinished_md_knows_the_members_by_number", WRITE, """ran & {head["member"] for head in unused.values()}""", """ran & {head["role"] for head in unused.values()}""", True),
    ("unfinished_the_others_show_these_numbers", WRITE, """for number in head["members"]}\n    if not out""", """for number in _served(head)}\n    if not out""", True),

    # Zones that are older than the others, or that run only with old drives.
    ("unfinished_a_place_that_was_taken_over_has_nothing", WRITE, " if part not in here and did not in passed}", " if part not in here}", True),
    ("unfinished_the_new_disk_can_have_the_rest", WRITE, """for member in replacing.with_joining(state, zone)["members"]}\n        runs, others""", """for member in zone["members"]}\n        runs, others""", True),
    ("unfinished_only_who_can_have_the_rest_is_named", WRITE, OTHERS, "", True),
    ("unfinished_the_question_does_not_depend_on_that", WRITE, OTHERS, OTHERS.replace(" or others", ""), True),
    ("unfinished_a_start_compares_the_new_disk_too", WRITE, """for member in replacing.with_joining(state, zone)["members"]}\n        place = """, """for member in zone["members"]}\n        place = """, True),
    ("unfinished_the_slot_of_a_replaced_drive_does_not_tell", WRITE, """        elif head["member"] in served""", """        elif head["role"] in {slot for row in heads for slot in _served(row)} - {row["role"] for row in heads}""", True),
    ("unfinished_an_older_zone_does_not_wait_for_one_that_has_nothing", WRITE, COMPARED, COMPARED.replace("superseded(state, zone)", "set()"), True),
    ("unfinished_drives_with_one_place_count_once", WRITE, COMPARED, COMPARED.replace(", place)", ", set())"), True),
    ("unfinished_a_place_can_have_had_three", WRITE, "max(len(place & more.keys()) - 1, 0)", "len(place & more.keys()) > 1", True),
    ("unfinished_a_place_without_a_drive_that_is_away_costs_nothing", WRITE, "max(len(place & more.keys()) - 1, 0)", "len(place & more.keys()) - 1", True),
    ("unfinished_only_those_that_can_have_more_count", WRITE, "max(len(place & more.keys()) - 1, 0)", "max(len(place) - 1, 0)", True),

    # Names, copies and the pool's own arrays.
    ("unfinished_an_array_with_the_new_disk_is_the_pools", OPS, "strange, failed = rebuild_alias.strange_array(replacing.with_joining(state, zone))", "strange, failed = rebuild_alias.strange_array(zone)", True),
    ("unfinished_status_knows_that_too", ALIAS, "    zone = replacing.with_joining(state, zone)\n    strange", "    strange", True),
    ("unfinished_a_copy_is_as_old_as_the_new_disk_says", REBIND, """for m in replacing.with_joining(state, zone)["members"]]""", """for m in zone["members"]]""", True),
    ("unfinished_a_copy_of_the_new_disk_is_looked_at", REBIND, """    zones = [replacing.with_joining(state, zone) for zone in state["zones"]]\n""", """    zones = state["zones"]\n""", True),

    # A replace that is moved to another disk after md had filled the first one.
    ("moved_the_new_slice_is_filled_first", EXT, FIRST, "", True),
    ("moved_only_when_the_first_one_has_the_data", EXT, FIRST, "        _fill_first(state, real_md, part, new_part)\n", True),
    ("moved_a_slice_that_is_there_is_not_added_twice", EXT, "    if _role_afresh(real_md, new_part) is None:\n", "    if True:\n", True),
    ("moved_an_empty_place_is_filled_without_an_exchange", EXT, WAIT, WAIT.replace("    wait_md_idle(real_md)\n", ""), True),
    ("moved_else_it_is_an_exchange", EXT, WAIT, WAIT.replace("""md_member_role(real_md, new_part) == "spare\"""", "False"), True),
    ("moved_the_first_one_stays_when_that_fails", EXT, """, "--replace", part, "--with", new_part])\n    _wait_filled(real_md, new_part)\n""", """, "--replace", part, "--with", new_part])\n""", True),
    ("moved_one_that_md_put_out_is_added_again", EXT, "    role = md_member_role(real_md, part)\n    if role == \"faulty\":\n", "    role = md_member_role(real_md, part)\n    if False:\n", True),
    ("moved_a_slice_that_the_array_needs_stays", EXT, "    if needs_member(real_md, part):\n", "    if False:\n", True),
    ("spared_one_that_is_not_in_service", SYS, NEEDED, "    return _too_few(device, there - {name})\n", True),
    ("spared_not_when_too_few_are_left", SYS, NEEDED, "    return name in there and _too_few(device, there)\n", True),
    ("spared_an_array_that_is_gone_needs_nobody", SYS, "    there, name = members_in_service(device) or set(), ", "    there, name = members_in_service(device), ", True),
]
