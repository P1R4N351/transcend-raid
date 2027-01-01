"""Start an array that was being written to when the power failed and that lacks a drive, or one that had failed.

md writes the parity of a stripe along with its data. When the power fails in between, the two disagree until md has computed
the parity again from all the data. An array that lacks a member cannot do that, so neither mdadm nor the kernel starts it,
and the pool does not mount. At stake is what the missing member holds in the stripes that were being written: it can only be
computed from parity that may be stale, and it can be old data of any file. Btrfs finds such blocks by their checksums. It
repairs its metadata from the second copy, and reports data.

A mirror starts by itself from the only member that is left. But with nothing to compare, md then forgets where it was being written to. When the pool does
not start after all, the other member can still come back, and md takes both for equal. So those notes are put back too (Start.with_one).

The headers of the members that are left say whether anything better can be had. Each carries the slots that were in service
when it was last written. A drive that was out of service by then cannot help, so the array is started from the members that
are left. With a drive that was still in service the array starts whole and nothing is lost, so it is waited for: without it
the array is started only when the user says so (assemble --without-missing), and only after an attempt that said what can be lost then.

An array fails when it loses more members than it can do without, as when several drives share a cable that comes loose. mdadm does
not start it again by itself, and with --force it can also take members that had left long before. md takes no data for an
array that has failed. So all its data is on the members that are left and on those that left last (last_in_service).

A start by force changes md's superblocks: afterwards the members that were taken count as current, and any other one as out of
date. It also clears md's bitmap, the note of where the array was being written to. With all members there md computes the parity
again only in those places. None of that may be the result of an attempt that fails, for the drive that is missing can come back
with all that is needed. So both are saved before, and put back as they were when the pool does not start (Start.attempt). When the
attempt is killed, or the power fails, the next one does that first (Start.finish_earlier)."""
from contextlib import contextmanager, suppress
import mmap
import os
import re
import time
import zlib

import transcend_replace_journal as replacing
import transcend_service_record as service
from transcend_sys import (OTHER_NAMES, SETTLE_UDEV, DoubtfulDisksError, TranscendSysError, _created_array, _md_uuid_hex, _member_names, bind_md_name, mounted_at,
                           members_needed, run_cmd, running_arrays_holding, stop_leftovers, stop_unused_arrays)

SPARE = {"raid5": 1, "raid6": 2}  # members that the array can do without; a mirror starts by itself
FIELDS = ("Array UUID", "Raid Level", "Raid Devices", "State", "Events", "Update Time", "Device Role", "Array State")
RESHAPE = re.compile(r"^[ \t]*(Reshape pos'n|(?:Delta Devices|New Level|New Layout|New Chunksize)[ \t]*:[^\r\n]*)", re.M)

OPTION = "If that is not possible, run assemble with --without-missing"
NEW_REASON = ("--without-missing counts only for what the attempt before has named, and this is new. If you accept it, run assemble with "
              "--without-missing once more")
DAMAGED = "Blocks that were being written then may be damaged: run scrub, which finds them, also in older files"
CONTRADICTORY = ("md's notes on its members contradict each other, as after mdadm --assemble --force. The handbook says what to do then, in "
                 "\"When too many drives drop out\"")

SUPERBLOCK = 4096  # where metadata 1.2, which every array of a pool has, keeps md's superblock, and also its greatest length
# In there: the magic, the UUIDs of the array and of the slice, the slice's place in the table of members, and the time and number of md's last write.
MAGIC, ARRAY, SLICE, PLACE, TIME, NUMBER = (slice(*ends) for ends in ((0, 4), (16, 32), (168, 184), (160, 164), (192, 200), (200, 208)))
# That table begins here. It has so many entries, and in each the slot of a member in two bytes, or this or more when it has none.
MEMBERS, ENTRIES, NO_SLOT = 256, slice(220, 224), 0xFF00
EQUAL, EVERYWHERE = slice(208, 216), bytes([255] * 8)  # up to where the members are known to agree. While an array is being written to, that is nowhere
LEVEL, WIDTH, DATA = slice(72, 76), slice(92, 96), slice(128, 136)
SECONDS = (1 << 40) - 1  # in md's times. The bits above them are microseconds
LONGEST = 3600  # seconds. No start takes longer than that, from mdadm to the mounted pool
# Whether the array has a bitmap, and at which sector from there it begins. Its head says how many sectors it covers, and for how many bytes a bit stands.
# The bits come after the head. One is set while the members may differ in its place.
FEATURES, BITMAP, COVERED, PER_BIT, HEAD = 8, slice(96, 100), slice(40, 48), slice(52, 56), 256
MD_MAGIC, FILLING = bytes.fromhex("fc4e2ba9"), 2  # the second one is the feature of a slice that md is still filling, also in exchange for another one
RESHAPING, POINT, SUM = 4, slice(104, 112), slice(216, 220)  # the feature of an array whose data md is laying out again, up to where it has done so, and the checksum
BACKWARDS = 32  # it does so from the end to the beginning, as for an array that gets narrower
DIRECT = getattr(os, "O_DIRECT", 0)


def _zones(numbers):
    """'zone 3', or 'zones 0, 1 and 3'"""
    words = [str(number) for number in sorted(numbers)]
    return f"zone {words[0]}" if len(words) == 1 else f"zones {', '.join(words[:-1])} and {words[-1]}"


def together(questions):
    """Questions about zones, each as the zone, what it is about, and the times. Those about the same are one list: they share a sentence."""
    same = {}
    for question in questions:
        same.setdefault(question[1], []).append(question)
    return [*same.values()]


def _which_state(same):
    """What to ask when drives are back that zones were started by force without. The times of a zone: when that was, when md wrote last to it, and since when
    those that were taken lack something. For several zones they are the first, the last and the first of them all."""
    (_, (back, old, one), _), (starts, writes, since) = same[0], zip(*(times for *_, times in same))
    zones, many = _zones(zone for zone, *_ in same), len(same) > 1
    return (f"{zones} {'were' if many else 'was'} started by force at {minute(min(starts))} without {back}, and md wrote last to {'them' if many else 'it'} at "
            f"{minute(max(writes))}. {back} {'is attached, and has' if one else 'are attached, and have'} what {old} had missed since {minute(min(since))}. To use "
            f"{back} again instead of {old}, run assemble with --without-missing: what was written since that start can be lost or damaged then, and scrub finds "
            f"what is damaged. To go on with the state that the {'zones have' if many else 'zone has'} now, detach {back} and run assemble again")


class Start:
    """What assemble may do about such arrays, and what it did: by what they lack and what is lost with that, the zones it started (started); by what to do
    about it, those that wait for a drive (waiting); by reason, those that it could not use (failed); and the zones without an array that the mount can use
    (idle). The array of a zone in renamed runs under another name, because an old array has the zone's. save(parts) changes these parts of the pool's state,
    and saves them and nothing else. notes is the list of what else to tell the user. Of the zones whose array had failed: by what they lack and what is lost
    with that, those that run again (revived), and by reason, those that do not (halted). serials are the drives' serial numbers as saved, before any disk
    was looked at. aside are the slices that are not used because the pool ran without them, and old are these and those that md leaves out when it assembles
    an array from all. chosen are the zones where the ones set aside could be used too, and which ones these are. forced has every start by force: what is
    saved of it, and md's notes on its slices as they were before. halves has the same for mirrors that were started from one member. behind and alone are the
    zones that lack what the pool wrote since, and are used all the same (accept). named is what the user has to agree to, by zone, and asked is what the attempt
    before has named. told are the zones where that includes the loss of everything that was written since. late has, by slice, the places where those that an
    array was started without can differ from the others. judged has md's superblock on each slice as it was before they were judged (same)."""

    def __init__(self, without_missing, state, save, notes):
        self.without_missing, self.state, self.save, self.notes = without_missing, state, save, notes
        self.started, self.waiting, self.failed, self.idle, self.renamed = {}, {}, {}, set(), set()
        self.revived, self.halted, self.old, self.aside, self.chosen, self.forced, self.after = {}, {}, set(), set(), {}, [], DAMAGED
        self.serials = {drive["drive_id"]: drive.get("serial") for drive in state.get("drives", [])}
        self.behind, self.alone, self.told, self.halves = {}, {}, set(), []
        self.named, self.asked, self.late, self.judged = {}, state.get("asked", {}), {}, {}

    def look_up(self, candidates):
        """Note to which slice each of these names leads, before the slices are judged. candidates has those of each zone."""
        names = sorted({os.path.realpath(path) for paths in candidates for path in paths})
        self.judged = {**dict.fromkeys(names, b""), **_superblocks(names)}

    def same(self, paths):
        """Stop when one of these names leads to another slice by now than when they were judged, or to one that could not be read then. Which slices an array
        does not get is known by their names, and mdadm takes what has a name when it is called: it starts a mirror from its old half when it gets only that.
        One that cannot be read now is of no use to mdadm either."""
        for path, block in _superblocks([path for path in paths if path in self.judged]).items():
            _compare(path, block, self.judged[path])

    def agreed(self, idx, what):
        """Whether the user accepts this for the zone. --without-missing counts only for what the attempt before has named. Since then another drive can have
        dropped out, or an old copy can have taken the place of a drive: then more would be lost than the user knows of."""
        named = self.named.setdefault(str(idx), [])
        if what not in named:
            named.append(what)
        return self.without_missing and what in self.asked.get(str(idx), [])

    def decided(self, idx, which, what):
        """Whether the user accepts that these slices of the zone (which: the drives, each with the time of md's last write) are set aside. Once the pool has
        started without them, that is not asked again, as long as md has not written to them since."""
        self.chosen[str(idx)] = which
        return self.state.get("chosen", {}).get(str(idx)) == which or self.agreed(idx, what)

    @contextmanager
    def asking(self):
        """When the pool is not started, save what the user would have to accept. The next attempt with --without-missing counts for that."""
        try:
            yield
        except TranscendSysError as error:
            said = str(error)
            if self.without_missing and any(what not in self.asked.get(idx, []) for idx, named in self.named.items() for what in named):
                said = f"{said}. {NEW_REASON}"
            if self.named != self.asked:
                try:
                    self.save({"asked": self.named})
                except TranscendSysError as trouble:
                    said = f"{said}. But that has no effect as long as this cannot be saved: {trouble}"
            raise type(error)(said) from error

    def accept(self, behind, alone):
        """Use zones that lack what the pool wrote since only when the user says so: those that are older than the others (behind, by the drives that can have the
        rest), and those that run only with drives that the pool was used without (alone, by these drives, the others, and the time since when). When other zones
        had failed, the age of a zone may only show once those were started by force."""
        agreed = [self.agreed(idx, said) for ones, words in ((behind, _older_ones), (alone, _alone_ones)) for key, zones in ones.items()
                  for idx in zones for said in words({key: [idx]})]
        if not all(agreed):
            raise DoubtfulDisksError(f"{'; '.join([*_older_ones(behind), *_alone_ones(alone)])}. Attach what is missing and run assemble again. {OPTION}. What "
                                     "was written there since is lost then")
        for idx in sorted(idx for zones in behind.values() for idx in zones):
            self.mark(idx)
        self.behind, self.alone = behind, alone

    def mark(self, idx):
        """Remember that the zone needs a scrub, until one has read the whole pool."""
        self.save({"scrub_due": sorted({*(self.state.get("scrub_due") or []), idx})})

    def keep(self, zone, before, parts):
        """Save what a start by force of this zone is about to change, which are md's notes on the slices that it takes (before). And save the time, the drives
        that it does without, and those of them that are away: their slices are not among the parts. Every start has its own entry, for it is done with as a
        whole."""
        drives = {os.path.realpath(member["part_path"]): member["drive_id"] for member in replacing.with_joining(self.state, zone)["members"]}
        without, away = (sorted(did for part, did in drives.items() if part not in there) for there in (before, parts))
        start = {**_entry(before), "zone": zone["zone_idx"], "without": without, "away": away}
        self.forced.append((start, before))
        self.save({"forced": [*self.state.get("forced", []), start]})

    def look_at(self, slices):
        """Read where these slices can differ from the others of their array since a power failure. The array was started without them and is to be stopped. A mirror
        that was started from one member has forgotten these places."""
        for path in sorted(slices):
            self.late[path] = noted([path])

    def with_one(self, part):
        """Remember md's notes on the only member of a mirror that is there, before the mirror is started from it, when it was being written to."""
        with suppress(TranscendSysError):  # md cannot use this slice either
            before = {part: _notes(part)}
            if before[part][EQUAL] != EVERYWHERE:
                self.halves.append((_entry(before), before))

    def by_force(self):
        """The slices from which arrays were started by force. They are not all current for md."""
        return {path for _, before in self.forced for path in before}

    def _others(self, start):
        """What is saved of all starts by force but this one."""
        return [other for other in self.state.get("forced", []) if other != start]

    def _goes_on(self, start):
        """What to save when md can have let data through after this start by force: nothing of it is put back any more. The number of md's last write before it
        stays, by the array's UUID. A slice with this number or a lower one was left out then, and lacks what is written later. When the array has failed
        again, nothing on the disks tells that for certain. And the pool's file has to say which drives the zone runs without."""
        array, known = _array_of(start).hex(), self.state.get("restarted", {})
        return {"restarted": {**known, array: max(known.get(array, 0), _last_number(_notes_of(start)))}, "forced": self._others(start),
                **service.runs_without(self.state, start["zone"], start["without"], start["at"])}

    def oldest(self, block):
        """The oldest of md's notes that are known of a slice, of which this is the superblock. A start by force that was cut off can have given an old slice a
        new number and a new time."""
        uuid = block[SLICE].hex()
        for start in reversed(self.state.get("forced", [])):
            saved = _notes_of(start) if uuid in start["notes"] else {}
            block = saved[uuid] if saved and _left_by(start, saved, block) else block
        return block

    def settle(self, starts):
        """The pool was used after these starts by force: nothing of them is put back any more."""
        for start in list(starts):
            self.state.update(self._goes_on(start))

    def remember(self):
        """The pool runs. What was started by force stays as it is once md has given its members new superblocks. It does that within a second, but it can come
        after mdadm has ended. When the power fails before that, the next start has to undo it. So what is not certain after five seconds stays saved, and the
        next start looks at it again. The earlier starts of its array stay too: a slice that was away when they were undone needs what is saved of them."""
        for key in ("asked", "chosen"):
            self.state.pop(key, None)
        self.state.update({"chosen": self.chosen} if self.chosen else {})
        waiting = self.forced
        for _ in range(50):
            waiting = [(start, before) for start, before in waiting if not _was_used(start, _own_superblocks(start, before))]
            if not waiting:
                break
            time.sleep(0.1)
        open_ones = {_array_of(start) for start, _ in waiting}
        self.settle(start for start in self.state.get("forced", []) if _array_of(start) not in open_ones)

    def _undo(self, start, before, others=()):
        """Put md's notes back as they were before this start by force, on those of its slices that are there. The others are all slices of the pool. When a slice
        is away, everything stays saved: it has its turn when it is there again, and only the other ones can tell then that the array was not used."""
        _put_back(start, before, [path for path in others if path not in before])
        if len(before) == len(start["notes"]):
            self.save({"forced": self._others(start)})

    def _give_up(self, start, now):
        """The user wants the state before this start by force back. That is saved first, with the number of md's last write: when some of its slices are away, or
        this is cut off, a later attempt has to go on with it, unless the array was used again. now has the superblocks of its slices. What was written since can
        have damaged older blocks."""
        self.mark(start["zone"])
        chosen = dict(start, given_up=max(map(_number, now.values())))
        self.save({"forced": [chosen if other == start else other for other in self.state["forced"]]})
        return chosen

    def finish_earlier(self, mountpoints):
        """Undo the earlier starts by force that were cut off, the last one first. One counts when md can have let data through: nothing of it is put back any
        more, unless the user wants the state before it (_better). It stays saved until the pool runs, for this attempt can fail, and the drive that has more
        can turn up later. One that may still do so, because the pool is mounted at one of these places, is left alone, and so is one of which too few slices
        are there to tell. An earlier one of the same array is then left alone too: what it has left cannot be told from what came after it."""
        import transcend_rebind as rebind  # it imports transcend_last_write, which imports this module
        starts, open_ones, questions = self.state.get("forced", []), set(), []
        if not starts:
            return
        run_cmd(SETTLE_UDEV, check=False)
        rows = rebind._partition_inventory()
        own, (labelled, strange) = rebind.own_slices(self.state, rows), rebind._own_and_strange(self.state, rows)
        labelled = {**{key: row for slices in strange.values() for key, row in slices.items()}, **labelled}  # a copy can have taken the place of a drive
        running = running_arrays_holding(own)
        mounted = any(mounted_at(place) in running for place in mountpoints)
        for start in reversed(starts):
            saved, there = _notes_of(start), _superblocks(row["path"] for row in rows if row.get("partuuid"))
            before, array = _find(start, saved, there), _array_of(start)
            now = {path: there[path] for path in before}
            used = _was_used(start, now)
            if array in open_ones:
                continue
            slices = {there[row["path"]][SLICE].hex(): (there[row["path"]], did) for (did, _), row in labelled.items() if row["path"] in there}
            question = self._better(start, saved, slices) if used and not mounted else None
            refused = [question] if question and not self.agreed(start["zone"], _which_state([question])) else []
            questions += refused
            if used and not question:
                kept = self.state["forced"]
                self.settle(one for one in starts[:starts.index(start) + 1] if _array_of(one) == array)
                self.state["forced"] = kept
            if refused or not question and (mounted or used is not False):
                open_ones.add(array)
                continue
            start = self._give_up(start, now) if question else start
            try:
                self._undo(start, before, own)
            except (TranscendSysError, OSError) as error:
                raise TranscendSysError(f"an earlier start was cut off, and what it has changed cannot be put back: {error}. If that disk is failing, "
                                        "detach it and run assemble again") from error
        if questions:
            raise DoubtfulDisksError("; ".join(map(_which_state, together(questions))))

    def _better(self, start, saved, slices):
        """A drive that was away at this start by force can be back, and have more than one that was taken. When the health check runs, nothing is saved of a
        start any more once the pool was used for a few minutes. So the state before it is most likely the better one, but only the user can say so: the
        question, or None. saved are md's notes from before the start. slices has the superblocks of the pool's slices, each with its drive, by the UUID of the
        slice. An earlier start that was cut off can have taken that drive, and then mdadm has noted there that the others of that start are in service. That
        does not count (oldest)."""
        taken, better, worse = saved.keys() & slices.keys(), set(), {}
        latest = max((slices[uuid][0] for uuid in taken), key=lambda block: (_number(block), -len(_table(block)[1])), default=bytes(SUPERBLOCK))
        for block, did in ((self.oldest(block), did) for block, did in slices.values()):
            number, members = _table(block)
            for old in taken if did in start["away"] and block[ARRAY] == latest[ARRAY] and number not in _table(latest)[1] else ():
                known = self.oldest(saved[old])
                if _number(known) < _number(block) and _table(known)[0] not in members:
                    better.add(did)
                    worse[slices[old][1]] = _seconds(known)
        if not better:
            return None
        drives = " and ".join(sorted(better)), " and ".join(sorted(worse)), len(better) == 1
        return start["zone"], drives, (start["at"], _seconds(latest), min(worse.values()))

    @contextmanager
    def attempt(self):
        """What is started by force in here is undone when the pool does not start after all. So is the start of a mirror from one member."""
        try:
            yield
        except BaseException:
            failed = []
            for undo, start, before in [*((self._undo, *row) for row in reversed(self.forced)), *((_put_back, *row) for row in self.halves)]:
                try:
                    undo(start, before)
                except (TranscendSysError, OSError) as error:
                    failed.append(str(error))
            self.after = f"This could not be undone: {'; '.join(failed)}" if failed else "This was undone, because the pool did not start"
            raise

    def warnings(self):
        """What to tell the user when the pool runs."""
        return self._by_force() + [f"{_older(zones)}, and started without {lacked}. What was written there since is lost: run scrub, which finds the damaged files"
                                   for lacked, zones in sorted(self.behind.items())] + [f"{said}, and is not in use" for said in _alone_ones(self.alone)]

    def _by_force(self):
        """What was started by force, and what that can cost, unless it was undone."""
        def after(loss):
            return f"{loss}. {self.after}" if loss and self.after == DAMAGED else self.after
        return [f"{_written(zones)}, and started without {lacked}. {after(loss)}" for (lacked, loss), zones in sorted(self.started.items())] + [
                f"{_had_failed(zones)}. {'It was' if len(zones) == 1 else 'They were'} started again{lacked and ' without ' + lacked}. {after(loss)}"
                for (lacked, loss), zones in sorted(self.revived.items())]

    def refusal(self, error, notes):
        """The error of a mount that failed, behind what kept zones from being used and what else there is to say."""
        held = [f"{_written(zones)}. {what}" for what, zones in sorted(self.waiting.items())]
        held += [f"{_written(zones)} while a member was missing, and cannot be used: {reason}"
                 for reason, zones in sorted(self.failed.items())]
        held += [f"{_had_failed(zones)}. {reason}" for reason, zones in sorted(self.halted.items())]
        other = self.idle - {idx for zones in [*self.waiting.values(), *self.failed.values(), *self.halted.values()] for idx in zones}
        held += [f"{_zones(other)} {'has' if len(other) == 1 else 'have'} no usable array"] if other else []
        held += [*self._by_force(), *_older_ones(self.behind), *_alone_ones(self.alone), *notes]
        return type(error)("; ".join([*held, str(error)])) if held else error


def used(state):
    """What to save of the starts by force when the pool is mounted, and was used since: nothing of them is put back any more."""
    start = Start(False, dict(state), None, [])
    start.settle(state.get("forced", []))
    return {key: start.state[key] for key in ("forced", "restarted", service.KEY) if key in start.state}


def _had_failed(zones):
    return f"{_zones(zones)} could not start, because too many of {'its' if len(zones) == 1 else 'their'} drives had dropped out or are missing"


def _older(zones):
    return f"{_zones(zones)} {'is' if len(zones) == 1 else 'are'} older than the rest of the pool"


def _older_ones(behind):
    return [f"{_older(zones)}. What was written there since can be on {lacked}" for lacked, zones in sorted(behind.items())]


def _alone_ones(alone):
    return [f"{_zones(zones)} {'runs' if len(zones) == 1 else 'run'} only with {runs}, and the pool was used without {'them' if ' and ' in runs else 'it'}. What was "
            f"written there after {since} is on {others}" for (runs, others, since), zones in sorted(alone.items())]


def _written(zones):
    return f"{_zones(zones)} {'was' if len(zones) == 1 else 'were'} being written to when the power failed"


def _advice(lacked, whole, loss):
    """What to do about the drives that are not there and of which at least one was in service at the power cut. Only an
    array that gets all its members back can compute its parity again."""
    way = (f"{lacked} had been in service until then, and no disk that can be read now has what was written there last: attach what is "
           "missing and run assemble again, and nothing is lost") if whole else (
           f"Of {lacked}, at least one had been in service until then: attach what you have and run assemble again")
    return f"{way}. {OPTION}: blocks that were being written may then be damaged, and scrub finds them{loss and '. ' + loss}"


def header(path, kind="Active"):
    """What a slice's md header says about its array, or None for a slice that cannot be read or has no slot in it. Nor for one that is to replace another one,
    unless it is asked for. While md was laying the data out again, reshaping says how."""
    reply = run_cmd(["mdadm", "--examine", path], check=False)
    if reply.returncode:
        return None
    found = {name: re.findall(r"^[ \t]*" + name + r"[ \t]*:[ \t]*([^\r\n]*)$", reply.stdout, re.M) for name in FIELDS}
    if any(len(values) != 1 for values in found.values()):
        return None
    uuid, level, width, state, events, time, place, slots = (found[name][0].strip() for name in FIELDS)
    role, slots = re.fullmatch(kind + r" device (\d+)", place), re.match(r"[A.R]+(?= |$)", slots)
    if not role or not slots or not width.isdigit() or not events.isdigit():
        return None
    return {"uuid": uuid, "level": level, "width": int(width), "dirty": state.startswith("active"), "events": int(events), "time": time,
            "role": int(role[1]), "slots": slots[0], "rebuilding": "Recovery Offset" in reply.stdout,
            "reshaping": ", ".join(RESHAPE.findall(reply.stdout))}


def survivors(headers):
    """From the headers of an array that md did not start, by slice: the slices to start it from, and of the slots that none
    of them has, whether any was in service at the last write and whether all were. None when md had another reason, the
    headers do not agree, or too many members are missing."""
    newest = max(row["events"] for row in headers.values())
    last = [row for row in headers.values() if row["events"] == newest]
    # The power can fail when only one member has md's new header. If that drive is away at the next start, the others get the same number, and their headers
    # show it out of service: those with fewer members in service are the later ones.
    slots = min((row["slots"] for row in last), key=lambda slots: len(_served(slots)))
    if any(not _served(slots) <= _served(row["slots"]) for row in last) or not any(row["dirty"] for row in last):
        return None
    # Like md, take a member whose header is one event behind, because the last update did not reach it any more. A
    # member that failed right then is one behind too: the newest headers no longer have it in service.
    fresh = {path: row for path, row in headers.items() if row["events"] >= newest - 1 and row["role"] in _served(slots)}
    roles, shapes = {row["role"] for row in fresh.values()}, {_order(row) for row in fresh.values()}
    if len(shapes) != 1 or len(roles) != len(fresh):
        return None
    level, width, _ = shapes.pop()
    if level not in SPARE or len(slots) != width:
        return None
    # A member that md was still rebuilding is attached, but it cannot stand in for a missing one.
    complete = sum(not row["rebuilding"] for row in fresh.values())
    if not 1 <= width - complete <= SPARE[level]:
        return None
    in_service = [slot in _served(slots) for slot in sorted(set(range(width)) - roles)]
    return sorted(fresh), any(in_service), all(in_service)


def _served(slots):
    """The slots that a header shows in service. One whose member md is copying to a replacement has an R. header() returns nothing for the replacement."""
    return {slot for slot, letter in enumerate(slots) if letter != "."}


def _order(row):
    """How the data of the array is laid out by this header, and in the middle of a change, how it was to be."""
    return row["level"], row["width"], row["reshaping"]


def last_in_service(headers, restarted=0, every=False):
    """From the headers of an array that has too few members, by slice: the slices to start it from again, those of them that md had put out, and whether
    they certainly have all its data. No slices when there are too few, or when the headers contradict each other, which is certain then. None when
    there are enough, or it cannot be judged. Each header also has the number by which md knows this member, and the numbers of all members that it shows
    in service. restarted is the number that md's last write had before the array was last started by force. every also takes the slices that missed md's last
    note (_missed) when there are enough without them.

    The way back begins with the members that are left. A slice whose header shows none of them can have been left out of a start by force. Its number
    went its own way since, and can be higher than that of a member that left later. So such slices are only looked at when the others are too few. A
    member that md was still rebuilding does not count for that: the others can have left at the moment when it was added, and never have seen it.

    md raises the number with every change of the members. But it lowers it when the array becomes clean, and that can be when it notices that a drive
    is gone. So the number can be the same before and after a drive left. Then the header that shows fewer members in service is the later one."""
    kinds = {(*_order(row), len(row["slots"])) for row in headers.values()}
    states = sorted({(row["events"], row["slots"]) for row in headers.values()}, key=lambda state: (-state[0], len(_served(state[1]))))
    (level, width, _, length), (newest, slots) = min(kinds), states[0]
    if len(kinds) != 1 or level not in SPARE or length != width:
        return None
    if len({(number, len(_served(slots))) for number, slots in states}) != len(states):
        return [], [], True
    needed, seen = width - SPARE[level], _served(slots)
    kept = {path: row for path, row in headers.items() if row["events"] >= newest - 1 and row["role"] in seen}
    # A member that md was still rebuilding never had all the data. Its slot looks like one in service.
    rebuilt = {row["role"] for row in kept.values() if row["rebuilding"]}
    whole = {row["role"] for row in kept.values()} - rebuilt
    if len(whole) >= needed:
        return None
    late = _late(headers, kept, seen)
    if late and len(whole | {row["role"] for row in late.values()}) >= needed:
        return sorted(kept | late), sorted(late), False
    for way in ([state for state in states if whole & _served(state[1])], states):
        found = _way_back(way, headers, kept, rebuilt, seen, needed, restarted, every)
        if found:
            return found
    return [], [], False


def _with_tables(headers, blocks):
    """The headers with what these superblocks tell more exactly: md's table of the members, and how far md had got with laying the data out again (_point)."""
    return {part: dict(headers[part], member=number, members=members, point=_point(blocks[part]))
            for part, (number, members) in ((part, _table(block)) for part, block in blocks.items())}


def with_tables(headers):
    """The headers of these slices with md's tables of the members, as their superblocks have them now."""
    return _with_tables(headers, _superblocks(headers))


def contradict(headers):
    """Whether the array cannot be started by force from the slices with these headers, because they contradict each other."""
    headers = with_tables(headers)
    return bool(headers) and last_in_service(headers) == ([], [], True)


def _go_together(headers, members, certain):
    """Whether md can go on from these slices by how far it had got with laying the data out again.

    Every few seconds md writes that point to all members. When drives drop out at that moment and the array fails with that, only the others get the new
    one. The earlier one still holds for all. Before md goes past the last point that every member has, it lets no data be written there, and it overwrites
    nothing that the old order needs from there on (read in Linux 6.12: reshape_safe in raid5.c). So the slices that left at that moment have to show the
    earliest point, which is the lowest one while an array gets wider. When it is not certain that the array failed then, md can have gone on without them,
    over the old data."""
    points, first = {part: headers[part]["point"] for part in members}, min((headers[part]["events"] for part in members), default=0)
    return len(set(points.values())) <= 1 or certain and None not in points.values() and {points[part] for part in members if headers[part]["events"] == first} == {min(points.values())}


def _late(headers, kept, seen):
    """The slices that md leaves out because they are two or more writes behind, although the newest headers show them in service. seen are these slots.

    The power can fail while md writes its headers, and again when the next start does so. If the same members got them both times, the others are two
    behind. But nothing else was written, for md waits until all have its header. Old copies of these drives look the same, so it is never certain. None
    when they do not agree with each other: a power failure leaves all of them as they were at one moment. And none that the newest headers do not know by its
    number: such a slice was replaced, and its slot is that of the new one."""
    known = set().union(*(row["members"] for row in kept.values()))
    late = {path: row for path, row in headers.items()
            if row["role"] in seen - {row["role"] for row in kept.values()} and row["member"] in known and not row["rebuilding"]}
    agree = len({(row["events"], row["slots"], row["time"]) for row in late.values()}) == 1 and len({row["role"] for row in late.values()}) == len(late)
    return late if agree else {}


def _missed(headers, state, there):
    """The slices that md's note of this state of the array did not reach any more, although it shows them in service. They are one write behind, and left with
    those that have the note. there are the slots that need none.

    md notices that such a member does not take the note, and lets no data through before all others have the next one. So it has all that the others had
    then. md itself takes members that are one write behind, too. A copy from long ago can look the same, above all when all members were in service. Only the
    serial number of its disk tells (_doubtful)."""
    known = set().union(*(row["members"] for row in headers.values() if (row["events"], row["slots"]) == state))
    return {path: row for path, row in headers.items() if row["events"] == state[0] - 1 and row["role"] not in there
            and row["member"] in known and not row["rebuilding"]}


def _way_back(way, headers, kept, rebuilt, seen, needed, restarted, every):
    """What last_in_service says, or None when these states of the array do not lead to enough slices. way has them as the headers show them, the last one
    first. kept are the headers of the members that are left, rebuilt the slots of those of them that do not have all the data, and seen all the slots
    that the newest headers show in service.

    The others are taken in the order in which they left, the last one first, until there are enough. A slice that missed md's note of a state left with
    those that show it (_missed). The header of the last one taken shows which members were in service when it left. If those of them that stayed were too
    few, the array failed at that moment, and nothing was written since. If they were enough, the array went on, and one that is not among those taken can
    have what was written then. That is also so when the array has not failed, and only too few of its members are attached. And it is so when it was started
    again in between: a later header shows a slot in service that an earlier one does not, or an earlier one had another member in the slot of one that is
    taken, or the number of a header is not higher than restarted. The number can be higher by one, because the power can fail when only a part of the
    members has got md's last write.

    When it is not certain, and those that left last are enough by themselves, only they are taken. They have the data of one moment. The members that are
    left can have gone on without them, and then the data of two moments would be mixed."""
    taken, went_on = dict(kept), False
    for state in way:
        # A slice whose slot was in service at a later time has been replaced since, or is an old copy.
        group = {path: row for path, row in headers.items() if (row["events"], row["slots"]) == state and row["role"] not in seen and not row["rebuilding"]}
        if every or len({row["role"] for row in (*taken.values(), *group.values())} - rebuilt) < needed:
            group.update(_missed(headers, state, seen | {row["role"] for row in group.values()}))
        roles, leaving, served = {row["role"] for row in (*taken.values(), *group.values())}, {row["role"] for row in group.values()}, _served(state[1])
        moments = {(row["events"], row["slots"], row["time"]) for row in group.values()}
        if len(moments) > len({number for number, _, _ in moments}) or len(roles) != len(taken) + len(group):
            return [], [], True
        strangers = {row["member"] for row in taken.values() if not row["rebuilding"]}.difference(*(row["members"] for row in group.values()))
        went_on |= not seen <= served or min((number for number, _, _ in moments), default=state[0]) <= restarted + 1 or bool(group and strangers)
        seen, taken = seen | served, taken | group
        if len(roles - rebuilt) >= needed:
            certain = len(served - leaving) < needed and not went_on
            taken = taken if certain or len(leaving) < needed or leaving == roles - rebuilt else group
            return sorted(taken), sorted(taken.keys() - kept.keys()), certain
    return None


def _read(path, length):
    """So many bytes of the slice from md's superblock on, as they are on the disk. While an array holds the slice, a normal read can give what was there before."""
    page, what = mmap.mmap(-1, length), "superblock" if length == SUPERBLOCK else "bitmap"  # a direct read needs memory that begins at a page
    try:
        handle = os.open(path, os.O_RDONLY | DIRECT)
        try:
            found = os.preadv(handle, [page], SUPERBLOCK)
        finally:
            os.close(handle)
    except OSError as error:
        raise TranscendSysError(f"md's {what} on {path} cannot be read: {error.strerror}") from error
    if found != length:
        raise TranscendSysError(f"md's {what} on {path} cannot be read")
    return page[:]


def _superblock(path):
    return _read(path, SUPERBLOCK)


def _compare(path, there, block):
    """Stop when the slice with the superblock there, which has this name now, is not the one with these notes of md."""
    if any(there[part] != block[part] for part in (MAGIC, ARRAY, SLICE)):
        raise DoubtfulDisksError(f"{path} is another partition now than when the command began: {OTHER_NAMES}")


def _look(path, block):
    """Stop when another partition has this name by now than the slice with these notes of md."""
    _compare(path, _superblock(path), block)


def _write(path, block):
    """Write md's notes to a slice that no array holds. It is looked at once more when it is open: from then on no other disk can get its name."""
    try:
        handle = os.open(path, os.O_RDWR | os.O_EXCL)
        try:
            _look(path, block)
            os.pwrite(handle, block, SUPERBLOCK)
            os.fsync(handle)
        finally:
            os.close(handle)
    except OSError as error:
        raise TranscendSysError(f"md's superblock on {path} cannot be written: {error.strerror}") from error
    if _read(path, len(block)) != block:
        raise TranscendSysError(f"{path} has not kept what was written to it")


def _length(block):
    """The length of this superblock. The table of the members is its end, and it says how many entries that has."""
    return min(MEMBERS + 2 * int.from_bytes(block[ENTRIES], "little"), SUPERBLOCK)


def _point(block):
    """Up to where md had laid the data out again when it wrote this superblock. None when it was not at that. Nor when it was making the array narrower, which this
    program never does: there the earliest point is the highest one."""
    return int.from_bytes(block[POINT], "little") if block[FEATURES] & (RESHAPING | BACKWARDS) == RESHAPING else None


def _sum(block):
    """md's checksum of this superblock: of all its 32-bit words without the one that has the checksum. What does not fit into 32 bits is added again."""
    words = block[:SUM.start] + bytes(4) + block[SUM.stop:_length(block)]
    whole = sum(int.from_bytes(words[at:at + 4], "little") for at in range(0, len(words), 4))
    return ((whole & 0xFFFFFFFF) + (whole >> 32) & 0xFFFFFFFF).to_bytes(4, "little")


def _agree(before):
    """Change what keeps mdadm from starting the array with all of these slices, even by force, in md's notes on them, which are before. Whether anything was written.

    It takes none with different points up to which md had laid the data out again: those that show a later one get the earliest (_go_together). It takes all that
    are at most one write behind the newest, but of the others only as many as the start needs. One that missed md's last note could stay out, although it has all
    the data (_missed). And mdadm 4.4 loses count of those others (force_array in Assemble.c). Then it marks an array that has all its members as clean, and md does
    not compute the parity again. So the others get a number that is one behind the newest. Without force the array still does not start, for the newest ones show
    that they were left without them. Only where the newest ones show them in service could it start (_late), and the user has agreed to those."""
    points = {path: point for path, block in before.items() if (point := _point(block)) is not None}
    nearest, written = max(map(_number, before.values())) - 1, False
    for path, notes in before.items():
        block = bytearray(notes[:SUPERBLOCK])
        if path in points:
            block[POINT] = min(points.values()).to_bytes(8, "little")
        if _number(notes) < nearest:
            block[NUMBER] = nearest.to_bytes(8, "little")
        if block == notes[:SUPERBLOCK]:
            continue
        if notes[SUM] != _sum(notes):
            raise TranscendSysError(f"md's superblock on {path} has a wrong checksum")
        block[SUM] = _sum(block)
        _write(path, bytes(block))
        written = True
    return written


def _parts(whole, size):
    """How many parts of this size the whole takes."""
    return -(-whole // size)


def _notes(path):
    """What md notes on a slice: its superblock, and the bitmap behind that when the array has one."""
    block = _superblock(path)
    if not block[FEATURES] & 1:
        return block
    begin = int.from_bytes(block[BITMAP], "little") * 512
    head = _read(path, begin + SUPERBLOCK)[begin:]
    if head[:4] != b"bitm":
        raise TranscendSysError(f"md's bitmap on {path} cannot be read")
    return _read(path, begin + SUPERBLOCK * _parts(HEAD + _parts(_places(head), 8), SUPERBLOCK))


def _judged(path, row):
    """md's notes on a slice that a start by force is to take, when it still has the header by which it was chosen, which is row. When drives drop out for a moment
    and come back, an outdated one can have got its name, and so can a disk that is none of the pool's. The header is read after the notes: so it shows that they
    were those of the same slice."""
    notes, now = _notes(path), header(path)
    if now is None or row | now != row:
        raise TranscendSysError(f"{path} is another partition now than when the command began: {OTHER_NAMES}")
    return notes


def _places(head):
    """For how many places the bitmap with this head has a bit."""
    return _parts(int.from_bytes(head[COVERED], "little") * 512, int.from_bytes(head[PER_BIT], "little"))


def noted(paths):
    """The numbers of the places where these slices of an array can differ from its others, by their bitmaps. The bits behind the last place mean nothing."""
    found = set()
    for block in map(_notes, paths):
        if len(block) > SUPERBLOCK:
            head = block[int.from_bytes(block[BITMAP], "little") * 512:]
            found.update(number for number in range(_places(head)) if head[HEAD + number // 8] >> number % 8 & 1)
    return sorted(found)


def _with_bits(paths, saved):
    """md's notes on those of these slices that are of the same array as the saved ones, with the bits added that are set there. After a start by force that was cut
    off, udev can have started the array from all its slices. md then gives all of them the bitmap of one, and that can be one that was cleared."""
    found, first = {}, int.from_bytes(saved[BITMAP], "little") * 512 + HEAD
    for path in paths:
        with suppress(TranscendSysError):  # md cannot read it either
            block = _notes(path)
            if block[ARRAY] == saved[ARRAY] and len(block) == len(saved) > SUPERBLOCK:
                bits = int.from_bytes(block[first:], "little") | int.from_bytes(saved[first:], "little")
                found[path] = block[:first] + bits.to_bytes(len(block) - first, "little")
    return found


def _seconds(block):
    """When md wrote last to this slice."""
    return int.from_bytes(block[TIME], "little") & SECONDS


def _number(block):
    """The number of md's last write to this slice."""
    return int.from_bytes(block[NUMBER], "little")


def _superblocks(paths):
    """md's superblocks on those of these slices that can be read. mdadm cannot use the others either."""
    found = {}
    for path in paths:
        with suppress(TranscendSysError):
            found[path] = _superblock(path)
    return found


def _entry(before):
    """What to save before a start: when it is, and md's notes on the slices that it takes, by the UUID of the slice."""
    return {"at": int(time.time()), "notes": {block[SLICE].hex(): zlib.compress(block).hex() for block in before.values()}}


def _notes_of(start):
    """md's notes that are saved of a start by force, by the UUID of the slice."""
    return {uuid: zlib.decompress(bytes.fromhex(text)) for uuid, text in start["notes"].items()}


def _own_superblocks(start, paths):
    """md's superblocks on those of these paths that still lead to a slice of this start by force. When a disk is unplugged, another one can get its name."""
    return {path: block for path, block in _superblocks(paths).items() if block[SLICE].hex() in start["notes"]}


def _array_of(start):
    """The UUID of the array that was started by force."""
    return next(iter(_notes_of(start).values()))[ARRAY]


def _last_number(saved):
    """The number of md's last write before the start by force of which these are the saved notes."""
    return max(map(_number, saved.values()))


def _left_by(start, saved, block):
    """Whether this can be what a start by force has left on its slice, of which saved has md's notes from before. mdadm raises the number and keeps the time,
    and what md writes then has a time after the start. Everything else is on another disk than then: a drive and an old copy of it have the same UUID."""
    old = saved[block[SLICE].hex()]
    return _number(block) >= _number(old) if block[TIME] == old[TIME] else _seconds(block) >= start["at"] and _number(block) >= _last_number(saved)


def _find(start, saved, there):
    """The notes that are saved of a start by force, by where their slices are now. there are the superblocks of all partitions. They are not for a disk that has
    taken the place of another since: written to the drive itself, what an old copy of it had would make its data look old. When two disks have the same
    slice, nothing is written to either, for it cannot be told which of them is the copy."""
    found = {}
    for path, now in there.items():
        old = saved.get(now[SLICE].hex())
        if old and old[ARRAY] == now[ARRAY]:
            twin = next((other for other in found if found[other] is old), None)
            if twin:
                raise DoubtfulDisksError(f"{twin} and {path} have the same slice of the pool, so one of them is on a copy. Detach the copy and run assemble again")
            found[path] = old
    return {path: old for path, old in found.items() if _left_by(start, saved, there[path])}


def _table(block):
    """The number that this member has for md, and the numbers of the members that its superblock shows in service."""
    ends = range(MEMBERS, _length(block), 2)
    members = {number for number, at in enumerate(ends) if int.from_bytes(block[at:at + 2], "little") < NO_SLOT}
    return int.from_bytes(block[PLACE], "little"), members


def _was_used(start, now):
    """Whether md can have let data through to the array since this start by force. now has the superblocks of those of its slices that are there. None when that
    cannot be told without the others. What the user has given up does not count, unless md has written to the array again since then.

    Before the first data md gives all members in service a new superblock, with the next number. One that does not take it is put out, and the others get
    another one. So data needs enough members with a new superblock, and one that was put out can have got it before. That tells nothing when a member was
    exchanged for an old copy since. But then the pool was used for some time, and that is certain when enough members have got more than one new superblock,
    or one that md wrote too late for this start."""
    if now and max(map(_number, now.values())) <= start.get("given_up", -1):
        return False
    saved, there = _notes_of(start), {block[SLICE].hex(): block for block in now.values()}
    last, one = _last_number(saved), next(iter(saved.values()))
    needed = members_needed(f"raid{int.from_bytes(one[LEVEL], 'little')}", int.from_bytes(one[WIDTH], "little"))
    late = {uuid for uuid, block in there.items() if block[TIME] == saved[uuid][TIME] and _number(block) <= last}
    slices = {_table(block)[0]: uuid for uuid, block in saved.items()}
    shown = {uuid: {slices[number] for number in _table(there[uuid])[1] & slices.keys()} for uuid in there.keys() - late}
    if any(_number(there[uuid]) > last + 1 and len(members) >= needed or _seconds(there[uuid]) > start["at"] + LONGEST for uuid, members in shown.items()):
        return True
    in_service = set().union(*shown.values())
    if there and (not shown or len(saved) - len(late) < needed or in_service & late):
        return False
    return True if in_service <= there.keys() and len(shown) >= needed else None


def _put_back(start, before, others=()):
    """Stop the array that was started by force, and write md's notes on its slices as they were, unless the array was used since and the user has not given
    that up. before has the notes of those that are there. A slice is known by its UUID, so nothing is written to another disk that has the node by now. The
    array's slices among the others get the bits of its bitmap."""
    run_cmd(SETTLE_UDEV, check=False)  # mdadm has written to the slices, so udev looks at them again and can put them into an array
    saved = next(iter(before.values()))
    rest = list(_with_bits(others, saved))
    kept = stop_unused_arrays([*before, *rest])
    if kept:
        raise TranscendSysError(f"{' and '.join(kept)} could not be stopped")
    now = {path: _notes(path) for path in before}
    changed = [path for path, block in before.items() if any(now[path][part] != block[part] for part in (MAGIC, ARRAY, SLICE))]
    if not changed and _was_used(start, now) is not False:
        changed = [path for path, block in before.items() if now[path][TIME] != block[TIME]]
    if changed:
        raise TranscendSysError(f"{' and '.join(changed)} changed in the meantime")
    for path, block in (before | _with_bits(rest, saved)).items():
        if _notes(path) != block:
            _write(path, block)


def _name_for(state, zone, path):
    """The zone's name, or the name that udev gives an array whose own name is taken. An old array of the zone has it when
    a drive that was lost earlier came up first. assemble then finds the zone's array through its members and settles the
    names. It does not do that beside any other array, so there nothing is started."""
    import transcend_rebuild_alias as rebuild_alias  # it imports transcend_assemble, which imports this module
    taken = sorted(device for device in rebuild_alias.name_holders(path) if os.path.exists(device))
    if taken and rebuild_alias.lookup(state, zone) is None:
        raise TranscendSysError(f"{' and '.join(taken)} has its name and is no old array of this zone. Stop that array, then "
                                "run assemble again")
    return f"{path}_0" if taken else path


def _force(name, uuid, members, backup, *options):
    """Start the array from these slices and return its node. It is found through them: udev can be slow to make its name. backup is the file that mdadm needs
    when md had only begun to lay the data out again. mdadm can leave a process behind then, which holds its output open."""
    options, log = ([*options, f"--backup-file={backup}"], os.path.splitext(backup)[0] + ".log") if backup else (options, None)
    reply = run_cmd(["mdadm", "--assemble", "--force", "--run", *options, f"--uuid={uuid}", name, *members], check=False, log_path=log)
    if reply.returncode:
        raise TranscendSysError(reply.stderr.strip() or "mdadm does not start it")
    return _created_array(_member_names(members), _md_uuid_hex(uuid))


def filled(path):
    """Whether this slice has the data of an array: False when it has never had any, or when md is still filling it. None when it cannot be read."""
    block = _superblocks([path]).get(path)
    if block is None:
        return None
    number, members = _table(block)
    return block[MAGIC] == MD_MAGIC and number in members and not block[FEATURES] & FILLING


def superseded(state, zone):
    """The drives of the zone that an unfinished replace or add has for one place, without those that can have the newest data of this place. Until md has filled
    the slice of a new disk, that has nothing, and afterwards those that had the place before get nothing any more. A disk that is away can be either. Then the
    pool's file tells more: a drive without which the pool ran has less than one of which that is not known."""
    known = service.on_record(state, zone)
    place = {member["drive_id"]: filled(os.path.realpath(member["part_path"])) for member in replacing.rivals(state, zone)}
    possible = [did for did, there in place.items() if there is not False]
    possible = [did for did in possible if did not in known] or possible
    last = next((number for number, did in enumerate(possible, start=1) if place[did]), len(possible))
    return place.keys() - set(possible[:last])


def _outdone(state, zone, blocks):
    """The slices that a drive had for a place before an unfinished replace or add gave it to another one, when that one has the data, and md wrote last to it.
    blocks are the superblocks of the array's slices. The earlier one has nothing that is needed. But the later one can have been away, and the zone have gone
    on with the earlier one."""
    old, last, parts = set(), None, [os.path.realpath(member["part_path"]) for member in replacing.rivals(state, zone)]
    for part in (part for part in parts if part in blocks):
        written = _seconds(blocks[part]), _number(blocks[part])
        if last and written <= last:
            old.add(part)
        elif filled(part):
            last = written
    return old


def _outgrown(headers, blocks):
    """The slices that left the array before md widened it, or while it did so. Their data is in another order than that of the last header, at least in part, and lacks
    what was written since. Those that left in the middle show the same order as long as the widening has not ended: then only the last ones are used
    (_go_together). Not among them is a slice to which md wrote after the last header: it can have been in use without the others."""
    written = {part: (headers[part]["events"], _seconds(block)) for part, block in blocks.items()}
    last = max(written, key=written.get, default=None)
    return {part for part, (number, moment) in written.items() if _order(headers[part]) != _order(headers[last]) and number < written[last][0]
            and moment <= written[last][1]}


def start(zone, path, uuid, parts, policy, backup=None):
    """Start the zone's array from the slices in parts, which carry its name and UUID, when their headers say that it was
    being written to while it lacked a member, or that it had failed. True when it runs under the zone's name. backup is the
    backup file of a widening that has not ended."""
    headers = {part: row for part, row in ((part, header(part)) for part in parts if part not in policy.aside) if row and row["uuid"] == uuid}
    found = survivors(headers) if headers else None
    if found is None:
        return _start_again(zone, path, uuid, headers, parts, policy, backup)
    (members, in_service, whole), idx = found, zone["zone_idx"]
    drives = {os.path.realpath(m["part_path"]): m["drive_id"] for m in replacing.with_joining(policy.state, zone)["members"]}
    away = sorted({did for part, did in drives.items() if part not in members} - superseded(policy.state, zone))
    lacked = " and ".join(away) or "the member that md was rebuilding"
    row = headers[members[0]]
    # Those that are missing may have gone on by themselves, when they are enough for the array.
    apart = whole and row["width"] - len(members) >= members_needed(row["level"], row["width"])
    loss = f"If the pool was used with {lacked} after {_last_time([headers[part] for part in members])}, what was written since is lost" if apart else ""
    what = _advice(lacked, whole, loss)
    if in_service and not policy.agreed(idx, what):
        policy.waiting.setdefault(what, []).append(idx)
        return False
    if apart:
        policy.told.add(idx)
    runs = _run(zone, path, uuid, {part: headers[part] for part in members}, parts, policy, policy.failed, backup)
    if runs is not None:
        policy.started.setdefault((lacked, loss), []).append(idx)
    return bool(runs)


def _choice(policy, zone, uuid, headers, drives):
    """From which slices to start an array that has too few members, as last_in_service says it. None when it cannot be judged.

    A slice that missed md's last note has as much as those that have the note. When the start is certain with all of them, and their disks have the right
    serial numbers, all are taken. The zone lacks none of them afterwards, and nobody has to be asked. Otherwise it is only as many as the start needs, for an
    old copy of a drive can look like one of them."""
    for every in (True, False):
        found = last_in_service(headers, policy.state.get("restarted", {}).get(_md_uuid_hex(uuid), 0), every)
        if not found:
            return None
        members, left, certain = found
        # What md notes can look certain although it is not (transcend_service_record).
        certain = certain and not service.on_record(policy.state, zone).keys() & {drives.get(part) for part in members}
        if not _go_together(headers, members, certain):
            members, left = [], []
        if members and certain and not _doubtful(left, drives, policy.serials):
            break
    return members, left, certain


def _start_again(zone, path, uuid, headers, parts, policy, backup):
    """Start an array that has too few members, unless something speaks against it. True when it runs under the zone's name."""
    blocks, idx = _superblocks(headers), zone["zone_idx"]
    old = _outdone(policy.state, zone, blocks) | _outgrown(headers, blocks)
    headers = _with_tables(headers, {part: block for part, block in blocks.items() if part not in old})
    drives = {os.path.realpath(m["part_path"]): m["drive_id"] for m in replacing.with_joining(policy.state, zone)["members"]}
    found = headers and _choice(policy, zone, uuid, headers, drives)
    if not found:
        return False
    (members, left, certain), passed = found, superseded(policy.state, zone)
    away = sorted({did for part, did in drives.items() if part not in members} - passed)
    since = minute(min(_seconds(policy.oldest(blocks[part])) for part in left)) if left else ""
    absent = " and ".join(sorted({did for part, did in drives.items() if part not in headers.keys() | old | policy.aside} - passed))
    trouble, choice = _in_the_way((members, left, certain), since, absent, drives, policy.serials)
    if trouble and not (choice and policy.agreed(idx, trouble)):
        policy.halted.setdefault(trouble, []).append(idx)
        return False
    if not certain:
        policy.told.add(idx)
    # The parity of what was being written then can be wrong. With all members in service md computes it again.
    whole = len(members) == headers[members[0]]["width"] and not any(headers[part]["rebuilding"] for part in members)
    runs = _run(zone, path, uuid, {part: headers[part] for part in members}, parts, policy, policy.halted, backup, *(["--update=resync"] if whole else []))
    if runs is not None:
        policy.revived.setdefault((" and ".join(away), "" if certain else f"What was written after {since} can be lost"), []).append(idx)
    return bool(runs)


def minute(moment):
    """A time to the minute, so that it is the same for all zones."""
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(moment))


def _last_time(rows):
    """When md wrote last to the slice of these to which it wrote first."""
    try:
        return minute(min(time.mktime(time.strptime(row["time"], "%a %b %d %H:%M:%S %Y")) for row in rows))
    except ValueError:
        return rows[0]["time"]


def _in_the_way(found, since, absent, drives, serials):
    """Why an array that has too few members is not started from the slices that were found, and whether the user can have it started all the same. No reason
    when nothing speaks against it. since is when md wrote last to those that it had put out, and absent are the drives that are missing."""
    members, out, certain = found
    if not members and certain:
        return CONTRADICTORY, False
    if not members:
        return "What is attached does not have all the data" + (f": attach {absent} as well, and run assemble again" if absent else ""), False
    if not certain:
        way = (f"Newer data can be on {absent}. Attach what is missing and run assemble again. {OPTION}" if absent else
               "It cannot be told whether this is the newest data. If all drives are attached, run assemble with --without-missing")
        old = sorted(drives.get(part, part) for part in out)
        return (f"{way}: it takes {' and '.join(old)} as {'it was' if len(old) == 1 else 'they were'} at {since}. What was written after that can be lost then, and "
                "older files can be damaged"), True
    doubtful = " and ".join(_doubtful(out, drives, serials))
    return doubtful and (f"This needs the slices of {doubtful}, but the serial number does not confirm the drive: the disk shows another one or none, or a "
                         "second disk shows the same. If it can be an older copy, attach the drive itself and run assemble again. If not, run assemble with "
                         "--without-missing"), True


def _doubtful(parts, drives, serials):
    """The drives, or else the nodes, of those slices whose disk does not show the serial number that the pool has on record for the drive. An old copy
    of a drive that md had put out looks like the drive itself."""
    import transcend_rebind as rebind  # it imports transcend_last_write, which imports this module
    rows = rebind._partition_inventory()
    return sorted({drives.get(part, part) for part in parts if not rebind.shows_serial(rows, part, serials.get(drives.get(part)))})


def _run(zone, path, uuid, members, parts, policy, trouble, *options):
    """Start the array from these members, each with the header by which it was chosen, with these options for _force. True when it runs under the zone's name,
    False under another one, and None when it does not run: trouble says why."""
    idx = zone["zone_idx"]
    try:
        stop_leftovers(list(parts))  # udev leaves such slices in an inactive array
        name = _name_for(policy.state, zone, path)
        policy.mark(idx)  # before the start: after it the array counts as clean, and nothing would tell any more
        before = {part: _judged(part, row) for part, row in members.items()}
        policy.keep(zone, before, parts)
        if _agree(before):
            run_cmd(SETTLE_UDEV, check=False)  # udev looks at slices that were written to, and can put them into an array
            stop_leftovers(list(parts))
        for part, notes in before.items():
            _look(part, notes)  # mdadm takes what has the name now
        node = _force(name, uuid, members, *options)
        if name == path:
            bind_md_name(path, node)
    except TranscendSysError as error:
        trouble.setdefault(str(error), []).append(idx)
        return None
    if name != path:
        policy.renamed.add(idx)
    return name == path
