"""An attempt to start the pool that fails leaves md's superblocks and bitmaps as they were.

On Debian 13 (2026-12-25) a drive had dropped out of a pool, and minutes later a second one. `assemble --without-missing` started the zones by force with the
first one and without the second. The pool did not mount, because the first drive lacked too much. Then the second one was attached again. It had all the
data, but the pool did not start: for md the first drive was current now, and the second one out of date.

The same is left when the attempt is killed or the power fails. So the superblocks are saved, and the next start puts them back. It must not do that once the
array was used. In a simulation one of its drives was away when that was noticed. Its superblock stayed on file, and was put back after a later start that was
cut off. The drive had the newest data, and looked out of date. In others a slice that was away decided what the array had been through: judged without it, a
start that was cut off counted as done, and assemble asked for the good drives to be detached.

With the superblocks alone, parity stayed wrong. The power had failed while a pool was written to, and one drive came up late. A start by force without it was
undone. Then the array started with all members, but md computed no parity again in the places that had been written to: a start by force clears the bitmap, where
md had noted them. 3072 sectors of one array did not agree.

A mirror needs no force to start from one member, but md clears its bitmap too. In the kernel (6.12, raid1_run and bitmap_load) such a mirror counts as equal
everywhere, and what was noted is dropped within seconds, or when it is stopped, although nothing was written to it."""
from contextlib import nullcontext
from itertools import product
import json
import os
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
import zlib

import transcend_assemble as assemble
import transcend_dirty_start as dirty
import transcend_ops as ops
import transcend_rebind as rebind
import transcend_sys as storage
from test_dirty_start import policy_of
from transcend_sys import DoubtfulDisksError, TranscendSysError


def block(member, *, array=9, first=None, written=100, events=7, magic=b"\xfc\x4e\x2b\xa9", out=(), width=2, noted=b"", level=5, equal=False):
    """A superblock of md's metadata 1.2: only what the program looks at. A raid5 needs one member less than its width. In the table of the members, those in
    out have no slot. noted is the bitmap behind it. first is the array whose number the slice's UUID has, if that is another one. equal: the array was not being
    written to."""
    page = bytearray(4096)
    page[0:4], page[16:32], page[160:164], page[168:184] = magic, bytes([array]) * 16, member.to_bytes(4, "little"), bytes([member]) * 15 + bytes([first or array])
    page[72:76], page[92:96], page[220:224] = level.to_bytes(4, "little"), width.to_bytes(4, "little"), (8).to_bytes(4, "little")
    page[192:200], page[200:208], page[208:216] = written.to_bytes(8, "little"), events.to_bytes(8, "little"), bytes([255 * equal] * 8)
    page[256:272] = b"".join((0xFFFE if number in out else number).to_bytes(2, "little") for number in range(8))
    page[8], page[96:100] = bool(noted), (8 if noted else 0).to_bytes(4, "little")
    return bytes(page) + noted


def summed(notes):
    """These notes with the checksum that md gives them: over the 32-bit words up to the end of the members' table."""
    page = bytearray(notes)
    page[216:220] = bytes(4)
    whole = sum(struct.unpack("<68I", page[:272]))
    page[216:220] = ((whole & 0xFFFFFFFF) + (whole >> 32) & 0xFFFFFFFF).to_bytes(4, "little")
    return bytes(page)


def reshaped(notes, point):
    """These notes in the middle of a widening. The point is where md had got to."""
    return summed(notes[:8] + bytes([notes[8] | 4]) + notes[9:104] + point.to_bytes(8, "little") + notes[112:])


def taken_by_mdadm(numbers, needed, places):
    """Which slots of an array `mdadm --assemble --force` fills (mdadm 4.4, Assemble.c), and which ones it ticks off. It fills those whose slice is at most one write
    behind the newest. And while those ticked off are too few, the newest one of the others, with all that have the same number. But it ticks off each of these at
    its place in the command, not at its slot. When not all are ticked off at the end, the array counts as degraded, and is marked as clean."""
    taken = {slot for slot, number in enumerate(numbers) if number >= max(numbers) - 1}
    ticked = set(taken)
    for number in sorted({*numbers}, reverse=True):
        if len(ticked) < needed:
            more = {slot for slot, other in enumerate(numbers) if other == number} - taken
            taken, ticked = taken | more, ticked | {places[slot] for slot in more}
    return taken, ticked


def bitmap(*places, covered=2 * 1024 * 1024, blocks=1, events=1):
    """A bitmap with these bits set. Each stands for 64 MiB. mdadm sets all those that stand for nothing, behind the last one."""
    page = bytearray(blocks * 4096)
    used = -(-covered // (64 * 2048))
    page[256 + -(-used // 8):] = b"\xff" * (len(page) - 256 - -(-used // 8))
    page[0:4], page[24:32], page[40:48], page[52:56] = b"bitm", events.to_bytes(8, "little"), covered.to_bytes(8, "little"), (64 * 1024 * 1024).to_bytes(4, "little")
    for place in places:
        page[256 + place // 8] |= 1 << place % 8
    return bytes(page)


def saved(*blocks, at=150, zone=3, without=(), away=()):
    """What is saved of a start of this zone by force that took these slices. It did without some drives, and some of these were away."""
    return {"at": at, "zone": zone, "without": [*without], "away": [*away], "notes": {notes[168:184].hex(): zlib.compress(notes).hex() for notes in blocks}}


def alike(first, second, msg=None):
    """What assertEqual does with the blocks here. Its own way looks for the difference line by line, and needs minutes for that."""
    if first != second:
        raise AssertionError(msg or f"{str(first)[:300]} is not {str(second)[:300]}")


class SliceCase(unittest.TestCase):
    """Files in place of slices. Two of them had members of an array, which a start by force has changed: d0 has got the number of d1."""

    def setUp(self):
        for kind in (dict, list, tuple):
            self.addTypeEqualityFunc(kind, alike)
        self.directory = self.enterContext(TemporaryDirectory())
        self.enterContext(mock.patch.object(dirty, "DIRECT", 0))  # not every file system takes direct reads
        self.stopped, self.in_use, self.naps = [], [], []
        self.enterContext(mock.patch.object(dirty.time, "sleep", side_effect=self.naps.append))
        self.enterContext(mock.patch.object(dirty, "stop_unused_arrays", side_effect=lambda parts: self.stopped.append(parts) or self.in_use))
        self.enterContext(mock.patch.object(dirty, "run_cmd", side_effect=lambda argv, check: self.stopped.append(argv[0])))
        self.slices = [self.slice(f"d{n}", block(n, events=events)) for n, events in enumerate((7, 9))]
        self.at_first = self.contents()
        self.before = {path: dirty._superblock(path) for path in self.slices}
        self.first = saved(*self.before.values())
        self.put(0, block(0, events=9))

    def slice(self, name, superblock):
        path = Path(self.directory, name)
        path.write_bytes(b"\x11" * 4096 + superblock + b"\x22" * 4096)
        return str(path)

    def put(self, number, superblock):
        data = Path(self.slices[number]).read_bytes()
        Path(self.slices[number]).write_bytes(data[:4096] + superblock + data[4096 + len(superblock):])

    def contents(self):
        return [Path(path).read_bytes() for path in self.slices]


class PutBackTests(SliceCase):
    def test_the_superblock_is_what_is_on_the_disk_at_4_kib(self):
        self.assertEqual(self.before[self.slices[1]], block(1, events=9))
        with mock.patch.object(dirty, "DIRECT", 1 << 40), mock.patch.object(os, "open", side_effect=OSError(5, "Input/output error")) as opened, \
                self.assertRaisesRegex(TranscendSysError, "^md's superblock on /dev/sdx1 cannot be read: Input/output error$"):
            dirty._superblock("/dev/sdx1")
        self.assertEqual(opened.call_args.args, ("/dev/sdx1", os.O_RDONLY | 1 << 40), "not from a cache")
        short = Path(self.directory, "short")
        short.write_bytes(b"x" * 5000)
        with self.assertRaisesRegex(TranscendSysError, f"^md's superblock on {short} cannot be read$"):
            dirty._superblock(str(short))

    def test_the_table_of_the_members_is_as_long_as_the_superblock_says(self):
        """Behind it are zeros, which look like slot 0."""
        self.assertEqual(dirty._table(block(3, out={1})), (3, {0, 2, 3, 4, 5, 6, 7}))
        long = bytearray(block(3))
        long[220:224] = b"\xff" * 4
        self.assertEqual(len(dirty._table(bytes(long))[1]), (4096 - 256) // 2)

    def test_what_a_start_by_force_has_changed_is_put_back(self):
        real, opened = os.open, []
        with mock.patch.object(os, "open", side_effect=lambda path, flags: opened.append((path, flags)) or real(path, flags)), \
                mock.patch.object(os, "fsync", wraps=os.fsync) as synced:
            dirty._put_back(self.first, self.before)
        self.assertEqual((self.contents(), self.stopped), (self.at_first, ["udevadm", self.slices]), "first udev, which looks at what mdadm has written to")
        self.assertEqual([row for row in opened if row[1] != os.O_RDONLY], [(self.slices[0], os.O_RDWR | os.O_EXCL)], "only where something changed, and nobody uses it")
        self.assertEqual(synced.call_count, 1)

    def test_a_disk_that_does_not_keep_what_is_written_is_told(self):
        with mock.patch.object(os, "pwrite", return_value=4096), self.assertRaisesRegex(TranscendSysError, f"^{self.slices[0]} has not kept what was written to it$"):
            dirty._put_back(self.first, self.before)
        with mock.patch.object(os, "pwrite", side_effect=OSError(5, "Input/output error")), \
                self.assertRaisesRegex(TranscendSysError, f"^md's superblock on {self.slices[0]} cannot be written: Input/output error$"):
            dirty._put_back(self.first, self.before)

    def test_nothing_is_written_when_a_slice_is_not_the_same_any_more(self):
        """md writes the time whenever it writes. Another disk can have the node by now."""
        for case, changed in {"md went on without the other one": block(1, written=101, events=10, out={0}), "another array": block(1, array=8, first=9, events=9),
                              "another slice": block(5, events=9), "no superblock": block(1, magic=bytes(4), events=9)}.items():
            self.put(1, changed)
            seen = self.contents()
            with self.subTest(case=case), self.assertRaisesRegex(TranscendSysError, f"^{self.slices[1]} changed in the meantime$"):
                dirty._put_back(self.first, self.before)
            self.assertEqual(self.contents(), seen)

    def test_nor_when_it_has_changed_right_before_the_write(self):
        """It is looked at once more when it is open: from then on no other disk can get its name."""
        real = os.open
        for case, other in {"another array": block(0, array=8, first=9, events=9), "another slice": block(5, events=9), "no superblock": block(0, magic=bytes(4), events=9)}.items():
            def exchanged(path, flags):
                if flags != os.O_RDONLY:
                    self.put(0, other)
                return real(path, flags)
            self.put(0, block(0, events=9))
            with self.subTest(case=case), mock.patch.object(os, "open", side_effect=exchanged), \
                    self.assertRaisesRegex(TranscendSysError, f"^{self.slices[0]} is another partition now than when the command began: disks were unplugged"):
                dirty._put_back(self.first, self.before)
            self.assertEqual(dirty._superblock(self.slices[0]), other, case)

    def test_nothing_is_written_once_md_has_let_data_through(self):
        """It does that when all members in service have new superblocks."""
        self.put(0, block(0, written=101, events=10))
        self.put(1, block(1, written=101, events=10))
        seen = self.contents()
        with self.assertRaisesRegex(TranscendSysError, f"^{self.slices[0]} and {self.slices[1]} changed in the meantime$"):
            dirty._put_back(self.first, self.before)
        self.assertEqual(self.contents(), seen)

    def test_new_superblocks_on_a_part_of_the_members_are_put_back_too(self):
        self.put(1, block(1, written=101, events=10))
        dirty._put_back(self.first, self.before)
        self.assertEqual(self.contents(), self.at_first)

    def test_nothing_is_written_while_the_array_is_in_use(self):
        self.in_use, seen = ["/dev/md9", "/dev/md8"], self.contents()
        with self.assertRaisesRegex(TranscendSysError, "^/dev/md9 and /dev/md8 could not be stopped$"):
            dirty._put_back(self.first, self.before)
        self.assertEqual(self.contents(), seen)


class AgreeTests(SliceCase):
    """md goes on with a widening from one point, but only some slices got the last one."""

    def setUp(self):
        super().setUp()
        self.old = [reshaped(block(n, events=9 - n // 2, noted=bitmap(5)), 9000 - 1000 * n) for n in range(3)]
        self.slices = [self.slice(f"d{n}", notes) for n, notes in enumerate(self.old)]
        self.before, self.at_first = {path: dirty._notes(path) for path in self.slices}, self.contents()

    def agree(self):
        """Whether something was written, and which slices were opened for that."""
        real, opened = os.open, []
        with mock.patch.object(os, "open", side_effect=lambda path, flags: opened.append((path, flags)) or real(path, flags)):
            return dirty._agree(self.before), [row for row in opened if row[1] != os.O_RDONLY]

    def test_all_get_the_earliest_point_and_nothing_else_changes(self):
        self.assertEqual(self.agree(), (True, [(path, os.O_RDWR | os.O_EXCL) for path in self.slices[:2]]), "nobody uses them, and the third one has it")
        self.assertEqual(self.contents(), [b"\x11" * 4096 + reshaped(notes, 7000) + b"\x22" * 4096 for notes in self.old])

    def test_nothing_is_written_when_they_agree(self):
        for notes in ([reshaped(notes, 7000) for notes in self.old], [block(n, noted=bitmap(5)) for n in range(3)]):
            self.before = dict(zip(self.slices, notes))
            self.assertEqual(self.agree(), (False, []))

    def test_one_on_which_the_widening_has_ended_keeps_that(self):
        self.before[self.slices[0]] = block(0, events=9)
        self.assertEqual(self.agree(), (True, [(self.slices[1], os.O_RDWR | os.O_EXCL)]))
        self.before = {self.slices[1]: self.old[1], self.slices[0]: block(0, events=9)}
        self.assertEqual(self.agree(), (False, []))

    def test_an_array_that_was_getting_narrower_is_left_to_mdadm(self):
        """The earliest point is the highest one then. This program makes no array narrower."""
        self.before = {path: notes[:8] + bytes([notes[8] | 32]) + notes[9:] for path, notes in self.before.items()}
        self.assertEqual(self.agree(), (False, []))

    def test_a_checksum_that_is_not_right_is_no_place_to_write(self):
        """Then this is not what the program takes it for."""
        self.before[self.slices[0]] = self.old[0][:300] + b"\x01" + self.old[0][301:]
        self.assertTrue(self.agree()[0], "behind the table of the members")
        self.put(0, self.old[0])
        self.before[self.slices[0]] = self.old[0][:270] + b"\x01" + self.old[0][271:]
        with self.assertRaisesRegex(TranscendSysError, f"^md's superblock on {self.slices[0]} has a wrong checksum$"):
            self.agree()
        self.assertEqual(self.contents()[0], self.at_first[0])

    def of(self, *numbers, **fields):
        """The array has such slices now, with these numbers of md's last write."""
        self.old = [summed(block(n, events=number, noted=bitmap(5), **fields)) for n, number in enumerate(numbers)]
        self.slices = [self.slice(f"of{n}", notes) for n, notes in enumerate(self.old)]
        self.before, self.at_first = {path: dirty._notes(path) for path in self.slices}, self.contents()

    def test_those_that_are_far_behind_get_a_number_that_mdadm_takes(self):
        """d2 and d3 went in one moment, and md's last note with both reached only d2. With that one the others are enough, so mdadm would leave d3 out. In the
        second case the power failed right after the next note, and d2 is only one behind."""
        for numbers, then in (((24, 24, 20, 19), (24, 24, 23, 23)), ((12, 10, 11), (12, 11, 11)), ((9, 8, 1), (9, 8, 8))):
            self.of(*numbers)
            with self.subTest(numbers=numbers):
                changed = [(path, os.O_RDWR | os.O_EXCL) for path, old, new in zip(self.slices, numbers, then) if old != new]
                self.assertEqual(self.agree(), (True, changed), "nobody uses them")
                self.assertEqual(self.contents(), [b"\x11" * 4096 + summed(notes[:200] + new.to_bytes(8, "little") + notes[208:]) + b"\x22" * 4096
                                                   for notes, new in zip(self.old, then)], "and nothing else changes")
                dirty._put_back(saved(*self.before.values()), self.before)
                self.assertEqual(self.contents(), self.at_first, "when the pool does not start")

    def test_a_disk_that_has_got_the_name_meanwhile_is_not_written_to(self):
        """A drive was unplugged when its slice had been chosen. On the disk that had its name then, this place was empty: that looks like a superblock with the
        number 0 and the right checksum. In a simulation it got the number, because the look before the write compared it with itself."""
        self.of(24, 24, 20)
        rows, empty, trouble = {path: {"events": number} for path, number in zip(self.slices, (24, 24, 20))}, bytes(4096), {}
        with mock.patch.multiple(dirty, _name_for=lambda *_: self.put(2, empty) or "/dev/md/tank_z3", stop_leftovers=mock.DEFAULT, _force=mock.DEFAULT, bind_md_name=mock.DEFAULT,
                                 header=lambda path: rows[path] if dirty._superblock(path) != empty else None) as done:
            runs = dirty._run({"zone_idx": 3, "members": []}, "/dev/md/tank_z3", "9", rows, self.slices, policy_of(), trouble, None)
        self.assertEqual(self.contents(), [*self.at_first[:2], b"\x11" * 4096 + empty + self.at_first[2][8192:]])
        self.assertIsNone(runs)
        self.assertRegex(next(iter(trouble)), f"^{self.slices[2]} is another partition now than when the command began: ")
        done["_force"].assert_not_called()

    def test_then_mdadm_takes_all_of_them(self):
        """In whatever order they are named, and it ticks them all off. Otherwise it leaves one out, or miscounts, or nothing had to be written."""
        written, notes = {}, {(n, number): summed(block(n, events=number)) for n in range(5) for number in range(7, 11)}
        self.enterContext(mock.patch.object(dirty, "_write", side_effect=lambda path, block: written.update({path: int.from_bytes(block[200:208], "little")})))
        for count, needed in ((3, 2), (4, 3), (4, 2), (5, 3)):
            every, orders = {*range(count)}, (range(count), range(count)[::-1], [*range(1, count), 0])
            for numbers in product(range(7, 11), repeat=count):
                written.clear()
                agreed = dirty._agree({n: notes[n, number] for n, number in enumerate(numbers)})
                then = [written.get(n, number) for n, number in enumerate(numbers)]
                needs = any(taken_by_mdadm(numbers, needed, places) != (every, every) for places in orders)
                self.assertEqual((agreed, bool(written)), (needs, needs), (needed, numbers))
                self.assertEqual([taken_by_mdadm(then, needed, places) for places in orders], [(every, every)] * 3, (needed, numbers, then))

    def test_a_sum_of_more_than_32_bits_counts_what_goes_beyond(self):
        full = reshaped(b"\xff" * 4096, 7000)
        self.assertEqual(dirty._sum(b"\xfc\x4e\x2b\xa9" + bytes(212) + b"\x99" * 4 + bytes(3876)), b"\xfc\x4e\x2b\xa9", "without itself")
        short = full[:220] + (8).to_bytes(4, "little") + full[224:]
        self.assertEqual(dirty._sum(short), reshaped(short, 7000)[216:220])
        odd = block(2)[:220] + (7).to_bytes(4, "little") + block(2)[224:]
        self.assertEqual(int.from_bytes(dirty._sum(odd), "little"), sum(struct.unpack("<67I", odd[:216] + bytes(4) + odd[220:268])[:67]) + 6 + sum(odd[270:270]))
        self.assertEqual(len(dirty._sum(full)), 4, "a length beyond the superblock ends with it")

    def test_when_the_pool_does_not_start_they_get_their_own_points_back(self):
        """Also when this was cut off in the middle. mdadm has not raised a number yet."""
        for cut in (False, True):
            with self.subTest(cut=cut):
                if cut:
                    with mock.patch.object(dirty, "_write", side_effect=[dirty._write(self.slices[1], reshaped(self.old[1], 7000)), KeyboardInterrupt]), self.assertRaises(KeyboardInterrupt):
                        self.agree()
                else:
                    self.agree()
                self.assertNotEqual(self.contents(), self.at_first)
                dirty._put_back(saved(*self.before.values()), self.before)
                self.assertEqual(self.contents(), self.at_first)


class BitmapTests(SliceCase):
    def test_it_is_put_back_with_the_superblock(self):
        path = self.slice("d2", block(2, noted=bitmap(0, 5)))
        before, at_first = {path: dirty._notes(path)}, Path(path).read_bytes()
        start = saved(before[path], block(3, events=9))
        Path(path).write_bytes(b"\x11" * 4096 + block(2, events=9, noted=bitmap()) + b"\x22" * 4096)
        dirty._put_back(start, before)
        self.assertEqual(Path(path).read_bytes(), at_first)
        Path(path).write_bytes(b"\x11" * 4096 + block(2, noted=bitmap()) + b"\x22" * 4096)
        dirty._put_back(start, before)
        self.assertEqual(Path(path).read_bytes(), at_first, "also when nothing else has changed")
        with mock.patch.object(os, "pwrite") as written:
            dirty._put_back(start, before)
        written.assert_not_called()

    def test_it_is_as_long_as_it_needs_to_be(self):
        """Behind its head, and in whole blocks. The first one has room for 30720 bits, and every other one for 32768."""
        path, each = Path(self.directory, "d2"), 64 * 2048
        for covered, blocks in ((1, 1), (30720 * each, 1), (30720 * each + 1, 2), (30721 * each, 2), (63488 * each, 2), (63489 * each, 3)):
            notes = block(2, noted=bitmap(0, 7, covered=covered, blocks=blocks))
            self.slice("d2", notes)
            with self.subTest(covered=covered):
                self.assertEqual(dirty._notes(str(path)), notes)

    def test_nothing_is_written_when_that_of_another_slice_cannot_be_read(self):
        path = self.slice("d2", block(2, noted=bitmap(5)))
        before = {**self.before, path: dirty._notes(path)}
        Path(path).write_bytes(Path(path).read_bytes().replace(b"bitm", b"bitn"))
        seen = self.contents()
        with self.assertRaisesRegex(TranscendSysError, f"^md's bitmap on {path} cannot be read$"):
            dirty._put_back(saved(*before.values()), before)
        self.assertEqual(self.contents(), seen)

    def test_it_is_where_the_superblock_says(self):
        notes = bytearray(block(2, noted=b"\x33" * 4096 + bitmap(3)))
        notes[96] = 16
        self.assertEqual(dirty._notes(self.slice("d2", bytes(notes))), notes)

    def test_an_array_can_be_without_one(self):
        self.assertEqual(dirty._notes(self.slices[1]), block(1, events=9))

    def test_one_that_cannot_be_read_is_told(self):
        path = self.slice("d2", block(2, noted=bitmap().replace(b"bitm", b"bitn")))
        with self.assertRaisesRegex(TranscendSysError, f"^md's bitmap on {path} cannot be read$"):
            dirty._notes(path)
        Path(path).write_bytes(Path(path).read_bytes()[:9000])
        with self.assertRaisesRegex(TranscendSysError, f"^md's bitmap on {path} cannot be read$"):
            dirty._notes(path)

    def test_the_places_that_are_noted(self):
        """On any of the slices. mdadm sets the bits behind the last place, and they stay set."""
        noted = {"d2": bitmap(0, 9, 15), "d3": bitmap(4, 9), "none": b"", "short": bitmap(2, 13, 14, covered=13 * 64 * 2048), "moved": b"\x33" * 4096 + bitmap(7)}
        paths = {name: self.slice(name, block(2, noted=bits)) for name, bits in noted.items()}
        with open(paths["moved"], "r+b") as moved:
            moved.seek(4096 + 96)
            moved.write(b"\x10")
        for names, places in ((("d2", "d3", "none"), [0, 4, 9, 15]), (("d3",), [4, 9]), (("short",), [2]), (("moved",), [7]), (("none",), []), ((), [])):
            with self.subTest(names=names):
                self.assertEqual(dirty.noted([paths[name] for name in names]), places)
        with self.assertRaisesRegex(TranscendSysError, "cannot be read"):
            dirty.noted([paths["d2"], str(Path(self.directory, "gone"))])

    def test_the_other_slices_of_the_array_get_the_bits(self):
        """Theirs stay, and so does the rest. A slice of another array is left alone, as is one that has a bitmap of another length or none."""
        saved, long = block(0, noted=bitmap(3, 9)), bitmap(1, covered=30721 * 64 * 2048, blocks=2)
        others = {"d2": block(2, written=300, noted=bitmap(4, 9, events=6)), "strange": block(3, array=8, noted=bitmap(1)), "long": block(4, noted=long), "none": block(5)}
        paths = {name: self.slice(name, notes) for name, notes in others.items()}
        self.assertEqual(dirty._with_bits([*paths.values(), str(Path(self.directory, "gone"))], saved), {paths["d2"]: block(2, written=300, noted=bitmap(3, 4, 9, events=6))})
        self.assertEqual(dirty._with_bits([paths["none"]], block(0)), {})
        saved, now, wanted = (bytearray(block(number, noted=between * 4096 + bitmap(*bits))) for number, between, bits in ((0, b"\x33", (3,)), (2, b"\x44", (5,)), (2, b"\x44", (3, 5))))
        saved[96] = now[96] = wanted[96] = 16
        path = self.slice("moved", bytes(now))
        self.assertEqual(dirty._with_bits([path], bytes(saved)), {path: wanted})


class AttemptTests(SliceCase):
    DAMAGED = "Blocks that were being written then may be damaged: run scrub, which finds them, also in older files"

    def policy(self):
        policy = policy_of()
        policy.forced, policy.revived, policy.started = [(self.first, self.before)], {("d1", ""): [0]}, {("d2", ""): [3]}
        return policy

    def notes(self, policy, after):
        self.assertEqual(policy.warnings(), [f"zone 3 was being written to when the power failed, and started without d2. {after}",
                                             f"zone 0 could not start, because too many of its drives had dropped out or are missing. It was started again without d1. {after}"])

    def test_an_attempt_that_succeeds_stays(self):
        policy, seen = self.policy(), self.contents()
        with policy.attempt():
            pass
        self.assertEqual((self.contents(), self.stopped), (seen, []))
        self.notes(policy, self.DAMAGED)

    def test_one_that_fails_is_undone_however_it_ends(self):
        for error in (TranscendSysError("no mount"), OSError("read-only"), KeyboardInterrupt()):
            self.put(0, block(0, events=9))
            policy = self.policy()
            with self.subTest(error=error), self.assertRaises(type(error)) as caught, policy.attempt():
                raise error
            self.assertIs(caught.exception, error)
            self.assertEqual(self.contents(), self.at_first)
            self.notes(policy, "This was undone, because the pool did not start")

    def test_what_cannot_be_undone_is_told_and_does_not_keep_the_rest(self):
        gone, policy = str(Path(self.directory, "gone")), self.policy()
        others = [{self.slices[1]: block(1, written=99)}, {gone: block(2)}]
        policy.forced += [(saved(*before.values()), before) for before in others]
        with self.assertRaises(TranscendSysError), policy.attempt():
            raise TranscendSysError("no mount")
        self.assertEqual(self.contents(), self.at_first)
        self.notes(policy, f"This could not be undone: md's superblock on {gone} cannot be read: No such file or directory; {self.slices[1]} changed in the meantime")

    def test_two_starts_of_one_array_are_undone_in_turn(self):
        policy = self.policy()
        second = dict(self.before, **{self.slices[0]: block(0, events=8)})
        policy.forced.append((saved(*second.values()), second))
        with self.assertRaises(TranscendSysError), policy.attempt():
            raise TranscendSysError("no mount")
        self.assertEqual(self.contents(), self.at_first)

    def test_a_slice_that_something_else_holds_is_told_too(self):
        policy, real = self.policy(), os.open
        busy = lambda path, flags: (_ for _ in ()).throw(OSError(16, "Device or resource busy", path)) if flags & os.O_EXCL else real(path, flags)
        with mock.patch.object(os, "open", side_effect=busy), self.assertRaises(TranscendSysError), policy.attempt():
            raise TranscendSysError("no mount")
        self.notes(policy, f"This could not be undone: md's superblock on {self.slices[0]} cannot be written: Device or resource busy")


class OtherNamesTests(SliceCase):
    """Which slices are outdated, and which the pool ran without, is known by their names. Drives can drop out for a moment and come back under each other's names before mdadm
    gets them. In a simulation mdadm got only the old half of a mirror then, and started the mirror from it."""

    def setUp(self):
        super().setUp()
        self.policy, self.gone = policy_of(), str(Path(self.directory, "gone"))
        self.policy.look_up([[*self.slices], [self.slices[1], self.gone]])

    def refused(self, path, *paths):
        with self.assertRaisesRegex(DoubtfulDisksError, f"^{path} is another partition now than when the command began: disks were unplugged meanwhile, and have got other names[.] "):
            self.policy.same(paths or [path])

    def test_a_slice_to_which_md_has_written_is_the_same(self):
        self.put(1, block(1, written=200, events=40, out=(0,)))
        self.policy.same(self.slices)

    def test_two_that_have_each_others_names(self):
        self.put(0, block(1, events=9))
        self.put(1, block(0, events=7))
        for path in self.slices:
            self.refused(path)
        self.refused(self.slices[0], *self.slices)

    def test_one_of_another_array_or_without_a_superblock(self):
        for other in (block(1, array=8, first=9, events=9), block(1, events=9, magic=b"none"), bytes(4096)):
            self.put(1, other)
            self.policy.same(self.slices[:1])
            self.refused(self.slices[1], *self.slices)

    def test_one_that_could_not_be_read_then(self):
        """Nobody has judged it. But when it cannot be read now, it is of no use to mdadm."""
        self.policy.same([self.gone])
        self.slice("gone", block(3))
        self.refused(self.gone)
        os.unlink(self.slices[0])
        self.policy.same(self.slices)

    def test_others_are_not_looked_at(self):
        """A command that was cut off can have a zone of its own, which no start judges."""
        self.policy.same([self.slice("another", block(4))])

    def test_a_link_counts_for_what_it_leads_to(self):
        link = Path(self.directory, "link")
        link.symlink_to(self.slices[0])
        self.policy.look_up([[str(link)]])
        self.put(0, block(5))
        self.refused(os.path.realpath(self.slices[0]))

    def exchange(self, *_):
        self.put(0, block(1, events=9))
        self.put(1, block(0, events=7))

    def given(self, meanwhile=None, start=True):
        """What mdadm gets for a zone of which the second slice is outdated. This happens meanwhile, when the program has just read which slices there are."""
        self.policy.old, given = {self.slices[1]}, []
        with mock.patch.multiple(assemble, _md_identity=lambda *_: "uuid", read_md_state=lambda _: {"present": bool(given), "real_dev": "/dev/md9"}, _under_another_name=lambda *_: None,
                                 stop_unfinished_arrays=meanwhile or mock.DEFAULT, run_cmd=lambda argv, **_: given.append(argv[5:]) if argv[0] == "mdadm" else None), \
                nullcontext() if meanwhile is None else self.assertRaisesRegex(DoubtfulDisksError, f"^{self.slices[0]} is another partition now "):
            assemble.assemble_owned_zone("tank", {"zone_idx": 0, "md_path": "/dev/md/tank_z0", "members": []}, self.slices, lambda *_, **__: {self.slices[0]}, False,
                                         start=self.policy if start else None)
        return given

    def test_mdadm_gets_none_that_was_not_judged(self):
        self.assertEqual(self.given(), [self.slices[:1]])
        self.policy.halves.clear()
        self.assertEqual((self.given(self.exchange), self.policy.halves), ([], []), "nor is it remembered as the one half of a mirror")

    def test_without_a_start_mdadm_gets_all_of_them_whatever_their_names(self):
        self.policy.judged = dict.fromkeys(self.slices, b"")
        self.assertEqual(self.given(start=False), [self.slices])

    def test_at_the_end_the_outdated_ones_are_looked_at(self):
        """When the names change right when mdadm is called, an array can have got one of them. All arrays are stopped then, as they are for every doubtful disk."""
        start = lambda boot: ops._boot_devices({"zones": [{"zone_idx": 0, "members": []}], "drives": []}, [self.slices], self.slices[1:], self.directory, False, self.policy, [])
        for boot, refused in ((lambda *_: None, False), (self.exchange, True)):
            with self.subTest(refused=refused), mock.patch.multiple(ops, _locate_rebuilt_alias=lambda *_: None, _zone_boot_device=boot, stop_arrays_with=mock.DEFAULT, require_left_out=mock.DEFAULT), \
                    self.assertRaisesRegex(DoubtfulDisksError, f"^{self.slices[1]} is another partition now ") if refused else nullcontext():
                start(boot)


class OneMemberTests(SliceCase):
    """The power failed while a mirror was being written to. One member is there, and md starts the mirror from it."""

    def setUp(self):
        super().setUp()
        self.part, self.policy = self.slice("half", b""), policy_of()

    def attempt(self, error=None, started=(), **how):
        """Whether the slice has the same notes again after this attempt to start the pool."""
        notes = block(0, level=1, noted=bitmap(3, 9), **how)
        self.slice("half", notes)
        with nullcontext() if error is None else self.assertRaises(type(error)), self.policy.attempt():
            self.policy.with_one(self.part)
            self.slice("half", block(0, level=1, noted=bitmap(), **{**how, **dict(started)}))
            if error:
                raise error
        return dirty._notes(self.part) == notes

    def test_when_the_pool_does_not_start_md_gets_its_notes_back(self):
        """The other member can come back, and md compares the two in these places."""
        for error in (TranscendSysError("no mount"), DoubtfulDisksError("zone 2 is older"), KeyboardInterrupt()):
            with self.subTest(error=error):
                self.assertTrue(self.attempt(error))
                self.assertEqual(self.stopped, ["udevadm", [self.part]], "md clears them once more when it stops the array")
            self.stopped.clear()
            self.policy.halves.clear()
        self.assertEqual(self.policy.warnings(), [])

    def test_when_it_starts_they_stay_cleared(self):
        """The other member gets a complete copy when it comes back."""
        self.assertEqual((self.attempt(), self.stopped, self.policy.forced), (False, [], []))

    def test_nothing_is_put_back_once_md_has_written_to_the_mirror(self):
        self.assertFalse(self.attempt(TranscendSysError("no mount"), {"written": 200, "events": 9, "out": (1,)}))

    def test_one_that_was_not_being_written_to_goes_on(self):
        self.assertEqual((self.attempt(TranscendSysError("no mount"), equal=True), self.stopped), (False, []))

    def test_a_slice_that_cannot_be_read_is_no_error_here(self):
        self.policy.with_one(str(Path(self.directory, "gone")))
        self.assertEqual(self.policy.halves, [])


class CompareAgainTests(unittest.TestCase):
    """The kernel is told in which places an array has to be made equal."""

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "md127" / "md").mkdir(parents=True)
        self.enterContext(mock.patch.object(storage, "MD_SYSFS", root))
        self.file, self.told, write = root / "md127" / "md" / "bitmap_set_bits", [], Path.write_text
        self.enterContext(mock.patch.object(Path, "write_text", autospec=True, side_effect=lambda path, text, **how: self.told.append((path, text)) or write(path, text, **how)))

    def test_places_in_a_row_are_told_as_one(self):
        self.assertEqual(storage.compare_again("/dev/md127", [0, 1, 2, 5, 7, 8]), [])
        self.assertEqual(self.told, [(self.file, "0-2 5-5 7-8")])

    def test_it_takes_a_page_of_text_at_a_time(self):
        places = [10 ** 12 + 2 * number for number in range(250)]
        storage.compare_again("/dev/md127", places)
        self.assertEqual([int(row.partition("-")[0]) for _, text in self.told for row in text.split()], places)
        self.assertLess(max(len(text) for _, text in self.told), 4096)

    def test_the_user_is_told_when_the_kernel_does_not_take_them(self):
        md = self.file.parents[2] / "md126" / "md"
        self.assertEqual(storage.compare_again("/dev/md126", [1]), [
            "the members of /dev/md126 can differ since the last power failure, and md could not be told where (No such file or directory). Have it make them equal "
            f"everywhere: echo repair > {md}/sync_action"])


class AssembleCase(SliceCase):
    """The assemble command with a state file. Every start by force of it takes both slices."""

    def setUp(self):
        super().setUp()
        self.file, self.steps = {"pool": "trtest", "zones": [], "drives": [], "mountpoint": "/m", "btrfs_uuid": "fs"}, []
        self.boot_error, self.mount_error, self.written = None, None, (0, 1)
        rows = [{"path": path, "partuuid": "u", "pkname": None} for path in self.slices]
        for where, name, does in ((ops, "pool_lock", lambda *_: nullcontext()), (ops, "run_cmd", None), (ops, "load_state", lambda *_: json.loads(json.dumps(self.file))),
                                  (ops, "save_state", self.save), (rebind, "_partition_inventory", lambda: rows), (ops.old_arrays, "free_names", lambda *_: []),
                                  (ops, "_boot_devices", self.boot), (ops, "_scan_and_mount_pool", self.mount), (ops, "cmd_status", lambda **_: {}), (ops, "_still_running", lambda *_: ""),
                                  (ops, "_note_use", None),
                                  (ops.half_removed, "mount", lambda mount, *_: mount()), (ops, "wake_array", self.wake),
                                  (dirty, "running_arrays_holding", lambda _parts: []), (dirty, "mounted_at", lambda _place: None), (dirty.time, "time", lambda: 150)):
            self.enterContext(mock.patch.object(where, name, side_effect=does))

    def save(self, _directory, _pool, state):
        self.file = json.loads(json.dumps(state))
        self.steps.append(("save", sum(len(start["notes"]) for start in state.get("forced", [])), state.get("restarted")))

    def boot(self, _state, _parts, _old, _directory, _loop, start, _warnings):
        self.assertEqual(self.contents(), self.at_first, "nothing is left of an earlier start")
        start.keep({"zone_idx": 1, "members": []}, self.before, self.slices)
        self.put(0, block(0, events=9))
        self.steps.append("mdadm")
        start.revived["d3", ""] = [1]
        if self.boot_error:
            raise self.boot_error
        return ["/dev/md9"], {}

    def mount(self, *_):
        if self.mount_error:
            raise self.mount_error
        return "fs"

    def assemble(self):
        self.steps.clear()
        try:
            return ops.cmd_assemble(pool="trtest", mountpoint="/m", state_dir=self.directory, loop_only=True)
        except TranscendSysError as error:
            return error

    def wake(self, device):
        """md gives the members of an array that takes data new superblocks."""
        self.steps.append(f"wake {device}")
        for number in self.written:
            self.put(number, block(number, written=200, events=10))


class AssembleTests(AssembleCase):
    def test_which_slice_has_each_name_is_noted_before_any_is_judged(self):
        """Also of those that are on an old copy of a drive. Then the names must still lead to the drives for which they were found: in a simulation a drive had got the name of another
        one by then, and what the pool's file says of that one was taken for its own."""
        steps, note = [], lambda what, gives=None: lambda *args, **_: steps.append(what) or gives
        with mock.patch.multiple(ops, _zone_candidates=lambda *_: [[*self.slices]], set_aside=note("set aside", set()), refuse_old_slices=note("judge", []), require_names=note("whose they are")), \
                mock.patch.object(rebind, "with_old_copies", lambda _state, _rows, parts: [[*parts[0], "/dev/copy"]]), \
                mock.patch.object(dirty.Start, "look_up", lambda _self, found: steps.append(found)):
            self.put(0, block(0, events=7))
            self.assemble()
        self.assertEqual(steps, [[[*self.slices, "/dev/copy"]], "whose they are", "set aside", "judge"])

    def test_it_ends_when_a_name_is_that_of_another_drive_by_then(self):
        drive = {"drive_id": "d0", "path": "/dev/sda", "partitions": [{"part_num": 1, "part_path": self.slices[0], "partuuid": "u"}]}
        row = {"path": self.slices[0], "partuuid": "u", "pkname": "/dev/sda", "partlabel": "trtest_d0_p1"}
        self.file["drives"] = [drive]

        def another(_state, _rows, parts):
            row["partlabel"] = "trtest_d1_p1"
            return parts
        with mock.patch.multiple(ops, _zone_candidates=lambda *_: [self.slices[:1]], refresh_device_paths=mock.DEFAULT, _look_alikes_at_a_start=lambda _: []), \
                mock.patch.object(ops.given_up, "keep_out", return_value=[]), mock.patch.object(rebind, "_partition_inventory", lambda: [dict(row)]), \
                mock.patch.object(rebind, "with_old_copies", another):
            self.assertRegex(str(self.assemble()), f"^{self.slices[0]} is another partition now than when the command began: ")
        self.assertEqual(self.steps, [])

    def test_assemble_undoes_it_when_the_pool_does_not_start(self):
        self.put(0, block(0, events=7))
        for errors in ({"boot_error": DoubtfulDisksError("zone 2 is older")}, {"mount_error": TranscendSysError("could not mount")}):
            with self.subTest(errors=errors), mock.patch.multiple(self, **errors):
                error = self.assemble()
                self.assertEqual((type(error), self.contents()), (type(next(iter(errors.values()))), self.at_first))
                self.assertEqual(self.steps, [("save", 2, None), "mdadm", ("save", 0, None)], "saved before mdadm changes them, until they are put back")
                self.assertRegex(str(error), "^zone 1 could not start, because too many of its drives had dropped out or are missing[.] It was started again without d3[.] "
                                 "This was undone, because the pool did not start; (zone 2 is older|could not mount)$")

    def test_when_the_pool_runs_md_writes_to_all_members(self):
        """Until then those that were taken by force have another time than the rest, and look out of date."""
        self.put(0, block(0, events=7))
        result = self.assemble()
        self.assertEqual([content[4096:8192] for content in self.contents()], [block(number, written=200, events=10) for number in (0, 1)])
        self.assertEqual(self.steps, [("save", 2, None), "mdadm", "wake /dev/md9", ("save", 0, {"09" * 16: 9})],
                         "the highest number from before the start by force, by the array's UUID")
        self.assertRegex(result["power_cut_warnings"][0], f"It was started again without d3[.] {AttemptTests.DAMAGED}$")

    def test_at_its_end_it_notes_which_drives_the_zones_run_without(self):
        """Whether a start by force stays is settled by then."""
        self.put(0, block(0, events=7))
        with mock.patch.object(ops, "_note_use") as note, mock.patch.object(self, "mount_error", TranscendSysError("could not mount")):
            self.assemble()
            note.assert_not_called()
            self.mount_error = None
            result = self.assemble()
        note.assert_called_once_with(result, "trtest", self.directory, True, used=False)

    def test_it_can_be_undone_until_md_has_done_that(self):
        """The command has ended, and then the power fails."""
        self.put(0, block(0, events=7))
        for self.written in ((), (1,)):
            self.assertIn("power_cut_warnings", self.assemble())
            self.assertEqual((self.steps[-1], self.naps), (("save", 2, None), 50 * [0.1]), "md has five seconds for it")
            self.naps.clear()
        self.written = (0, 1)
        self.assertIn("power_cut_warnings", self.assemble())
        self.assertEqual((self.steps[-1], self.naps), (("save", 0, {"09" * 16: 9}), []))

    def test_md_can_do_that_after_mdadm_has_ended(self):
        self.put(0, block(0, events=7))
        self.written = ()
        with mock.patch.object(dirty.time, "sleep", side_effect=lambda _: self.naps.append(1) or [self.put(n, block(n, written=200, events=10)) for n in (0, 1) if len(self.naps) == 3]):
            self.assertIn("power_cut_warnings", self.assemble())
        self.assertEqual((self.steps[-1], len(self.naps)), (("save", 0, {"09" * 16: 9}), 3))

    def test_the_next_start_looks_at_both_mount_points(self):
        self.file["mountpoint"] = "/old"
        with mock.patch.object(dirty.Start, "finish_earlier") as finish:
            self.put(0, block(0, events=7))
            self.assemble()
        finish.assert_called_once_with({"/m", "/old"})

    def test_what_a_killed_start_has_left_is_undone_by_the_next_one(self):
        """Also when the undo is what was interrupted."""
        self.put(0, block(0, events=7))
        self.boot_error = KeyboardInterrupt()
        with mock.patch.object(dirty, "_put_back", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.assemble()
        self.assertEqual((self.contents()[0][4096:8192], [len(start["notes"]) for start in self.file["forced"]]), (block(0, events=9), [2]))
        self.boot_error = TranscendSysError("newer data can be on d3")
        self.assertIsInstance(self.assemble(), TranscendSysError)
        self.assertEqual(self.steps, [("save", 0, None), ("save", 2, None), "mdadm", ("save", 0, None)])
        self.assertEqual((self.contents(), self.file["forced"]), (self.at_first, []))


class FinishCase(SliceCase):
    """What the next start does first. The superblocks are saved, and mdadm has changed that of d0."""

    def setUp(self):
        super().setUp()
        self.state = {"zones": [], "drives": [], "forced": [saved(block(0, events=7), block(1, events=9))]}
        self.rows, self.mounted, self.saves, self.asked = [{"path": path, "partuuid": "u"} for path in self.slices], {}, [], None
        self.enterContext(mock.patch.object(rebind, "_partition_inventory", side_effect=lambda: self.rows))
        self.enterContext(mock.patch.object(rebind, "own_slices", side_effect=lambda _state, rows: [row["path"] for row in rows]))
        self.enterContext(mock.patch.object(dirty, "running_arrays_holding", side_effect=lambda parts: ["/dev/md9"] if set(parts) & set(self.slices) else []))
        self.enterContext(mock.patch.object(dirty, "mounted_at", side_effect=self.mounted.get))

    def finish(self):
        """asked is what the attempt before has named, when the user has given --without-missing."""
        def save(parts):
            self.state.update(parts)
            self.saves.append(json.loads(json.dumps(parts)))
        policy = policy_of(self.asked is not None, self.state, save)
        policy.asked = self.asked or {}
        try:
            policy.finish_earlier({"/new", "/old"})
        finally:
            self.named = policy.named

    def left(self):
        """The members of which superblocks are still saved, and the numbers of the arrays that went on."""
        return sorted(int(uuid[:2], 16) for start in self.state["forced"] for uuid in start["notes"]), self.state.get("restarted")


class FinishEarlierTests(FinishCase):
    def test_it_is_undone(self):
        self.finish()
        self.assertEqual((self.contents(), self.left(), self.saves), (self.at_first, ([], None), [{"forced": []}]))
        self.assertEqual(self.stopped, ["udevadm", "udevadm", self.slices], "udev has looked at the slices before they are looked for")

    def test_without_one_nothing_is_looked_at(self):
        self.state["forced"] = []
        self.finish()
        del self.state["forced"]
        self.finish()
        self.assertEqual((self.stopped, self.saves), ([], []))

    def test_an_array_that_was_used_goes_on(self):
        for case, superblocks in {"with all members": (block(0, written=200, events=10), block(1, written=200, events=10)),
                                  "without d0": (block(0, events=9), block(1, written=200, events=11, out={0})),
                                  "without d1": (block(0, written=200, events=11, out={1}), block(1, events=9))}.items():
            self.setUp()
            for number, superblock in enumerate(superblocks):
                self.put(number, superblock)
            seen = self.contents()
            with self.subTest(case=case):
                self.finish()
                self.assertEqual((self.contents(), self.left(), self.saves), (seen, ([0, 1], {"09" * 16: 9}), []), "this attempt can fail too, so everything stays saved")
                policy_of(state=self.state).remember()
                self.assertEqual(self.left(), ([], {"09" * 16: 9}), "now the pool runs")

    def test_md_had_begun_to_write_when_the_power_failed(self):
        self.put(1, block(1, written=200, events=10))
        self.finish()
        self.assertEqual((self.contents(), self.left()), (self.at_first, ([], None)))

    def test_a_pool_that_is_mounted_goes_on(self):
        """md may not have written to the members yet. So the superblocks stay saved."""
        for place in ("/new", "/old"):
            self.setUp()
            self.mounted[place], seen = "/dev/md9", self.contents()
            with self.subTest(place=place):
                self.finish()
                self.assertEqual((self.contents(), self.left(), self.saves), (seen, ([0, 1], None), []))
        self.setUp()
        self.mounted.update({"/new": "/dev/sda1", "/old": None})
        self.finish()
        self.assertEqual((self.contents(), self.left()), (self.at_first, ([], None)), "something else is mounted there")

    def test_a_disk_that_fails_when_the_pool_has_started_is_no_error(self):
        policy, gone = policy_of(state=self.state), str(Path(self.directory, "gone"))
        policy.forced = [(saved(block(2, array=8)), {gone: block(2, array=8)}), (self.first, self.before)]
        self.put(0, block(0, written=200, events=10, out={1}))
        policy.remember()
        self.assertEqual(self.left(), ([], {"09" * 16: 9}))

    def test_another_disk_can_get_a_drive_s_name_meanwhile(self):
        """What is on that disk says nothing about the pool's array. The slices that are still there can tell that it was used, or else the next start looks again."""
        for case, there, left in (("d0 has the last number", block(0, written=200, events=10, out={1}), ([], {"09" * 16: 9})),
                                  ("d0 cannot tell it alone", block(0, written=200, events=10), ([0, 1], None))):
            for other in (block(1, array=7, written=500, events=99), block(5, array=9, written=500, events=99)):
                self.setUp()
                policy = policy_of(state=self.state)
                policy.forced = [(self.first, self.before)]
                self.put(0, there)
                self.put(1, other)
                with self.subTest(case=case, array=other[16]), mock.patch.object(dirty.time, "sleep"):
                    policy.remember()
                    self.assertEqual(self.left(), left)

    def test_a_slice_that_is_away_has_its_turn_later(self):
        first, second = self.rows
        self.rows = [second]
        self.finish()
        self.assertEqual((self.contents()[0][4096:8192], self.left(), self.saves), (block(0, events=9), ([0, 1], None), []))
        self.rows = [first, second]
        self.finish()
        self.assertEqual((self.contents(), self.left()), (self.at_first, ([], None)))

    def test_one_that_is_back_is_judged_with_the_others(self):
        """The power failed when only d0 had md's new superblock. At the next start d0 was away. By itself it looks as if the array had been used."""
        self.put(0, block(0, written=200, events=10))
        first, second = self.rows
        self.rows = [second]
        self.finish()
        self.rows = [first, second]
        self.finish()
        self.assertEqual((self.contents(), self.left()), (self.at_first, ([], None)))

    def test_what_only_a_slice_that_is_away_can_tell_stays_open(self):
        """d0 has md's new superblock. If d1 has it too, data can have gone through."""
        for number, (superblock, contents, left) in enumerate(((block(1, events=9), self.at_first, ([], None)),
                                                               (block(1, written=200, events=10), None, ([0, 1], {"09" * 16: 9})))):
            self.setUp()
            self.put(0, block(0, written=200, events=10))
            self.put(1, superblock)
            seen, rows = self.contents(), self.rows
            with self.subTest(number=number):
                self.rows = rows[:1]
                self.finish()
                self.assertEqual((self.contents(), self.left(), self.saves), (seen, ([0, 1], None), []))
                self.rows = rows
                self.finish()
                self.assertEqual(([row[4096:8192] for row in self.contents()], self.left()), ([row[4096:8192] for row in contents or seen], left))

    def test_an_array_that_has_too_few_members_took_no_data(self):
        """d1 failed at md's first write, and the array of three with it. d0 has got a second superblock, and a third one when the array was stopped."""
        for events in (11, 12):
            self.setUp()
            self.state["forced"] = [saved(block(0, events=7, width=3), block(1, events=9, width=3))]
            self.put(0, block(0, written=200, events=events, out={1}, width=3))
            self.put(1, block(1, events=9, width=3))
            with self.subTest(events=events):
                self.finish()
                self.assertEqual([row[4096:8192] for row in self.contents()], [block(0, events=7, width=3), block(1, events=9, width=3)])
                self.assertEqual(self.left(), ([], None))

    def test_a_member_that_was_put_out_can_have_had_data_too(self):
        """Of three drives d0 and d1 were started by force. d1 is out of service since, and away now. Only its superblock tells whether it failed at md's first write
        or later."""
        for events, written, left in ((9, 100, ([], None)), (10, 200, ([0, 1], {"09" * 16: 9}))):
            self.setUp()
            self.state["forced"] = [saved(block(0, events=7, width=3), block(1, events=9, width=3))]
            self.put(0, block(0, written=200, events=11, out={1}, width=3))
            self.put(1, block(1, written=written, events=events, width=3))
            seen, rows = self.contents(), self.rows
            with self.subTest(events=events):
                self.rows = rows[:1]
                self.finish()
                self.assertEqual((self.contents(), self.left(), self.saves), (seen, ([0, 1], None), []))
                self.rows = rows
                self.finish()
                self.assertEqual(self.left(), left)

    def test_an_old_copy_in_the_place_of_a_drive_does_not_undo_what_was_used(self):
        """d1 is a copy from the moment of the start. d0 has got more than one new superblock since, or it is as after the first one, because md lowers the
        number again in an array that has all its members. Then the time tells it: no start takes that long."""
        for new in (block(0, written=200, events=11), block(0, written=150 + 3601, events=10)):
            self.setUp()
            self.put(0, new)
            seen = self.contents()
            with self.subTest(events=new[200]):
                self.finish()
                self.assertEqual((self.contents(), self.left()), (seen, ([0, 1], {"09" * 16: 9})))
        self.setUp()
        self.put(0, block(0, written=150 + 3600 + (77 << 40), events=10))
        self.finish()
        self.assertEqual((self.contents(), self.left()), (self.at_first, ([], None)), "the bits above the seconds are none of them")

    def test_md_can_write_twice_in_a_second(self):
        for number in (0, 1):
            self.put(number, block(number, events=10))
        seen = self.contents()
        self.finish()
        self.assertEqual((self.contents(), self.left()), (seen, ([0, 1], {"09" * 16: 9})))

    def test_beside_a_copy_nothing_is_written(self):
        """Not even when one of the two has a lower number: neither of them has to be the drive."""
        for events in (6, 9, 30):
            self.setUp()
            copy = self.slice("copy", block(0, events=events))
            self.rows.insert(1, {"path": copy, "partuuid": "v"})
            seen = self.contents()
            with self.subTest(events=events), self.assertRaisesRegex(
                    DoubtfulDisksError, f"^{self.slices[0]} and {copy} have the same slice of the pool, so one of them is on a copy[.] Detach the copy and run assemble again$"):
                self.finish()
            self.assertEqual((self.contents(), self.left(), self.saves), (seen, ([0, 1], None), []))

    def test_an_array_that_was_used_is_done_with_as_a_whole(self):
        """The slice that had the highest number is away. When it is there again, it can have the newest data, so nothing is put back on it. An earlier number of
        the array is not higher, and those of other arrays stay."""
        for number in (0, 1):
            self.put(number, block(number, written=200, events=11))
        self.rows, self.state["restarted"] = self.rows[:1], {"09" * 16: 4, "08" * 16: 99}
        self.finish()
        policy_of(state=self.state).remember()
        self.assertEqual(self.left(), ([], {"09" * 16: 9, "08" * 16: 99}))

    def test_the_last_start_is_undone_first(self):
        """The first one had taken d0 before, and could not be undone."""
        self.state["forced"].append(saved(block(0, events=8), block(1, events=9)))
        self.finish()
        self.assertEqual((self.contents(), self.left()), (self.at_first, ([], None)))

    def test_what_came_before_a_start_that_was_used_is_not_undone(self):
        """d0 was away when the first start was to be undone. The last one took d1 and d2 without it, and was used. Now d0 is back and d2 is away. By itself the
        first one looks as if no data had gone through, for d0 has got nothing since. So the last one stays saved with it, until the pool runs."""
        self.state["forced"] = [saved(block(0, events=7, width=3), block(1, events=9, width=3)), saved(block(1, events=9, width=3), block(2, events=5, width=3), at=195)]
        self.put(0, block(0, events=9, width=3))
        self.put(1, block(1, written=200, events=12, width=3, out={0}))
        seen = self.contents()
        for number in (1, 2):
            with self.subTest(attempt=number):
                self.finish()
                self.assertEqual((self.contents(), self.left(), self.saves), (seen, ([0, 1, 1, 2], {"09" * 16: 9}), []))
        policy_of(state=self.state).remember()
        self.assertEqual(self.left(), ([], {"09" * 16: 9}))

    def test_an_older_start_is_done_with_when_the_pool_runs(self):
        """One of its slices is away. The pool is used from now on, so nothing of that start is put back any more."""
        self.state["forced"].append(saved(block(2, array=8, events=5)))
        policy_of(state=self.state).remember()
        self.assertEqual(self.left(), ([], {"09" * 16: 9, "08" * 16: 5}))

    def test_while_the_last_start_is_open_the_earlier_ones_of_the_array_are_too(self):
        """d2 was away when the first one was to be undone. The last one took it along, and it is away again. So nobody knows whether that one was used."""
        self.state["forced"].append(saved(block(0, events=7), block(1, events=9), block(2, events=9), at=90_000))
        other = self.slice("d3", block(3, array=8, events=9))
        self.state["forced"].insert(0, saved(block(3, array=8, events=5), block(4, array=8, events=9)))
        for number in (0, 1):
            self.put(number, block(number, written=90_005, events=10))
        self.rows.append({"path": other, "partuuid": "u"})
        seen = self.contents()
        self.finish()
        self.assertEqual((self.contents(), self.left()), (seen, ([0, 0, 1, 1, 2, 3, 4], None)))
        self.assertEqual(Path(other).read_bytes()[4096:8192], block(3, array=8, events=5), "another array has its turn")

    def test_the_earlier_starts_stay_saved_with_the_last_one_of_the_array(self):
        """d1 was away when the first one was undone. The last one took d2 in its place, and the power failed before md had written. Now all are there, and all are
        put back."""
        at_first = [block(0, events=7, width=3), block(1, events=9, width=3, out={0, 2}), block(2, events=5, width=3)]
        last = saved(at_first[0], at_first[2], at=195)
        self.state["forced"] = [saved(block(3, array=8, events=5)), saved(*at_first[:2]), last]
        self.slices.append(self.slice("d2", block(2, events=7, width=3)))
        self.rows.append({"path": self.slices[2], "partuuid": "u"})
        self.put(0, block(0, events=7, width=3, out={1}))
        self.put(1, block(1, events=9, width=3, out={2}))
        policy = policy_of(state=self.state)
        policy.forced = [(last, {self.slices[0]: at_first[0], self.slices[2]: at_first[2]})]
        policy.remember()
        self.assertEqual(self.left(), ([0, 0, 1, 2], {"08" * 16: 5}), "another array has nothing to do with it")
        self.finish()
        self.assertEqual(([content[4096:8192] for content in self.contents()], self.left()), (at_first, ([], {"08" * 16: 5})))

    def test_the_starts_before_one_that_was_used_go_on_with_it(self):
        """The first one had taken d0, which has been away since. So d0 has the highest number of what was left out. The zone runs without the drives that the last
        one did without."""
        first, last = (block(0, events=12, width=3), block(1, events=9, width=3)), (block(1, events=9, width=3), block(2, events=5, width=3))
        self.state["forced"] = [saved(*first, without=["d2"]), saved(*last, at=195, without=["d0"])]
        self.slices.append(self.slice("d2", block(2, written=200, events=11, width=3, out={0})))
        self.rows = [{"path": path, "partuuid": "u"} for path in self.slices[1:]]
        self.put(1, block(1, written=200, events=11, width=3, out={0}))
        self.finish()
        self.assertEqual((self.left(), self.saves), (([0, 1, 1, 2], {"09" * 16: 12}), []))
        self.assertEqual(self.state["out_of_service"], {"3": {"d0": 195}})
        policy_of(state=self.state).remember()
        self.assertEqual((self.left(), self.state["out_of_service"]), (([], {"09" * 16: 12}), {"3": {"d0": 195}}))

    def test_a_later_start_does_not_go_on_with_an_earlier_one(self):
        """The first one was used. The last one was not, but d2, which it had taken, is away. So it stays saved."""
        used = [block(number, written=200, events=12, width=3, out={2}) for number in (0, 1)]
        self.state["forced"].append(saved(used[0], block(2, events=5, width=3), at=250))
        for number in (0, 1):
            self.put(number, used[number])
        self.finish()
        self.assertEqual((self.left(), self.saves), (([0, 0, 1, 2], {"09" * 16: 9}), []))

    def test_a_start_none_of_whose_slices_is_there_stays_saved(self):
        self.rows = []
        self.finish()
        self.assertEqual((self.left(), self.saves), (([0, 1], None), []))

    def test_every_array_has_the_time_that_it_needs(self):
        policy = policy_of(state=self.state)
        policy.forced = [(saved(*before.values()), before) for before in ({self.slices[0]: block(0, events=7)}, {self.slices[1]: block(1, array=8, events=9)})]
        self.state["forced"] = [start for start, _ in policy.forced]
        self.put(0, block(0, written=200, events=10))
        self.put(1, block(1, array=8, events=9))
        with mock.patch.object(dirty.time, "sleep", side_effect=lambda _: self.naps.append(1) or len(self.naps) == 3 and self.put(1, block(1, array=8, written=200, events=10))):
            policy.remember()
        self.assertEqual((self.left(), len(self.naps)), (([], {"09" * 16: 7, "08" * 16: 9}), 3))

    def test_an_earlier_number_of_the_array_is_not_lowered(self):
        self.put(0, block(0, written=200, events=10))
        self.put(1, block(1, written=200, events=10))
        self.state["restarted"] = {"09" * 16: 40}
        self.finish()
        self.assertEqual(self.left(), ([0, 1], {"09" * 16: 40}))

    def test_every_array_is_judged_by_itself(self):
        other = self.slice("d2", block(2, array=8, written=200, events=9))
        self.rows.append({"path": other, "partuuid": "u"})
        self.state["forced"].append(saved(block(2, array=8, events=5)))
        self.finish()
        self.assertEqual((self.contents(), Path(other).read_bytes()[4096:8192], self.left()), (self.at_first, block(2, array=8, written=200, events=9), ([2], {"08" * 16: 5})))

    def test_every_slice_of_the_pool_gets_the_bits_that_were_cleared(self):
        """udev had started the array again with d2, and md had given d2 the bitmap of d0. The disk beside it is none of the pool's, and a slice is of another zone."""
        first, second, cleared = block(0, noted=bitmap(3)), block(1, events=9, noted=bitmap(3)), block(4, array=8, noted=bitmap())
        self.slices += [self.slice("d2", block(2, events=9, noted=bitmap())), self.slice("copy", block(3, events=9, noted=bitmap())), self.slice("zone 1", cleared)]
        for number, notes in ((0, block(0, events=9, noted=bitmap())), (1, block(1, events=9, noted=bitmap()))):
            self.slices[number] = self.slice(f"with{number}", notes)
        self.rows = [{"path": path, "partuuid": "u"} for path in self.slices]
        self.state["forced"] = [saved(first, second)]
        with mock.patch.object(rebind, "own_slices", return_value=[*self.slices[:3], self.slices[4]]):
            self.finish()
        self.assertEqual([content[4096:12288] for content in self.contents()], [first, second, block(2, events=9, noted=bitmap(3)), block(3, events=9, noted=bitmap()), cleared])
        self.assertEqual((self.stopped[-1], self.left()), (self.slices[:3], ([], None)))

    def test_the_superblocks_of_every_array_are_saved(self):
        policy = policy_of(state=self.state, save=self.state.update)
        with mock.patch.object(dirty.time, "time", side_effect=(300.7, 400.2)):
            policy.keep({"zone_idx": 0, "members": []}, {"/dev/sdx1": block(2, array=8)}, [])
            policy.keep({"zone_idx": 2, "members": [{"drive_id": f"d{n}", "part_path": f"/dev/sd{letter}2"} for n, letter in enumerate("wvyxu")]},
                        {"/dev/sdx2": block(3, array=7, noted=bitmap(2)), "/dev/sdy2": block(4, array=7)}, ["/dev/sdu2", "/dev/sdx2", "/dev/sdy2"])
        self.assertEqual((self.left(), policy.by_force()), (([0, 1, 2, 3, 4], None), {"/dev/sdx1", "/dev/sdx2", "/dev/sdy2"}))
        self.assertEqual(self.state["forced"][1:], [saved(block(2, array=8), at=300, zone=0), saved(block(3, array=7, noted=bitmap(2)), block(4, array=7), at=400, zone=2,
                         without=["d0", "d1", "d4"], away=["d0", "d1"])], "every start by itself, with its time and the drives that it does without")
        self.assertLess(len(self.state["forced"][2]["notes"]["03" * 15 + "07"]), 400, "it is mostly the same byte over and over")

    def test_only_the_slices_themselves_are_touched(self):
        """Whole disks and disks that cannot be read are passed over."""
        others = {"another array": block(0, array=8, first=9, events=9), "another slice": block(5, events=9), "disk": block(0, events=9)}
        paths = [self.slice(name, superblock) for name, superblock in others.items()]
        seen = [Path(path).read_bytes() for path in paths]
        self.rows = [{"path": str(Path(self.directory, "gone")), "partuuid": "u"}, *[{"path": path, "partuuid": None if path == paths[-1] else "u"} for path in paths], *self.rows]
        self.finish()
        self.assertEqual((self.contents(), [Path(path).read_bytes() for path in paths], self.left()), (self.at_first, seen, ([], None)))
        self.assertEqual(self.stopped[-1], self.slices)

    def test_an_old_copy_alone_is_not_touched(self):
        """It has a lower number than the drive had: a start by force does not lower it. So the drive is away. md can have written to both within the same second."""
        self.put(1, block(1, written=200, events=10))
        for written in (50, 100):
            self.put(0, block(0, written=written, events=6))
            seen = self.contents()
            self.finish()
            self.assertEqual((self.contents(), self.left(), self.saves), (seen, ([0, 1], None), []))

    def test_what_is_saved_of_an_old_copy_is_not_written_to_the_drive_itself(self):
        """The copy had been in the place of d0 at the start by force, and mdadm had changed that one. Its slices have the same UUIDs. The drive had dropped out before
        the start, so md wrote to it at another time than to the copy, and not since the start. The rest is undone, and the copy can have its turn later."""
        self.state["forced"] = [saved(block(0, events=3, written=40), block(1, events=9))]
        for real in (block(0, events=7, written=90), block(0, events=9, written=149), block(0, events=8, written=151)):
            self.put(0, real)
            self.put(1, block(1, events=9))
            self.finish()
            self.assertEqual(([row[4096:8192] for row in self.contents()], self.left()), ([real, block(1, events=9)], ([0, 1], None)))
        self.put(0, block(0, events=9, written=40))
        self.finish()
        self.assertEqual(([row[4096:8192] for row in self.contents()], self.left()), ([block(0, events=3, written=40), block(1, events=9)], ([], None)), "the copy is back")

    def test_nothing_starts_while_it_cannot_be_undone(self):
        """It is tried again, and then the rest has its turn. Without the disk nothing is in the way."""
        other = self.slice("d2", block(2, array=8, out={3}))
        self.rows.insert(0, {"path": other, "partuuid": "u"})
        self.state["forced"].append(saved(block(2, array=8)))
        real = os.open
        busy = lambda path, flags: (_ for _ in ()).throw(OSError(16, "Device or resource busy", path)) if flags & os.O_EXCL and path == other else real(path, flags)
        with mock.patch.object(os, "open", side_effect=busy), self.assertRaisesRegex(
                TranscendSysError, f"^an earlier start was cut off, and what it has changed cannot be put back: md's superblock on {other} cannot be written: Device or resource busy[.] "
                "If that disk is failing, detach it and run assemble again$"):
            self.finish()
        self.assertEqual(self.left(), ([0, 1, 2], None))
        rows, self.rows = self.rows, self.rows[1:]
        self.finish()
        self.assertEqual((self.contents(), self.left()), (self.at_first, ([2], None)))
        self.rows = rows
        self.finish()
        self.assertEqual((Path(other).read_bytes()[4096:8192], self.left()), (block(2, array=8), ([], None)))


class BetterDriveTests(FinishCase):
    """d1 left first, and d0 and d2 went on. At a start without d0 the array was started by force from d1 and d2. md had let data through when the power failed.
    Now d0 is back."""

    OLD, NEW = {"events": 5, "written": 60}, {"events": 9, "written": 100, "out": {1}}
    SINCE = {"events": 11, "written": 660, "out": {0}}
    SAID = ("zone 3 was started by force at 1970-01-01 00:10 UTC without d0, and md wrote last to it at 1970-01-01 00:11 UTC. d0 is attached, and has what d1 had missed since "
            "1970-01-01 00:01 UTC. To use d0 again instead of d1, run assemble with --without-missing: what was written since that start can be lost or damaged then, and "
            "scrub finds what is damaged. To go on with the state that the zone has now, detach d0 and run assemble again")

    def setUp(self):
        super().setUp()
        self.asked, self.rows, self.slices, self.state["forced"], self.copies = None, [], [], [], {}
        self.array(self.NEW, self.OLD, self.NEW)
        for number in (1, 2):
            self.put(number, block(number, width=3, **self.SINCE))
        self.enterContext(mock.patch.object(rebind, "_own_and_strange", side_effect=lambda _state, rows: ({row["key"]: row for row in rows if "key" in row}, self.copies)))

    def array(self, *members, zone=3, array=9, away=("d0",), **more):
        """Slices of an array with these members, and a start by force from all but the first one. Those that are away have come back since."""
        blocks = [block(number, array=array, width=len(members), **{**fields, **more}) for number, fields in enumerate(members)]
        paths = [self.slice(f"d{number}p{zone + 1}", notes) for number, notes in enumerate(blocks)]
        self.rows += [{"path": path, "partuuid": "u", "key": (f"d{number}", zone + 1)} for number, path in enumerate(paths)]
        self.slices += paths
        self.state["forced"].append(saved(*blocks[1:], at=600, zone=zone, without=["d0"], away=away))
        self.at_first = self.contents()

    def refused(self):
        """What is said when it asks. Nothing is written then, and the start stays saved."""
        seen, start = self.contents(), json.dumps(self.state["forced"])
        with self.assertRaises(DoubtfulDisksError) as caught:
            self.finish()
        self.assertEqual((self.contents(), json.dumps(self.state["forced"]), self.saves), (seen, start, []))
        return str(caught.exception)

    def goes_on(self, case):
        """Nobody is asked, and nothing is written or undone. From the pool's state it can be told what the zone runs without."""
        seen, self.state["restarted"] = self.contents(), {}
        self.finish()
        self.assertEqual((self.contents(), self.left(), self.named, self.saves), (seen, ([*range(1, len(self.slices))], {"09" * 16: 9}), {}, []), case)
        self.assertEqual(self.state["out_of_service"], {"3": {"d0": 600}})

    def test_the_user_is_asked_which_state_to_use(self):
        self.assertEqual((self.refused(), self.named), (self.SAID, {"3": [self.SAID]}))

    def test_with_the_option_it_is_undone_although_md_let_data_through(self):
        self.asked = {"3": [self.SAID]}
        self.finish()
        self.assertEqual((self.contents(), self.left(), self.state["scrub_due"]), (self.at_first, ([], None), [3]))

    def test_an_attempt_in_between_that_fails_does_not_end_the_question(self):
        """It was made without d0. The pool did not start then. Nothing of the start by force was saved any more, and the next one took d1 with d0 attached,
        without a word: the last 20 days were gone."""
        rows = self.rows
        for _ in range(2):
            self.rows = rows[1:]
            self.goes_on("d0 is away")
            self.rows = rows
            self.assertEqual(self.refused(), self.SAID)
        self.rows = rows[1:]
        self.finish()
        policy_of(state=self.state).remember()
        self.assertEqual(self.left(), ([], {"09" * 16: 9}), "now the pool runs without d0")
        self.rows = rows
        self.finish()
        self.assertEqual((self.named, self.state["out_of_service"]), ({}, {"3": {"d0": 600}}))

    def test_a_copy_of_the_drive_asks_too(self):
        """Its partitions got new UUIDs, so its slices are not the pool's own."""
        self.copies = {"/dev/sdx": {("d0", 4): {key: value for key, value in self.rows.pop(0).items() if key != "key"}}}
        self.rows.append(self.copies["/dev/sdx"]["d0", 4])
        self.assertEqual(self.refused(), self.SAID)
        old = self.slice("old", block(0, width=3, **self.OLD))
        self.rows.append({"path": old, "partuuid": "u", "key": ("d0", 4)})
        self.assertRegex(self.goes_on_with(old), "^the drive itself is what counts$")

    def goes_on_with(self, path):
        """The same, when one of the slices is not among those that were taken."""
        self.finish()
        self.assertEqual((self.left(), self.named, Path(path).exists()), (([1, 2], {"09" * 16: 9}), {}, True))
        return "the drive itself is what counts"

    def test_the_decision_is_saved_before_anything_is_written(self):
        """A disk fails then, or the power does. The next attempt goes on with it, without a question, and also without the option."""
        self.asked, seen = {"3": [self.SAID]}, self.contents()
        with mock.patch.object(dirty, "_put_back", side_effect=OSError(5, "Input/output error")), \
                self.assertRaisesRegex(TranscendSysError, "^an earlier start was cut off, .* If that disk is failing, detach it and run assemble again$"):
            self.finish()
        self.assertEqual((self.contents(), [list(parts) for parts in self.saves]), (seen, [["scrub_due"], ["forced"]]))
        self.assertEqual(self.state["forced"][0]["given_up"], 11, "the number of md's last write")
        self.asked = None
        self.finish()
        self.assertEqual((self.contents(), self.left(), self.named), (self.at_first, ([], None), {}))

    def test_what_was_written_by_hand_after_the_decision_is_not_undone(self):
        """It was cut off then. The user started the pool with mdadm instead, and used it for days. The next start wrote the old superblocks over that."""
        self.state["forced"][0]["given_up"] = 11
        self.put(0, block(0, array=7))
        for number, events in ((1, 12), (2, 11)):
            self.put(number, block(number, width=3, events=events, written=900, out={0}))
        self.goes_on("one of the slices tells it")

    def test_a_slice_that_is_away_then_has_its_turn_later(self):
        """In a random history d1 was put back, and d2 was away. Then d2 was attached without d0, and the zone went on with that. After that no slices fitted
        together any more, although every drive was there."""
        self.asked, away = {"3": [self.SAID]}, self.rows.pop(2)
        self.finish()
        self.assertEqual((self.contents()[1], self.contents()[2] == self.at_first[2], self.left()), (self.at_first[1], False, ([1, 2], None)))
        self.asked, self.rows[0] = None, away
        self.finish()
        self.assertEqual((self.contents(), self.left(), self.named), (self.at_first, ([], None), {}))

    def test_while_none_of_its_slices_is_there_it_stays_decided(self):
        self.state["forced"][0]["given_up"], rows, seen = 11, self.rows, self.contents()
        self.rows = rows[:1]
        self.finish()
        self.assertEqual((self.contents(), self.left(), self.saves), (seen, ([1, 2], None), []))
        self.rows = rows
        self.finish()
        self.assertEqual((self.contents(), self.left()), (self.at_first, ([], None)))

    def test_the_option_counts_for_that_only_when_it_was_named(self):
        for self.asked in ({}, {"3": [self.SAID.replace("d0", "d4")]}, {"2": [self.SAID]}):
            self.assertEqual(self.refused(), self.SAID)

    def test_without_that_drive_the_pool_goes_on(self):
        del self.rows[0]
        self.goes_on("d0 is away")

    def test_a_drive_that_has_nothing_more_than_those_that_were_taken_is_none(self):
        for case, fields in {"all left at the power failure": {**self.OLD, "events": 9}, "it left before d1": {**self.OLD, "events": 5},
                             "it is an old copy": {**self.NEW, "events": 4}, "d1 left after it": {**self.NEW, "out": set()}}.items():
            self.setUp()
            self.put(0, block(0, width=3, **fields))
            self.goes_on(case)

    def test_the_newest_superblock_tells_who_is_in_service(self):
        """d0 has been given back since. md had not written to d1 any more, and there d0 is out of service."""
        self.put(2, block(2, width=3, events=14, written=700, out={1}))
        self.goes_on("d0 is in service again")
        self.setUp()
        self.put(1, block(1, width=3, events=10, written=650, out=set()))
        self.assertEqual(self.refused(), self.SAID)
        self.setUp()
        self.put(2, block(2, width=3, events=11, written=650, out=set()))
        self.assertEqual(self.refused(), self.SAID, "with the same number the one with fewer members is the later one")

    def test_slices_of_another_array_do_not_count(self):
        """d0 was wiped, or had belonged to the zone before."""
        self.put(0, block(0, array=7, width=3, **self.NEW))
        self.goes_on("another array")

    def test_a_disk_that_is_none_of_the_pools_does_not_count(self):
        """Nor does one whose zone is gone, because its data has moved to other zones."""
        del self.rows[0]["key"]
        self.goes_on("a disk of another pool")

    def test_a_pool_that_is_mounted_is_left_alone(self):
        self.mounted["/new"] = "/dev/md9"
        with mock.patch.object(dirty, "running_arrays_holding", return_value=["/dev/md9"]):
            self.goes_on("the user has seen what is there")

    def test_a_start_that_md_had_not_let_data_through_needs_no_question(self):
        """Nothing is lost then."""
        for case, first in {"mdadm has changed d1": {"events": 9, "written": 60}, "md had begun to write": {"events": 10, "written": 600, "out": {0}}}.items():
            self.setUp()
            self.put(1, block(1, width=3, **first))
            self.put(2, block(2, width=3, **self.NEW))
            self.finish()
            self.assertEqual((self.contents(), self.left(), self.named, self.state.get("scrub_due")), (self.at_first, ([], None), {}, None), case)

    def test_nothing_is_undone_when_md_lets_data_through_meanwhile(self):
        """Then d0 has not been asked about."""
        self.put(1, block(1, width=3, events=9, written=60))
        self.put(2, block(2, width=3, **self.NEW))
        with mock.patch.object(dirty, "stop_unused_arrays", side_effect=lambda _parts: [self.put(number, block(number, width=3, **self.SINCE)) for number in (1, 2)] and []), \
                self.assertRaisesRegex(TranscendSysError, "^an earlier start was cut off, and what it has changed cannot be put back: "):
            self.finish()
        self.assertEqual(self.left(), ([1, 2], None))

    def test_it_says_since_when_the_first_of_them_was_away(self):
        """In a pool that can do without two members, d1 and then d2 had left before the start."""
        self.rows, self.slices, self.state["forced"], new = [], [], [], {**self.NEW, "out": {1, 2}}
        self.array(new, self.OLD, {"events": 7, "written": 180}, new, level=6)
        for number in (1, 2, 3):
            self.put(number, block(number, width=4, level=6, **self.SINCE))
        self.assertEqual(self.refused(), self.SAID.replace("what d1 had", "what d1 and d2 had").replace("instead of d1", "instead of d1 and d2"))

    def test_after_two_such_starts_the_first_one_tells_since_when(self):
        """It was cut off, and gave d1 a new number and a new time. At the second one these were saved as what had been there before. d1 looked as new as d0 then:
        there was no question, or one with a date from yesterday."""
        self.state["forced"] = [saved(block(1, width=3, **self.OLD), block(2, width=3, **self.NEW), at=300, without=["d0"], away=["d0"]),
                                saved(block(1, width=3, events=10, written=400, out={0}), block(2, width=3, events=10, written=400, out={0}), at=600, without=["d0"], away=["d0"])]
        self.assertEqual(self.refused(), self.SAID)

    def test_what_an_earlier_start_has_left_on_the_drive_does_not_count(self):
        """That one was without d2, and the power failed before md wrote. mdadm had noted on d0 that d1 is in service, and d0 was away when the rest was undone. Now that
        it is back, it looked as if it had nothing that d1 had missed: the pool went on without what only d0 has, and without a word."""
        self.state["forced"].insert(0, saved(block(0, width=3, **self.NEW), block(1, width=3, **self.OLD), at=300, without=["d2"], away=["d2"]))
        self.put(0, block(0, width=3, **{**self.NEW, "out": set()}))
        self.assertEqual(self.refused(), self.SAID)
        self.asked = {"3": [self.SAID]}
        self.finish()
        self.assertEqual((self.contents(), self.left()), (self.at_first, ([], None)), "both starts are undone")

    def test_a_drive_that_was_attached_at_the_start_is_no_news(self):
        """It was left out then, although it had more: the user had been told so, and agreed. Now that both are back, the pool goes on as it was. In a pool with
        zones of different sizes, every start after such a one was refused."""
        self.state["forced"][0]["away"] = []
        self.goes_on("d0 was attached")

    def test_a_drive_that_was_taken_and_left_since_is_none(self):
        """It has more than d1, which had left before it. That is no state from before the start."""
        self.rows, self.slices = [], []
        self.array(*(({"events": 9},) * 4), level=6)
        self.state["forced"] = [saved(*(block(number, width=4, level=6, events=9) for number in range(4)), at=600)]
        for number, fields in enumerate(({"events": 17, "out": {1, 2}}, {"events": 11}, {"events": 14, "out": {1}}, {"events": 17, "out": {1, 2}})):
            self.put(number, block(number, width=4, level=6, written=660, **fields))
        self.finish()
        self.assertEqual((self.left(), self.named), (([0, 1, 2, 3], {"09" * 16: 9}), {}))

    def test_zones_with_the_same_question_share_one_sentence(self):
        """A pool can have a dozen zones, and the question was the same text a dozen times. The user agrees for each of them all the same."""
        before = self.at_first
        self.array(self.NEW, {"events": 5, "written": 120}, self.NEW, zone=2, array=8)
        self.state["forced"][-1]["at"], self.at_first[:3] = 540, before
        for number in (1, 2):
            self.put(3 + number, block(number, array=8, width=3, events=11, written=730, out={0}))
        each = {"2": [self.SAID.replace("zone 3", "zone 2").replace("00:10", "00:09").replace("00:11", "00:12").replace("00:01", "00:02")], "3": [self.SAID]}
        self.assertEqual(self.refused(), "zones 2 and 3 were started by force at 1970-01-01 00:09 UTC without d0, and md wrote last to them at 1970-01-01 00:12 UTC. d0 is attached, and "
                         "has what d1 had missed since 1970-01-01 00:01 UTC. To use d0 again instead of d1, run assemble with --without-missing: what was written since that start can "
                         "be lost or damaged then, and scrub finds what is damaged. To go on with the state that the zones have now, detach d0 and run assemble again")
        self.assertEqual(self.named, each)
        self.asked = each
        self.finish()
        self.assertEqual((self.contents(), self.left()), (self.at_first, ([], None)))

    def test_every_zone_has_its_question(self):
        """In zone 2, which can do without two members, d0 is back, and d3 too."""
        self.array(self.NEW, {"events": 5, "written": 120}, self.NEW, self.NEW, zone=2, array=8, away=["d0", "d3"], level=6)
        del self.state["forced"][-1]["notes"]["03" * 15 + "08"]
        for number in (1, 2):
            self.put(3 + number, block(number, array=8, width=4, level=6, events=11, written=670, out={0, 3}))
        other = self.SAID.replace("zone 3", "zone 2").replace("d0 is attached, and has", "d0 is attached, and have").replace("d0", "d0 and d3").replace("d3 is", "d3 are").replace("00:01", "00:02")
        self.assertEqual(self.refused(), f"{other}; {self.SAID}", "the last start comes first")
        self.asked = {"2": [other]}
        with self.assertRaises(DoubtfulDisksError) as caught:
            self.finish()
        self.assertEqual((str(caught.exception), self.left()), (self.SAID, ([1, 2], None)), "what the user has accepted is done")
        self.assertNotIn("given_up", self.state["forced"][0])
        self.assertEqual(self.contents()[3:], self.at_first[3:])
