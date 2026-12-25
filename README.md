# ZKTeco K40 Backup Toolkit

Two small Python tools for working with a ZKTeco K40 `backupdata.dat` file:

| Tool | What it does |
|------|--------------|
| `zkt_backup.py` | Unpacks a `backupdata.dat` into plain files, and repacks them into a `.dat` the device can restore. |
| `zkt_editor.py` | A local web app (Flask) for fixing attendance punches in the backup's database: wrong times, missing punches, duplicates, future-dated entries. |

Typical use: **take a backup from the device → fix the wrong punches in your browser → download the repacked `.dat` → restore it.**

---

## Requirements

- Python 3.8+
- `zkt_backup.py` uses only the standard library.
- `zkt_editor.py` needs Flask:

```bash
pip install flask
```

Keep both scripts in the **same folder**. The editor imports `zkt_backup.py`.

---

## Quick start

```bash
# 1. Open the editor on your backup (it unpacks automatically on first run)
python3 zkt_editor.py backupdata.dat

# 2. Open http://127.0.0.1:5000 in your browser and fix the punches

# 3. Click "Download repacked .dat" (top right)

# 4. Restore the downloaded file to the device
```

On first run the editor creates a folder next to your file (`backupdata_work/`) and works inside it. Run the same command again later and it resumes where you left off, with your edit history intact.

---

## How it fits together

```
backupdata.dat ──unpack──► backupdata_work/
                              ├── header.bin        container header, kept verbatim
                              ├── manifest.json     file order, permissions, owners
                              ├── files/
                              │     ├── ZKConfig.cfg
                              │     └── mnt/mtdblock/data/ZKDB.db   ◄── zkt_editor.py edits this
                              ├── ZKDB.db.orig      pristine copy (made by the editor)
                              └── audit.db          change history (made by the editor)
                                         │
new_backupdata.dat ◄──────repack─────────┘
```

`audit.db` and `ZKDB.db.orig` sit outside `files/`, so they are never packed into the `.dat`.

---

## The backup file format

Reverse-engineered from a real K40 backup:

| Offset | Content |
|--------|---------|
| `0x000` | `ZK format 1.0.0.0` |
| `0x020` | Device serial number (ASCII) |
| `0x0A0` | Backup timestamp (ISO 8601) |
| `0x420` | Inner file name (`backupdata.dat`) |
| `0xC20` | A gzip stream (mtime 0, OS byte 3) holding a tar archive |

The tar archive contains:

- `mnt/mtdblock/data//ZKDB.db`, the device database (SQLite 3)
- `ZKConfig.cfg`, the device configuration

Punches are in the `ATT_LOG` table. `Verify_Time` is local-time text (`YYYY-MM-DDTHH:MM:SS`). `Status` is `0` check-in, `1` check-out, `2` break-out, `3` break-in, `4` OT-in, `5` OT-out.

---

## `zkt_backup.py`: unpack and repack

```bash
python3 zkt_backup.py info    backupdata.dat           # show header + file list
python3 zkt_backup.py unpack  backupdata.dat  work/    # extract to work/
python3 zkt_backup.py repack  work/  new_backupdata.dat
python3 zkt_backup.py verify  backupdata.dat           # unpack + repack round-trip check
```

- `repack` stamps the header with the current time. Add `--keep-timestamp` to keep the original.
- `unpack` refuses to write into a non-empty folder unless you pass `--force`.
- You can edit anything in `work/files/` (for example `ZKConfig.cfg`, or the database with `sqlite3`) before repacking.
- `verify` rebuilds the header and tar payload and confirms they match the original byte for byte. The gzip layer is recompressed, so the final `.dat` is not byte-identical, but it decompresses to the same contents.

---

## `zkt_editor.py`: the punch editor

```bash
python3 zkt_editor.py backupdata.dat              # or an already-unpacked folder
python3 zkt_editor.py backupdata.dat --port 8080  # different port
```

### Tabs

- **Punches**: list and filter by employee, name or PIN search, date range, punch type and problem. Edit, add or delete punches.
- **Daily view**: one employee's punches per day with first punch, last punch and the span in hours. Click a punch to edit it.
- **History**: every change made, with timestamp and your note. **Undo** reverts any one change.

### Problem filters

| Flag | Meaning |
|------|---------|
| **future** | Dated after now, usually a wrong device clock. |
| **repeat tap** | Within 2 minutes of the same person's previous punch. Only the extra taps are flagged. |
| **odd day** | An odd number of distinct punches that day, which suggests a missing in or out. A burst of repeat taps counts once. |

Use these to find the punches that cost money, then fix them in the edit dialog.

### Safety features

- A pristine copy of the database is saved as `ZKDB.db.orig` the first time you run the editor.
- All changes are logged to `audit.db` and are undoable from the History tab.
- The server listens on `127.0.0.1` only, and changes need a token that is regenerated on every run.
- "Download repacked .dat" runs a database integrity check first.

---

## Typical workflow

1. **Back up** the device and keep the original file untouched.
2. Run `python3 zkt_editor.py backupdata.dat`.
3. In **Punches**, choose *Problems → Future-dated* or *Odd punches in a day* to find suspect punches.
4. Fix, add or delete punches. Add a note explaining each change so the History tab stays useful.
5. Click **Download repacked .dat**.
6. Restore the downloaded file to the device.

---

## Important notes

- **Keep the original `.dat`.** Always work on a copy and test a restore on a spare device if you can.
- **Time zone.** Punch times are stored without a time zone. Enter corrections in the same local time the device shows.
- **Restoring is not the same as correcting your payroll data.** If your software has already pulled the old punches from the device, correct them there too. Editing the backup only changes what a restore puts back on the device.
- **Don't edit the serial number** in the header. The device probably checks it on restore.
- **Hand-editing the database.** Keep the schema unchanged. The device expects its own table layout.
- **Tested scope.** The tools were developed against one K40 backup (format `1.0.0.0`). Other firmware versions or models may differ. `verify` will tell you whether a given file round-trips cleanly. The repacked file has not been restored onto a physical device.

---

## Troubleshooting

| Problem | Fix |
|---------|-----|
| `not a ZK backup (bad magic …)` | The file isn't a `ZK format` backup, or it is damaged or encrypted. |
| `no gzip stream at 0xc20` | A different container version. Run `info` and compare the header layout. |
| `ModuleNotFoundError: flask` | Run `pip install flask`. |
| `bad token - reload the page` | You restarted the server. Refresh the browser tab. |
| `no database at …` | Pass the `.dat`, or a folder created by `zkt_backup.py unpack`. |
| Port already in use | Use `--port 8080` (or any free port). |
