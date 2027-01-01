"""Fault arms for test_running_operation.py: what status and monitor say while a command works on the pool."""

OPS, REPLACE, RELAYOUT, SYS, CLI = "transcend_ops.py", "transcend_replace_journal.py", "transcend_relayout_journal.py", "transcend_sys.py", "transcendraid.py"

RUNNING_MUTATIONS = [
    # Which command is at work, and whether it still is.
    ("running_the_lock_is_read_before_the_state", OPS,
     "            return running, _load_operational_state(state_dir, pool, loop_only, allow_removal=True, allow_reclaim=True, allow_reprotect=True,\n"
     "                                                    read_only=True, allow_replace=True, allow_add=True, allow_relayout=True, allow_conversion=True)\n",
     "            state = _load_operational_state(state_dir, pool, loop_only, allow_removal=True, allow_reclaim=True, allow_reprotect=True,\n"
     "                                            read_only=True, allow_replace=True, allow_add=True, allow_relayout=True, allow_conversion=True)\n"
     "            return _pool_operation_active(state_dir, pool), state\n", True),
    ("running_status_looks_again_while_a_command_works", OPS, "for look in range(1, STATUS_LOOKS + 1):", "for look in [STATUS_LOOKS]:", True),
    ("running_status_does_not_look_for_ever", OPS, "STATUS_LOOKS = 10 ", "STATUS_LOOKS = 100 ", True),
    ("running_status_reports_the_error_of_its_last_look", OPS, "            if look == STATUS_LOOKS or True not in", "            if True not in", True),
    ("running_status_reports_an_error_at_once_when_no_command_works", OPS, "or True not in (running, _pool_operation_active(state_dir, pool)):", "or False:", True),
    ("running_a_command_that_ended_during_the_look_explains_it", OPS, "True not in (running, _pool_operation_active(state_dir, pool)):", "True not in (_pool_operation_active(state_dir, pool),):", True),
    ("running_a_command_that_began_during_the_look_explains_it", OPS, "True not in (running, _pool_operation_active(state_dir, pool)):", "True not in (running,):", True),
    ("running_a_repair_does_not_wait_for_another_command", OPS, "    if not working and _repairable(st) and _pool_operation_active(state_dir, pool):", "    if False:", True),
    ("running_a_healthy_pool_has_nothing_to_wait_for", OPS, "    if not working and _repairable(st) and _pool_operation_active", "    if not working and _pool_operation_active", True),
    ("running_monitor_says_why_it_does_not_repair", OPS, "The repair can start when it has ended", "", True),
    ("running_status_waits_between_two_looks", OPS, "                raise\n        time.sleep(1)\n", "                raise\n", True),
    ("running_status_tells_the_replace_journal", OPS, "**replacing.report(state, running),", "**replacing.report(state),", True),
    ("running_status_tells_the_split_journal", OPS, "**_relayout_report(state, pool_state, running),", "**_relayout_report(state, pool_state),", True),
    ("running_status_tells_the_conversion", OPS, "**convert.report(state, running),", "**convert.report(state, False),", True),
    ("running_status_tells_the_removal", OPS, "**_removal_report(running, state, zone_views, drive_views, mounted),",
     "**_removal_report(False, state, zone_views, drive_views, mounted),", True),
    ("running_split_is_reported_as_running", OPS, "**relayout_journal.report(state, running)}", "**relayout_journal.report(state)}", True),
    ("running_only_a_pending_replace_or_add_can_be_running", REPLACE, 'f"{which}_in_progress": running if journal else None})',
     'f"{which}_in_progress": running})', True),
    ("running_only_a_pending_split_can_be_running", RELAYOUT, '"relayout_in_progress": running if state.get(KEY) else None}', '"relayout_in_progress": running}', True),

    # What they say.
    ("running_the_replace_line_says_that_it_runs", REPLACE, "    if running is False:", "    if True:", True),
    ("running_the_replace_line_says_that_it_stopped", REPLACE, "    if running is False:", "    if False:", True),
    ("running_the_replace_line_counts_what_is_done", REPLACE, "f\"{len(journal['done'])} of {len(journal['steps'])} zone steps\"",
     "f\"{len(journal['steps'])} of {len(journal['steps'])} zone steps\"", True),
    ("running_the_replace_line_says_whether_the_lock_could_be_read", REPLACE, "{LOCK_NOTES[running]}", "{LOCK_NOTES[True]}", True),
    ("running_the_split_line_says_that_it_runs", RELAYOUT, " if running is False else (", " if not running or running else (", True),
    ("running_the_split_line_says_whether_the_lock_could_be_read", RELAYOUT, '("is", LOCK_NOTES[running])', '("is", LOCK_NOTES[True])', True),
    ("running_the_removal_line_says_that_it_runs", OPS, " if running is False else LOCK_NOTES[running]\n", "\n", True),
    ("running_the_note_for_a_held_lock", SYS, 'LOCK_NOTES = {True: "A pool operation holds the lock.', 'LOCK_NOTES = {True: "The lock is held.', True),
    ("running_the_note_for_an_unreadable_lock", SYS, 'None: "Cannot read the pool lock.', 'None: "The pool is locked.', True),
    ("running_the_command_line_shows_an_add", CLI, '    if data.get("add_status"):', "    if False:", True),

    # What holds no data.
    ("running_a_zone_that_a_removal_emptied_holds_no_data", OPS, 'emptied = removed.get("phase") in ("clear", "rebuild") and not', "emptied = False and not", True),
    ("running_a_zone_that_a_removal_empties_holds_data", OPS, 'removed.get("phase") in ("clear", "rebuild")', 'removed.get("phase") in ("evacuate", "clear", "rebuild")', True),
    ("running_a_zone_that_a_removal_gave_back_holds_data", OPS, 'removed.get("phase") in ("clear", "rebuild")', 'removed.get("phase") in ("clear", "rebuild", "add")', True),
    ("running_a_recovery_in_a_removal_proves_nothing", OPS, ' and not removed.get("recovery_uuid")\n', "\n", True),
    ("running_a_zone_that_an_add_emptied_holds_no_data", OPS, ', replacing.emptied_zone(state)} - {None}', "} - {None}", True),
    ("running_a_zone_with_a_new_array_holds_no_data_yet", REPLACE, '(state, "evacuated", "created")', '(state, "evacuated")', True),
    ("running_a_zone_that_an_add_empties_holds_data", REPLACE, '(state, "evacuated", "created")', '(state, "decided", "evacuated", "created")', True),
    ("running_a_zone_that_an_add_gives_back_holds_data", REPLACE, '(state, "evacuated", "created")', '(state, "evacuated", "created", "wiped")', True),
    ("running_a_zone_that_grows_in_place_holds_data", REPLACE, '.get("path") == "recreate" and step["widen"].get("phase") in phases', '.get("phase") in phases', True),
    ("running_a_finished_widening_holds_data", REPLACE, " if step[\"zone_idx\"] not in journal[\"done\"]\n            and (step", " if (step", True),
    ("running_the_state_passes_over_a_missing_zone_without_data", OPS, '    missing -= sum(z["sync_action"] == "missing" for z in emptied)\n', "", True),
    ("running_the_state_passes_over_a_zone_without_data_that_is_built", OPS, '    degraded -= sum(z["degraded"] > 0 for z in emptied)\n', "", True),
    ("running_a_missing_zone_is_not_a_degraded_one", OPS, '    degraded -= sum(z["degraded"] > 0 for z in emptied)\n', '    degraded -= sum(z["degraded"] != 0 for z in emptied)\n', True),

    # What monitor makes of it.
    *((f"running_monitor_leaves_a_running_{work}_alone", OPS, 'for work in ("removal", "replace", "add", "conversion", "relayout"))', f'for work in {rest})', True)
      for work, rest in ((w, tuple(x for x in ("removal", "replace", "add", "conversion", "relayout") if x != w))
                         for w in ("removal", "replace", "add", "conversion", "relayout"))),
    ("running_monitor_reports_what_lacks_redundancy", OPS, 'st["action"] = "alert_only" if _lacks_redundancy(st) else working', 'st["action"] = working', True),
    ("running_monitor_passes_over_the_zone_without_data", OPS, "    emptied = _emptied_zones(st) | (", "    emptied = set() | (", True),
    ("running_monitor_reports_a_drive_that_is_gone", OPS, 'any(d["status"] == "missing" for d in st["drives"])\n            or', "False\n            or", True),
    ("running_monitor_reports_a_zone_that_lacks_a_member", OPS, 'or any((z["degraded"] or "failure" in z) and z["zone_idx"] not in emptied for z in st["zones"]))', "or False)", True),
    ("running_monitor_looks_twice_before_it_reports", OPS, "    if _work_in_progress(st) and _lacks_redundancy(st):", "    if False:", True),
]
