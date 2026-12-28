"""Tests for iphone_copy.py: the script runs as a separate program, through the real
pymobiledevice3 AfcService, against a stand-in iPhone (fake_iphone.py)."""
import csv
import hashlib
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from fake_iphone import FakeIPhone

SCRIPT = str(HERE.parent / "iphone_copy.py")
DRIVE = DEST = OLD_PLACE = None      # set for every test, always inside pytest's temporary folder
EARLIER, LATER = 1_790_000_000, 1_798_000_000


def aae(n, extra=b""):
    return b"<plist>edit %06d" % n + extra + b"</plist>"


class World:
    """A phone folder, a destination folder and a stand-in iPhone."""

    def __init__(self, tmp):
        self.rnd = random.Random(7)
        self.media = tmp / "Media"
        (self.media / "DCIM").mkdir(parents=True)
        self.phone = FakeIPhone(self.media)

    def put(self, rel, data, when=EARLIER):
        p = self.media / "DCIM" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        os.utime(p, (when, when))
        return data

    def photos(self, folder, first, last, when=EARLIER):
        """Photos with a Live Photo video for every 2nd one and an edit file for every 3rd one."""
        for i in range(first, last + 1):
            self.put(f"{folder}/IMG_{i:04}.HEIC", self.rnd.randbytes(150_000 + self.rnd.randrange(300_000)), when + i)
            if i % 2 == 0:
                self.put(f"{folder}/IMG_{i:04}.MOV", self.rnd.randbytes(1_100_000 + self.rnd.randrange(900_000)), when + i)
            if i % 3 == 0:
                self.put(f"{folder}/IMG_{i:04}.AAE", aae(i), when + i)

    def files(self):
        root = self.media / "DCIM"
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
                if p.is_file() and not any(part.startswith(".") for part in p.relative_to(root).parts)}

    def run(self, *args, answer="y\n", port=None, **env):
        cmd = [sys.executable, str(HERE / "runner.py"), str(self.phone.port if port is None else port), SCRIPT, str(DEST), *args]
        r = subprocess.run(cmd, capture_output=True, text=True, input=answer, timeout=120, env={**os.environ, **env})
        out = r.stdout.replace("\r", "\n")
        assert "Traceback" not in r.stderr, r.stderr
        return r.returncode, out

    def new_count(self, out):
        m = re.search(r"^New: (\d+) files", out, re.M)
        return int(m.group(1)) if m else 0


@pytest.fixture
def world(tmp_path):
    global DRIVE, DEST, OLD_PLACE
    DRIVE = tmp_path / "Drive"
    DEST, OLD_PLACE = DRIVE / "2026" / "iPhone", DRIVE / "iPhone"
    DEST.parent.mkdir(parents=True)
    w = World(tmp_path)
    yield w
    w.phone.assert_read_only()          # after EVERY test: nothing but reads was sent to the iPhone
    w.phone.stop()


def snapshot(folder):
    return {p: (p.read_bytes(), p.stat().st_mtime) for p in Path(folder).rglob("*") if p.is_file()}


def everything_is_copied(world, *folders):
    have = {hashlib.sha256(p.read_bytes()).digest() for f in folders for p in Path(f).rglob("*") if p.is_file()}
    return all(hashlib.sha256(d).digest() in have for d in world.files().values())


# ---- repeat runs -------------------------------------------------------------------------------

def test_second_run_copies_only_new_files(world):
    world.photos("100APPLE", 1, 20)
    assert world.run()[0] == 0                              # first transfer
    before = snapshot(DEST)
    world.photos("100APPLE", 21, 26, LATER)                        # 6 photos, 3 videos, 2 edits
    code, out = world.run()
    assert code == 0, out
    assert "Already copied: 36 files" in out and "New: 11 files" in out and "(6 photos, 3 videos, 2 other)" in out
    assert "Done. All 47 files" in out
    for rel, data in world.files().items():
        assert (DEST / rel).read_bytes() == data
        assert abs((DEST / rel).stat().st_mtime - (world.media / "DCIM" / rel).stat().st_mtime) < 1
    assert all(snapshot(DEST)[p] == v for p, v in before.items())     # earlier files untouched
    assert not list(DEST.rglob("*.part"))
    code, out = world.run()                                           # third run: nothing to do, no question
    assert code == 0 and "Nothing new to copy." in out


def test_earlier_copies_in_another_folder(world):
    world.photos("100APPLE", 1, 10)
    assert world.run()[0] == 0
    shutil.move(DEST, OLD_PLACE)
    world.photos("100APPLE", 11, 12, LATER)
    code, out = world.run("--also-check", str(OLD_PLACE))
    assert code == 0, out
    assert "Already copied: 18 files" in out and f"18 in {OLD_PLACE}" in out and "New: 4 files" in out
    assert sorted(p.name for p in DEST.rglob("IMG*")) == ["IMG_0011.HEIC", "IMG_0012.AAE", "IMG_0012.HEIC", "IMG_0012.MOV"]
    assert everything_is_copied(world, DEST, OLD_PLACE)


def test_photos_copied_with_image_capture_are_recognised(world):
    world.photos("100APPLE", 1, 10)
    world.photos("101APPLE", 1, 4)                                    # same names in another iPhone folder
    DEST.mkdir()
    for rel, data in world.files().items():                           # flat folder, other dates, some other names
        p = DEST / Path(rel).name
        if p.exists():
            p = DEST / f"{p.stem} 1{p.suffix}"
        p.write_bytes(data)
    world.put("101APPLE/IMG_0005.HEIC", b"new" * 100_000, LATER)
    code, out = world.run()
    media = [r for r in world.files() if not r.endswith(".AAE")]
    assert code == 0 and "1 photos, 0 videos" in out, out
    assert everything_is_copied(world, DEST)
    assert len([p for p in DEST.rglob("*") if p.suffix in (".HEIC", ".MOV")]) == len(media)   # no photo twice


def test_earlier_by_date_folders_are_recognised(world):
    world.photos("100APPLE", 1, 9)
    assert world.run("--by-date")[0] == 0
    world.photos("100APPLE", 10, 12, LATER)
    code, out = world.run("--by-date")
    assert code == 0 and world.new_count(out) == 3 + 2 + 1, out
    assert everything_is_copied(world, DEST)
    code, out = world.run("--by-date")
    assert "Nothing new to copy." in out, out


# ---- nothing may be lost or replaced ---------------------------------------------------------

def test_reused_name_keeps_both_photos(world):
    world.photos("100APPLE", 1, 6)
    assert world.run()[0] == 0
    before = snapshot(DEST)
    shutil.rmtree(world.media / "DCIM" / "100APPLE")                  # iPhone restarts its numbering
    live = {e: world.put(f"100APPLE/IMG_0001{e}", d, LATER) for e, d in
            {".HEIC": os.urandom(200_000), ".MOV": os.urandom(900_000), ".AAE": aae(901)}.items()}
    code, out = world.run()
    assert code == 0, out
    assert "Name already used by a different file: 3." in out
    for ext, data in live.items():                                    # photo, video and edit stay together
        assert (DEST / f"100APPLE/IMG_0001_2{ext}").read_bytes() == data
    assert all(snapshot(DEST)[p] == v for p, v in before.items())
    assert "Nothing new to copy." in world.run()[1]


def test_reused_name_with_exactly_the_same_size(world):
    old = world.put("100APPLE/IMG_0001.HEIC", os.urandom(300_000))
    assert world.run()[0] == 0
    new = world.put("100APPLE/IMG_0001.HEIC", os.urandom(300_000), LATER)
    code, out = world.run()
    assert code == 0 and world.new_count(out) == 1
    assert (DEST / "100APPLE/IMG_0001.HEIC").read_bytes() == old
    assert (DEST / "100APPLE/IMG_0001_2.HEIC").read_bytes() == new


def test_new_edit_of_an_old_photo(world):
    world.put("100APPLE/IMG_0003.HEIC", os.urandom(200_000))
    first = world.put("100APPLE/IMG_0003.AAE", aae(1))
    assert world.run()[0] == 0
    second = world.put("100APPLE/IMG_0003.AAE", aae(2), LATER)     # same size, other contents
    code, out = world.run()
    assert code == 0 and "New: 1 files" in out, out
    assert (DEST / "100APPLE/IMG_0003.AAE").read_bytes() == first
    assert (DEST / "100APPLE/IMG_0003_2.AAE").read_bytes() == second
    assert "Nothing new to copy." in world.run()[1]


def test_identical_edit_files_of_different_photos_are_all_kept(world):
    for i in (1, 2, 3):
        world.put(f"100APPLE/IMG_000{i}.HEIC", os.urandom(200_000 + i))
    world.put("100APPLE/IMG_0001.AAE", aae(5))
    assert world.run()[0] == 0
    world.put("100APPLE/IMG_0002.AAE", aae(5), LATER)
    world.put("100APPLE/IMG_0003.AAE", aae(5), LATER)
    code, out = world.run()
    assert code == 0 and "New: 2 files" in out, out
    assert len(list(DEST.rglob("*.AAE"))) == 3


def test_files_that_differ_only_at_the_end_or_start(world):
    body = os.urandom(500_000)
    world.put("100APPLE/IMG_0001.MOV", body)
    assert world.run()[0] == 0
    world.put("100APPLE/IMG_0002.MOV", body[:-1] + bytes([body[-1] ^ 1]), LATER)
    world.put("100APPLE/IMG_0003.MOV", bytes([body[0] ^ 1]) + body[1:], LATER)
    world.put("100APPLE/IMG_0004.MOV", body, LATER)                # a true duplicate
    code, out = world.run()
    assert code == 0 and "New: 2 files" in out, out


# ---- only copy after "y" ---------------------------------------------------------------------

@pytest.mark.parametrize("args,answer", [(["--dry-run"], ""), ([], "n\n"), ([], "\n"), ([], "")])
def test_nothing_is_written_without_a_yes(world, args, answer):
    world.photos("100APPLE", 1, 3)
    code, out = world.run(*args, answer=answer)
    assert code == 0 and "Nothing was copied." in out
    assert not DEST.exists()
    assert "No earlier files were found there" in out


# ---- things that go wrong --------------------------------------------------------------------

def test_cable_pulled_while_copying(world):
    world.photos("100APPLE", 1, 12)
    world.phone.drop_after = 14
    code, out = world.run()
    assert code == 2 and "The iPhone stopped answering" in out and "Done" not in out, out
    assert not list(DEST.rglob("*.part"))
    partial = {p.relative_to(DEST).as_posix() for p in DEST.rglob("IMG*")}
    assert 0 < len(partial) < len(world.files())
    assert all((DEST / rel).read_bytes() == world.files()[rel] for rel in partial)
    world.phone.drop_after = None
    code, out = world.run()
    assert code == 0 and f"Already copied: {len(partial)} files" in out, out
    assert {p.relative_to(DEST).as_posix() for p in DEST.rglob("IMG*")} == set(world.files())


def test_cable_pulled_while_checking(world):
    world.photos("100APPLE", 1, 6)
    DEST.mkdir()
    for rel, data in world.files().items():
        (DEST / Path(rel).name).write_bytes(data)
    world.phone.drop_after = 3
    code, out = world.run()
    assert code == 2 and "The iPhone stopped answering" in out, out


def test_iphone_stops_answering(world):
    world.photos("100APPLE", 1, 6)
    world.phone.hang_after = 5
    t = time.time()
    code, out = world.run(FAST_TIMEOUT="2")
    assert code == 2 and "The iPhone stopped answering" in out and time.time() - t < 30, out
    assert not list(DEST.rglob("*.part"))


@pytest.mark.parametrize("moment", ["during a file", "between two files"])
def test_drive_unplugged_while_copying(world, moment):
    world.photos("100APPLE", 1, 10)

    def unplug(n, path):
        if n == 8:
            os.rename(DRIVE, DRIVE.with_name("unplugged"))
    if moment == "during a file":
        world.phone.on_read = unplug
        code, out = world.run()
    else:
        code, out = world.run(FAKE_UNPLUG_AFTER="3", FAKE_DRIVE=str(DRIVE))
    assert code == 2 and "The destination folder is no longer there" in out and "Done." not in out, out
    assert not DRIVE.exists()                   # nothing re-created on the Mac's own disk


def test_one_unreadable_photo_does_not_stop_the_rest(world):
    world.photos("100APPLE", 1, 6)
    world.phone.deny = {"/DCIM/100APPLE/IMG_0004.HEIC"}
    code, out = world.run()
    assert code == 1 and "NOT complete: 1 iPhone files" in out and "IMG_0004.HEIC" in out and "Done." not in out, out
    assert len(list(DEST.rglob("IMG*"))) == len(world.files()) - 1
    world.phone.deny = set()
    code, out = world.run()
    assert code == 0 and "New: 1 files" in out and "Done." in out


def test_photo_changes_while_it_is_copied(world):
    world.photos("100APPLE", 1, 3)
    target = world.media / "DCIM/100APPLE/IMG_0002.MOV"

    def grow(n, path):
        if path.endswith("IMG_0002.MOV") and target.stat().st_size < 3_000_000:
            with open(target, "ab") as fh:
                fh.write(os.urandom(2_000_000))
    world.phone.on_read = grow
    code, out = world.run()
    assert code == 1 and "changed on the iPhone" in out, out
    assert not (DEST / "100APPLE/IMG_0002.MOV").exists()              # no half video left behind


def test_not_enough_space(world):
    world.photos("100APPLE", 1, 3)
    code, out = world.run(FAKE_FREE="1000")
    assert code == 3 and "Not enough free space" in out and not DEST.exists()


def test_messages_for_connection_problems(world):
    assert "No iPhone found" in world.run(port=0)[1]
    assert "The iPhone is locked" in world.run(FAKE_LOCKED="1")[1]
    shutil.rmtree(DRIVE)
    code, out = world.run()
    assert code == 2 and "Folder not found" in out and not DRIVE.exists()


@pytest.mark.parametrize("when", ["question", "copying"])
def test_ctrl_c(world, when):
    world.photos("100APPLE", 1, 10)
    p = subprocess.Popen([sys.executable, str(HERE / "runner.py"), str(world.phone.port), SCRIPT, str(DEST)], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if when == "copying":
        world.phone.on_read = lambda n, path: (p.send_signal(signal.SIGINT), time.sleep(0.5)) if n == 9 else None
        out, err = p.communicate("y\n", timeout=60)
    else:
        time.sleep(4)
        p.send_signal(signal.SIGINT)
        out, err = p.communicate(timeout=60)
    assert p.returncode == 130 and "Stopped." in out and "Traceback" not in err, out + err
    assert not list(DRIVE.rglob("*.part"))
    if when == "copying":
        world.phone.on_read = None
        assert world.run()[0] == 0 and everything_is_copied(world, DEST)


# ---- details ---------------------------------------------------------------------------------

def test_hidden_empty_and_odd_files(world):
    world.photos("100APPLE", 1, 2)
    world.put("100APPLE/.DS_Store", b"x")
    world.put(".MISC/Incoming/tmp.jpg", b"x")
    world.put("100APPLE/IMG_0007.PNG", b"")
    world.put("100APPLE/IMG_0008.PNG", b"")
    world.put("100APPLE/Фото из отпуска.JPG", os.urandom(5000))
    world.put("in_the_root.JPG", os.urandom(6000))
    code, out = world.run()
    assert code == 0, out
    assert {p.relative_to(DEST).as_posix() for p in DEST.rglob("*") if p.is_file() and p.suffix != ".csv"} == set(world.files())
    assert "Nothing new to copy." in world.run()[1]
    assert "Nothing new to copy." in world.run("--by-date")[1]


def test_manifest(world):
    world.photos("100APPLE", 1, 3)
    world.run()
    world.photos("100APPLE", 4, 5, LATER)
    world.run()
    first, second = sorted(DEST.glob("manifest_*.csv"), key=lambda p: p.stat().st_mtime)
    rows = list(csv.DictReader(open(second, encoding="utf-8")))
    assert len(rows) == len(world.files())
    for r in rows:
        data = Path(r["saved_as"]).read_bytes()
        assert data == world.files()[r["iphone_path"][len("/DCIM/"):]]
        if r["status"] == "copied":
            assert r["sha256"] == hashlib.sha256(data).hexdigest()
    assert {r["status"] for r in rows} == {"copied", "already copied"}


def test_also_check_a_parent_folder(world):
    world.photos("100APPLE", 1, 4)
    other = DRIVE / "2025" / "holiday"
    other.mkdir(parents=True)
    (other / "renamed.heic").write_bytes(world.files()["100APPLE/IMG_0001.HEIC"])
    code, out = world.run("--also-check", str(DRIVE))
    assert code == 0 and "Already copied: 1 files" in out, out
    assert not (DEST / "100APPLE/IMG_0001.HEIC").exists()
    code, out = world.run("--also-check", str(DRIVE))
    assert "Nothing new to copy." in out, out


@pytest.mark.parametrize("copy_name", ["IMG_0003 1.AAE", "IMG_0003-1.AAE", "IMG_0003 (1).AAE", "IMG_0003(1).AAE", "IMG_0003_2.AAE"])
def test_edit_files_with_a_counter_are_recognised(world, copy_name):
    data = world.put("100APPLE/IMG_0003.AAE", aae(3))
    DEST.mkdir()
    (DEST / copy_name).write_bytes(data)
    assert "Nothing new to copy." in world.run()[1]


def test_rounded_or_shifted_dates(world):
    """Files saved by the script are accepted without reading the iPhone, unless the disk shifted the date."""
    world.photos("100APPLE", 1, 6)
    assert world.run()[0] == 0
    for shift, reads_expected in ((1.5, False), (3600, True)):
        for rel in world.files():
            when = (world.media / "DCIM" / rel).stat().st_mtime + shift
            os.utime(DEST / rel, (when, when))
        world.phone.ops.clear()
        assert "Nothing new to copy." in world.run()[1]
        assert any(op == "READ" for op, _ in world.phone.ops) == reads_expected


def test_macos_blocks_the_folder(world):
    """A folder that cannot be read must never look like an empty one."""
    world.photos("100APPLE", 1, 3)
    assert world.run()[0] == 0
    code, out = world.run(FAKE_DENY=str(DEST / "100APPLE"))
    assert code == 2 and "macOS did not allow access" in out and "New:" not in out, out
