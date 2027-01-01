"""Find a disk with old content that md would take for current.

md numbers its writes to the superblocks. It takes a member for current when its number is the newest or one less, because a power failure can come
between the writes to two members. But the number does not always grow: when an array becomes clean, md takes it back by one. So a disk that was copied
can be at most one behind after the pool was used with only one of the two. The same goes for a virtual disk that was put back to a snapshot, and for a
drive that lost writes in a power failure after it had reported them as done. md would read old data from such a disk, and compute parity from it. The
time that md saves with the number tells: all members that are in service together get the same one.

A power failure can leave such a difference too. But then the disk was in service until shortly before, and the other zones show it: Btrfs writes to
every zone that it uses whenever it saves the state of the filesystem. So the disk has the last write to one of them in common with another disk. An old
disk has nothing in common with the current ones since it was copied. That is why a disk that is more than a few minutes behind is always found.

An old disk can also have the higher number: a copy that was started without the other disks, or a half of the pool that was used more often. md then
goes on with it, and leaves out the disks that were in use later. The time shows this as well. A drive that left the pool while the clock was wrong
can look the same. That start is refused too: the drive can be detached at any time, but what is written to an old state cannot be taken back.

The zones do not lack the same drives. md can have put a slice out of one zone only, long ago. When the drive with the other slice of that zone is
gone, the old one starts again, and nothing on it says that it was left out. Or the last drive that a zone had was replaced by an old copy of it. But
Btrfs numbers its states too, and saves the number on every zone each time. So the zone is older than the others (old_zones). When all zones start with
drives that had dropped out, they are equally old. Then only the pool's file tells, which has the drives that it was used without (only_with_old).

The user can want just that, because the others are gone. The slices that were not taken then keep the number that they have, and it can be the higher one
for a long time. Here too the pool's file tells which ones were in use (set_aside)."""
from __future__ import annotations

from collections import Counter
import os
import struct
import time
from typing import Any, Callable, Iterator, NamedTuple

import transcend_replace_journal as replacing
import transcend_service_record as service
import transcend_sys as storage
from transcend_dirty_start import DATA, LEVEL, _doubtful, _superblocks, _zones, contradict, header, minute, superseded, together, with_tables
from transcend_sys import DoubtfulDisksError, TranscendSysError, run_cmd

# Btrfs saves the state of the filesystem every 30 seconds, if there is something new. With slow disks that can take minutes.
SHORTLY_S = 300
BTRFS_SUPERBLOCK, BTRFS_MAGIC = 65536, b"_BHRfS_M"
NO_PROOF, OLD_COPY = "the serial number does not confirm the disk in its place", "the disk in its place lacks what this drive had"

CUT_OFF = ("If none of these disks is a copy or was put back to an earlier state, the power failed just when md was writing to them, and nothing is missing. "
           "Then run assemble with --without-missing")
WRONG_CLOCK = ("If the computer's clock was wrong at the latest of these times, that disk was not in use without the others. Then run assemble with "
               "--without-missing, which goes by the order of md's writes")

Write = tuple[int, int]  # the number and the time of a write
Question = tuple[int, tuple[Any, ...], tuple[Any, ...]]  # the zone, what it is about, and when md wrote. Zones that differ in nothing but the times share a sentence


class Array(NamedTuple):
    """The slices of one array."""
    zone: int
    current: dict[str, Write]  # those that md takes for current, with its last write to each
    outdated: list[str]        # those that it leaves out because they are two or more behind, although the newest superblocks show them in service
    apart: dict[str, Write]    # those that it leaves out although they were in use later than the newest ones, and without them
    torn: bool                 # whether a power failure can have come between the writes to the current ones
    left: list[str]            # all that it leaves out when it assembles the array from all slices
    way: str                   # what to do when it looks old and is not, if only the user can know that

    def last(self) -> int:
        """When md wrote last to a current slice."""
        return max((moment for _, moment in self.current.values()), default=0)


def last_write(path: str) -> tuple[str, str, str]:
    """What md wrote last to the superblock of a partition: the UUID of its array, the number of the write and its time. Empty where there is none."""
    reply = run_cmd(["mdadm", "--examine", "--export", path], check=False)
    fields = dict(line.split("=", 1) for line in reply.stdout.splitlines() if "=" in line)
    return fields.get("MD_UUID", ""), fields.get("MD_EVENTS", ""), fields.get("MD_UPDATE_TIME", "")


def shortly(one: str, other: str) -> bool:
    """Whether two of the times that md saves are at most a few minutes apart."""
    return one.isdigit() and other.isdigit() and abs(int(one) - int(other)) <= SHORTLY_S


def _served(head: dict[str, Any]) -> set[int]:
    """The slots that a superblock shows in service."""
    return {slot for slot, letter in enumerate(head["slots"]) if letter != "."}


def _source(heads: dict[str, dict[str, Any]], rows: dict[str, Write]) -> tuple[list[str], list[str]]:
    """The newest slices of a mirror when md was still filling them, and those to go on with instead. None when mdadm can use all of them.

    When the last slice that has all the data is gone, md ends the filling. But first it notes on the new slice what it could not read any more, and each time the
    number grows: by 34 within a tenth of a second (Linux 6.12). If the power fails then, mdadm goes by this number and starts nothing. Yet nothing is missing: as
    long as md fills a slice, a write that only this one got has failed for the filesystem. So the slice that the new one shows in service has all there is."""
    newest = max((rows[path][0] for path in heads), default=0)
    new = [path for path, head in heads.items() if rows[path][0] == newest and head["rebuilding"] and head["level"] == "raid1"]
    if not new:
        return [], []
    tables, since = with_tables(heads), max(rows[path][1] for path in new)
    own = {tables[path]["member"] for path in new if path in tables}
    seen = {number for path in new if path in tables for number in tables[path]["members"]} - own
    # When another disk took the place of the new one since then, md gave it the same number.
    whole = {path: rows[path][0] for path, row in tables.items()
             if not row["rebuilding"] and (row["member"] in seen or row["member"] in own and rows[path][1] > since)}
    found = [path for path, number in whole.items() if number >= max(whole.values()) - 1]
    # mdadm takes a slice that is one behind, unless that one shows the newest out of service.
    usable = any(whole[path] >= newest - 1 and own <= tables[path]["members"] - {tables[path]["member"]} for path in found)
    return ([], []) if usable or not found else (new, found)


def _array(zone: int, rows: dict[str, Write]) -> Array:
    """What md does with these slices of one array when it assembles it from all of them."""
    if len(set(rows.values())) < 2:
        return Array(zone, rows, [], {}, False, [], "")
    heads = {path: head for path, head in ((path, header(path)) for path in rows) if head}  # without spares, which md does not write to each time
    exchanged = {path: head for path, head in ((path, header(path, "Replacement")) for path in rows.keys() - heads.keys()) if head}
    new, source = _source(heads | exchanged, rows)
    heads |= {path: exchanged[path] for path in new if path in exchanged}
    newest = max((rows[path][0] for path in heads), default=0)
    served = {path: _served(heads[path]) for path in heads if rows[path][0] == newest}
    # md lowers the number when an array becomes clean. If it notices then that a drive is gone, the number is the same before and after. The superblocks
    # that show fewer slots in service are the later ones.
    level = [path for path, slots in served.items() if not any(later < slots and heads[path]["role"] not in later for later in served.values())]
    roles = {heads[path]["role"] for path in level}
    # A slice with the slot of a newer one is left from a replacement. When the newest superblocks show a slot as empty, its drive was away since.
    slots = {slot for path in level for slot in served[path]} - roles
    others = [path for path in heads if rows[path][0] < newest and heads[path]["role"] in slots]
    behind = source or [path for path in others if rows[path][0] == newest - 1]
    # Two halves of a pool can be used without each other, and a copy can have been started alone. Then the numbers do not tell which was in use last.
    since = max((rows[path][1] for path in level + source), default=0)
    apart = {path: rows[path] for path in heads if path not in behind and rows[path][1] > since}
    # The power can fail between the writes to two members. Then the newest superblocks say that the array was being written to, or a member was
    # joining or leaving it: md writes for these reasons. A clean array with all its members gives no reason.
    torn = any(heads[path]["dirty"] for path in level) or any(
        head["rebuilding"] or head["reshaping"] or set(head["slots"]) != {"A"} for head in (heads[path] for path in level + behind))
    alone = max((rows[path][1] for path in source), default=-1)  # until then the array went on without the new ones
    current = {path: rows[path] for path in level + behind if path not in new or rows[path][1] > alone}
    # A drive that was used without the others does not show them in service. One that does had dropped out while the clock was wrong, or it was copied and
    # used together with copies of all the others.
    clock = apart and all(served[path] < _served(heads[other]) for path in level for other in apart)
    # Nor does a power failure explain a slice that shows one of the newest out of service, unless that one was just joining.
    cut = all(heads[path]["role"] in _served(heads[other]) for path in level if not heads[path]["rebuilding"] for other in behind)
    return Array(zone, current, [path for path in others if path not in behind], apart, torn,
                 [path for path in heads if path not in current or path in new], WRONG_CLOCK if clock else CUT_OFF if cut and not apart else "")


def _by_array(slices: dict[str, tuple[str, str, str]]) -> list[dict[str, Write]]:
    """md's last write to each of these slices, for each array that they belong to."""
    arrays: dict[str, dict[str, Write]] = {}
    for path, (uuid, number, moment) in slices.items():
        if number.isdigit() and moment.isdigit():
            arrays.setdefault(uuid, {})[path] = int(number), int(moment)
    return [*arrays.values()]


def _arrays(zones: list[dict[str, Any]], writes: list[dict[str, tuple[str, str, str]]]) -> list[Array]:
    """The arrays of all zones, from md's last write to each slice."""
    return [_array(zone["zone_idx"], rows) for zone, slices in zip(zones, writes) for rows in _by_array(slices)]


def _enough(heads: list[dict[str, Any]]) -> bool:
    """Whether an array can run with the slices that have these headers."""
    return bool(heads) and len({head["role"] for head in heads if not head["rebuilding"]}) >= storage.members_needed(heads[0]["level"], heads[0]["width"])


def _ran_together(heads: list[dict[str, Any]]) -> bool:
    """Whether some of the slices with these headers were in service together and are enough for the array. Each of them shows the others then. One that left
    before the others did only shows them."""
    return any(_enough([other for other in heads if other["member"] in head["members"] and head["member"] in other["members"]]) for head in heads)


def _unused(rows: dict[str, Write], record: set[str], passed: set[str]) -> tuple[set[str], bool]:
    """Those of an array's slices that the pool ran without, if one of them could be used all the same. And whether the array could go on with them: then there
    are two states to choose from.

    record has the slices of which the pool's file says that the pool ran without them. That is only believed when the superblocks of the others show the
    same, for a drive can have been given back since. They go by md's numbers of the members, because the slot of a drive that was replaced is that of the new
    one. When the ones on record are too few for the array, md must also have written to the others later. passed are the slices of which another one has the
    place: they are not used either, but no state to go on with has them."""
    array, out = _array(0, rows), rows.keys() & record
    heads = with_tables({path: head for path, head in ((path, header(path)) for path in rows) if head})
    unused, others = ({path: head for path, head in heads.items() if (path in out) == old} for old in (True, False))
    newest = max((head["events"] for head in others.values()), default=0)
    ran = {number for head in others.values() if head["events"] == newest for number in head["members"]}
    if not out or not _enough([*others.values()]) or ran & {head["member"] for head in unused.values()}:
        return set(), False
    # md would go on with them, or they were in use after the others. Or md has too few slices, and a start by force can only choose without them.
    stuck = not _enough([heads[path] for path in array.current if path in heads]) and contradict(heads) and not contradict(others)
    if not stuck and not out & (array.current.keys() | array.apart.keys()):
        return set(), False
    choice = _ran_together([head for path, head in unused.items() if path not in passed])
    later = max(rows[path][1] for path in out) < min(rows[path][1] for path in rows.keys() - out)
    return (set(out), choice) if choice or later else (set(), False)


def _sides(idx: int, rows: dict[str, Write], out: set[str], drives: dict[str, str]) -> Question:
    """The question about a zone that can start from the slices that the pool ran without (out), or from the others: the drives that it ran with, those that it
    ran without, and whether md wrote last to these. And when it wrote last to the ones and to the others."""
    sides = [(" and ".join(sorted(drives.get(path, path) for path in side)), max(rows[path][1] for path in side)) for side in (rows.keys() - out, out)]
    (runs, last), (unused, before) = sides
    return idx, (runs, unused, before > last), (last, before)


def _two_states(same: list[Question]) -> str:
    """What to ask then. When md wrote last to those that the pool ran without, a start was cut off, or one of the others is an old copy, and the newest data is
    on none of these disks. The user can find out which."""
    (_, (runs, unused, later), _), (last, before) = same[0], (max(times) for times in zip(*(times for *_, times in same)))
    doubt = f", but md wrote last to {unused}. If what is attached as {runs} is an old copy, attach the drive itself instead" if later else ""
    return (f"{_zones(zone for zone, *_ in same)} can start in two states, because {'its' if len(same) == 1 else 'their'} drives were in use without each other: with "
            f"{runs}, where md wrote last at {minute(last)}, or with {unused}, where it did so at {minute(before)}. The pool's file says that the pool ran without "
            f"{unused}{doubt}. To go on with {runs}, run assemble with --without-missing. To go on with {unused}, detach {runs} and run assemble again. What only "
            "the others have is lost then")


def set_aside(state: dict[str, Any], candidates: list[list[str]], decided: Callable[[int, list[Any], str], bool]) -> set[str]:
    """The slices of all zones that are not to be used, because the pool ran without them. When they are enough to start their zone too, the user has to
    choose: decided says whether that has been done, or is done now."""
    found, questions = set(), []
    for zone, paths in zip(state["zones"], candidates):
        drives = {os.path.realpath(member["part_path"]): member["drive_id"] for member in replacing.with_joining(state, zone)["members"]}
        record, passed = ({path for path, did in drives.items() if did in ones} for ones in (service.on_record(state, zone), superseded(state, zone)))
        for rows in _by_array({os.path.realpath(path): last_write(path) for path in paths}) if record else ():
            out, choice = _unused(rows, record, passed)
            found |= out
            rows = {path: write for path, write in rows.items() if path not in out & passed}
            question = _sides(zone["zone_idx"], rows, out - passed, drives) if choice else None
            if question and not decided(zone["zone_idx"], sorted([drives[path], rows[path][1]] for path in out - passed), _two_states([question])):
                questions.append(question)
    if questions:
        raise DoubtfulDisksError("; ".join(map(_two_states, together(questions))))
    return found


def _at_odds(array: Array) -> list[str]:
    """The current slices to which md wrote last at different times, when a power failure is no explanation."""
    numbers = sorted({number for number, _ in array.current.values()}) if array.torn else [None]
    groups = [[path for path, (number, _) in array.current.items() if wanted in (None, number)] for wanted in numbers]
    return next((group for group in groups if len({array.current[path][1] for path in group}) > 1), [])


def _in_service(arrays: list[Array], disks: dict[str, str]) -> tuple[dict[str, set[int]], Counter]:
    """For each disk the times of those of md's last writes that it has in common with another disk: it was in service then. And the number of arrays
    in which it lacks the last write."""
    seen: dict[str, set[int]] = {}
    lacking: Counter = Counter()
    for array in arrays:
        having = {disks.get(path, path) for path, (_, moment) in array.current.items() if moment == array.last()}
        lacking.update({disks.get(path, path) for path in (*array.current, *array.outdated)} - having)
        for disk in having if len(having) > 1 else ():
            seen.setdefault(disk, set()).add(array.last())
    return seen, lacking


def _left_behind(array: Array, disks: dict[str, str], seen: dict[str, set[int]], lacking: Counter) -> list[str]:
    """The current slices that lack md's last write, unless the disk was in service at that time. If no other array tells, a slice that lacks only this
    one write and was in use shortly before is taken for current: a power failure leaves that too."""
    last, found = array.last(), []
    for path, (_, moment) in array.current.items():
        disk = disks.get(path, path)
        there = any(abs(last - when) <= SHORTLY_S for when in seen.get(disk, ()))
        if moment < last and not there and (lacking[disk] > 1 or last - moment > SHORTLY_S):
            found.append(path)
    return found


def _old_slices(arrays: list[Array], disks: dict[str, str]) -> Iterator[tuple[Array, list[str], list[str], str]]:
    """The arrays that must not start, each with its slices that differ, those of them that are probably old, and what to do when only the user can know that
    none is. None is probably old when the disks were in use without each other."""
    seen, lacking = _in_service(arrays, disks)
    for array in arrays:
        if array.apart:
            yield array, [*array.current, *array.apart], [], array.way
        odd = _at_odds(array)
        if odd:
            # The number of an array at rest never falls, but a clock can have been wrong: the time decides only among equal numbers.
            newest = max(array.current[path] for path in odd)
            yield array, odd, [path for path in odd if array.current[path] != newest], ""
        old = [] if odd else _left_behind(array, disks, seen, lacking)
        if old:
            yield array, list(array.current), old, "" if array.apart else array.way


def _writes(array: Array, slices: list[str], old: list[str], way: str, disks: dict[str, str]) -> Question:
    """The question about an array whose slices differ, or the refusal: the disks that they are on, the earliest write first, those that are probably old, and what
    to do. And md's writes, each with its time and slices, and the slices that are probably old."""
    writes, by_time = array.current | array.apart, {}
    for path in sorted(slices, key=lambda path: writes[path][1]):
        by_time.setdefault(writes[path][1], []).append(path)
    named = [tuple(sorted({disks.get(path) or path for path in paths})) for paths in (*by_time.values(), old)]
    return array.zone, (*named, way), ([*by_time.items()], old)


def _refusal(same: list[Question]) -> str:
    """Why zones are not started. With several of them it names the disks in place of their slices, and the latest of the times."""
    (_, (*where, old, _), (writes, slices)), one = same[0], len(same) == 1
    if not one:
        writes = [(max(times[0][number][0] for *_, times in same), paths) for number, paths in enumerate(where)]
    said = ", but at ".join(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(moment))} UTC to {' and '.join(paths)}" for moment, paths in writes)
    zones = f"{_zones(zone for zone, *_ in same)} {'is' if one else 'are'} not started: "
    if not old:
        return (f"{zones}{'its' if one else 'their'} disks were in use without each other. md wrote last at {said}, and would go on with the older state. Detach "
                "every disk whose state you do not want to keep, and run assemble again")
    which = f"{'the one' if len(slices) == 1 else 'those'} with {' and '.join(slices)}" if one else " and ".join(old)
    return (f"{zones}md wrote last at {said}, and takes all of them for current. But it looks as if at least one of these disks "
            "holds an older state, without what the pool wrote since, as an old copy of a drive does, or a drive whose copy was used in its place. Detach every "
            f"disk with an older state, most likely {which}, and run assemble again")


def refuse_old_slices(zones: list[dict[str, Any]], candidates: list[list[str]], disks: dict[str, str], agreed: Callable[[int, str], bool]) -> list[str]:
    """Refuse to start the pool when a disk lacks what was written to the others, and md would take it for current. disks says on which disk each
    partition is, and agreed whether the user accepts something for a zone. The slices that md leaves out when it assembles the arrays."""
    writes = [{path: last_write(path) for path in paths} for paths in candidates]
    arrays = _arrays(zones, writes)
    if any(_old_slices(arrays, disks)) or any(array.left for array in arrays):
        # md may have written between two of these looks, if an array runs. Then the slices that were read before that have changed by now.
        same = [{path: write for path, write in slices.items() if last_write(path) == write} for slices in writes]
        arrays = _arrays(zones, same)
        refused = []
        for array, slices, old, way in _old_slices(arrays, disks):
            question = _writes(array, slices, old, way, disks)
            said = _refusal([question])
            if not way:
                raise DoubtfulDisksError(said)
            if not agreed(array.zone, f"{said}. {way}"):
                refused.append(question)
        if refused:
            raise DoubtfulDisksError(". ".join(["; ".join(map(_refusal, together(refused))), *dict.fromkeys(about[-1] for _, about, _ in refused)]))
    return [path for array in arrays for path in array.left]


def _unwritten(device: str) -> bool:
    """Whether an array runs and md has probably not written to its members since it was started. After a pause md's state is the same: then their numbers tell."""
    try:
        state = (storage.MD_SYSFS / os.path.basename(device) / "md" / "array_state").read_text(encoding="utf-8")
    except OSError:
        return False  # it is gone
    return state.strip() in ("read-auto", "clean")


def _run_with(old: list[str]) -> dict[str, str]:
    """The arrays that run with one of these slices, and what to say of each. Not those that md is writing to: it writes to all members, so what was read of
    them before is no longer true. A member that md has put out is no longer used, although the array still has it."""
    found = {}
    for device in storage.running_arrays_holding(old):
        md = storage.MD_SYSFS / os.path.basename(device) / "md"
        members = {os.path.realpath(path) for path in old} & set(storage.running_members(device))
        slices = sorted(path for path in members if "faulty" not in storage.member_words(md / f"dev-{os.path.basename(path)}"))
        if slices and _unwritten(device):
            found[device] = f"{device} runs with outdated slices ({' and '.join(slices)})"
    return found


def stop_arrays_with(old: list[str]) -> None:
    """Stop the arrays that udev has started with one of these slices. They are then assembled without them.

    udev starts an array as soon as it has all slices that the newest one so far shows in service. Afterwards it gives the array no other. So when two
    halves of a pool were used without each other, the half whose disks appear first runs, also when it is the older one, and that can differ from zone
    to zone. A slice that appears just when its array starts is added to the running array. At the first write md brings it up to date, but only by its
    log: with what the others got since that drive was away. What this slice got itself in the meantime stays in it.

    Debian lets md start arrays read-only until the first write (read-auto). Elsewhere the state is clean at once. Until that write md changes nothing on the
    disks in either case (measured on Debian 13, with md's option start_ro set and not set)."""
    for device, what in _run_with(old).items():
        try:
            storage.stop_md_zone(device)
        except TranscendSysError as error:
            raise DoubtfulDisksError(f"{what}, and cannot be stopped: {error}") from error


def started_early(device: str, slices: list[str]) -> bool:
    """Whether an array lacks one of these slices only because it appeared later. slices are those of the array without the outdated ones.

    udev starts an array half a minute after its first slice has appeared, also when a drive takes longer. And mdadm can take what is left of a given-up disk for
    a slice in service (transcend_given_up). Then the array gets none that comes later. As long as md has written nothing, that one is as good as the others."""
    members = set(storage.running_members(device))
    if set(slices) <= members or not _unwritten(device):
        return False
    return any(rows.keys() - members and rows.keys() & members for rows in (
        _array(0, writes).current for writes in _by_array({path: last_write(path) for path in slices})))


def require_left_out(old: list[str]) -> None:
    """However the arrays were started: none of them may have one of these slices."""
    found = _run_with(old)
    if found:
        raise DoubtfulDisksError(f"{'; '.join(found.values())}. Detach the disks with these slices, and run assemble again")


def _saved_state(device: str, start: int = 0) -> int | None:
    """The number of the last state of the filesystem that Btrfs has saved on an array. None when the array has none, or cannot be read. start is where the array
    begins on this device."""
    try:
        with open(device, "rb") as array:
            array.seek(start + BTRFS_SUPERBLOCK + 64)
            magic, number = struct.unpack("<8sQ", array.read(16))
    except (OSError, struct.error):
        return None
    return number if magic == BTRFS_MAGIC else None


class Others(NamedTuple):
    """The drives with which the array of a zone runs, those of them whose serial number does not confirm the disk in their place, and those of the others that
    can have more. When a disk is in the place of one of these, with what is wrong with it."""
    here: set[str]
    doubtful: set[str]
    more: dict[str, str]
    needed: int  # how many drives can use the array by themselves

    def lacked(self) -> list[str]:
        found = [f"{did} ({why})" if why else did for did, why in sorted(self.more.items())]
        return found if len(found) >= self.needed else []


def _others(device: str, drives: dict[str, str], serials: dict[str, str | None], passed: set[str], place: set[str]) -> Others:
    """The slices that can be read were compared when the array was started: it runs with the newest ones. One that dropped out has less. But the array shows it
    as gone then. A slice that is two or more writes behind although the array shows it in service is on an old copy. That goes by md's number of the member, for
    the slot of a drive that was replaced is that of the new one. The drives in place have the same one, and those in passed have nothing, because another one
    has theirs (superseded)."""
    here = storage.running_members(device)
    doubtful = set(_doubtful({*here, *drives}, drives, serials))
    rows = with_tables({part: head for part in dict.fromkeys([*here, *drives]) if (head := header(part))})
    mine, heads = {drives.get(part, part) for part in here}, [rows[part] for part in here if part in rows]
    if not heads:
        return Others(mine, doubtful & mine, {}, 1)
    newest, more = max(head["events"] for head in heads), {}
    served = {number for head in heads if head["events"] == newest for number in head["members"]} - {head["member"] for head in heads}
    for did, head in {did: rows.get(part) for part, did in drives.items() if part not in here and did not in passed}.items():
        if not head or head["uuid"] != heads[0]["uuid"]:
            more[did] = ""
        elif did in doubtful:
            more[did] = NO_PROOF
        elif head["member"] in served and head["events"] < newest - 1:
            more[did] = OLD_COPY
    twice = max(len(place & more.keys()) - 1, 0)
    return Others(mine, doubtful & mine, more, storage.members_needed(heads[0]["level"], heads[0]["width"]) + twice)


def _require_newest(idx: int, others: Others, slices: dict[str, str], newest: int) -> None:
    """md's numbers can mislead: what is left of a given-up disk can have started a mirror from the older of two slices (transcend_given_up), and md has written to that
    one since. Then the other one looks like an old copy, although it has the newest state of the filesystem. As it is attached, nothing is missing."""
    for did in [did for did, why in others.more.items() if why == OLD_COPY]:
        block = _superblocks([slices[did]]).get(slices[did], b"")
        level, start = (int.from_bytes(block[field], "little") for field in (LEVEL, DATA))
        if level == 1 and (_saved_state(slices[did], start * 512) or 0) >= newest:
            here = " and ".join(sorted(others.here))
            raise DoubtfulDisksError(f"zone {idx} is older than the rest of the pool. What was written there since is on {did}, but md went on with the older state on "
                                     f"{here}. Detach {here} and run assemble again")


def old_zones(state: dict[str, Any], arrays: dict[int, str], serials: dict[str, str | None]) -> dict[str, list[int]]:
    """The zones that lack what was written to the others, by the drives that can have it. arrays are those that hold data, by zone. serials are the
    drives' serial numbers as saved.

    A power failure can leave a zone one state behind the others. An array that had failed can be further behind, because Btrfs goes on without it. When
    all its drives are attached, they have all there is, unless one of them is an old copy. A drive that is away can have more, also when it was no longer
    in service at the last write to the others: a mirror can have been started from it alone later."""
    states = {idx: number for idx, device in arrays.items() if (number := _saved_state(device)) is not None}
    behind, found = [idx for idx, number in states.items() if number < max(states.values()) - 1], {}
    if not behind:
        return found
    others = {}
    for zone in (zone for zone in state["zones"] if zone["zone_idx"] in arrays):
        drives = {os.path.realpath(member["part_path"]): member["drive_id"] for member in replacing.with_joining(state, zone)["members"]}
        place = {member["drive_id"] for member in replacing.rivals(state, zone)}
        others[zone["zone_idx"]] = _others(arrays[zone["zone_idx"]], drives, serials, superseded(state, zone), place)
        if zone["zone_idx"] in behind:
            _require_newest(zone["zone_idx"], others[zone["zone_idx"]], {did: part for part, did in drives.items()}, max(states.values()) - 1)
    copies = {did for other in others.values() for did, why in other.more.items() if why == OLD_COPY}
    for idx in sorted(behind):
        old = dict.fromkeys(others[idx].doubtful, NO_PROOF) | dict.fromkeys(copies & others[idx].here, f"in another zone, {OLD_COPY}")
        lacked = others[idx].lacked() or [f"{did} itself ({why})" for did, why in sorted(old.items())]
        if lacked:
            found.setdefault(" and ".join(lacked), []).append(idx)
    return found


def only_with_old(state: dict[str, Any], arrays: dict[int, str]) -> dict[tuple[str, str, str], list[int]]:
    """The zones whose array runs only with drives that the pool was used without, by these drives, by those that it was used with, and by the time since when
    the first ones lack something, the earliest one if that differs. arrays are those that hold data, by zone."""
    found: dict[tuple[str, str], dict[int, int]] = {}
    for zone in state["zones"]:
        idx, old = zone["zone_idx"], service.on_record(state, zone)
        if not old or idx not in arrays:
            continue
        slices = {os.path.realpath(member["part_path"]): member["drive_id"] for member in replacing.with_joining(state, zone)["members"]}
        runs, others = {slices.get(f"/dev/{name}") for name in storage.members_in_service(arrays[idx]) or ()}, set(slices.values()) - old.keys()
        if runs and others and runs <= old.keys():
            others = others - superseded(state, zone) or others
            # md wrote last to such a slice when its drive dropped out, unless a start without the others was cut off since.
            found.setdefault((" and ".join(sorted(runs)), " and ".join(sorted(others))), {})[idx] = min(
                min(int(last_write(path)[2] or 0), old[did]) for path, did in slices.items() if did in runs)
    return {(*key, minute(min(zones.values()))): sorted(zones) for key, zones in found.items()}
