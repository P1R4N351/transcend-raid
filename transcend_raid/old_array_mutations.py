"""Fault arms for the old arrays that init, add and replace stop with --force-wipe."""
from __future__ import annotations

OLD, SYS, OPS, EXT = "transcend_old_arrays.py", "transcend_sys.py", "transcend_ops.py", "transcend_ops_ext.py"

FREE = "    if force_wipe:\n        old_arrays.release([real_new],"
LOOKS = "        old_arrays.release([new_device], loop_only=loop_only, state_dir=state_dir, given_up=_given_up(state, old_target))\n"
HELD = "        if judged.old or judged.going_on:\n"

OLD_ARRAY_MUTATIONS: list[tuple[str, str, str, str, bool]] = [
    # Finding the arrays.
    ("old_arrays_looked_up_after_udev_is_done", OLD, "    storage.run_cmd(storage.SETTLE_UDEV, check=False)  #", "    pass  #", True),
    ("old_arrays_empty_disk_reads_no_pool", OLD, "    if not (arrays or slices):\n", "    if False:\n", True),
    ("old_arrays_disk_of_a_stopped_pool_is_looked_up", OLD, "    if not (arrays or slices):\n", "    if not arrays:\n", True),
    ("old_arrays_on_an_empty_disk_count", OLD, "    if not (arrays or slices):\n", "    if not slices:\n", True),
    ("old_arrays_disk_given_by_a_link", OLD, "os.path.basename(os.path.realpath(disk))", "os.path.basename(disk)", True),
    ("old_arrays_on_a_partition_count", OLD, 'for entry in (storage.MD_SYSFS / name).glob("*/partition")', "for entry in ()", True),
    ("old_arrays_on_the_whole_disk_count", OLD, "    nodes = whole | slices\n", "    nodes = slices\n", True),
    ("old_arrays_elsewhere_do_not_count", OLD, "if array and array.members & nodes}", "if array}", True),
    ("old_arrays_going_away_are_skipped", OLD, "    except OSError:\n        return None\n", "    except KeyError:\n        return None\n", True),
    ("old_arrays_that_run_are_told_apart", OLD, 'Array(state != "inactive" or metadata', "Array(metadata", True),
    ("old_arrays_firmware_container_counts_as_running", OLD, ' or metadata.startswith("external:")', "", True),
    # What the saved pools say.
    ("old_arrays_slice_of_a_zone_is_listed", OLD, "        listed = (did, num) in zones\n", "        listed = False\n", True),
    ("old_arrays_listed_slice_is_in_service_whatever_the_status", OLD, 'listed or drive.get("status") not in', 'drive.get("status") not in', True),
    ("old_arrays_drive_status_counts", OLD, 'listed or drive.get("status") not in RETIRED_STATUSES', "listed", True),
    ("old_arrays_first_version_known_by_label", OLD, 'part.get("partuuid") or storage.partlabel_path(f"{pool}_{did}_p{num}")',
     'part.get("partuuid")', True),
    ("old_arrays_label_leads_to_the_node", OLD, ' + saved.get(node, [])', "", True),
    ("old_arrays_unnamed_partition_matches_nothing", OLD, "        if key:\n", "        if True:\n", True),
    ("old_arrays_saved_guid_in_any_case", OLD, "yield key.lower(),", "yield key,", True),
    ("old_arrays_journal_guid_in_any_case", OLD, "yield guid.lower(),", "yield guid,", True),
    ("old_arrays_read_guid_in_any_case", OLD, "saved.get(guid.lower(), [])", "saved.get(guid, [])", True),
    ("old_arrays_read_the_guid_from_the_disk_when_udev_has_none", OLD, 'storage.run_cmd(["blkid", "-p", "-s", "PART_ENTRY_UUID", "-o", "value", node], check=False).stdout.strip()', '""', True),
    ("old_arrays_a_disk_without_guids_is_no_error", OLD, '"value", node], check=False)', '"value", node])', True),
    ("old_arrays_unfinished_add_or_replace_uses_its_slices", OLD, '*(journal.get("partuuids") or ()), ', "*(), ", True),
    ("old_arrays_unfinished_rebuild_uses_its_slices", OLD, ', *(journal.get("parts") or {}).values()', ",", True),
    ("old_arrays_unreadable_pool_refused", OLD, '            raise TranscendSysError(f"cannot tell whether a saved pool uses this disk: '
     '{path} is not readable as a pool ({exc!r})") from exc', "            continue", True),
    # The verdict.
    ("old_arrays_slice_in_service_refused", OLD, "    _refuse_used(slices, saved, arrays, own, needed)\n", "", True),
    ("old_arrays_slice_that_has_left_is_free", OLD, "            if row.in_service and row.user != given_up:", "            if row.user != given_up:", True),
    ("old_arrays_one_record_is_the_proof", OLD, "if len(rows) != 1 or rows[0].listed]", "if not rows or rows[0].listed]", True),
    ("old_arrays_listed_slice_elsewhere_keeps_the_array", OLD, "if len(rows) != 1 or rows[0].listed]", "if len(rows) != 1]", True),
    ("old_arrays_running_one_needs_proof", OLD, "        return not unproven\n", "        return True\n", True),
    ("old_arrays_running_one_with_proof_is_stopped", OLD, "        return not unproven\n", "        return False\n", True),
    ("old_arrays_unproven_slice_elsewhere_keeps_the_array", OLD, "    if others:\n", "    if False:\n", True),
    ("old_arrays_chosen_disks_need_no_proof", OLD, "others = [node for node in unproven if node not in chosen]", "others = unproven", True),
    # Stopping them.
    ("old_arrays_checks_before_the_first_stop", OLD, "        storage._check_target_tree(info, mounted, True, released=old, left=going_on)\n", "        pass\n", True),
    ("old_arrays_checks_every_disk_first", OLD, "    for disk in disks:\n", "    for disk in disks[:1]:\n", True),
    ("old_arrays_gone_meanwhile_is_fine", OLD, "        if now is None:\n", "        if False:\n", True),
    ("old_arrays_changed_meanwhile_is_not_stopped", OLD, "        if now != judged.arrays[device]:\n", "        if False:\n", True),
    ("old_arrays_changed_meanwhile_are_judged_again", OLD, "    for _ in range(LOOKS):\n", "    for _ in range(1):\n", True),
    ("old_arrays_that_change_all_the_time_end_the_command", OLD, "    raise TranscendSysError(f\"{changed} changed", "    str(f\"{changed} changed", True),
    ("old_arrays_are_stopped", OLD, "        else:\n            storage.stop_md_zone(device)\n", "", True),
    # The start that udev has ordered for later, and the superblock under a new partition.
    ("old_arrays_no_late_start_while_others_are_stopped", OLD, "        storage.cancel_late_start(device)  # all of them first: stopping", "        pass  # all of them first: stopping", True),
    ("old_arrays_late_start_cancelled_by_every_stop", SYS, "        cancel_late_start(real_md)\n", "", True),
    ("old_arrays_late_start_cancelled_first", SYS, '        cancel_late_start(real_md)\n        run_cmd(["mdadm", "--stop", real_md])\n',
     '        run_cmd(["mdadm", "--stop", real_md])\n        cancel_late_start(real_md)\n', True),
    ("old_arrays_late_start_only_of_one_never_started", SYS, '"array_state").read_text().strip() == "inactive"\n    except OSError:\n        return  # there',
     '"array_state").read_text().strip() != ""\n    except OSError:\n        return  # there', True),
    ("old_arrays_late_start_of_no_array", SYS, "        return  # there is no such array", "        never_started = True  # there is no such array", True),
    ("old_arrays_late_start_only_with_systemd", SYS, "    if never_started and os.path.isdir(SYSTEMD_RUN_DIR):", "    if never_started:", True),
    ("old_arrays_late_start_may_be_absent", SYS, 'f"mdadm-last-resort@{name}.timer"], check=False)', 'f"mdadm-last-resort@{name}.timer"])', True),
    ("old_arrays_superblock_under_a_new_partition_wiped", SYS, '"--no-reread", "--wipe-partitions", "always", dev_path]', '"--no-reread", dev_path]', True),
    ("old_arrays_about_to_be_stopped_are_no_holders", SYS, ' != "part" and path not in released:', ' != "part":', True),
    ("old_arrays_holder_that_is_an_array_gets_the_hint", SYS, '(hint if path.startswith("/dev/md") else "")', '""', True),
    ("old_arrays_other_holder_gets_no_hint", SYS, '(hint if path.startswith("/dev/md") else "")', "hint", True),
    # The four commands, each only with --force-wipe.
    ("old_arrays_released_by_init", OPS, "    if force_wipe:\n        old_arrays.release(devices,", "    if False:\n        old_arrays.release(devices,", True),
    ("old_arrays_init_asks_for_force_wipe", OPS, "    if force_wipe:\n        old_arrays.release(devices,", "    if True:\n        old_arrays.release(devices,", True),
    ("old_arrays_init_gives_all_disks_together", OPS, "old_arrays.release(devices,", "old_arrays.release(devices[:1],", True),
    ("old_arrays_released_by_add", OPS, "    if force_wipe:\n        old_arrays.release([device],", "    if False:\n        old_arrays.release([device],", True),
    ("old_arrays_add_asks_for_force_wipe", OPS, "    if force_wipe:\n        old_arrays.release([device],", "    if True:\n        old_arrays.release([device],", True),
    ("old_arrays_released_by_replace", EXT, "    _free_target(state, old_target, real_new, **asked)\n", "", True),
    ("old_arrays_released_by_a_moved_replace", EXT, '    _free_target(state, journal["old_id"], real_new, **asked)\n', "", True),
    ("old_arrays_replace_asks_for_force_wipe", EXT, FREE, FREE.replace("force_wipe", "True"), True),
    ("old_arrays_are_released_for_replace_with_consent", EXT, FREE, FREE.replace("force_wipe", "False"), True),
    ("old_arrays_replace_judges_them_only_with_consent", EXT, "    if force_wipe:\n        judged =", "    if True:\n        judged =", True),
    # replace stops nothing before every other check has passed.
    ("old_arrays_replace_only_judges_them_first", EXT, "        judged = old_arrays.check([new_device], ", LOOKS + "        judged = old_arrays.check([new_device], ", True),
    ("old_arrays_replace_judges_them_before_anything_changes", EXT, HELD, "        if False:\n", True),
    ("old_arrays_replace_knows_a_disk_that_one_holds", EXT, HELD, "        if judged.going_on:\n", True),
    ("old_arrays_replace_checks_a_free_disk_at_once", EXT, HELD, "        if True:\n", True),
    ("old_arrays_replace_checks_the_disk_when_they_are_gone", EXT, "        validate_target_device(real_new, loop_only=loop_only, allow_wipe_signatures=True)\n", "", True),
]
