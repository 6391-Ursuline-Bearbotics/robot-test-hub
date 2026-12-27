"""Find robot USB sticks with logs so a student can import them with one button.

Lists removable drives (Windows drive type "removable"; /Volumes or /media mounts
elsewhere), looks for .wpilog and .wpilogxz files near the top of each drive (bounded scan), and
counts the ones that look new: no earlier import with the same file name and size.
That count is only for the banner; the import itself identifies files by content
hash, so a renamed or repeated file is never imported twice. Read-only: nothing on
the drive is changed.
"""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time

MAX_DEPTH = 3
MAX_ENTRIES = 5000
CACHE_SECONDS = 4.0
SUFFIXES = ('.wpilog', '.wpilogxz')


TEST_DRIVES_ENV = 'ROBOT_TEST_HUB_USB_DRIVES'


def removable_drives():
    """[(root Path, label)] for removable drives currently mounted.

    For tests and demos, ROBOT_TEST_HUB_USB_DRIVES (folders separated by the OS path
    separator) is used instead of real drives.
    """
    override = os.environ.get(TEST_DRIVES_ENV)
    if override:
        return [(Path(p), 'TEST') for p in override.split(os.pathsep) if p and Path(p).is_dir()]
    if os.name == 'nt':
        import ctypes
        kernel = ctypes.windll.kernel32
        mask = kernel.GetLogicalDrives()
        drives = []
        for index in range(26):
            if not mask & (1 << index):
                continue
            root = f'{chr(65 + index)}:\\'
            if kernel.GetDriveTypeW(ctypes.c_wchar_p(root)) != 2:  # DRIVE_REMOVABLE
                continue
            name = ctypes.create_unicode_buffer(261)
            ok = kernel.GetVolumeInformationW(ctypes.c_wchar_p(root), name, 261, None, None, None, None, 0)
            drives.append((Path(root), name.value if ok else ''))
        return drives
    bases = [Path('/Volumes')] if sys.platform == 'darwin' else [Path('/media'), Path('/run/media')]
    found = []
    for base in bases:
        try:
            for child in base.iterdir():
                for mount in ([child] if sys.platform == 'darwin' else [child, *child.iterdir()] if child.is_dir() else []):
                    if mount.is_dir() and os.path.ismount(mount):
                        found.append((mount, mount.name))
        except OSError:
            continue
    return found


def scan(root):
    """[(path, size)] of .wpilog/.wpilogxz files within MAX_DEPTH levels of root (bounded)."""
    logs, seen, stack = [], 0, [(Path(root), 0)]
    while stack and seen < MAX_ENTRIES:
        folder, depth = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            seen += 1
            if seen >= MAX_ENTRIES:
                break
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir() and depth < MAX_DEPTH and not entry.name.startswith(('.', '$')) \
                        and entry.name != 'System Volume Information':
                    stack.append((Path(entry.path), depth + 1))
                elif entry.is_file() and entry.name.lower().endswith(SUFFIXES):
                    size = entry.stat().st_size
                    if size > 0:
                        logs.append((Path(entry.path), size))
            except OSError:
                continue
    return sorted(logs)


def _imported(catalog):
    """{(original file name, size)} already imported, read-only."""
    if not catalog.exists():
        return set()
    try:
        with closing(sqlite3.connect(catalog.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            db.execute('PRAGMA query_only=ON')
            return {(name, size) for name, size in db.execute(
                'SELECT r.original_name, a.size_bytes FROM import_requests r JOIN import_artifacts a ON a.sha256=r.artifact_sha256')}
    except sqlite3.Error:
        return set()


class UsbWatcher:
    """Cached drive listing for the home page (scans at most every CACHE_SECONDS)."""
    def __init__(self, root, *, drives=removable_drives, clock=time.monotonic):
        self.root, self.drives, self.clock = Path(root), drives, clock
        self.lock = threading.Lock()
        self.cached, self.at = None, None

    def status(self):
        with self.lock:
            now = self.clock()
            if self.cached is not None and now - self.at < CACHE_SECONDS:
                return self.cached
            imported = _imported(self.root / 'catalog.sqlite3')
            result = []
            for root, label in self.drives():
                logs = scan(root)
                if not logs:
                    continue
                new = [p for p, size in logs if (p.name, size) not in imported]
                result.append({'drive': str(root), 'label': label or None, 'logs': len(logs), 'new': len(new),
                               'bytes': sum(size for _, size in logs)})
            self.cached, self.at = {'drives': result}, now
            return self.cached

    def forget(self):
        with self.lock:
            self.cached = None
