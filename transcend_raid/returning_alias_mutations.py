"""Mutation probes for identifying the recovery MD when a returning disk took its name."""
RETURNING_ALIAS_MUTATIONS = [
    ("returning_name_prior_uuid_requires_enrollment_in_that_generation", "transcend_returning_alias.py",
     'if did in r["recovery_member_ids"]]', ']',
     True),
    ("returning_name_refuses_registered_occupant", "transcend_returning_alias.py",
     'or any(p == claim[0] or u == signed for p, u in roster.values())', '', True),
    ("returning_name_checks_registered_devid", "transcend_returning_alias.py",
     'or roster.get(rec["devid"]) != (device, uuid)', '', True),
    ("returning_name_rechecks_live_roster_during_release", "transcend_returning_alias.py",
     'retired._mounted_members(state, actual, mounted) != roster or ', '', True),
    ("sibling_recovery_refuses_foreign_partition_identity", "transcend_returning_alias.py",
     'if saved and measured != saved:', 'if False:', True),
]

RETURNING_ALIAS_MUTATIONS += [
    ("planned_return_requires_original_enrollment", "transcend_returning_alias.py",
     ' and did in {x["drive_id"] for x in shape["members"]}', '', True),
    ("returning_group_checks_all_kernel_slaves", "transcend_returning_group.py",
     'or {p.name for p in (root / "slaves").iterdir()} != {os.path.basename(p) for p in paths}', '', True),
    ("returning_group_requires_one_generation", "transcend_returning_group.py",
     'len({(uid, geom) for uid, geom, _, _ in observed}) != 1', 'False', True),
    ("returning_group_rechecks_before_stop", "transcend_returning_group.py",
     'if _cohort(state, zone, entries, claim, roster) != evidence:', 'if False:', True),
    ("returned_zone_uses_stable_udev_uuid_link", "transcend_recovery_names.py",
     'os.symlink(stable, path)', 'os.symlink(device, path)', True),
    ("returned_zone_rejects_wrong_uuid_on_same_geometry", "transcend_recovery_names.py",
     'or any(rec["recovery_uuid"] != found for rec in receipts)', '', True),
    ("registered_next_removal_proves_journal_uuid", "transcend_recovery_names.py",
     'uuid != journal.get("new_uuid") or ', '', True),
    ("later_rebuild_requires_registered_source", "transcend_recovery_names.py",
     '!= (uuid, devid, fsid):', '!= (uuid, receipt.get("devid"), fsid):', True),
]
