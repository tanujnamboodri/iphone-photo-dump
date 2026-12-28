#!/usr/bin/env python3
"""
iphone_copy.py - copy only the NEW photos and videos from a USB-connected iPhone to a folder on a Mac or SSD.

Run it (the folder can be on an external drive or on the Mac itself)
  python3 iphone_copy.py "/Volumes/MySSD/iPhone"               check, show what is new, ask, then copy
  python3 iphone_copy.py ~/Pictures/iPhone --dry-run           only check; copy nothing
  python3 iphone_copy.py "/Volumes/MySSD/iPhone" --by-date     save the new files in YYYY/YYYY-MM folders
  python3 iphone_copy.py "/Volumes/MySSD/iPhone" --also-check "/Volumes/MySSD/Old"   look for earlier copies there too

When does a file count as "already copied"?
  When a file with the same size and the same contents is there. Its name and subfolder do not matter, so
  photos that were moved, renamed or copied with Image Capture are recognised too.
  Contents are compared by the first and last 64 KB, which keeps the check fast for long videos.
  Files this script saved earlier (same subfolder, name, size and date) are accepted without that step.
  Small edit files (.AAE) must also have the same name, because each one belongs to one photo.

What it never does
  It never deletes or changes anything on the iPhone. It only reads.
  It never replaces a file in the destination folder. If a different file already has the name, the new one is saved as
  IMG_0001_2.HEIC, and its Live Photo video and edit file get the same number.

Limits
  Only files stored on the iPhone itself can be copied. Originals that exist only in iCloud ("Optimize
  iPhone Storage") cannot be read over the cable.
  A photo edited on the iPhone is copied as the original plus its .AAE edit file, not as the edited picture.

Every run that copies something writes a manifest_*.csv in the destination folder: which file is where.
Needs Python 3.9 or newer and:  pip3 install pymobiledevice3
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import errno
import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

try:
    from pymobiledevice3 import exceptions as pmd_exc
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.afc import AfcService
except ImportError:
    sys.exit("Missing library. Install it with:  pip3 install pymobiledevice3")

VERSION = "1.0"

DCIM = "/DCIM"            # the camera roll on the iPhone
CHUNK = 1024 * 1024       # bytes per read while copying
SAMPLE = 64 * 1024        # bytes compared at the start and at the end of a file
SAME_DATE = 2             # seconds; disk formats round file dates differently
PHONE_TIMEOUT = 60        # seconds without an answer before giving up

PHOTO_EXT = {".heic", ".heif", ".jpg", ".jpeg", ".png", ".dng", ".gif", ".tif", ".tiff", ".webp", ".avif", ".bmp"}
VIDEO_EXT = {".mov", ".mp4", ".m4v", ".hevc", ".3gp"}
COUNTER = re.compile(r"([ _-]\d{1,2}| ?\(\d{1,2}\))$")   # added when a name was taken: IMG_0001_2, IMG_0001 1, IMG_0001 (1)


class PhoneGone(Exception):
    """The iPhone stopped answering: cable pulled, phone switched off, or no reply for a long time."""


# ---------------------------------------------------------------- small helpers

def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def progress(text: str, done: bool = False) -> None:
    """Rewrite one status line, at most five times a second."""
    now = time.monotonic()
    if done or now - progress.last > 0.2:
        progress.last = now
        print(f"\r{text:<78}", end="\n" if done else "", flush=True)


progress.last = 0.0


def count_kinds(files) -> str:
    kinds = Counter(f.kind for f in files)
    return f"{kinds['photo']} photos, {kinds['video']} videos, {kinds['other']} other"


# ---------------------------------------------------------------- the two sides

@dataclass(frozen=True)
class PhoneFile:
    rel: str        # place inside the camera roll, e.g. 100APPLE/IMG_0001.HEIC
    size: int
    mtime: float

    @property
    def path(self) -> str:
        return f"{DCIM}/{self.rel}"

    @property
    def folder(self) -> str:
        return self.rel.rpartition("/")[0]

    @property
    def name(self) -> str:
        return self.rel.rpartition("/")[2]

    @property
    def stem(self) -> str:
        return os.path.splitext(self.name)[0]

    @property
    def ext(self) -> str:
        return os.path.splitext(self.name)[1]

    @property
    def flat_name(self) -> str:
        """The name used in --by-date folders: 100APPLE_IMG_0001.HEIC."""
        return self.rel.replace("/", "_")

    @property
    def group(self) -> tuple[str, str]:
        """IMG_0001.HEIC, IMG_0001.MOV and IMG_0001.AAE belong together (Live Photo, edit)."""
        return self.folder, self.stem.casefold()

    @property
    def kind(self) -> str:
        ext = self.ext.lower()
        return "photo" if ext in PHOTO_EXT else "video" if ext in VIDEO_EXT else "other"


@dataclass(frozen=True)
class SavedFile:
    path: Path
    size: int
    mtime: float
    root: Path      # the checked folder it was found in


class SavedIndex:
    """All files that were copied earlier, searchable by place, by size and by name."""

    def __init__(self) -> None:
        self.by_place = defaultdict(list)
        self.by_size = defaultdict(list)
        self.by_name = defaultdict(list)
        self.roots: list[Path] = []
        self.total = 0

    def add_folder(self, root: Path) -> int:
        """Index one folder with everything below it. Returns the number of files found."""
        root = root.resolve()
        if any(root == r or r in root.parents for r in self.roots):
            return 0                                                    # already covered by another folder

        def stop(error: OSError):                                       # an unreadable folder must not look empty
            raise error

        found = 0
        for here, dirs, names in os.walk(root, onerror=stop):
            dirs[:] = [d for d in dirs if not d.startswith(".") and Path(here, d) not in self.roots]
            for name in names:
                if name.startswith(".") or name.endswith(".part"):      # system files, unfinished copies
                    continue
                path = Path(here, name)
                try:
                    st = path.stat()
                except FileNotFoundError:                               # e.g. a broken link
                    continue
                entry = SavedFile(path, st.st_size, st.st_mtime, root)
                self.by_place[path.relative_to(root).as_posix().casefold()].append(entry)
                self.by_size[entry.size].append(entry)
                stem, ext = os.path.splitext(name.casefold())
                for key in {stem + ext, COUNTER.sub("", stem) + ext}:
                    self.by_name[entry.size, key].append(entry)
                found += 1
        self.roots.append(root)
        self.total += found
        return found


async def phone(request):
    """Wait for one answer from the iPhone. A lost connection or a long silence becomes PhoneGone."""
    try:
        return await asyncio.wait_for(request, PHONE_TIMEOUT)
    except (pmd_exc.ConnectionTerminatedError, asyncio.TimeoutError, ConnectionError) as exc:
        raise PhoneGone from exc


@contextlib.asynccontextmanager
async def iphone():
    """A connection to the iPhone's photo storage, closed again at the end."""
    lockdown = await create_using_usbmux()
    try:
        async with AfcService(lockdown) as afc:
            yield afc
    finally:
        with contextlib.suppress(Exception):
            await lockdown.close()


@contextlib.asynccontextmanager
async def opened(afc, f: PhoneFile):
    """Open one iPhone file for reading."""
    handle = await phone(afc.fopen(f.path, "r"))
    try:
        yield handle
    finally:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(afc.fclose(handle), 5)


# ---------------------------------------------------------------- step 1: check

async def scan_phone(afc) -> tuple[list[PhoneFile], list[str]]:
    """List every file in the camera roll, and every entry that could not be read."""
    files, unreadable, folders = [], [], [DCIM]
    while folders:
        folder = folders.pop()
        try:
            names = await phone(afc.listdir(folder))
        except pmd_exc.AfcException:
            if folder == DCIM:
                raise
            unreadable.append(folder)
            continue
        for name in names:
            if not name or name.startswith("."):
                continue
            path = f"{folder}/{name}"
            try:
                st = await phone(afc.stat(path))
            except pmd_exc.AfcException:
                unreadable.append(path)
                continue
            if st["st_ifmt"] == "S_IFDIR":
                folders.append(path)
            elif st["st_ifmt"] == "S_IFREG":
                files.append(PhoneFile(path[len(DCIM) + 1:], st["st_size"], st["st_mtime"].timestamp()))
            progress(f"Reading the iPhone's file list... {len(files)}")
    progress(f"Reading the iPhone's file list... {len(files)}", done=True)
    return sorted(files, key=lambda f: f.rel), unreadable


async def phone_sample(afc, f: PhoneFile) -> bytes:
    async with opened(afc, f) as handle:
        if f.size <= 2 * SAMPLE:
            return await phone(afc.fread(handle, f.size)) if f.size else b""
        start = await phone(afc.fread(handle, SAMPLE))
        await phone(afc.fseek(handle, f.size - SAMPLE))
        return start + await phone(afc.fread(handle, SAMPLE))


def saved_sample(s: SavedFile) -> bytes:
    with open(s.path, "rb") as fh:
        if s.size <= 2 * SAMPLE:
            return fh.read()
        start = fh.read(SAMPLE)
        fh.seek(s.size - SAMPLE)
        return start + fh.read(SAMPLE)


async def find_copy(afc, f: PhoneFile, index: SavedIndex) -> SavedFile | None:
    """Where the earlier copy of this iPhone file is, or None if it is new."""
    for s in index.by_place.get(f.rel.casefold(), ()):
        if s.size == f.size and abs(s.mtime - f.mtime) <= SAME_DATE:
            return s                                                    # saved by this script earlier
    if f.kind == "other" or f.size == 0:                                # edit files: the name must match as well
        candidates = [s for key in {f.name.casefold(), f.flat_name.casefold()} for s in index.by_name.get((f.size, key), ())]
    else:
        candidates = index.by_size.get(f.size, ())
    if not candidates:
        return None
    try:
        wanted = await phone_sample(afc, f)
    except pmd_exc.AfcException:
        return None                                                     # unreadable: the copy step will report it
    for s in sorted(candidates, key=lambda s: s.path.name.casefold() != f.name.casefold()):
        with contextlib.suppress(OSError):
            if saved_sample(s) == wanted:
                return s
    return None


def choose_places(new: list[PhoneFile], files: list[PhoneFile], dest: Path, by_date: bool) -> list[tuple[PhoneFile, Path]]:
    """Pick a free place for every new file. An existing file is never replaced."""
    oldest: dict[tuple[str, str], float] = {}
    for f in files:
        oldest[f.group] = min(f.mtime, oldest.get(f.group, f.mtime))
    groups = defaultdict(list)
    for f in new:
        groups[f.group].append(f)

    places, used = [], set()
    for key, members in groups.items():
        month = datetime.fromtimestamp(oldest[key]).strftime("%Y/%Y-%m") if by_date else None
        number = 1
        while True:
            paths = []
            for f in members:
                stem, ext = os.path.splitext(f.flat_name if by_date else f.name)
                name = stem + (f"_{number}" if number > 1 else "") + ext
                paths.append(dest / (month if by_date else f.folder) / name)
            if not any(p.exists() or str(p).casefold() in used for p in paths):
                break
            number += 1
        used.update(str(p).casefold() for p in paths)
        places += zip(members, paths)
    return places


@dataclass
class Plan:
    files: list[PhoneFile]                 # everything in the camera roll
    unreadable: list[str]                  # camera roll entries the iPhone did not let us read
    saved: dict[PhoneFile, Path]           # where the copy of each file is
    new: list[tuple[PhoneFile, Path]]      # what to copy, and to where


async def check(dest: Path, also_check: list[Path], by_date: bool) -> Plan:
    index = SavedIndex()
    found = index.add_folder(dest) if dest.is_dir() else 0
    print(f"Destination: {dest} ({found} files there now)")
    for folder in also_check:
        found = index.add_folder(folder)
        if found:
            print(f"Also checking: {folder} ({found} files)")

    print("Connecting to the iPhone (unlock it, and tap Trust if it asks)...")
    async with iphone() as afc:
        files, unreadable = await scan_phone(afc)
        saved, new = {}, []
        for n, f in enumerate(files, 1):
            match = await find_copy(afc, f, index)
            if match:
                saved[f] = match
            else:
                new.append(f)
            progress(f"Comparing with earlier copies... {n} of {len(files)}", done=n == len(files))

    others = Counter(f.ext.upper() or "no ending" for f in files if f.kind == "other")
    kinds = Counter(f.kind for f in files)
    detail = f" ({', '.join(f'{ext} {n}' for ext, n in others.most_common(5))})" if others else ""
    print(f"\nOn the iPhone: {len(files)} files")
    print(f"  Photos: {kinds['photo']}   Videos: {kinds['video']}   Other: {kinds['other']}{detail}")
    print("  (A Live Photo counts as one photo and one short video.)")
    if unreadable:
        print(f"  {len(unreadable)} more could not be read, e.g. {unreadable[0]}")
    print(f"Already copied: {len(saved)} files")
    where = Counter(s.root for s in saved.values())
    if len(where) > 1 or (where and dest.resolve() not in where):
        for root, n in where.most_common():
            print(f"  {n} in {root}")
    if files and not index.total:
        print("  No earlier files were found there, so everything counts as new.")
        print("  If you expected your earlier photos in this folder, answer n and check the folder path.")
    return Plan(files, unreadable, {f: s.path for f, s in saved.items()}, choose_places(new, files, dest, by_date))


def show_new(plan: Plan) -> int:
    """Print what would be copied. Returns the number of bytes."""
    files = [f for f, _ in plan.new]
    need = sum(f.size for f in files)
    first, last = (datetime.fromtimestamp(pick(f.mtime for f in files)).strftime("%Y-%m-%d") for pick in (min, max))
    print(f"New: {len(files)} files, {human(need)} ({count_kinds(files)}), dated {first} to {last}")
    renamed = [(f, p) for f, p in plan.new if p.name not in (f.name, f.flat_name)]
    if renamed:
        f, p = renamed[0]
        print(f"  Name already used by a different file: {len(renamed)}. Both files are kept, and the new one")
        print(f"  gets a number, e.g. {f.name} is saved as {p.name}")
    return need


# ---------------------------------------------------------------- step 2: copy

async def copy_file(afc, f: PhoneFile, out: Path, tick) -> str:
    """Copy one file and check it. Returns its SHA-256. The final name appears only when it is complete."""
    part = out.with_name(out.name + ".part")
    sha, left = hashlib.sha256(), f.size
    try:
        with open(part, "wb") as fh:
            async with opened(afc, f) as handle:
                while left:
                    data = await phone(afc.fread(handle, min(CHUNK, left)))
                    if not data:
                        break
                    fh.write(data)
                    sha.update(data)
                    left -= len(data)
                    tick(len(data))
        now = await phone(afc.stat(f.path))
        if left or now["st_size"] != f.size or part.stat().st_size != f.size:
            raise OSError("the file changed on the iPhone or arrived incomplete")
        os.utime(part, (f.mtime, f.mtime))
        if out.exists():
            raise FileExistsError(f"{out} already exists")
        os.rename(part, out)
    except BaseException:
        with contextlib.suppress(OSError):
            part.unlink()
        raise
    return sha.hexdigest()


async def copy_new(plan: Plan, dest: Path) -> int:
    total = sum(f.size for f, _ in plan.new)
    received, copied, failed, stopped, start = 0, 0, [], "", time.monotonic()

    def tick(n: int) -> None:
        nonlocal received
        received += n
        rate = received / max(time.monotonic() - start, 0.001)
        progress(f"Copying {min(copied + len(failed) + 1, len(plan.new))} of {len(plan.new)}: {human(received)} of "
                 f"{human(total)}, {human(rate)}/s, {max(total - received, 0) / rate / 60:.0f} min left")

    dest.mkdir(parents=True, exist_ok=True)
    with create_manifest(dest) as mf:
        rows = csv.writer(mf)
        rows.writerow(["iphone_path", "saved_as", "size_bytes", "sha256", "status"])
        rows.writerows([f.path, path, f.size, "", "already copied"] for f, path in plan.saved.items())
        rows.writerows([path, "", "", "", "NOT READABLE on the iPhone"] for path in plan.unreadable)
        async with iphone() as afc:
            for f, out in plan.new:
                try:
                    if not dest.is_dir():
                        raise FileNotFoundError(dest)
                    out.parent.mkdir(parents=True, exist_ok=True)
                    digest = await copy_file(afc, f, out, tick)
                except PhoneGone:
                    stopped = "The iPhone stopped answering. Check the cable and unlock the iPhone."
                    break
                except (OSError, pmd_exc.PyMobileDevice3Exception) as exc:
                    if not dest.is_dir():
                        stopped = "The destination folder is no longer there. Check that the drive is connected."
                        break
                    if exc.__class__ is OSError and exc.errno == errno.ENOSPC:
                        stopped = "The destination is full."
                        break
                    failed.append((f, exc))
                    rows.writerow([f.path, out, f.size, "", f"FAILED: {exc}"])
                else:
                    copied += 1
                    plan.saved[f] = out
                    rows.writerow([f.path, out, f.size, digest, "copied"])
                mf.flush()
    progress(f"Copied {copied} of {len(plan.new)} new files.", done=True)

    if stopped:
        print(f"{stopped}\nThen run the same command again: finished files are skipped and it carries on from here.")
        return 2
    missing = [f for f in plan.files if f not in plan.saved or not is_complete(plan.saved[f], f.size)]
    print(f"List of all files: {mf.name}")
    if missing or plan.unreadable:
        print(f"NOT complete: {len(missing) + len(plan.unreadable)} iPhone files are not copied. Run it again to "
              "retry, and do not delete anything from the iPhone yet.")
        for f, exc in failed[:10]:
            print(f"  {f.path}: {exc}")
        return 1
    print(f"Done. All {len(plan.files)} files from the iPhone's camera roll are copied.")
    if any(f.ext.upper() == ".AAE" for f in plan.files):
        print("Photos you edited on the iPhone are there as the original plus an .AAE edit file, not as the edited picture.")
    print("Nothing was deleted from the iPhone. Open a few of the new photos and videos before you delete any there,")
    print("and eject an external drive in Finder before you unplug it.")
    return 0


def create_manifest(dest: Path):
    """Open a new manifest file. Mode "x" refuses to touch an existing one."""
    name = f"manifest_{datetime.now():%Y%m%d_%H%M%S}"
    number = 1
    while True:
        try:
            return open(dest / (name + (f"_{number}" if number > 1 else "") + ".csv"), "x", newline="", encoding="utf-8")
        except FileExistsError:
            number += 1


def is_complete(path: Path, size: int) -> bool:
    try:
        return path.stat().st_size == size
    except OSError:
        return False


# ---------------------------------------------------------------- start

def keep_mac_awake() -> None:
    if sys.platform == "darwin":
        with contextlib.suppress(OSError):
            subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])


def run(args) -> int:
    dest = Path(args.dest).expanduser()
    if not dest.parent.is_dir():
        print(f"Folder not found: {dest.parent}\nIs the drive connected, and is the path spelled correctly?")
        return 2
    also_check = [Path(p).expanduser() for p in args.also_check]
    for folder in also_check:
        if not folder.is_dir():
            print(f"Folder not found: {folder}")
            return 2

    print(f"iPhone copy, version {VERSION}")
    plan = asyncio.run(check(dest, also_check, args.by_date))
    if not plan.new:
        print("Nothing new to copy." if plan.files else "The iPhone's camera roll is empty over the cable. "
              "If you expected photos: are the originals only in iCloud?")
        return 1 if plan.unreadable else 0
    need = show_new(plan)
    free = shutil.disk_usage(dest if dest.is_dir() else dest.parent).free
    print(f"Free space: {human(free)}")
    if need > free:
        print("Not enough free space. Nothing was copied.")
        return 3
    if args.dry_run:
        print("Check only. Nothing was copied.")
        return 0
    if not args.yes:
        try:
            answer = input(f"\nCopy the {len(plan.new)} new files now? Type y and press Enter: ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Nothing was copied.")
            return 0
    return asyncio.run(copy_new(plan, dest))


def main() -> int:
    ap = argparse.ArgumentParser(description="Copy only the new photos and videos from an iPhone to a Mac or SSD.")
    ap.add_argument("dest", metavar="FOLDER", help='where to save new files, e.g. "/Volumes/MySSD/iPhone" or ~/Pictures/iPhone')
    ap.add_argument("--also-check", action="append", default=[], metavar="FOLDER",
                    help="another folder that may already hold copies (can be used more than once)")
    ap.add_argument("--by-date", action="store_true", help="save new files in YYYY/YYYY-MM folders")
    ap.add_argument("--dry-run", action="store_true", help="only check; copy nothing")
    ap.add_argument("--yes", action="store_true", help="copy without asking first")
    args = ap.parse_args()
    logging.getLogger("asyncio").setLevel(logging.CRITICAL)   # library noise; real problems are reported below
    keep_mac_awake()
    try:
        return run(args)
    except KeyboardInterrupt:
        print("\nStopped. Files that were already copied are safe. Run the same command again to carry on.")
        return 130
    except PhoneGone:
        print("\nThe iPhone stopped answering. Check the cable, unlock the iPhone and run this again.")
    except (pmd_exc.NoDeviceConnectedError, pmd_exc.DeviceNotFoundError):
        print("No iPhone found. Check the cable, unlock the iPhone and run this again.")
    except pmd_exc.PasswordRequiredError:
        print("The iPhone is locked. Unlock it and run this again.")
    except (pmd_exc.NotTrustedError, pmd_exc.NotPairedError, pmd_exc.PairingError):
        print("The iPhone does not trust this Mac yet. Unlock it, tap Trust and run this again.")
    except pmd_exc.PyMobileDevice3Exception as exc:
        print(f"\nThe iPhone reported a problem ({type(exc).__name__}: {exc}).\nUnplug it, plug it in again, unlock it "
              "and run this again.")
    except PermissionError as exc:
        print(f"\nmacOS did not allow access to {exc.filename}.\nIn System Settings > Privacy & Security > Files & Folders, "
              "turn on Removable Volumes for Terminal\n(if it is not listed there, use Full Disk Access). Then quit "
              "Terminal, open it again and run this again.")
    except OSError as exc:
        print(f"\nProblem with the destination: {exc}\nCheck that the drive is connected, then run this again.")
    return 2


if __name__ == "__main__":
    sys.exit(main())
