"""Fault arms for test_init_again.py: init under the name of an earlier pool while a disk of that pool is attached."""

OPS, IDS, ALIAS, REBIND, SYS, EXT = "transcend_ops.py", "transcend_drive_ids.py", "transcend_rebuild_alias.py", "transcend_rebind.py", "transcend_sys.py", "transcend_ops_ext.py"
SAME = "_target_identity(dev_path, _probe_lsblk(dev_path))[1:] != seen"

INIT_MUTATIONS = [
    # A name that fits into the labels of the partitions and the names of the arrays.
    ("init_takes_a_name_of_any_length", OPS, "    if len(pool) > LONGEST_NEW_NAME:\n", "    if False:\n", True),
    ("init_refuses_the_longest_name", OPS, "len(pool) > LONGEST_NEW_NAME", "len(pool) >= LONGEST_NEW_NAME", True),
    ("a_new_name_may_have_one_character_more", SYS, "LONGEST_NEW_NAME = 24 ", "LONGEST_NEW_NAME = 25 ", True),
    # Drive IDs.
    ("init_skips_the_ids_on_an_attached_disk", IDS, ' for number in range(len(taken) + len(disks)) if f"d{number}" not in taken]\n    return free',
     " for number in range(len(taken) + len(disks))]\n    return free", True),
    ("init_does_not_count_the_labels_on_its_own_disks", IDS, 'labelled_ids(pool, [row for row in rows if row.get("pkname") not in disks])', "labelled_ids(pool, rows)", True),
    ("init_finds_enough_free_ids", IDS, "range(len(taken) + len(disks))", "range(1 + len(disks))", True),
    ("init_reads_the_labels_of_the_attached_disks", OPS, "drive_ids.for_new_pool(pool, list(disks), rebind._partition_inventory())",
     "drive_ids.for_new_pool(pool, list(disks), [])", True),
    ("init_tells_which_disks_are_its_own", OPS, "drive_ids.for_new_pool(pool, list(disks), rebind._partition_inventory())",
     "drive_ids.for_new_pool(pool, devices[:1] * len(disks), rebind._partition_inventory())", True),
    ("init_saves_the_next_id", OPS, '"next_drive_num": int(specs[-1].drive_id[1:]) + 1, ', "", True),
    ("init_saves_the_id_after_the_last_one", OPS, 'int(specs[-1].drive_id[1:]) + 1', "len(specs)", True),
    ("init_refuses_a_disk_that_is_given_twice", OPS, "        if real in disks:\n", "        if False:\n", True),
    ("init_keeps_each_size_with_its_disk", OPS, "zip(ids, disks.items())]", "zip(ids, reversed(disks.items()))]", True),

    # Array names.
    ("init_checks_the_names_of_its_arrays", OPS,
     "    rebuild_alias.require_free_names([md_dev_path(pool, z.zone_idx) for z in plan.zones], [spec.path for spec in specs])\n", "", True),
    ("init_checks_the_names_of_all_its_arrays", OPS, "require_free_names([md_dev_path(pool, z.zone_idx) for z in plan.zones],",
     "require_free_names([md_dev_path(pool, z.zone_idx) for z in plan.zones[:1]],", True),
    ("init_checks_no_other_name", OPS, "require_free_names([md_dev_path(pool, z.zone_idx) for z in plan.zones],",
     "require_free_names([md_dev_path(pool, idx) for idx in range(len(plan.zones) + 1)],", True),
    ("init_finds_a_name_that_only_mdadm_knows", ALIAS, "        for holder in name_holders(path):\n",
     "        for holder in [os.path.realpath(path)] if os.path.lexists(path) else []:\n", True),
    ("init_finds_a_name_that_only_a_link_has", ALIAS, "        for holder in name_holders(path):\n",
     "        for holder in {_mapped_name_holder(path)[0]} - {None}:\n", True),
    ("init_takes_the_name_of_an_array_that_is_gone", ALIAS, "            if array.is_dir():\n                others", "            if True:\n                others", True),
    ("init_names_the_slices_of_the_other_array", ALIAS, ", *members_of(holder)}\n", "}\n", True),
    ("init_names_the_other_array", ALIAS, "{holder, *members_of(holder)}", "{*members_of(holder)}", True),

    # Old arrays that are not assembled.
    ("init_finds_a_name_in_a_superblock", ALIAS, "others = set(elsewhere.get(os.path.basename(path), ()))", "others = set()", True),
    ("init_reads_only_md_superblocks", ALIAS, 'row["fstype"] == "linux_raid_member" and not', "not", True),
    ("init_does_not_count_the_superblocks_on_its_own_disks", ALIAS, '{row["path"], row["pkname"]} & disks', "set()", True),
    ("init_does_not_count_a_superblock_on_its_own_whole_disk", ALIAS, '{row["path"], row["pkname"]} & disks', '{row["pkname"]} & disks', True),
    ("init_does_not_count_a_superblock_on_its_own_slices", ALIAS, '{row["path"], row["pkname"]} & disks', '{row["path"]} & disks', True),
    ("init_tells_which_superblocks_are_its_own", OPS, "[spec.path for spec in specs])\n    with pool_lock", "[specs[0].path])\n    with pool_lock", True),
    ("init_leaves_out_the_name_of_the_host", ALIAS, '(row["label"] or "").rpartition(":")[2]', '(row["label"] or "")', True),
    ("init_compares_the_whole_name", ALIAS, '(row["label"] or "").rpartition(":")[2]', '(row["label"] or "").partition(":")[2]', True),
    ("init_accepts_a_member_without_a_name", ALIAS, '(row["label"] or "").rpartition(":")[2]', 'row["label"].rpartition(":")[2]', True),
    ("init_names_every_slice_with_the_name", ALIAS, 'found.setdefault((row["label"] or "").rpartition(":")[2], set()).add(row["path"])',
     'found.setdefault((row["label"] or "").rpartition(":")[2], {row["path"]})', True),

    # Another disk gets the name of a new one after the check.
    ("seen_the_disk_is_looked_at_again_before_its_table_is_written", SYS, "    if " + SAME + ":\n", "    if False:\n", True),
    ("seen_the_size_counts", SYS, SAME, "_target_identity(dev_path, _probe_lsblk(dev_path))[2] != seen[1]", True),
    ("seen_the_serial_number_counts", SYS, SAME, "_target_identity(dev_path, _probe_lsblk(dev_path))[1] != seen[0]", True),
    ("seen_init_says_what_it_saw", OPS, "seen=(d.size_bytes, d.serial)", "seen=(d.size_bytes, os.path.basename(d.path))", True),
    ("seen_add_says_what_it_saw", OPS, "seen=(size_bytes, serial)", "seen=(size_bytes, new_id)", True),
    ("seen_replace_says_what_it_saw", EXT, "plan[\"slices\"], label_prefix=f\"{pool}_{new_id}\", seen=(size_bytes, serial)", "plan[\"slices\"], label_prefix=f\"{pool}_{new_id}\", seen=(size_bytes, new_id)", True),
    ("seen_a_disk_that_takes_over_is_looked_at_again_too", EXT, "real_new, slices, label_prefix=f\"{pool}_{new_id}\", seen=(size_bytes, serial)", "real_new, slices, label_prefix=f\"{pool}_{new_id}\", seen=(size_bytes, new_id)", True),
    ("init_looks_again_before_each_array", OPS, "        require_names({\"pool\": pool, \"drives\": drive_recs})\n", "", True),
    ("init_looks_again_before_every_array", OPS, "        require_names({\"pool\": pool, \"drives\": drive_recs})\n", "        if not zone_recs:\n            require_names({\"pool\": pool, \"drives\": drive_recs})\n", True),

    # The mount, and a disk that is attached later.
    ("init_mounts_the_filesystem_that_it_made", OPS, 'run_cmd(["mount", f"UUID={fsid}", mountpoint]', 'run_cmd(["mount", f"LABEL={pool}", mountpoint]', True),
    ("rebind_names_both_partitions_with_one_label", REBIND, "{first} and {row['path']} have the same label", "two partitions have the same label", True),
    ("rebind_rejects_one_label_on_two_partitions", REBIND, "        if key in resolved:\n            raise", "        if False:\n            raise", True),
    ("rebind_rejects_a_label_on_another_slot", REBIND, "        if part_path(parent, key[1]) != path:\n", "        if False:\n", True),
]
