"""Fault arms for test_consent.py and test_service_record.py: what the user has to agree to, which drives the pool was used without, and what to ask when a start
by force was cut off and a better drive is back (BetterDriveTests in test_undone_start.py)."""

DIRTY, WRITE, OPS, CLI, RECORD = "transcend_dirty_start.py", "transcend_last_write.py", "transcend_ops.py", "transcendraid.py", "transcend_service_record.py"
DESTROY = "transcend_destroy.py"
AGREED = "        return self.without_missing and what in self.asked.get(str(idx), [])\n"
NEW = "            if self.without_missing and any(what not in self.asked.get(idx, []) for idx, named in self.named.items() for what in named):\n"
CHANGED = "            if self.named != self.asked:\n"
TELLS = '        if view["degraded"] < 0 or "failure" in view:\n'
SOUND = '        elif view["degraded"] == 0 and len(members) == len(listed):\n'
KEPT = "    return {KEY: found} if found or KEY in state else {}\n"
ALONE = "        if runs and others and runs <= old.keys():\n"
OTHER = """            if mounted_at(state["mountpoint"]) not in {view["real_dev"] for view in views}:\n"""
FREE, PARTS = "            if not free:\n", "parts = dirty.used(state) if used else {}\n"
RECORDED = "            parts.update(service.record({**state, **parts}, views, _active_md_members, int(time.time())))\n"
BESIDE = "                if parts:\n                    _save_file(state_dir, pool, path, service.note(saved, parts))\n"
KNOWN = "{**zones.get(idx, {}), **known.get(idx, {})}"
CLOCK = "    clock = apart and all(served[path] < _served(heads[other]) for path in level for other in apart)\n"
CUT = """    cut = all(heads[path]["role"] in _served(heads[other]) for path in level if not heads[path]["rebuilding"] for other in behind)\n"""
WAY = 'WRONG_CLOCK if clock else CUT_OFF if cut and not apart else ""'
GIVE_UP = "            start = self._give_up(start, now) if question else start\n"
STANDS = """    if now and max(map(_number, now.values())) <= start.get("given_up", -1):\n        return False\n"""
ASKED = "if used and not mounted else None\n"
REFUSED = "            refused = [question] if question and not self.agreed(start[\"zone\"], _which_state([question])) else []\n"
SAME = "        same.setdefault(question[1], []).append(question)\n"
BETTER = """            for old in taken if did in start["away"] and block[ARRAY] == latest[ARRAY] and number not in _table(latest)[1] else ():\n"""
LACKED = "                if _number(known) < _number(block) and _table(known)[0] not in members:\n"
COPIES = "{**{key: row for slices in strange.values() for key, row in slices.items()}, **labelled}"
OLDEST = """        for start in reversed(self.state.get("forced", [])):\n            saved = _notes_of(start) if uuid"""
AWAY = "(sorted(did for part, did in drives.items() if part not in there) for there in (before, parts))"
RUNS_WITHOUT = '                **service.runs_without(self.state, start["zone"], start["without"], start["at"])}\n'
ASIDE = "    if not out or not _enough([*others.values()]) or ran & {head[\"member\"] for head in unused.values()}:\n"
STUCK = "    stuck = not _enough([heads[path] for path in array.current if path in heads]) and contradict(heads) and not contradict(others)\n"
TAKEN = "    if not stuck and not out & (array.current.keys() | array.apart.keys()):\n"
TOGETHER = """    return any(_enough([other for other in heads if other["member"] in head["members"] and head["member"] in other["members"]]) for head in heads)\n"""
CHOICE = "    return (set(out), choice) if choice or later else (set(), False)\n"
DECIDED = "            if question and not decided(zone[\"zone_idx\"], sorted([drives[path], rows[path][1]] for path in out - passed), _two_states([question])):\n"
CHOSEN = '        return self.state.get("chosen", {}).get(str(idx)) == which or self.agreed(idx, what)\n'
LATEST = "key=lambda block: (_number(block), -len(_table(block)[1])), default=bytes(SUPERBLOCK))"
APART = 'apart = whole and row["width"] - len(members) >= members_needed(row["level"], row["width"])'
TOLD = "only_with_old(state, {idx: found[idx] for idx in found.keys() - start.told})"

CONSENT_MUTATIONS = [
    # --without-missing counts only for what the attempt before has named.
    ("consent_only_the_option_is_one", DIRTY, AGREED, AGREED.replace("self.without_missing and ", ""), True),
    ("consent_only_for_what_was_named", DIRTY, AGREED, "        return self.without_missing\n", True),
    ("consent_only_for_that_zone", DIRTY, AGREED, "        return self.without_missing and any(what in said for said in self.asked.values())\n", True),
    ("consent_every_question_of_a_zone_is_kept", DIRTY, "            named.append(what)\n", "            named[:] = [what]\n", True),
    ("consent_no_question_twice", DIRTY, "        if what not in named:\n", "        if True:\n", True),
    ("consent_what_was_named_is_saved", DIRTY, '                    self.save({"asked": self.named})\n', "                    pass\n", True),
    ("consent_a_new_question_is_told", DIRTY, '                said = f"{said}. {NEW_REASON}"\n', "                pass\n", True),
    ("consent_without_the_option_nothing_is_new", DIRTY, NEW, NEW.replace("self.without_missing and ", ""), True),
    ("consent_what_was_named_before_is_not_new", DIRTY, NEW, "            if self.without_missing and self.named:\n", True),
    ("consent_the_file_is_only_written_when_it_changes", DIRTY, CHANGED, "            if True:\n", True),
    ("consent_ends_with_the_next_refusal", DIRTY, CHANGED, "            if self.named and self.named != self.asked:\n", True),
    ("consent_that_cannot_be_saved_is_told", DIRTY, """                    said = f"{said}. But that has no effect as long as this cannot be saved: {trouble}"\n""", "                    pass\n", True),
    ("consent_an_error_keeps_its_kind", DIRTY, "            raise type(error)(said) from error\n", "            raise TranscendSysError(said) from error\n", True),
    ("consent_a_fault_of_the_program_is_no_refusal", DIRTY, "        except TranscendSysError as error:\n            said = ", "        except Exception as error:\n            said = ", True),
    ("consent_ends_when_the_pool_runs", DIRTY, '        for key in ("asked", "chosen"):\n', '        for key in ("chosen",):\n', True),
    ("consent_covers_the_whole_start", OPS, "        with start.asking():\n", "        if True:\n", True),
    ("consent_old_slices_need_it", OPS, """for row in rows}, start.agreed)\n""", """for row in rows}, lambda *_: True)\n""", True),
    ("consent_what_cannot_be_saved_ends_the_start", OPS, """        except OSError as error:\n            raise TranscendSysError(f"the pool's file""",
     """        except ZeroDivisionError as error:\n            raise TranscendSysError(f"the pool's file""", True),

    # Which drives each zone runs without.
    ("record_only_drives_of_the_zone", RECORD, ' if any(member["drive_id"] == did for member in replacing.with_joining(state, zone)["members"])}', "}", True),
    ("record_a_zone_that_takes_no_data_keeps_it", RECORD, TELLS + "            out = before\n", TELLS + "            out = {}\n", True),
    ("record_a_whole_array_lacks_none", RECORD, SOUND + "            out = {}\n", SOUND + "            out = before\n", True),
    ("record_a_failed_array_can_look_whole", RECORD, TELLS, """        if view["degraded"] < 0 or "failure" in view and view["degraded"]:\n""", True),
    ("record_what_a_failed_array_lost_last_is_not_old", RECORD, TELLS, """        if view["degraded"] < 0 or "failure" in view and not view["degraded"]:\n""", True),
    ("record_only_a_degraded_array_is_asked", RECORD, SOUND, "        elif False:\n", True),
    ("record_a_slice_can_be_saved_by_its_link", RECORD, 'if os.path.realpath(member["part_path"]) not in active]', 'if member["part_path"] not in active]', True),
    ("record_the_time_is_that_when_it_was_noticed_first", RECORD, 'before.get(member["drive_id"], now) for member in gone', "now for member in gone", True),
    ("record_a_sound_pool_gets_none", RECORD, KEPT, "    return {KEY: found}\n", True),
    ("record_what_is_no_longer_true_goes", RECORD, KEPT, "    return {KEY: found} if found else {}\n", True),
    ("record_a_start_by_force_tells_it_too", DIRTY, RUNS_WITHOUT, "                }\n", True),
    ("record_what_such_a_start_did_without", DIRTY, RUNS_WITHOUT, RUNS_WITHOUT.replace('start["without"]', 'start["away"]'), True),
    ("record_of_several_starts_the_last_one_counts", DIRTY, "starts[:starts.index(start) + 1]", "starts[starts.index(start)::-1]", True),
    ("record_such_a_start_keeps_the_time_too", RECORD, "before.get(did, now) for did in out}", "now for did in out}", True),
    ("record_a_drive_that_it_took_goes_off", RECORD, "zones = {**known, str(idx): {did:", "zones = {**known, str(idx): {**before} | {did:", True),
    ("record_a_zone_without_any_goes_off", RECORD, "    return {KEY: {key: drives for key, drives in zones.items() if drives}}\n", "    return {KEY: zones}\n", True),

    # An array that runs only with such drives.
    ("alone_a_zone_without_an_array_is_passed_over", WRITE, "        if not old or idx not in arrays:\n", "        if not old:\n", True),
    ("alone_one_drive_that_was_in_use_is_enough", WRITE, ALONE, ALONE.replace("runs <= old", "runs & old"), True),
    ("alone_another_drive_must_have_more", WRITE, ALONE, ALONE.replace("others and ", ""), True),
    ("alone_an_array_that_shows_no_member_is_passed_over", WRITE, ALONE, ALONE.replace("runs and ", ""), True),
    ("alone_the_others_are_those_that_were_in_use", WRITE, "set(slices.values()) - old.keys()", "set(slices.values()) - runs", True),
    ("alone_the_time_is_that_of_the_slices_that_run", WRITE, "old[did]) for path, did in slices.items() if did in runs)", "old.get(did, 1 << 40)) for path, did in slices.items())", True),
    ("alone_the_time_is_that_of_the_first", WRITE, "{})[idx] = min(\n", "{})[idx] = max(\n", True),
    ("alone_a_start_that_was_cut_off_is_no_use", WRITE, "min(int(last_write(path)[2] or 0), old[did])", "int(last_write(path)[2] or 0)", True),
    ("alone_the_health_check_comes_later", WRITE, "min(int(last_write(path)[2] or 0), old[did])", "old[did]", True),
    ("alone_the_earliest_time_of_several_zones", WRITE, "minute(min(zones.values()))", "minute(max(zones.values()))", True),
    ("alone_a_start_asks", OPS, TOLD, "{}", True),
    ("alone_a_start_does_not_ask_twice", OPS, TOLD, "only_with_old(state, found)", True),
    ("alone_a_cut_off_zone_names_it_itself", DIRTY, "    if apart:\n        policy.told.add(idx)\n", "", True),
    ("alone_a_failed_zone_names_it_itself", DIRTY, "    if not certain:\n        policy.told.add(idx)\n", "", True),
    ("alone_a_failed_zone_only_when_it_does", DIRTY, "    if not certain:\n        policy.told.add(idx)\n", "    policy.told.add(idx)\n", True),
    ("alone_the_user_must_agree", DIRTY, "((behind, _older_ones), (alone, _alone_ones))", "((behind, _older_ones),)", True),
    ("alone_the_refusal_names_them", DIRTY, "[*_older_ones(behind), *_alone_ones(alone)]", "_older_ones(behind)", True),
    ("alone_no_scrub_is_due", DIRTY, "for zones in behind.values() for idx in zones):\n            self.mark(idx)", "for zones in [*behind.values(), *alone.values()] for idx in zones):\n            self.mark(idx)", True),
    ("alone_the_user_is_told", DIRTY, "        self.behind, self.alone = behind, alone\n", "        self.behind = behind\n", True),
    ("alone_a_failed_start_names_them", DIRTY, "*_alone_ones(self.alone), ", "", True),
    ("alone_the_failed_zones_are_not_certain_then", DIRTY, "    certain = certain and not service.on_record(", "    certain = certain or not service.on_record(", True),
    ("alone_only_when_one_of_them_is_taken", DIRTY, "service.on_record(policy.state, zone).keys() & {drives.get(part) for part in members}\n", "service.on_record(policy.state, zone)\n", True),

    # What the health check and assemble save.
    ("note_only_the_command_writes_to_the_pools_file", OPS, FREE, "            if False:\n", True),
    ("note_not_when_something_else_is_mounted", OPS, OTHER, """            if mounted_at(state["mountpoint"]) is None:\n""", True),
    ("note_beside_it_while_a_command_works", OPS, BESIDE, "", True),
    ("note_beside_it_only_when_there_is_something", OPS, BESIDE, BESIDE.replace("if parts:", "if True:"), True),
    ("note_beside_it_what_is_there_counts", OPS, "            service.add_note(state, path)\n", "", True),
    ("note_beside_it_until_the_pools_file_has_it", OPS, "                os.unlink(path)\n    except", "                pass\n    except", True),
    ("note_beside_it_not_gone_too_early", OPS, "            if any(saved.get(key) != value for key, value in parts.items()):\n",
     "            with suppress(FileNotFoundError):\n                os.unlink(path)\n            if any(saved.get(key) != value for key, value in parts.items()):\n", True),
    ("note_beside_it_an_error_is_no_alarm", OPS, "        if free:\n            st[", "        if True:\n            st[", True),
    ("note_beside_it_a_start_reads_it", OPS, "        service.add_note(state, service.beside(state_dir, pool))\n", "", True),
    ("note_beside_it_only_that_of_this_filesystem", RECORD, """        if noted["filesystem"] != state.get("btrfs_uuid"):\n            return\n""", "", True),
    ("note_beside_it_the_first_time_counts", RECORD, KNOWN, "{**known.get(idx, {}), **zones.get(idx, {})}", True),
    ("note_beside_it_what_the_pools_file_has_stays", RECORD, "for idx in sorted({*zones, *known})}", "for idx in sorted(zones)}", True),
    ("note_beside_it_one_without_drives_changes_nothing", RECORD, "    if zones != known:\n", "    if True:\n", True),
    ("note_beside_it_one_that_cannot_be_read_is_an_error", RECORD, "(OSError, ValueError, KeyError, TypeError)", "(ValueError, KeyError, TypeError)", True),
    ("note_beside_it_nor_one_that_is_cut_off", RECORD, "(OSError, ValueError, KeyError, TypeError)", "(OSError, KeyError, TypeError)", True),
    ("note_beside_it_nor_one_of_another_kind", RECORD, "(OSError, ValueError, KeyError, TypeError)", "(OSError, ValueError)", True),
    ("note_beside_it_goes_with_the_pool", DESTROY, 'for state_file in (os.path.join(state_dir, f"{pool}.json"), service.beside(state_dir, pool)):', 'for state_file in (os.path.join(state_dir, f"{pool}.json"),):', True),
    ("note_the_file_is_only_written_when_it_changes", OPS, "            if any(saved.get(key) != value for key, value in parts.items()):\n", "            if True:\n", True),
    ("note_nothing_else_is_saved", OPS, "save_state(state_dir, pool, dict(saved, **parts))", "save_state(state_dir, pool, dict(state, **parts))", True),
    ("note_the_drives_are_saved", OPS, RECORDED, "", True),
    ("note_what_a_start_by_force_tells_is_known", OPS, RECORDED, RECORDED.replace("{**state, **parts}", "state"), True),
    ("note_that_the_pool_was_used", OPS, PARTS, "parts = {}\n", True),
    ("note_assemble_knows_better_whether_it_was", OPS, PARTS, PARTS.replace(" if used else {}", ""), True),
    ("note_a_full_disk_is_no_crash", OPS, "    except (TranscendSysError, OSError) as error:\n        if free:\n", "    except TranscendSysError as error:\n        if free:\n", True),
    ("note_what_cannot_be_read_is_no_crash", OPS, "    except (TranscendSysError, OSError) as error:\n        if free:\n", "    except OSError as error:\n        if free:\n", True),
    ("note_what_cannot_be_saved_is_told", OPS, """            st["record_error"] = f"it cannot""", """            st["no_error"] = f"it cannot""", True),
    ("note_assemble_saves_it", OPS, "    _note_use(status, pool, state_dir, loop_only, used=False)\n", "", True),
    ("note_assemble_does_not_say_that_the_pool_was_used", OPS, "    _note_use(status, pool, state_dir, loop_only, used=False)\n", "    _note_use(status, pool, state_dir, loop_only)\n", True),
    ("note_monitor_saves_it", OPS, "        _note_use(st, pool, state_dir, loop_only)\n", "        pass\n", True),
    ("note_monitor_also_while_a_command_works", OPS, """    if st["mounted"]:\n        _note_use(""", """    if st["mounted"] and not _work_in_progress(st):\n        _note_use(""", True),
    ("note_monitor_only_when_the_pool_is_mounted", OPS, """    if st["mounted"]:\n        _note_use(""", """    if True:\n        _note_use(""", True),
    ("note_monitor_raises_an_alarm", OPS, """    elif st.get("record_error"):\n""", """    elif False:\n""", True),
    ("note_monitor_says_why", CLI, """*filter(None, [res.get("record_error")])]""", "]", True),
    ("note_the_lock_can_be_taken", OPS, "            yield False\n            return\n", "            yield True\n            return\n", True),
    ("note_a_command_waits_for_the_lock", OPS, "fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB)", "fcntl.LOCK_EX | fcntl.LOCK_NB", True),
    ("note_what_is_saved_of_starts_by_force", DIRTY, """    start.settle(state.get("forced", []))\n""", "", True),

    # Slices that look old, although nothing is missing.
    ("way_a_wrong_clock_is_one", WRITE, CLOCK, "    clock = False\n", True),
    ("way_not_for_a_drive_that_was_used_alone", WRITE, CLOCK, "    clock = bool(apart)\n", True),
    ("way_not_for_one_that_shows_the_same_members", WRITE, CLOCK, CLOCK.replace("] < _", "] <= _"), True),
    ("way_without_such_a_slice_there_is_no_wrong_clock", WRITE, CLOCK, CLOCK.replace("apart and ", ""), True),
    ("way_a_power_failure_is_one", WRITE, CUT, "    cut = False\n", True),
    ("way_not_when_one_shows_the_newest_out_of_service", WRITE, CUT, "    cut = True\n", True),
    ("way_a_member_that_was_joining_can_be_unknown", WRITE, CUT, CUT.replace(' if not heads[path]["rebuilding"]', ""), True),
    ("way_a_power_failure_does_not_explain_disks_used_apart", WRITE, WAY, WAY.replace(" and not apart", ""), True),
    ("way_nor_does_a_wrong_clock_explain_an_old_slice", WRITE, 'yield array, list(array.current), old, "" if array.apart else array.way', "yield array, list(array.current), old, array.way", True),
    ("way_the_user_can_only_agree_where_there_is_one", WRITE, "            if not way:\n                raise DoubtfulDisksError(said)\n", "", True),
    ("way_the_user_is_asked", WRITE, """            if not agreed(array.zone, f"{said}. {way}"):\n""", """            if not agreed(array.zone, f"{said}. {way}") and False:\n""", True),
    ("way_the_consent_counts", WRITE, """            if not agreed(array.zone, f"{said}. {way}"):\n""", """            if not agreed(array.zone, f"{said}. {way}") or True:\n""", True),
    ("way_every_one_is_told_once", WRITE, "*dict.fromkeys(about[-1] for _, about, _ in refused)]", "*(about[-1] for _, about, _ in refused)]", True),

    # Slices that the pool ran without, and that are used all the same: they have the higher number.
    ("aside_the_pools_file_must_say_so", WRITE, "for ones in (service.on_record(state, zone), superseded(state, zone)))", "for ones in ({*drives.values()}, superseded(state, zone)))", True),
    ("aside_the_others_must_be_enough", WRITE, ASIDE, ASIDE.replace(" or not _enough([*others.values()])", ""), True),
    ("aside_not_one_that_is_in_service_again", WRITE, ASIDE, "    if not out or not _enough([*others.values()]):\n", True),
    ("aside_the_newest_of_the_others_tells_that", WRITE, 'for head in others.values() if head["events"] == newest for number', "for head in others.values() for number", True),
    ("aside_only_what_would_be_used", WRITE, TAKEN, "    if False:\n", True),
    ("aside_what_md_would_go_on_with", WRITE, TAKEN, TAKEN.replace("(array.current.keys() | array.apart.keys())", "array.apart.keys()"), True),
    ("aside_what_was_in_use_after_the_others", WRITE, TAKEN, TAKEN.replace("(array.current.keys() | array.apart.keys())", "array.current.keys()"), True),
    ("aside_what_a_start_by_force_would_trip_over", WRITE, TAKEN, TAKEN.replace("not stuck and ", ""), True),
    ("aside_md_must_have_too_few_for_that", WRITE, STUCK, STUCK.replace("not _enough([heads[path] for path in array.current if path in heads]) and ", ""), True),
    ("aside_the_slices_must_contradict_each_other", WRITE, STUCK, STUCK.replace(" and contradict(heads)", ""), True),
    ("aside_that_must_end_without_them", WRITE, STUCK, STUCK.replace(" and not contradict(others)", ""), True),
    ("aside_they_must_have_been_in_service_together", WRITE, TOGETHER, "    return _enough(heads)\n", True),
    ("aside_the_last_one_shows_who_was_there", WRITE, TOGETHER, TOGETHER.replace("""other["member"] in head["members"] and """, ""), True),
    ("aside_the_others_must_show_the_last_one", WRITE, TOGETHER, TOGETHER.replace(""" and head["member"] in other["members"]""", ""), True),
    ("aside_any_of_them_can_be_the_last_one", WRITE, TOGETHER, TOGETHER.replace("for head in heads)", "for head in heads[:1])"), True),
    ("aside_too_few_must_be_older", WRITE, CHOICE, "    return set(out), choice\n", True),
    ("aside_too_few_are_left_out_without_a_question", WRITE, CHOICE, "    return (set(out), choice) if choice else (set(), False)\n", True),
    ("aside_they_are_older_when_all_are", WRITE, "later = max(rows[path][1] for path in out) < min(", "later = min(rows[path][1] for path in out) < max(", True),
    ("aside_without_headers_nothing_contradicts", DIRTY, "    return bool(headers) and last_in_service(headers) == ([], [], True)\n", "    return last_in_service(headers) == ([], [], True)\n", True),
    ("aside_one_being_rebuilt_is_not_enough", WRITE, 'for head in heads if not head["rebuilding"]}) >= storage', "for head in heads}) >= storage", True),
    ("aside_when_they_are_enough_the_user_chooses", WRITE, DECIDED, "            if False:\n", True),
    ("aside_the_decision_counts", WRITE, DECIDED, "            if question:\n", True),
    ("aside_what_the_times_can_mean", WRITE, "(runs, unused, before > last)", "(runs, unused, False)", True),
    ("aside_no_doubt_without_a_reason", WRITE, "(runs, unused, before > last)", "(runs, unused, True)", True),
    ("aside_the_same_time_is_no_reason", WRITE, "(runs, unused, before > last)", "(runs, unused, before >= last)", True),
    ("aside_every_question_is_told", WRITE, '"; ".join(map(_two_states, together(questions)))', "_two_states(together(questions)[0])", True),
    ("aside_every_zone_has_its_question", WRITE, DECIDED, DECIDED.replace("_two_states([question])", "_two_states([*questions, question])"), True),
    ("aside_a_shared_sentence_has_the_latest_times", WRITE, "(max(times) for times in zip(", "(min(times) for times in zip(", True),
    ("aside_a_shared_sentence_is_about_several_zones", WRITE, "{'its' if len(same) == 1 else 'their'} drives were in use", "its drives were in use", True),
    ("together_the_same_question_shares_a_sentence", DIRTY, SAME, SAME.replace("question[1]", "question[0]"), True),
    ("together_another_question_has_its_own", DIRTY, SAME, SAME.replace("question[1]", "len(question)"), True),
    ("aside_the_others_come_first_in_it", WRITE, "for side in (rows.keys() - out, out)]", "for side in (out, rows.keys() - out)]", True),
    ("aside_the_start_leaves_them_out", OPS, "[*old, *start.aside]", "old", True),
    ("aside_nothing_asks_about_them", OPS, "for path in paths if os.path.realpath(path) not in start.aside]", "for path in paths]", True),
    ("chosen_it_is_not_asked_again", DIRTY, CHOSEN, "        return self.agreed(idx, what)\n", True),
    ("chosen_until_md_writes_to_them", DIRTY, CHOSEN, CHOSEN.replace(".get(str(idx)) == which", ".get(str(idx))"), True),
    ("chosen_the_option_counts", DIRTY, CHOSEN, CHOSEN.replace(" or self.agreed(idx, what)", ""), True),
    ("chosen_it_is_saved_when_the_pool_runs", DIRTY, '        self.state.update({"chosen": self.chosen} if self.chosen else {})\n', "", True),
    ("chosen_it_ends_with_the_choice", DIRTY, '        for key in ("asked", "chosen"):\n', '        for key in ("asked",):\n', True),

    # A start by force that was cut off, and a better drive that is back.
    ("better_only_after_the_array_was_used", DIRTY, ASKED, 'if not mounted else ""\n', True),
    ("better_not_while_the_pool_is_mounted", DIRTY, ASKED, 'if used else ""\n', True),
    ("better_the_user_is_asked", DIRTY, REFUSED, "            refused = []\n", True),
    ("better_the_option_goes_back", DIRTY, REFUSED, "            refused = [question] if question else []\n", True),
    ("better_the_question_ends_the_start", DIRTY, "        if questions:\n", "        if False:\n", True),
    ("better_the_drives_can_be_detached_then", DIRTY, """            raise DoubtfulDisksError("; ".join(map(_which_state""", """            raise TranscendSysError("; ".join(map(_which_state""", True),
    ("better_every_zone_has_its_question", DIRTY, REFUSED, REFUSED.replace("_which_state([question])", "_which_state([*questions, question])"), True),
    ("better_a_shared_sentence_has_the_first_start", DIRTY, "{minute(min(starts))}", "{minute(max(starts))}", True),
    ("better_a_shared_sentence_has_the_last_write", DIRTY, "minute(max(writes))", "minute(min(writes))", True),
    ("better_a_shared_sentence_says_since_when", DIRTY, "{minute(min(since))}", "{minute(max(since))}", True),
    ("better_a_shared_sentence_is_about_several_zones", DIRTY, "len(same) > 1\n    return", "False\n    return", True),
    ("better_one_zone_is_one", DIRTY, "len(same) > 1\n    return", "True\n    return", True),
    ("better_a_scrub_is_due_then", DIRTY, "        self.mark(start[\"zone\"])\n        chosen = ", "        chosen = ", True),
    ("better_what_was_written_since_is_given_up", DIRTY, GIVE_UP, "", True),
    ("better_only_then", DIRTY, GIVE_UP, GIVE_UP.replace(" if question else start", ""), True),
    ("better_only_that_start_is_given_up", DIRTY, "chosen if other == start else other for other in", "dict(other, given_up=99) for other in", True),
    ("better_the_decision_stands", DIRTY, STANDS, "", True),
    ("better_without_a_slice_there_is_nothing_to_undo", DIRTY, STANDS, """    if start.get("given_up"):\n        return False\n""", True),
    ("better_until_the_array_is_used_again", DIRTY, STANDS, """    if now and start.get("given_up"):\n        return False\n""", True),
    ("better_the_question_leaves_everything", DIRTY, "            if refused or not question and (", "            if not question and (", True),
    ("better_the_decision_undoes_it", DIRTY, "            if refused or not question and (", "            if refused or (", True),
    ("better_the_start_stays_saved_while_there_is_a_question", DIRTY, "            if used and not question:\n", "            if used:\n", True),
    ("better_only_one_that_was_away", DIRTY, BETTER, BETTER.replace('did in start["away"] and ', ""), True),
    ("better_not_one_that_was_added_since", DIRTY, BETTER, BETTER.replace(" and number not in _table(latest)[1]", ""), True),
    ("better_only_one_with_a_higher_number", DIRTY, LACKED, LACKED.replace("_number(known) < _number(block) and ", ""), True),
    ("better_only_one_that_went_on_without_the_other", DIRTY, LACKED, LACKED.replace(" and _table(known)[0] not in members", ""), True),
    ("better_a_copy_of_it_too", DIRTY, COPIES, "labelled", True),
    ("better_the_drive_itself_counts_first", DIRTY, COPIES, "{**labelled, **{key: row for slices in strange.values() for key, row in slices.items()}}", True),
    ("better_what_it_lacked_before_the_first_start", DIRTY, OLDEST, """        for start in ():\n            saved = _notes_of(start) if uuid""", True),
    ("better_not_before_the_last_one", DIRTY, OLDEST, OLDEST.replace('self.state.get("forced", []))', 'self.state.get("forced", [])[-1:])'), True),
    ("better_what_an_earlier_start_has_left_on_it_does_not_count", DIRTY, "in ((self.oldest(block), did) for block, did in slices.values()):", "in slices.values():", True),
    ("better_what_a_start_did_without_is_saved", DIRTY, AWAY, AWAY.replace("(before, parts)", "(before, before)"), True),
    ("better_also_what_was_attached", DIRTY, AWAY, AWAY.replace("(before, parts)", "(parts, parts)"), True),
    ("better_the_newest_superblock_shows_who_is_in_service", DIRTY, LATEST, LATEST.replace("_number(block), ", "-_number(block), "), True),
    ("better_the_later_one_of_two_with_the_same_number", DIRTY, LATEST, LATEST.replace("-len(", "len("), True),
    ("better_only_slices_of_that_array", DIRTY, BETTER, BETTER.replace("block[ARRAY] == latest[ARRAY] and ", ""), True),
    ("better_it_says_since_when", DIRTY, "_seconds(latest), min(worse.values()))", "_seconds(latest), max(worse.values()))", True),

    # Drives that can have gone on without the others.
    ("loss_only_when_all_of_them_were", DIRTY, APART, APART.replace("whole and ", ""), True),
    ("loss_only_when_they_are_enough", DIRTY, APART, "apart = whole", True),
    ("loss_as_many_as_needed_are_enough", DIRTY, APART, APART.replace(">=", ">"), True),
    ("loss_is_part_of_the_question", DIRTY, "    what = _advice(lacked, whole, loss)\n", '    what = _advice(lacked, whole, "")\n', True),
    ("loss_is_told_after_the_start", DIRTY, "policy.started.setdefault((lacked, loss), [])", 'policy.started.setdefault((lacked, ""), [])', True),
]
