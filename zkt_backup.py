#!/usr/bin/env python3
"""
zkt_backup.py - unpack / repack ZKTeco (K40 family) "backupdata.dat" files.

Container layout (reverse-engineered from a real K40 backup):

    0x000  "ZK format 1.0.0.0"            format tag
    0x020  device serial number (ASCII)
    0x0A0  backup timestamp (ISO 8601, ASCII)
    0x420  inner file name ("backupdata.dat")
    0x820  small flags (01 .. 01)
    ...    (all of the above is a fixed 0xC20-byte zero-padded header)
    0xC20  gzip stream (mtime=0, xfl=2, os=3)
              -> a tar archive containing
                   mnt/mtdblock/data//ZKDB.db   (device database, sqlite-like/ZK DB)
                   ZKConfig.cfg                 (device configuration)

Usage:
    python3 zkt_backup.py unpack backupdata.dat  workdir/
    ... edit files inside workdir/files/ ...
    python3 zkt_backup.py repack workdir/ new_backupdata.dat [--keep-timestamp]
    python3 zkt_backup.py info   backupdata.dat
    python3 zkt_backup.py verify backupdata.dat     # unpack+repack round-trip check

workdir/ contains:
    header.bin      the raw 0xC20-byte container header (kept verbatim)
    manifest.json   header fields + tar member metadata (order, mode, uid, ...)
    files/          the extracted payload files (edit these)
"""
import argparse
import datetime
import io
import json
import os
import sys
import tarfile
import tempfile
import zlib

HEADER_SIZE = 0xC20
MAGIC = b"ZK format"
SERIAL_OFF, SERIAL_LEN = 0x20, 0x20
TIME_OFF, TIME_LEN = 0xA0, 0x20
FMT_OFF, FMT_LEN = 0x00, 0x20
NAME_OFF, NAME_LEN = 0x420, 0x20


def _cstr(b):
    return b.split(b"\0", 1)[0].decode("ascii", "replace")


def read_container(path):
    data = open(path, "rb").read()
    if not data.startswith(MAGIC):
        raise SystemExit(f"{path}: not a ZK backup (bad magic {data[:9]!r})")
    if data[HEADER_SIZE:HEADER_SIZE + 2] != b"\x1f\x8b":
        raise SystemExit(f"{path}: no gzip stream at 0x{HEADER_SIZE:x}")
    header = data[:HEADER_SIZE]
    d = zlib.decompressobj(31)
    tar_bytes = d.decompress(data[HEADER_SIZE:])
    if not d.eof:
        raise SystemExit("gzip stream is truncated/corrupt")
    if d.unused_data:
        print(f"warning: {len(d.unused_data)} unexpected trailing bytes ignored",
              file=sys.stderr)
    return header, data[HEADER_SIZE:HEADER_SIZE + 10], tar_bytes


def header_fields(h):
    return {
        "format": _cstr(h[FMT_OFF:FMT_OFF + FMT_LEN]),
        "serial": _cstr(h[SERIAL_OFF:SERIAL_OFF + SERIAL_LEN]),
        "timestamp": _cstr(h[TIME_OFF:TIME_OFF + TIME_LEN]),
        "inner_name": _cstr(h[NAME_OFF:NAME_OFF + NAME_LEN]),
    }


def safe_member_path(root, name):
    """Map a tar member name to a path under root, refusing path escapes."""
    rel = os.path.normpath(name.lstrip("/"))
    if rel.startswith("..") or os.path.isabs(rel):
        raise SystemExit(f"unsafe path in archive: {name!r}")
    return os.path.join(root, rel)


def cmd_info(a):
    header, gzhdr, tar_bytes = read_container(a.backup)
    for k, v in header_fields(header).items():
        print(f"{k:11}: {v}")
    print(f"gzip header: {gzhdr.hex(' ')}  tar size: {len(tar_bytes)}")
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as t:
        for m in t:
            print(f"  {m.mode:04o} {m.uid}/{m.gid} {m.size:>10} "
                  f"{datetime.datetime.fromtimestamp(m.mtime, datetime.timezone.utc):%Y-%m-%d %H:%M:%S}Z  {m.name}")


def cmd_unpack(a):
    header, gzhdr, tar_bytes = read_container(a.backup)
    out = a.outdir
    if os.path.exists(out) and os.listdir(out) and not a.force:
        raise SystemExit(f"{out} is not empty (use --force to overwrite)")
    files_dir = os.path.join(out, "files")
    os.makedirs(files_dir, exist_ok=True)
    members = []
    # tarfile's format sniffing is unreliable; read the magic of the first header
    fmt = tarfile.GNU_FORMAT if tar_bytes[257:265] == b"ustar  \0" else tarfile.USTAR_FORMAT
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as t:
        for m in t:
            if not m.isreg():
                raise SystemExit(f"unsupported member type for {m.name!r}")
            dest = safe_member_path(files_dir, m.name)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as f:
                f.write(t.extractfile(m).read())
            members.append({
                "name": m.name, "mode": m.mode, "uid": m.uid, "gid": m.gid,
                "uname": m.uname, "gname": m.gname, "mtime": m.mtime,
            })
    with open(os.path.join(out, "header.bin"), "wb") as f:
        f.write(header)
    manifest = {
        "header": header_fields(header),
        "gzip_header_hex": gzhdr.hex(),
        "tar_format": fmt,
        "members": members,
    }
    with open(os.path.join(out, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=2)
    print(f"unpacked {len(members)} files to {files_dir}")
    for m in members:
        print("  ", m["name"])


def build_tar(workdir, manifest):
    files_dir = os.path.join(workdir, "files")
    buf = io.BytesIO()
    fmt = manifest.get("tar_format", tarfile.GNU_FORMAT)
    with tarfile.open(fileobj=buf, mode="w", format=fmt) as t:
        for m in manifest["members"]:
            src = safe_member_path(files_dir, m["name"])
            if not os.path.isfile(src):
                raise SystemExit(f"missing file for manifest entry: {src}")
            ti = tarfile.TarInfo(m["name"])
            ti.size = os.path.getsize(src)
            ti.mode, ti.uid, ti.gid = m["mode"], m["uid"], m["gid"]
            ti.uname, ti.gname, ti.mtime = m["uname"], m["gname"], m["mtime"]
            with open(src, "rb") as f:
                t.addfile(ti, f)
        end = buf.tell()  # end of last member's padded data
    # The device writes just two zero end-blocks, not Python's 10240-byte record padding.
    return buf.getvalue()[:end + 1024]


def build_container(workdir, keep_timestamp=True):
    manifest = json.load(open(os.path.join(workdir, "manifest.json")))
    header = bytearray(open(os.path.join(workdir, "header.bin"), "rb").read())
    if len(header) != HEADER_SIZE:
        raise SystemExit("header.bin has the wrong size")
    if not keep_timestamp:
        ts = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S").encode()
        header[TIME_OFF:TIME_OFF + TIME_LEN] = ts.ljust(TIME_LEN, b"\0")
    tar_bytes = build_tar(workdir, manifest)
    # gzip stream with the same header the device writes: mtime=0, xfl=2, os=3
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    raw = c.compress(tar_bytes) + c.flush()
    gz = (bytes.fromhex(manifest["gzip_header_hex"]) + raw +
          (zlib.crc32(tar_bytes) & 0xFFFFFFFF).to_bytes(4, "little") +
          (len(tar_bytes) & 0xFFFFFFFF).to_bytes(4, "little"))
    return bytes(header) + gz, tar_bytes


def cmd_repack(a):
    blob, tar_bytes = build_container(a.workdir, keep_timestamp=a.keep_timestamp)
    with open(a.output, "wb") as f:
        f.write(blob)
    print(f"wrote {a.output} ({len(blob)} bytes, tar {len(tar_bytes)} bytes)")


def cmd_verify(a):
    orig_header, _, orig_tar = read_container(a.backup)
    with tempfile.TemporaryDirectory() as td:
        a2 = argparse.Namespace(backup=a.backup, outdir=td, force=True)
        cmd_unpack(a2)
        blob, tar_bytes = build_container(td, keep_timestamp=True)
        p = os.path.join(td, "re.dat")
        open(p, "wb").write(blob)
        h2, _, t2 = read_container(p)
    ok_h, ok_t = h2 == orig_header, t2 == orig_tar
    print(f"header identical: {ok_h}\ntar payload identical: {ok_t}")
    if not (ok_h and ok_t):
        sys.exit(1)
    print("round-trip OK")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("info"); p.add_argument("backup"); p.set_defaults(f=cmd_info)
    p = sub.add_parser("verify"); p.add_argument("backup"); p.set_defaults(f=cmd_verify)
    p = sub.add_parser("unpack"); p.add_argument("backup"); p.add_argument("outdir")
    p.add_argument("--force", action="store_true"); p.set_defaults(f=cmd_unpack)
    p = sub.add_parser("repack"); p.add_argument("workdir"); p.add_argument("output")
    p.add_argument("--keep-timestamp", action="store_true",
                   help="keep the original timestamp in the header (default: set to now)")
    p.set_defaults(f=cmd_repack)
    a = ap.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
