#!/usr/bin/env python3
"""Move completed single-file pyLoad packages into GameVault's files folder.

pyLoad downloads into /gamevault/staging/<package>/<file>; GameVault indexes
/gamevault/files. The downloader writes <name>.chunk0/.chunks while a file is
in flight and renames the completed file to its real name at the end. This
watcher waits for a package containing exactly one completed file (no chunk
files, stable size across two polls), names it after the package folder plus
the file's extension, atomically moves it into /gamevault/files, and removes
the empty package folder. Multi-file packages and name collisions are left for
manual handling.
"""

import os
import re
import shutil
import signal
import sys
import time
from pathlib import Path

STAGING = Path(os.environ.get("HANDOFF_STAGING", "/gamevault/staging"))
FILES = Path(os.environ.get("HANDOFF_FILES", "/gamevault/files"))
INTERVAL = float(os.environ.get("HANDOFF_INTERVAL", "10"))

CHUNK_RE = re.compile(r"\.chunk\d+$|\.chunks$")
ILLEGAL_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
SUPPORTED_EXT = {
    ".7z", ".xz", ".bz2", ".gz", ".tar", ".zip", ".wim", ".ar", ".arj",
    ".cab", ".chm", ".cpio", ".cramfs", ".dmg", ".hfs", ".ihex", ".iso",
    ".lzh", ".lzma", ".mbr", ".msi", ".nsis", ".rar", ".rpm", ".squashfs",
    ".udf", ".vdi", ".vhd", ".vmdk", ".xar", ".z", ".exe", ".sh", ".appimage",
}

seen = {}
running = True


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + msg, flush=True)


def safe_name(package_name, ext):
    base = ILLEGAL_RE.sub("-", package_name).strip(" .")
    if not base:
        base = "game"
    lower = base.lower()
    if any(lower.endswith(e) for e in SUPPORTED_EXT):
        name = base
    else:
        name = base + ext
    # stay well below NAME_MAX (255 bytes) for the file name
    raw = name.encode("utf-8")
    if len(raw) > 200:
        stem, dot, suffix = name.rpartition(".")
        if dot:
            budget = 200 - len(suffix.encode("utf-8")) - 1
            stem = stem.encode("utf-8")[: max(1, budget)].decode("utf-8", "ignore")
            name = stem.rstrip(" .") + "." + suffix
        else:
            name = raw[:200].decode("utf-8", "ignore").rstrip(" .")
    return name


def candidates(package_dir):
    files = []
    chunk = False
    for entry in package_dir.iterdir():
        if entry.is_symlink() or not entry.is_file():
            continue
        if entry.name.startswith("."):
            continue
        if CHUNK_RE.search(entry.name):
            chunk = True
            continue
        files.append(entry)
    return files, chunk


def scan_once():
    if not STAGING.is_dir() or not FILES.is_dir():
        return
    for package_dir in sorted(STAGING.iterdir()):
        if not package_dir.is_dir() or package_dir.name.startswith("."):
            continue
        try:
            files, chunk = candidates(package_dir)
        except OSError as exc:
            log(f"skip {package_dir.name}: {exc}")
            continue
        if chunk or len(files) != 1:
            for f in files:
                seen.pop(str(f), None)
            continue
        src = files[0]
        ext = src.suffix.lower()
        if ext not in SUPPORTED_EXT:
            seen.pop(str(src), None)
            continue
        try:
            size = src.stat().st_size
        except OSError:
            continue
        if size <= 0:
            continue
        key = str(src)
        previous = seen.get(key)
        if previous != size:
            seen[key] = size
            continue
        dest = FILES / safe_name(package_dir.name, src.suffix)
        if dest.exists():
            log(f"skip {package_dir.name}/{src.name}: destination exists: {dest.name}")
            continue
        try:
            os.replace(src, dest)
            os.chmod(dest, 0o644)
            seen.pop(key, None)
            try:
                package_dir.rmdir()
            except OSError:
                pass
            log(f"moved {package_dir.name}/{src.name} -> files/{dest.name} ({size} bytes)")
        except OSError as exc:
            log(f"failed to move {package_dir.name}/{src.name}: {exc}")


def main():
    def stop(_signum, _frame):
        global running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log(f"watching {STAGING} -> {FILES} every {INTERVAL:g}s")
    while running:
        scan_once()
        time.sleep(INTERVAL)
    log("stopped")


if __name__ == "__main__":
    main()
