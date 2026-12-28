# iphone-photo-dump

Copy the photos and videos from your iPhone to an external SSD, or to your Mac, over the USB cable. Run it again later and it copies **only what is new**.

One Python script for macOS. No iCloud, no conversion to other formats.

## What it does

- **Copies the original files** (HEIC, JPG, MOV, ...) byte for byte and keeps their dates.
- **Skips what you already have.** It compares file size and contents, not names, so photos you moved or renamed are recognised.
- **Never deletes or changes anything on the iPhone.**
- **Never overwrites your files.** If a different file already has the name, the new one is saved as `IMG_0001_2.HEIC`.
- **Asks first.** It shows how many files are new and waits for your `y`.
- **Carries on after an interruption.** If the cable comes loose, run the same command again.

## Install

You need a Mac with Python 3.9 or newer. Download `iphone_copy.py`, then run this in Terminal:

```bash
pip3 install pymobiledevice3
```

If pip answers `externally-managed-environment`, use a virtual environment:

```bash
python3 -m venv ~/iphone-photo-dump-env
source ~/iphone-photo-dump-env/bin/activate
pip install pymobiledevice3
```

Run the `source` line again whenever you open a new Terminal window.

## Use

1. Connect the iPhone with a cable, unlock it and tap **Trust** if it asks.
2. Close Photos and Image Capture.
3. In Terminal, go to the folder with the script and run one of these:

```bash
# to an external SSD
python3 iphone_copy.py "/Volumes/MySSD/iPhone"

# to the Mac
python3 iphone_copy.py ~/Pictures/iPhone
```

Replace `MySSD` with the name of your drive in Finder. Keep the quotes if the name contains spaces.

| Option | What it does |
|---|---|
| `--dry-run` | Only check. Copies nothing. |
| `--by-date` | Save new files in `YYYY/YYYY-MM` folders. |
| `--also-check FOLDER` | Look for earlier copies in another folder too. |
| `--yes` | Copy without asking. |

## Before you delete anything from the iPhone

Wait for the line `Done. All ... files`, then open some of the copied photos and videos. Also know these limits:

- **iCloud-only photos are not copied.** With "Optimize iPhone Storage" on, some originals are not on the phone. Choose "Download and Keep Originals" first (Settings > your name > iCloud > Photos).
- **Edited photos arrive as the unedited original** plus a small `.AAE` edit file, not as the edited picture.
- **Large files are compared by size and by their first and last 64 KB**, not by every byte.
- With iCloud Photos on, deleting a photo on the iPhone also deletes it from iCloud and your other devices.
- One copy is not a backup. Keep a second one.

## Good to know

- A Live Photo is saved as a photo plus a short `.MOV`, so file counts differ from the Photos app.
- Each run that copies something writes a `manifest_*.csv` list in the destination folder. It contains your file names and folder paths, so look at it before sharing it.

## Tests

The tests use a simulated iPhone and temporary folders. They never touch a real phone.

```bash
pip install -r requirements.txt pytest
python -m pytest tests
```

## Credits and licence

The connection to the iPhone is made by [pymobiledevice3](https://github.com/doronz88/pymobiledevice3). This project is licensed under GPL-3.0; see `LICENSE`.

Not affiliated with Apple. Use at your own risk, and check your copies.
