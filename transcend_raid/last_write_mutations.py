"""Fault arms for test_last_write.py: a slice with old content that md would take for current. And for what happens to a pool that is not started
because of such a disk: its arrays are stopped (RestTests in test_look_alike.py), and status and monitor say that it is not mounted."""

WRITE, OPS, SYS, REBIND, CLI = "transcend_last_write.py", "transcend_ops.py", "transcend_sys.py", "transcend_rebind.py", "transcendraid.py"
ASSEMBLE, DIRTY = "transcend_assemble.py", "transcend_dirty_start.py"
SLOTS = "for slot in served[path]} - roles\n"
EARLIER = 'if not any(later < slots and heads[path]["role"] not in later for later in served.values())]'
APART = "if path not in behind and rows[path][1] > since}"
TORN = 'torn = any(heads[path]["dirty"] for path in level) or any('
SHAPE = 'head["rebuilding"] or head["reshaping"] or set(head["slots"]) != {"A"} for head'
NUMBERS = "sorted({number for number, _ in array.current.values()}) if array.torn else [None]"
THERE = "abs(last - when) <= SHORTLY_S for when"
BEHIND = "if moment < last and not there and (lacking[disk] > 1 or last - moment > SHORTLY_S):"
MOUNTED = '        if mounted_at(state["mountpoint"]) in running_arrays_holding(slices):\n'
HIDDEN = "    except (TranscendSysError, OSError, ValueError) as error:\n        return "
FORGET, OTHERS = '    run_cmd(["btrfs", "device", "scan", "--forget"])\n', '    run_cmd(["btrfs", "device", "scan"], check=False)\n'
AGAIN = '    run_cmd(["btrfs", "device", "scan", *devices])\n'
MAGIC, STATES = "return number if magic == BTRFS_MAGIC else None", "if number < max(states.values()) - 1]"
OTHER, COPIED = '        if not head or head["uuid"] != heads[0]["uuid"]:\n', '        elif head["member"] in served and head["events"] < newest - 1:\n'
ENOUGH, COPY = "return found if len(found) >= self.needed else []", "old = dict.fromkeys(others[idx].doubtful, NO_PROOF) | "
SERIALS = "_doubtful({*here, *drives}, drives, serials)"
STARTED = "if slices and _unwritten(device):"
REFUSED = "        if not all(agreed):\n"
LOOK_UP, WHOSE = "            start.look_up(found)\n", "            require_names(state)  # the same names still lead to the drives for which they were found\n"
ASIDE = "            start.aside = set_aside(state, found, start.decided)\n"
LATER = "        for path, block in _superblocks([path for path in paths if path in self.judged]).items():\n            _compare(path, block, self.judged[path])\n"
OLD_SLICES = """refuse_old_slices(state["zones"], [[path for path in paths if os.path.realpath(path) not in start.aside] for paths in found],
                                    {row["path"]: row.get("pkname") for row in rows}, start.agreed)
"""
CURRENT = "[part for part in verified if not start or part not in start.old] or list(verified)"
LEFT, MEMBERS = "[path for path in heads if path not in current or path in new], ", "{os.path.realpath(path) for path in old} & set(storage.running_members(device))"
NEW = 'if rows[path][0] == newest and head["rebuilding"] and head["level"] == "raid1"]'
WHOLE = 'if not row["rebuilding"] and (row["member"] in seen or row["member"] in own and rows[path][1] > since)}'
USABLE = 'any(whole[path] >= newest - 1 and own <= tables[path]["members"] - {tables[path]["member"]} for path in found)'
FOUND, NOTHING = "for path, number in whole.items() if number >= max(whole.values()) - 1]", "return ([], []) if usable or not found else (new, found)"
SOURCE, AT_LAST = "behind = source or [path for path in others", "for path in level + behind if path not in new or rows[path][1] > alone}"
LABEL = 'if row.get("partlabel") in labels and not is_strange(row.get("partuuid"), labels[row["partlabel"]][1])]'

LAST_WRITE_MUTATIONS = [
    # The slices of one array.
    ("last_write_the_time_tells", WRITE, "if len({array.current[path][1] for path in group}) > 1), [])", "if False), [])", True),
    # A mirror that lost the last complete slice while md was filling a new one: its number can be much higher, and it has no data.
    ("half_filled_the_complete_one_is_taken", WRITE, SOURCE, "behind = [path for path in others", True),
    ("half_filled_only_the_newest_one_tells", WRITE, NEW, NEW.replace("rows[path][0] == newest and ", ""), True),
    ("half_filled_a_finished_one_has_more", WRITE, NEW, NEW.replace('head["rebuilding"] and ', ""), True),
    ("half_filled_with_parity_that_is_not_enough", WRITE, NEW, NEW.replace(' and head["level"] == "raid1"', ""), True),
    ("half_filled_its_own_number_is_not_that_of_another_one", WRITE, """for number in tables[path]["members"]} - own\n""", """for number in tables[path]["members"]}\n""", True),
    ("half_filled_other_new_ones_do_not_count", WRITE, WHOLE, WHOLE.replace('not row["rebuilding"] and ', ""), True),
    ("half_filled_it_must_show_the_other_one", WRITE, WHOLE, WHOLE.replace('row["member"] in seen', "True"), True),
    ("half_filled_a_later_disk_gets_its_number", WRITE, WHOLE, WHOLE.replace(' or row["member"] in own and rows[path][1] > since', ""), True),
    ("half_filled_an_earlier_disk_had_its_number", WRITE, WHOLE, WHOLE.replace(" and rows[path][1] > since", ""), True),
    ("half_filled_the_latest_of_them_count", WRITE, FOUND, "for path in whole]", True),
    ("half_filled_one_of_them_can_be_one_behind", WRITE, FOUND, FOUND.replace(" - 1]", "]"), True),
    ("half_filled_mdadm_takes_one_that_is_one_behind", WRITE, USABLE, USABLE.replace("newest - 1", "newest"), True),
    ("half_filled_mdadm_leaves_out_one_that_is_further_behind", WRITE, USABLE, USABLE.replace("newest - 1", "newest - 2"), True),
    ("half_filled_mdadm_leaves_out_one_that_went_on_alone", WRITE, USABLE, 'any(whole[path] >= newest - 1 for path in found)', True),
    ("half_filled_a_later_disk_only_shows_itself", WRITE, USABLE, USABLE.replace(' - {tables[path]["member"]}', ""), True),
    ("half_filled_without_a_complete_one_it_stays", WRITE, NOTHING, "return ([], []) if usable else (new, found)", True),
    ("half_filled_it_is_left_out", WRITE, LEFT, "[path for path in heads if path not in current], ", True),
    ("half_filled_also_one_that_was_to_replace_another_one", WRITE, """    heads |= {path: exchanged[path] for path in new if path in exchanged}\n""", "", True),
    ("half_filled_the_time_is_that_of_the_one_taken", WRITE, "for path in level + source), default=0)", "for path in level), default=0)", True),
    ("half_filled_a_copy_of_the_complete_one_is_found", WRITE, AT_LAST, "for path in level + behind if path not in new}", True),
    ("half_filled_until_it_was_used_alone", WRITE, AT_LAST, "for path in level + behind}", True),
    ("half_filled_a_replacement_is_only_read_when_asked_for", DIRTY, """re.fullmatch(kind + r" device (\\d+)", place)""", """re.fullmatch(r"(?:Active|Replacement) device (\\d+)", place)""", True),
    ("last_write_one_behind_is_current_to_md", WRITE, "[path for path in others if rows[path][0] == newest - 1]", "[]", True),
    ("last_write_further_behind_is_left_out_by_md", WRITE, "[path for path in others if rows[path][0] == newest - 1]", "list(others)", True),
    ("last_write_a_replaced_slice_is_left_out", WRITE, SLOTS, "for slot in served[path]}\n", True),
    ("last_write_a_drive_that_was_away_is_left_out", WRITE, SLOTS, 'for slot in range(len(heads[path]["slots"]))} - roles\n', True),
    ("last_write_a_drive_can_leave_at_the_same_number", WRITE, EARLIER, "]", True),
    ("last_write_one_that_the_later_ones_show_in_service_did_not_leave", WRITE, EARLIER, "if not any(later < slots for later in served.values())]", True),
    ("last_write_only_the_header_with_fewer_members_is_later", WRITE, EARLIER, 'if not any(heads[path]["role"] not in later for later in served.values())]', True),
    ("last_write_a_drive_that_is_being_replaced_is_in_service", WRITE, 'if letter != "."}', 'if letter == "A"}', True),
    ("last_write_the_newest_is_that_of_a_member", WRITE, "newest = max((rows[path][0] for path in heads), default=0)\n    served", "newest = max((row[0] for row in rows.values()), default=0)\n    served", True),
    ("last_write_a_spare_can_be_behind", WRITE, "(path, header(path)) for path in rows) if head}  # without",
     '(path, header(path) or {"role": 2, "dirty": False, "rebuilding": False, "reshaping": False, "slots": "AAA"}) for path in rows) if head}  # without', True),
    ("last_write_a_power_failure_leaves_members_one_behind", WRITE, TORN, "torn = any(", True),
    ("last_write_one_that_was_written_to_is_enough", WRITE, TORN, 'torn = bool(level) and all(heads[path]["dirty"] for path in level) or any(', True),
    ("last_write_the_old_one_does_not_explain_itself", WRITE, 'heads[path]["dirty"] for path in level)', 'heads[path]["dirty"] for path in level + behind)', True),
    ("last_write_a_rebuilt_member_explains_it", WRITE, SHAPE, 'head["reshaping"] or set(head["slots"]) != {"A"} for head', True),
    ("last_write_a_new_width_explains_it", WRITE, SHAPE, 'head["rebuilding"] or set(head["slots"]) != {"A"} for head', True),
    ("last_write_a_member_that_left_explains_it", WRITE, SHAPE, 'head["rebuilding"] or head["reshaping"] for head', True),
    ("last_write_the_others_can_know_that_a_member_left", WRITE, "(heads[path] for path in level + behind))", "(heads[path] for path in level))", True),
    ("last_write_after_a_power_failure_equals_are_compared", WRITE, NUMBERS, "[] if array.torn else [None]", True),
    ("last_write_after_a_power_failure_those_behind_are_compared", WRITE, NUMBERS, "sorted({number for number, _ in array.current.values()})[-1:] if array.torn else [None]", True),
    ("last_write_after_a_power_failure_the_newest_are_not_compared_with_those_behind", WRITE, NUMBERS, "[None]", True),
    ("last_write_arrays_are_not_compared", WRITE, "arrays.setdefault(uuid, {})[path]", 'arrays.setdefault("", {})[path]', True),
    ("last_write_every_array_is_judged", WRITE, "    for array in arrays:\n        if array.apart:", "    for array in arrays[:1]:\n        if array.apart:", True),
    ("last_write_not_every_slice_shows_a_number", WRITE, "if number.isdigit() and moment.isdigit():", "if moment.isdigit():", True),
    ("last_write_not_every_slice_shows_a_time", WRITE, "if number.isdigit() and moment.isdigit():", "if number.isdigit():", True),

    # Two halves that were used without each other.
    ("apart_the_older_half_is_not_taken", WRITE, "        if array.apart:\n", "        if False:\n", True),
    ("apart_only_what_was_in_use_later", WRITE, APART, "if path not in behind}", True),
    ("apart_not_what_was_in_use_until_the_same_time", WRITE, APART, "if path not in behind and rows[path][1] >= since}", True),
    ("apart_also_when_the_others_show_its_slot_in_service", WRITE, APART, "if path not in behind and rows[path][1] > since and not roles & _served(heads[path])}", True),
    ("apart_not_what_md_takes", WRITE, APART, "if rows[path][1] > since}", True),

    # All zones together.
    ("last_write_every_zone_is_looked_at", WRITE, "in zip(zones, writes) for rows", "in zip(zones[:1], writes) for rows", True),
    ("last_write_every_zone_can_show_that_a_disk_was_there", WRITE, "    for array in arrays:\n        having = ", "    for array in arrays[:1]:\n        having = ", True),
    ("last_write_the_last_write_in_common_proves_it", WRITE, "if moment < last and not there and (", "if moment < last and (", True),
    ("last_write_only_the_last_write_proves_it", WRITE, "in array.current.items() if moment == array.last()}", "in array.current.items()}", True),
    ("last_write_a_zone_with_one_slice_proves_nothing", WRITE, "for disk in having if len(having) > 1 else ():", "for disk in having:", True),
    ("last_write_every_time_in_common_counts", WRITE, "seen.setdefault(disk, set()).add(array.last())", "seen[disk] = {array.last()}", True),
    ("last_write_an_earlier_time_in_common_proves_nothing", WRITE, THERE, "when - last <= SHORTLY_S for when", True),
    ("last_write_a_later_time_in_common_proves_nothing", WRITE, THERE, "last - when <= SHORTLY_S for when", True),
    ("last_write_five_minutes_are_shortly", WRITE, "SHORTLY_S = 300\n", "SHORTLY_S = 299\n", True),
    ("last_write_more_than_five_minutes_are_not", WRITE, "SHORTLY_S = 300\n", "SHORTLY_S = 301\n", True),
    ("last_write_what_md_leaves_out_lacks_the_last_write", WRITE, "for path in (*array.current, *array.outdated)} - having)", "for path in array.current} - having)", True),
    ("last_write_who_has_it_does_not_lack_it", WRITE, "for path in (*array.current, *array.outdated)} - having)", "for path in (*array.current, *array.outdated)})", True),
    ("last_write_the_slices_of_a_disk_lack_it_together", WRITE, "lacking.update({disks.get(path, path) for", "lacking.update({path for", True),
    ("last_write_a_disk_is_known_by_all_its_slices", WRITE, "having = {disks.get(path, path) for", "having = {path for", True),
    ("last_write_two_zones_are_enough", WRITE, BEHIND, BEHIND.replace("> 1 or", "> 2 or"), True),
    ("last_write_one_zone_shortly_before_is_not_enough", WRITE, BEHIND, BEHIND.replace("> 1 or", "> 0 or"), True),
    ("last_write_one_zone_long_before_is_enough", WRITE, BEHIND, "if moment < last and not there and lacking[disk] > 1:", True),
    ("last_write_who_has_it_is_not_old", WRITE, BEHIND, BEHIND.replace("moment < last", "moment <= last"), True),
    # Disks change their names between the look by which the slices are judged and the call of mdadm.
    ("other_names_mdadm_takes_what_was_judged", ASSEMBLE, "        start.same(current)\n", "", True),
    ("other_names_only_that_is_remembered", ASSEMBLE, "        start.same(current)\n        if len(current) == 1:\n            start.with_one(current[0])\n",
     "        if len(current) == 1:\n            start.with_one(current[0])\n        start.same(current)\n", True),
    ("other_names_what_no_array_got", OPS, "    start.same(start.old)  # or an array can have got one of them under another name\n", "", True),
    ("other_names_are_noted", OPS, LOOK_UP, "", True),
    ("other_names_are_noted_before_they_are_judged", OPS, LOOK_UP + WHOSE + ASIDE, WHOSE + ASIDE + LOOK_UP, True),
    ("other_names_those_on_a_copy_too", OPS, LOOK_UP, LOOK_UP.replace("found", "parts"), True),
    ("other_names_are_those_of_the_drives", OPS, WHOSE, "", True),
    ("other_names_also_when_they_were_noted", OPS, LOOK_UP + WHOSE, WHOSE + LOOK_UP, True),
    ("other_names_one_that_could_not_be_read", DIRTY, "{**dict.fromkeys(names, b\"\"), **_superblocks(names)}", "_superblocks(names)", True),
    ("other_names_through_a_link", DIRTY, "names = sorted({os.path.realpath(path) for paths in candidates for path in paths})", "names = sorted({path for paths in candidates for path in paths})", True),
    ("other_names_a_zone_that_nobody_judged", DIRTY, LATER, LATER.replace("[path for path in paths if path in self.judged]", "paths").replace("self.judged[path]", "self.judged.get(path, b\"\")"), True),
    ("other_names_all_arrays_are_stopped", DIRTY, "raise DoubtfulDisksError(f\"{path} is another partition now", "raise TranscendSysError(f\"{path} is another partition now", True),
    ("last_write_md_may_write_between_two_looks", WRITE, "for path, write in slices.items() if last_write(path) == write}", "for path, write in slices.items()}", True),

    # What the user is told.
    ("last_write_the_earliest_is_named_first", WRITE, "in sorted(slices, key=lambda path: writes[path][1]):", "in sorted(slices, key=lambda path: -writes[path][1]):", True),
    ("last_write_one_old_disk_is_named", WRITE, "if len(slices) == 1 else", "if False else", True),
    ("last_write_several_old_disks_are_named", WRITE, "if len(slices) == 1 else", "if slices else", True),
    ("last_write_zones_with_the_same_disks_share_a_sentence", WRITE, "sorted({disks.get(path) or path for path in paths})", "sorted(paths)", True),
    ("last_write_an_unknown_disk_is_not_the_same", WRITE, "sorted({disks.get(path) or path for path in paths})", "sorted({disks.get(path, path) for path in paths})", True),
    ("last_write_what_to_do_is_part_of_the_question", WRITE, "return array.zone, (*named, way), ", 'return array.zone, (*named, ""), ', True),
    ("last_write_who_is_old_is_part_of_the_question", WRITE, "in (*by_time.values(), old)]", "in (*by_time.values(), ())]", True),
    ("last_write_a_shared_sentence_names_the_disks", WRITE, "    if not one:\n", "    if False:\n", True),
    ("last_write_a_shared_sentence_has_the_latest_time", WRITE, "writes = [(max(times[0][number][0] for", "writes = [(min(times[0][number][0] for", True),
    ("last_write_one_zone_has_its_slices_named", WRITE, "(writes, slices)), one = same[0], len(same) == 1", "(writes, slices)), one = same[0], False", True),
    ("last_write_several_zones_are_named", WRITE, "(writes, slices)), one = same[0], len(same) == 1", "(writes, slices)), one = same[0], True", True),
    ("last_write_all_but_the_newest_are_named", WRITE, "[path for path in odd if array.current[path] != newest]", "[min(odd, key=array.current.get)]", True),
    ("last_write_the_lower_number_is_the_old_one", WRITE, "newest = max(array.current[path] for path in odd)", "newest = max((array.current[path] for path in odd), key=lambda write: write[1])", True),
    ("apart_no_half_is_called_old", WRITE, "    if not old:\n", "    if False:\n", True),

    # A start.
    ("last_write_a_start_asks", OPS, OLD_SLICES, "[]\n", True),
    # The arrays that udev has started with such slices.
    ("udev_started_what_md_leaves_out", WRITE, LEFT, "[], ", True),
    ("udev_started_only_what_md_leaves_out", WRITE, LEFT, "list(heads), ", True),
    ("udev_started_a_drive_that_was_away", WRITE, LEFT, "[path for path in others if path not in behind], ", True),
    ("udev_started_spares_are_not_old", WRITE, LEFT, "[path for path in rows if path not in current or path in new], ", True),
    ("udev_started_the_old_slices_are_told", WRITE, "    return [path for array in arrays for path in array.left]\n", "    return []\n", True),
    ("udev_started_the_second_look_counts", WRITE, "        arrays = _arrays(zones, same)\n", "", True),
    ("udev_started_what_is_left_out_is_looked_at_again", WRITE, "    if any(_old_slices(arrays, disks)) or any(array.left for array in arrays):\n", "    if any(_old_slices(arrays, disks)):\n", True),
    ("udev_started_what_md_writes_to_goes_on", WRITE, STARTED, "if slices:", True),
    ("udev_started_md_starts_an_array_read_only", WRITE, 'in ("read-auto", "clean")\n', '== "clean"\n', True),
    ("udev_started_or_md_starts_it_as_it_is", WRITE, 'in ("read-auto", "clean")\n', '== "read-auto"\n', True),
    ("udev_started_a_member_that_was_put_out_does_not_count", WRITE, "slices = sorted(path for path in members if", "slices = sorted(path for path in members if path or", True),
    ("udev_started_only_members_that_were_put_out_are_no_reason", WRITE, STARTED, "if _unwritten(device):", True),
    ("udev_started_a_gone_array_is_no_error", WRITE, "        return False  # it is gone\n", "        raise\n", True),
    ("udev_started_the_old_slices_are_named", WRITE, MEMBERS, "set(storage.running_members(device))", True),
    ("udev_started_only_its_own_slices_are_named", WRITE, MEMBERS, "{os.path.realpath(path) for path in old}", True),
    ("udev_started_arrays_are_stopped", WRITE, "            storage.stop_md_zone(device)\n", "            pass\n", True),
    ("udev_started_what_cannot_be_stopped_is_a_doubtful_disk", WRITE, 'raise DoubtfulDisksError(f"{what}, and cannot', 'raise TranscendSysError(f"{what}, and cannot', True),
    ("udev_started_what_cannot_be_stopped_ends_the_start", WRITE, '            raise DoubtfulDisksError(f"{what}, and cannot be stopped: {error}") from error\n', "            continue\n", True),
    ("udev_started_an_old_slice_that_is_left_ends_the_start", WRITE, "    found = _run_with(old)\n    if found:\n", "    found = _run_with(old)\n    if not old:\n", True),
    ("udev_started_an_old_slice_that_is_left_is_a_doubtful_disk", WRITE, "raise DoubtfulDisksError(f\"{'; '.join(found.values())}.", "raise TranscendSysError(f\"{'; '.join(found.values())}.", True),
    ("udev_started_mdadm_gets_no_old_slices", ASSEMBLE, CURRENT, "list(verified)", True),
    ("udev_started_mdadm_gets_some_slices", ASSEMBLE, CURRENT, CURRENT.replace(" or list(verified)", ""), True),
    ("udev_started_the_start_is_told_which_are_old", OPS, "    start.old = {os.path.realpath(path) for path in old}\n", "", True),
    ("udev_started_before_any_zone", OPS, "    stop_arrays_with(old)\n", "", True),
    ("udev_started_checked_at_the_end", OPS, "    require_left_out(sorted(start.old - start.by_force()))\n", "", True),
    ("udev_started_the_start_passes_them_on", OPS, "_boot_devices(state, parts, [*old, *start.aside], state_dir,", "_boot_devices(state, parts, [*start.aside], state_dir,", True),
    ("last_write_a_start_says_which_disk_a_slice_is_on", OPS, '{row["path"]: row.get("pkname") for row in rows}', "{}", True),
    ("last_write_a_start_looks_at_old_copies_too", OPS, "rebind.with_old_copies(state, rows, parts)", "parts", True),
    ("last_write_only_copies_are_looked_at", REBIND, "for slices in strange.values() if _copy_age(state, slices, own)]", "for slices in strange.values()]", True),
    ("last_write_notes_and_the_error_make_one_sentence", OPS, 'note.rstrip(".") for note', "note for note", True),

    # The arrays rest until the disk is detached.
    ("rest_the_arrays_are_stopped", OPS, "    except DoubtfulDisksError as error:\n        trouble = ", "    except ZeroDivisionError as error:\n        trouble = ", True),
    ("rest_only_when_a_disk_is_in_doubt", OPS, "    except DoubtfulDisksError as error:\n        trouble = ", "    except TranscendSysError as error:\n        trouble = ", True),
    ("rest_not_of_a_pool_that_is_mounted", OPS, MOUNTED, "        if False:\n", True),
    ("rest_of_a_pool_at_whose_path_something_else_is_mounted", OPS, MOUNTED, '        if mounted_at(state["mountpoint"]):\n', True),
    ("rest_a_failed_stop_does_not_hide_the_refusal", OPS, HIDDEN + 'f"The pool\'s', HIDDEN.replace("(TranscendSysError, OSError, ValueError)", "ZeroDivisionError") + 'f"The pool\'s', True),
    ("rest_a_failed_look_at_the_disks_does_not_hide_it", OPS, HIDDEN + '[f"the disks', HIDDEN.replace("(TranscendSysError, OSError, ValueError)", "ZeroDivisionError") + '[f"the disks', True),
    ("rest_no_other_command_comes_in_between", OPS, "with pool_lock(state_dir, pool), _doubtful_disks_rest(pool, state_dir):", "with _doubtful_disks_rest(pool, state_dir), pool_lock(state_dir, pool):", True),
    ("rest_what_was_not_stopped_is_named", OPS, "        if trouble:\n", "        if False:\n", True),
    ("rest_nothing_is_said_when_all_are_stopped", OPS, "{', '.join(kept)}.\" if kept else \"\"\n", "{', '.join(kept)}.\"\n", True),
    ("rest_a_note_does_not_hide_the_reason", "transcend_dirty_start.py", 'return type(error)("; ".join([*held, str(error)]))', 'return TranscendSysError("; ".join([*held, str(error)]))', True),
    ("rest_two_partitions_with_one_label", SYS, "class AmbiguousLabelError(DoubtfulDisksError):", "class AmbiguousLabelError(TranscendSysError):", True),
    ("rest_two_disks_with_the_labels_of_one_drive", REBIND, "    return DoubtfulDisksError(", "    return TranscendSysError(", True),
    ("rest_an_old_disk", WRITE, "                raise DoubtfulDisksError(said)\n", "                raise TranscendSysError(said)\n", True),
    ("rest_a_disk_that_is_old_unless_the_user_knows_better", WRITE, '            raise DoubtfulDisksError(". ".join(', '            raise TranscendSysError(". ".join(', True),
    ("rest_slices_in_several_arrays", ASSEMBLE, 'raise DoubtfulDisksError(f"the slices of', 'raise TranscendSysError(f"the slices of', True),
    ("rest_slices_of_different_arrays", ASSEMBLE, 'raise DoubtfulDisksError(f"conflicting md UUIDs', 'raise TranscendSysError(f"conflicting md UUIDs', True),
    ("rest_a_drive_on_two_disks", REBIND, "        if len(parents) != 1:\n            raise DoubtfulDisksError(", "        if len(parents) != 1:\n            raise TranscendSysError(", True),
    ("rest_a_drive_that_lacks_a_partition", REBIND, "                raise DoubtfulDisksError(", "                raise TranscendSysError(", True),
    ("rest_two_drives_on_one_disk", REBIND, "        if parent in owners:\n            raise DoubtfulDisksError(", "        if parent in owners:\n            raise TranscendSysError(", True),
    ("rest_a_member_that_is_not_the_pools", ASSEMBLE, 'raise DoubtfulDisksError(f"unverified active members', 'raise TranscendSysError(f"unverified active members', True),
    ("rest_every_slice_of_the_pool_counts", REBIND, LABEL, LABEL + "[:1]", True),
    ("rest_a_disk_of_another_pool_does_not", REBIND, LABEL, 'if row.get("partlabel") in labels]', True),
    ("rest_other_labels_do_not", REBIND, LABEL, 'if not is_strange(row.get("partuuid"), (labels.get(row.get("partlabel")) or (None, None))[1])]', True),
    ("rest_arrays_that_never_started", SYS, "for device in [*inactive_arrays_holding(parts), *running_arrays_holding(parts)]:", "for device in running_arrays_holding(parts):", True),
    ("rest_arrays_that_run", SYS, "for device in [*inactive_arrays_holding(parts), *running_arrays_holding(parts)]:", "for device in inactive_arrays_holding(parts):", True),
    ("rest_one_in_use_does_not_keep_the_others", SYS, "            kept.append(device)\n", "            return [device]\n", True),
    ("rest_one_in_use_is_reported", SYS, "            kept.append(device)\n", "            pass\n", True),

    # What status and monitor say.
    ("status_says_that_the_pool_is_not_mounted", CLI, '    if not data.get("mounted", True):\n', "    if False:\n", True),
    ("status_says_it_only_of_a_pool_that_is_not_mounted", CLI, '    if not data.get("mounted", True):\n', "    if True:\n", True),
    ("mounted_a_path_with_a_space", SYS, "lambda code: chr(int(code[1], 8))", "lambda code: code[0]", True),
    ("mounted_a_path_that_is_no_text", SYS, 'encoding="utf-8", errors="surrogateescape"', 'encoding="utf-8"', True),
    ("mounted_the_last_one_counts", SYS, "                found = os.path.realpath(source)", "                return os.path.realpath(source)", True),
    ("mounted_a_link_to_the_device", SYS, 'os.path.realpath(source) if source.startswith("/") else source', "source", True),
    ("monitor_a_pool_that_is_about_to_be_mounted_is_none", OPS, '    if busy and not st["mounted"]:\n', "    if False:\n", True),
    ("monitor_a_mounted_pool_is_judged_while_a_command_works", OPS, '    if busy and not st["mounted"]:\n', "    if busy:\n", True),
    ("monitor_the_lock_is_read_before_the_state", OPS, "    busy = _pool_operation_active(state_dir, pool)\n    if not busy:\n",
     "    cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)\n    busy = _pool_operation_active(state_dir, pool)\n    if not busy:\n", True),
    # Btrfs remembers the newer state of disks that were detached.
    ("btrfs_forgets_only_when_it_refuses", ASSEMBLE, 'if run_cmd(["btrfs", "device", "scan", *devices], check=False).returncode == 0:', "if False:", True),
    ("btrfs_a_refusal_is_noticed", ASSEMBLE, 'if run_cmd(["btrfs", "device", "scan", *devices], check=False).returncode == 0:', "if True:", True),
    ("btrfs_forgets_what_it_has_seen", ASSEMBLE, FORGET, "", True),
    ("btrfs_forgets_everything_that_is_not_mounted", ASSEMBLE, '"scan", "--forget"]', '"scan", "--forget", *devices]', True),
    ("btrfs_the_others_are_shown_again", ASSEMBLE, OTHERS, "", True),
    ("btrfs_an_error_with_the_others_is_none", ASSEMBLE, OTHERS, OTHERS.replace(", check=False", ""), True),
    ("btrfs_the_pools_arrays_come_last", ASSEMBLE, OTHERS + AGAIN, AGAIN + OTHERS, True),
    ("btrfs_the_pools_arrays_are_shown_again", ASSEMBLE, AGAIN, "", True),
    ("btrfs_a_second_refusal_is_an_error", ASSEMBLE, AGAIN, AGAIN.replace("*devices]", "*devices], check=False"), True),
    ("monitor_a_pool_that_is_not_mounted_is_an_alarm", OPS, '    elif not st["mounted"]:\n        st["action"] = "alert_only"', '    elif not st["mounted"]:\n        st["action"] = "none"', True),

    # A zone that is older than the rest of the pool.
    ("old_zones_btrfs_shows_where_its_number_is", WRITE, "array.seek(start + BTRFS_SUPERBLOCK + 64)", "array.seek(start + BTRFS_SUPERBLOCK + 56)", True),
    ("old_zones_the_number_has_eight_bytes", WRITE, 'struct.unpack("<8sQ", array.read(16))', 'struct.unpack("<8sI", array.read(12))', True),
    ("old_zones_only_a_filesystem_has_a_number", WRITE, MAGIC, "return number", True),
    ("old_zones_an_array_can_be_unreadable", WRITE, "    except (OSError, struct.error):\n", "    except struct.error:\n", True),
    ("old_zones_an_array_can_be_too_short", WRITE, "    except (OSError, struct.error):\n", "    except OSError:\n", True),
    ("old_zones_a_member_may_show_no_slot", WRITE, "if (head := header(part))})", "if (head := header(part)) or True})", True),
    ("old_zones_without_a_superblock_nothing_is_known", WRITE, "    if not heads:\n        return Others(mine, doubtful & mine, {}, 1)\n", "", True),
    ("old_zones_the_newest_superblock_tells", WRITE, 'for head in heads if head["events"] == newest for number', "for head in heads for number", True),
    ("old_zones_a_slot_that_was_taken_over_does_not_count", WRITE, 'in head["members"]} - {head["member"] for head in heads}', 'in head["members"]}', True),
    ("old_zones_one_that_cannot_be_read_is_away", WRITE, OTHER, OTHER.replace("not head or ", "not head:\n            continue\n        if "), True),
    ("old_zones_a_slice_of_another_array_does_not_count", WRITE, OTHER, "        if not head:\n", True),
    ("old_zones_one_that_runs_is_not_away", WRITE, "for part, did in drives.items() if part not in here and did", "for part, did in drives.items() if did", True),
    ("old_zones_a_copy_can_be_in_its_place", WRITE, "        elif did in doubtful:\n            more[did] = NO_PROOF\n", "", True),
    ("old_zones_an_old_copy_can_be_in_its_place", WRITE, COPIED, "        elif False:\n", True),
    ("old_zones_one_that_dropped_out_has_less", WRITE, COPIED, COPIED.replace('head["member"] in served and ', ""), True),
    ("old_zones_one_that_left_at_the_last_write_is_no_copy", WRITE, COPIED, COPIED.replace(' and head["events"] < newest - 1', ""), True),
    ("old_zones_two_writes_behind_is_a_copy", WRITE, COPIED, COPIED.replace("newest - 1", "newest - 2"), True),
    ("old_zones_enough_others_can_have_used_it", WRITE, ENOUGH, ENOUGH.replace(">=", ">"), True),
    ("old_zones_any_other_is_not_enough", WRITE, ENOUGH, "return found", True),
    ("old_zones_what_is_wrong_with_the_disk_is_told", WRITE, 'f"{did} ({why})" if why else did for did', "did for did", True),
    ("old_zones_a_power_failure_costs_one_state", WRITE, STATES, STATES.replace(" - 1]", "]"), True),
    ("old_zones_two_states_are_too_many", WRITE, STATES, STATES.replace(" - 1]", " - 2]"), True),
    ("old_zones_a_sound_pool_costs_no_look_at_its_slices", WRITE, "    if not behind:\n        return found\n", "", True),
    ("old_zones_an_array_that_had_failed_can_be_behind", WRITE, "        if lacked:\n            found", "        if True:\n            found", True),
    ("old_zones_the_drive_that_is_away_can_have_the_rest", WRITE, "lacked = others[idx].lacked() or [", "lacked = [", True),
    ("old_zones_the_last_member_can_be_an_old_copy", WRITE, COPY, "old = ", True),
    ("old_zones_the_drive_itself_has_all_there_is", WRITE, COPY, COPY.replace("doubtful", "here"), True),
    ("old_zones_another_zone_can_show_the_copy", WRITE, "for other in others.values() for did, why in other.more.items() if why == OLD_COPY}", "for did in ()}", True),
    ("old_zones_only_an_old_copy_counts_in_another_zone", WRITE, "in other.more.items() if why == OLD_COPY}", "in other.more.items()}", True),
    ("old_zones_only_where_the_copy_is_in_use", WRITE, "dict.fromkeys(copies & others[idx].here, f", "dict.fromkeys(copies, f", True),
    ("old_zones_every_disk_is_looked_at", WRITE, SERIALS, "_doubtful(here, drives, serials)", True),
    ("old_zones_also_one_that_no_drive_has", WRITE, SERIALS, "_doubtful(drives, drives, serials)", True),
    ("old_zones_only_the_disk_that_is_in_use_is_named", WRITE, "return Others(mine, doubtful & mine, more", "return Others(mine, doubtful, more", True),
    ("old_zones_the_serial_numbers_come_from_the_pools_file", OPS, "old_zones(state, found, start.serials)", "old_zones(state, found, {})", True),
    ("old_zones_one_without_a_number_is_not_judged", WRITE, "(number := _saved_state(device)) is not None}", "(number := _saved_state(device) or 0) >= 0}", True),
    ("old_zones_they_are_refused", DIRTY, REFUSED, "        if False:\n", True),
    ("old_zones_without_one_nothing_is_refused", DIRTY, REFUSED, "        if not (agreed and all(agreed)):\n", True),
    ("old_zones_the_option_uses_them", DIRTY, REFUSED, "        if agreed:\n", True),
    ("old_zones_the_user_knows_of_every_one", DIRTY, REFUSED, "        if agreed and not any(agreed):\n", True),
    ("old_zones_every_zone_is_agreed_to_by_itself", DIRTY, "for idx in zones for said in words({key: [idx]})]", "for idx in zones for said in words({key: zones})]", True),
    ("old_zones_their_arrays_are_stopped", DIRTY, "            raise DoubtfulDisksError(f\"{'; '.join([*_older_ones(", "            raise TranscendSysError(f\"{'; '.join([*_older_ones(", True),
    ("old_zones_they_are_marked", DIRTY, "for idx in zones):\n            self.mark(idx)\n", "for idx in zones):\n            pass\n", True),
    ("old_zones_the_user_is_told", DIRTY, "        self.behind, self.alone = behind, alone\n", "        self.alone = alone\n", True),
    ("old_zones_a_failed_start_names_the_drive", DIRTY, "*_older_ones(self.behind), ", "", True),
    ("old_zones_every_start_looks_at_them", OPS, "    start.accept(old_zones(", "    (old_zones(", True),
    ("old_zones_also_those_that_a_command_works_on", OPS, "old_zones(state, found, start.serials)",
     "old_zones(state, {idx: device for idx, device in found.items() if idx not in half_removed.in_transit(state, half_done)}, start.serials)", True),
]
