from __future__ import annotations

import csv
import ctypes
from ctypes import wintypes
import fnmatch
import gzip
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import stat as statmod
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from PySide6.QtCore import (
    QEasingCurve,
    QObject,
    QPointF,
    QRectF,
    QSettings,
    QStandardPaths,
    QThread,
    QTimer,
    Qt,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QIcon, QKeySequence, QPainter, QPainterPath, QPen, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QProgressDialog,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

try:
    import psutil
except Exception:
    psutil = None

try:
    from send2trash import send2trash
except Exception:
    send2trash = None

APP_NAME = "Space Rings"
ORG_NAME = "SpaceRingsUtility"
VERSION = "1.2.0"

FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_SYSTEM = 0x4
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
# Reading a file with any of these set makes a cloud provider download it.
FILE_ATTRIBUTE_ONLINE_ONLY = 0x1000 | 0x40000 | 0x400000  # OFFLINE | RECALL_ON_OPEN | RECALL_ON_DATA_ACCESS
REPARSE_TAG_NAME_SURROGATE = 0x20000000


# ------------------------------ Filesystem helpers ------------------------------
def long_path(path: str) -> str:
    """Return a form of *path* that Win32 file APIs accept beyond MAX_PATH."""
    if sys.platform != "win32" or len(path) < 240 or path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC" + path[1:]
    return "\\\\?\\" + path


def is_link(st) -> bool:
    """True for symlinks, junctions and mount points.

    Other reparse points (OneDrive items, compressed system files) hold real
    data at this location, so they must not be treated as links.
    """
    if statmod.S_ISLNK(st.st_mode):
        return True
    if not getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    tag = getattr(st, "st_reparse_tag", 0)
    return not tag or bool(tag & REPARSE_TAG_NAME_SURROGATE)


def is_online_only(st) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_ONLINE_ONLY)


def parse_extensions(text: str) -> List[str]:
    """Parse user input such as ".jpg, PNG; *.tar.gz" into unique extensions."""
    out: List[str] = []
    for part in re.split(r"[,;\s]+", text):
        ext = part.lower().lstrip("*").strip()
        if ext and not ext.startswith("."):
            ext = "." + ext
        if ext not in ("", ".") and ext not in out:
            out.append(ext)
    return out


def format_mtime(mtime: float) -> str:
    if not mtime:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
    except (OSError, OverflowError, ValueError):
        # Windows rejects dates before 1970, which real files can carry.
        return "Unknown"


# ------------------------------ Data model ------------------------------
@dataclass(slots=True, eq=False)
class EntryNode:
    name: str
    path: str
    is_dir: bool
    size: int = 0
    mtime: float = 0.0
    mtime_ns: int = 0
    parent: Optional["EntryNode"] = field(default=None, repr=False)
    children: List["EntryNode"] = field(default_factory=list, repr=False)
    is_duplicate: bool = False
    inaccessible: bool = False

    def add_child(self, child: "EntryNode") -> None:
        child.parent = self
        self.children.append(child)

    def _folders(self) -> List["EntryNode"]:
        """All folders at or below this node, each parent before its children."""
        out = [self] if self.is_dir else []
        for node in out:  # grows while iterating; no recursion-depth limit
            out.extend(c for c in node.children if c.is_dir)
        return out

    def sort_recursive(self) -> None:
        for folder in self._folders():
            folder.children.sort(key=lambda n: n.size, reverse=True)

    def recalc_size(self) -> int:
        for folder in reversed(self._folders()):
            folder.size = sum(c.size for c in folder.children)
        return self.size

    def all_files(self) -> Iterable["EntryNode"]:
        stack = [self]
        while stack:
            n = stack.pop()
            if n.is_dir:
                stack.extend(n.children)
            else:
                yield n


@dataclass(slots=True)
class ScanStats:
    files: int = 0
    folders: int = 0
    inaccessible: int = 0
    online_only: int = 0
    elapsed: float = 0.0
    engine: str = "Native"
    fallback_reason: str = ""
    snapshot: str = ""


@dataclass(slots=True)
class FilterSpec:
    name: str
    extensions: Tuple[str, ...]


DEFAULT_FILTERS = [
    FilterSpec("All Files", ()),
    FilterSpec("Images", (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".svg", ".heic")),
    FilterSpec("Video", (".mp4", ".mkv", ".mov", ".avi", ".wmv", ".m4v", ".webm", ".mpeg", ".mpg")),
    FilterSpec("Audio", (".mp3", ".wav", ".flac", ".aac", ".m4a", ".ogg", ".wma")),
    FilterSpec("Documents", (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".rtf", ".csv")),
    FilterSpec("Archives", (".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz", ".iso")),
    FilterSpec("Executables", (".exe", ".msi", ".dll", ".sys", ".appx", ".msix")),
]


def human_size(value: int) -> str:
    n = float(max(0, value))
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if n < 1024.0 or unit == "PB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024.0
    return f"{n:.2f} PB"


def elide_middle(text: str, limit: int = 55) -> str:
    if len(text) <= limit:
        return text
    keep = (limit - 3) // 2
    return text[:keep] + "..." + text[-keep:]


# ------------------------------ Scan history ------------------------------
SNAPSHOT_FOLDER_MIN = 1 << 20
SNAPSHOT_FILE_MIN = 10 << 20
SNAPSHOTS_KEPT = 20
CHANGE_MIN = 2 << 20


@dataclass(slots=True)
class Snapshot:
    file: str
    taken: float
    size: int
    engine: str


@dataclass(slots=True)
class Change:
    path: str  # relative to the scanned folder
    before: int
    now: int

    @property
    def delta(self) -> int:
        return self.now - self.before


def history_dir() -> str:
    return os.path.join(QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation), "history")


def _snapshot_folder(root_path: str) -> str:
    key = hashlib.blake2b(os.path.normcase(root_path).encode("utf-8", "surrogatepass"), digest_size=10).hexdigest()
    return os.path.join(history_dir(), key)


def snapshot_sizes(root: EntryNode) -> Dict[str, int]:
    """Sizes of the larger folders and files, keyed by path below *root*."""
    skip = len(root.path.rstrip("\\/")) + 1
    sizes = {"": root.size}
    stack = [root]
    while stack:
        for child in stack.pop().children:
            if child.size >= (SNAPSHOT_FOLDER_MIN if child.is_dir else SNAPSHOT_FILE_MIN):
                sizes[child.path[skip:]] = child.size
                if child.is_dir:
                    stack.append(child)
    return sizes


def save_snapshot(root: EntryNode, engine: str, options: dict) -> str:
    """Store the sizes of a finished scan and return the file written."""
    folder = _snapshot_folder(root.path)
    os.makedirs(folder, exist_ok=True)
    now = time.time_ns()
    path = os.path.join(folder, f"{now}.json.gz")
    meta = {"root": root.path, "taken": now / 1e9, "size": root.size, "engine": engine, "options": options}
    partial = path + ".tmp"
    with gzip.open(partial, "wt", encoding="ascii") as fh:
        fh.write(json.dumps(meta) + "\n")
        fh.write(json.dumps(snapshot_sizes(root)) + "\n")
    os.replace(partial, path)
    saved = sorted(n for n in os.listdir(folder) if n.endswith(".json.gz"))
    for name in saved[:-SNAPSHOTS_KEPT]:
        os.remove(os.path.join(folder, name))
    return path


def list_snapshots(root_path: str, options: dict) -> List[Snapshot]:
    """Earlier scans of the same place with the same exclusions, newest first."""
    folder = _snapshot_folder(root_path)
    try:
        names = sorted((n for n in os.listdir(folder) if n.endswith(".json.gz")), reverse=True)
    except OSError:
        return []
    out = []
    for name in names:
        path = os.path.join(folder, name)
        try:
            with gzip.open(path, "rt", encoding="ascii") as fh:
                meta = json.loads(fh.readline())
            if meta["options"] == options:
                out.append(Snapshot(path, float(meta["taken"]), int(meta["size"]), str(meta["engine"])))
        except (OSError, EOFError, ValueError, KeyError, TypeError):
            continue  # a damaged file only loses that one comparison
    return out


def load_snapshot(path: str) -> Dict[str, int]:
    with gzip.open(path, "rt", encoding="ascii") as fh:
        fh.readline()
        return {str(k): int(v) for k, v in json.loads(fh.readline()).items()}


def compare_sizes(before: Dict[str, int], now: Dict[str, int]) -> List[Change]:
    """Return the most specific places that changed, biggest change first.

    A folder is left out when one item inside it explains at least 80% of its
    change, so the list names the cause instead of every folder above it.
    """
    changes = {}
    for path in before.keys() | now.keys():
        change = Change(path, before.get(path, 0), now.get(path, 0))
        if path and abs(change.delta) >= CHANGE_MIN:
            changes[path] = change
    explained = set()
    for path, change in changes.items():
        parent = changes.get(os.path.dirname(path))
        if parent and change.delta * parent.delta > 0 and abs(change.delta) >= 0.8 * abs(parent.delta):
            explained.add(parent.path)
    return sorted((c for p, c in changes.items() if p not in explained), key=lambda c: abs(c.delta), reverse=True)


# ------------------------------ Cleanup suggestions ------------------------------
CLEANUP_ITEMS_MAX = 5000
TEMP_MIN_AGE = 7 * 86400
INSTALLER_MIN_AGE = 30 * 86400
INSTALLER_EXTENSIONS = (".exe", ".msi", ".msix", ".msixbundle", ".appx", ".appxbundle")
CHROMIUM_BROWSERS = (
    ("Google Chrome", "chrome.exe", ("Google", "Chrome", "User Data")),
    ("Microsoft Edge", "msedge.exe", ("Microsoft", "Edge", "User Data")),
    ("Brave", "brave.exe", ("BraveSoftware", "Brave-Browser", "User Data")),
    ("Vivaldi", "vivaldi.exe", ("Vivaldi", "User Data")),
)


@dataclass(slots=True)
class CleanupItem:
    path: str
    size: int


@dataclass(slots=True)
class CleanupGroup:
    title: str
    detail: str
    items: List[CleanupItem] = field(default_factory=list)
    suggested: bool = True
    min_age: float = 0.0   # items newer than this many seconds are never touched
    process: str = ""      # must not be running while items are removed
    info_size: int = 0     # for groups that are only reported

    @property
    def size(self) -> int:
        return self.info_size or sum(i.size for i in self.items)


def measure(path: str, cancelled: Callable[[], bool] = lambda: False) -> Tuple[int, float]:
    """Return (size, newest timestamp) of a file or folder, not following links.

    Creation time counts too: freshly unpacked files often carry old
    modification dates. Raises OSError if anything inside cannot be read.
    """
    def newest_of(st) -> float:
        return max(st.st_mtime, st.st_ctime, getattr(st, "st_birthtime", 0.0))

    st = os.stat(long_path(path), follow_symlinks=False)
    if is_link(st):
        raise OSError("Links are not cleaned up")
    size, newest = (0 if statmod.S_ISDIR(st.st_mode) else st.st_size), newest_of(st)
    stack = [path] if statmod.S_ISDIR(st.st_mode) else []
    while stack:
        if cancelled():
            raise DuplicateCancelled()
        folder = stack.pop()
        with os.scandir(long_path(folder)) as entries:
            for entry in entries:
                st = entry.stat(follow_symlinks=False)
                newest = max(newest, newest_of(st))
                if is_link(st):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(os.path.join(folder, entry.name))
                else:
                    size += st.st_size
    return size, newest


def _cleanup_base(path: str, env: Mapping[str, str]) -> str:
    """Resolve a cleanup folder, or return "" if it is missing or too broad.

    TEMP is only a setting. If it points at a drive, the user's profile or
    Windows itself, its contents are not temporary files.
    """
    if not path or not os.path.isabs(path) or not os.path.isdir(path):
        return ""
    base = os.path.realpath(path)
    if os.path.dirname(base) == base:
        return ""
    inside = os.path.normcase(base) + os.sep
    for var in ("USERPROFILE", "SystemRoot", "LOCALAPPDATA", "APPDATA", "ProgramFiles", "ProgramData"):
        value = env.get(var)
        if value and (os.path.normcase(os.path.realpath(value)) + os.sep).startswith(inside):
            return ""
    return base


def _old_entries(base: str, min_age: float, now: float, cancelled, accept=None) -> List[CleanupItem]:
    items = []
    own_files = os.path.normcase(os.path.realpath(getattr(sys, "_MEIPASS", "") or os.devnull))
    try:
        names = os.listdir(base) if base else []
    except OSError:
        return []
    for name in names:
        path = os.path.join(base, name)
        if (accept and not accept(path)) or os.path.normcase(path) == own_files:
            continue
        try:
            size, newest = measure(path, cancelled)
        except OSError:
            continue
        if now - newest >= min_age:
            items.append(CleanupItem(path, size))
    items.sort(key=lambda i: i.size, reverse=True)
    return items[:CLEANUP_ITEMS_MAX]


def find_cleanup(env: Mapping[str, str], downloads: str, now: float, cancelled: Callable[[], bool]) -> List[CleanupGroup]:
    """Look for space that is usually safe to clear, in known places only."""
    groups = []
    windows = env.get("SystemRoot", "")
    local = env.get("LOCALAPPDATA", "")

    temp = _cleanup_base(env.get("TEMP", ""), env)
    groups.append(CleanupGroup(
        "Your temporary files", "Left behind by programs and untouched for over 7 days.",
        _old_entries(temp, TEMP_MIN_AGE, now, cancelled), min_age=TEMP_MIN_AGE))
    windows_temp = _cleanup_base(os.path.join(windows, "Temp") if windows else "", env)
    if windows_temp and windows_temp != temp:
        groups.append(CleanupGroup(
            "Windows temporary files", "Untouched for over 7 days. Some need administrator rights.",
            _old_entries(windows_temp, TEMP_MIN_AGE, now, cancelled), min_age=TEMP_MIN_AGE))
    dumps = _cleanup_base(os.path.join(local, "CrashDumps") if local else "", env)
    groups.append(CleanupGroup(
        "Crash dumps", "Saved when programs crashed over 7 days ago. Only useful for troubleshooting.",
        _old_entries(dumps, TEMP_MIN_AGE, now, cancelled), min_age=TEMP_MIN_AGE))

    def add_browser(name: str, process: str, folders: List[str]):
        items = []
        for folder in folders:
            try:
                items.append(CleanupItem(folder, measure(folder, cancelled)[0]))
            except OSError:
                continue
        groups.append(CleanupGroup(
            f"{name} cache", "Copies of websites. Passwords, history and sign-ins are not touched.",
            [i for i in items if i.size], process=process))

    def subfolders(path: str) -> List[str]:
        try:
            return [os.path.join(path, n) for n in os.listdir(path)]
        except OSError:
            return []

    if local:
        for name, process, parts in CHROMIUM_BROWSERS:
            profiles = [p for p in subfolders(os.path.join(local, *parts)) if os.path.isfile(os.path.join(p, "Preferences"))]
            add_browser(name, process, [os.path.join(p, c) for p in profiles for c in ("Cache", "Code Cache", "GPUCache")])
        add_browser("Firefox", "firefox.exe",
                    [os.path.join(p, "cache2") for p in subfolders(os.path.join(local, "Mozilla", "Firefox", "Profiles"))])

    groups.append(CleanupGroup(
        "Old installers in Downloads", "Setup files over 30 days old. Check them first: some may be programs you still run.",
        _old_entries(downloads if downloads and os.path.isdir(downloads) else "", INSTALLER_MIN_AGE, now, cancelled,
                     lambda p: p.lower().endswith(INSTALLER_EXTENSIONS) and os.path.isfile(p)),
        suggested=False, min_age=INSTALLER_MIN_AGE))

    leftovers = 0
    if windows:
        for folder in (os.path.join(windows, "SoftwareDistribution", "Download"),
                       os.path.join(os.path.splitdrive(windows)[0] + os.sep, "Windows.old")):
            try:
                leftovers += measure(folder, cancelled)[0]
            except OSError:
                continue
    groups.append(CleanupGroup("Windows Update leftovers", "Windows must remove these itself. Use the Windows Storage Settings button.", info_size=leftovers))
    groups.append(CleanupGroup("Already in the Recycle Bin", "This space is freed only when you empty the Recycle Bin.", info_size=recycle_bin_size()))
    return sorted((g for g in groups if g.size), key=lambda g: (not g.items, -g.size))


def clean_items(selection: List[Tuple[CleanupGroup, List[CleanupItem]]], now: float, cancelled, progress):
    """Recycle the chosen items. Returns (removed items, failure messages)."""
    removed: List[CleanupItem] = []
    failed: List[str] = []
    done = 0
    for group, items in selection:
        for item in items:
            if cancelled():
                return removed, failed
            done += 1
            progress(done, item.path)
            try:
                if group.process and process_running(group.process):
                    raise RuntimeError("close the browser first")
                newest = measure(item.path, cancelled)[1]
                if group.min_age and now - newest < group.min_age:
                    raise RuntimeError("used recently, so it was kept")
                recycle_path(item.path)
                removed.append(item)
            except DuplicateCancelled:
                return removed, failed
            except Exception as exc:
                failed.append(f"{item.path}: {exc}")
    return removed, failed


def process_running(name: str) -> bool:
    if not psutil:
        return False
    return any((p.info["name"] or "").lower() == name for p in psutil.process_iter(["name"]))


def recycle_bin_size() -> int:
    if sys.platform != "win32":
        return 0

    class SHQUERYRBINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("i64Size", ctypes.c_longlong), ("i64NumItems", ctypes.c_longlong)]
    info = SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(info)
    return int(info.i64Size) if ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info)) == 0 else 0


# ------------------------------ Windows MFT/USN engine ------------------------------
class MFTScanner:
    """NTFS MFT/USN accelerated enumerator.

    Uses FSCTL_ENUM_USN_DATA to enumerate live MFT records. It is only used for
    an NTFS volume root on Windows. In Auto mode, a genuine MFT/API failure is
    reported to the worker so it can fall back to the native enumerator.
    """

    FSCTL_ENUM_USN_DATA = 0x000900B3
    GENERIC_READ = 0x80000000
    FILE_SHARE_READ = 0x1
    FILE_SHARE_WRITE = 0x2
    FILE_SHARE_DELETE = 0x4
    OPEN_EXISTING = 3
    ERROR_ACCESS_DENIED = 5
    ERROR_HANDLE_EOF = 38
    ERROR_NO_MORE_FILES = 18
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class MFT_ENUM_DATA_V0(ctypes.Structure):
        _fields_ = [
            ("StartFileReferenceNumber", ctypes.c_ulonglong),
            ("LowUsn", ctypes.c_longlong),
            ("HighUsn", ctypes.c_longlong),
        ]

    @staticmethod
    def _kernel32():
        if sys.platform != "win32":
            raise RuntimeError("Windows NTFS APIs are unavailable on this platform.")
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.DeviceIoControl.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        k32.DeviceIoControl.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.GetVolumeInformationW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPWSTR,
            wintypes.DWORD,
        ]
        k32.GetVolumeInformationW.restype = wintypes.BOOL
        return k32

    @staticmethod
    def _win_error(prefix: str) -> OSError:
        err = ctypes.get_last_error()
        if err:
            return OSError(err, f"{prefix}: {ctypes.FormatError(err).strip()}")
        return OSError(prefix)

    @classmethod
    def _volume_fs_type(cls, root: str) -> str:
        if sys.platform != "win32":
            return ""
        k32 = cls._kernel32()
        fs_name = ctypes.create_unicode_buffer(64)
        vol_name = ctypes.create_unicode_buffer(260)
        serial = wintypes.DWORD()
        max_comp = wintypes.DWORD()
        flags = wintypes.DWORD()
        ctypes.set_last_error(0)
        ok = k32.GetVolumeInformationW(
            root,
            vol_name,
            len(vol_name),
            ctypes.byref(serial),
            ctypes.byref(max_comp),
            ctypes.byref(flags),
            fs_name,
            len(fs_name),
        )
        return fs_name.value if ok else ""

    @classmethod
    def can_scan(cls, root: str) -> bool:
        if sys.platform != "win32":
            return False
        root = os.path.abspath(root)
        drive, tail = os.path.splitdrive(root)
        if not drive or tail not in ("\\", "/"):
            return False
        return cls._volume_fs_type(drive + "\\").upper() == "NTFS"

    @classmethod
    def enumerate_records(cls, root: str, cancel_cb, progress_cb):
        drive = os.path.splitdrive(os.path.abspath(root))[0]
        volume = "\\\\.\\" + drive
        k32 = cls._kernel32()
        ctypes.set_last_error(0)
        handle = k32.CreateFileW(
            volume,
            cls.GENERIC_READ,
            cls.FILE_SHARE_READ | cls.FILE_SHARE_WRITE | cls.FILE_SHARE_DELETE,
            None,
            cls.OPEN_EXISTING,
            0,
            None,
        )
        handle_value = getattr(handle, "value", handle) if handle is not None else None
        if handle_value in (None, 0, -1, cls.INVALID_HANDLE_VALUE):
            denied = ctypes.get_last_error() == cls.ERROR_ACCESS_DENIED
            hint = " (run Space Rings as administrator to use MFT mode)" if denied else ""
            raise cls._win_error("Unable to open NTFS volume for MFT enumeration" + hint)

        records: Dict[int, Tuple[int, str, int]] = {}
        try:
            med = cls.MFT_ENUM_DATA_V0(0, 0, 0x7FFFFFFFFFFFFFFF)
            out_size = 1024 * 1024
            out_buf = ctypes.create_string_buffer(out_size)
            bytes_ret = wintypes.DWORD(0)
            batches = 0
            while not cancel_cb():
                bytes_ret.value = 0
                ctypes.set_last_error(0)
                ok = k32.DeviceIoControl(
                    handle,
                    cls.FSCTL_ENUM_USN_DATA,
                    ctypes.byref(med),
                    ctypes.sizeof(med),
                    ctypes.byref(out_buf),
                    out_size,
                    ctypes.byref(bytes_ret),
                    None,
                )
                if not ok:
                    err = ctypes.get_last_error()
                    if err in (cls.ERROR_HANDLE_EOF, cls.ERROR_NO_MORE_FILES):
                        break
                    raise cls._win_error("FSCTL_ENUM_USN_DATA failed")
                if bytes_ret.value < 8 or bytes_ret.value > out_size:
                    raise RuntimeError("Invalid MFT response length")
                if bytes_ret.value == 8:
                    break

                data = out_buf.raw[: bytes_ret.value]
                next_frn = int.from_bytes(data[:8], "little", signed=False)
                pos = 8
                while pos + 60 <= len(data):
                    rec_len = int.from_bytes(data[pos : pos + 4], "little")
                    if rec_len < 60 or pos + rec_len > len(data):
                        raise RuntimeError("Malformed MFT record; result would be incomplete.")
                    major = int.from_bytes(data[pos + 4 : pos + 6], "little")
                    if major == 2:
                        frn = int.from_bytes(data[pos + 8 : pos + 16], "little")
                        parent = int.from_bytes(data[pos + 16 : pos + 24], "little")
                        attrs = int.from_bytes(data[pos + 52 : pos + 56], "little")
                        name_len = int.from_bytes(data[pos + 56 : pos + 58], "little")
                        name_off = int.from_bytes(data[pos + 58 : pos + 60], "little")
                        if (name_off >= 60 and name_len % 2 == 0 and name_off + name_len <= rec_len) or (name_len == 0 and (frn & 0xFFFFFFFFFFFF) == 5):
                            raw_name = data[pos + name_off : pos + name_off + name_len]
                            name = raw_name.decode("utf-16-le", errors="replace")
                            if name or (frn & 0xFFFFFFFFFFFF) == 5:
                                records[frn] = (parent, name, attrs)
                        else:
                            raise RuntimeError("Invalid MFT filename bounds")
                    else:
                        raise RuntimeError(f"Unsupported USN record version {major}")
                    pos += rec_len
                if pos != len(data):
                    raise RuntimeError("Truncated MFT record batch")

                if next_frn <= med.StartFileReferenceNumber:
                    raise RuntimeError("MFT enumeration did not advance; result would be incomplete.")
                med.StartFileReferenceNumber = next_frn
                batches += 1
                if batches % 2 == 0:
                    progress_cb(len(records), "Enumerating NTFS MFT records…")
        finally:
            k32.CloseHandle(handle)

        if not records and not cancel_cb():
            raise RuntimeError("NTFS MFT enumeration returned no records.")
        return records


# ------------------------------ Scanner worker ------------------------------
class ScanWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(object, object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, path: str, engine: str, exclude_exts: Tuple[str, ...], exclude_system: bool, save_history: bool = False):
        super().__init__()
        self.save_history = save_history
        self.path = os.path.abspath(path)
        self.engine = engine
        self.exclude_exts = tuple(parse_extensions(",".join(exclude_exts)))
        self.exclude_system = exclude_system
        self._cancel = False
        self._last_emit = 0.0

    def options(self) -> dict:
        """Settings that change totals; only matching scans are compared."""
        return {"exclude_exts": sorted(self.exclude_exts), "exclude_system": bool(self.exclude_system)}

    def stop(self):
        self._cancel = True

    def _emit(self, count: int, text: str):
        now = time.monotonic()
        if now - self._last_emit > 0.08:
            self.progress.emit(count, text)
            self._last_emit = now

    def run(self):
        start = time.monotonic()
        try:
            use_mft = False
            requested = self.engine.lower()
            if requested in ("auto", "mft") and MFTScanner.can_scan(self.path):
                use_mft = True
            if requested == "mft" and not use_mft:
                raise RuntimeError("MFT mode requires a Windows NTFS drive root such as C:\\.")
            if use_mft:
                try:
                    root, stats = self._scan_mft()
                except Exception as exc:
                    if self._cancel:
                        self.cancelled.emit()
                        return
                    if requested == "mft":
                        raise
                    self.progress.emit(0, f"MFT unavailable ({exc}); falling back to native scan…")
                    root, stats = self._scan_native()
                    stats.engine = "Native (MFT fallback)"
                    stats.fallback_reason = str(exc)
            else:
                root, stats = self._scan_native()
            if self._cancel:
                self.cancelled.emit()
                return
            root.sort_recursive()
            stats.elapsed = time.monotonic() - start
            if self.save_history:
                try:
                    stats.snapshot = save_snapshot(root, stats.engine, self.options())
                except OSError:
                    pass  # history is a convenience; the scan itself is fine
            self.finished.emit(root, stats)
        except Exception as exc:
            self.failed.emit(str(exc))

    def _skip_file(self, name: str, attrs: int = 0) -> bool:
        if name.lower().endswith(self.exclude_exts):
            return True
        if self.exclude_system and attrs & FILE_ATTRIBUTE_SYSTEM:
            return True
        return False

    def _scan_native(self):
        stats = ScanStats(engine="Native")
        root_name = os.path.basename(os.path.normpath(self.path)) or self.path
        root = EntryNode(root_name, self.path, True)
        stack: List[EntryNode] = [root]
        visited = 0
        while stack and not self._cancel:
            node = stack.pop()
            try:
                with os.scandir(long_path(node.path)) as it:
                    entries = list(it)
            except (PermissionError, OSError):
                if node is root:
                    raise
                node.inaccessible = True
                stats.inaccessible += 1
                continue
            for ent in entries:
                if self._cancel:
                    break
                try:
                    if ent.is_symlink():
                        continue
                    is_dir = ent.is_dir(follow_symlinks=False)
                    stat = ent.stat(follow_symlinks=False)
                    attrs = int(getattr(stat, "st_file_attributes", 0))
                    if is_link(stat):
                        continue
                    if (self.exclude_system and attrs & FILE_ATTRIBUTE_SYSTEM) or (not is_dir and self._skip_file(ent.name, attrs)):
                        continue
                    if not is_dir and is_online_only(stat):
                        stats.online_only += 1
                        continue
                    child = EntryNode(
                        ent.name,
                        os.path.join(node.path, ent.name),
                        is_dir,
                        0 if is_dir else int(stat.st_size),
                        stat.st_mtime,
                        int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000))),
                    )
                    node.add_child(child)
                    if is_dir:
                        stats.folders += 1
                        stack.append(child)
                    else:
                        stats.files += 1
                    visited += 1
                except (PermissionError, FileNotFoundError, OSError):
                    stats.inaccessible += 1
                if visited % 250 == 0:
                    self._emit(visited, f"Scanning {elide_middle(node.path, 70)}")
        root.recalc_size()
        return root, stats

    def _scan_mft(self):
        stats = ScanStats(engine="NTFS MFT/USN")
        records = MFTScanner.enumerate_records(self.path, lambda: self._cancel, self._emit)
        if self._cancel:
            return EntryNode(self.path, self.path, True), stats

        root_frn = None
        for frn, (parent, name, attrs) in records.items():
            if (frn & 0xFFFFFFFFFFFF) == 5 and attrs & FILE_ATTRIBUTE_DIRECTORY:
                root_frn = frn
                break
        if root_frn is None:
            candidates = [frn for frn, (p, _, a) in records.items() if (a & FILE_ATTRIBUTE_DIRECTORY) and p == frn]
            root_frn = candidates[0] if candidates else None
        if root_frn is None:
            # Windows may omit the root's own record. Its reference is still
            # known, because every top-level item names it as the parent.
            root_frn = next((p for p, _, _ in records.values() if (p & 0xFFFFFFFFFFFF) == 5), None)
        if root_frn is None:
            raise RuntimeError("Could not identify the NTFS root directory record.")

        drive_root = os.path.splitdrive(self.path)[0] + "\\"
        root = EntryNode(os.path.splitdrive(drive_root)[0] + "\\", drive_root, True)
        nodes: Dict[int, EntryNode] = {root_frn: root}

        # First create compact node objects without constructing/caching a full
        # path for every MFT record. This removes the old path_cache copy of the
        # entire volume tree and lowers peak memory use substantially.
        created = 0
        reparse_dirs = set()
        for frn, (parent, name, attrs) in records.items():
            if self._cancel:
                return root, stats
            if frn == root_frn:
                continue
            is_dir = bool(attrs & FILE_ATTRIBUTE_DIRECTORY)
            if self.exclude_system and attrs & FILE_ATTRIBUTE_SYSTEM:
                continue
            if not name or name in (".", "..") or "/" in name or "\\" in name or ":" in name:
                stats.inaccessible += 1
                continue
            if not is_dir and self._skip_file(name, attrs):
                continue
            nodes[frn] = EntryNode(name, "", is_dir)
            if is_dir and attrs & FILE_ATTRIBUTE_REPARSE_POINT:
                reparse_dirs.add(id(nodes[frn]))
            created += 1
            if created % 2000 == 0:
                self._emit(created, f"Building directory tree from MFT… {created:,} items")

        # Link by FRN while the compact record table is still available.
        for frn, node in nodes.items():
            if frn == root_frn:
                continue
            rec = records.get(frn)
            if not rec:
                continue
            parent_node = nodes.get(rec[0])
            if parent_node and parent_node.is_dir and parent_node is not node:
                parent_node.add_child(node)

        # Parent/child references now carry the hierarchy; release the large
        # record/node index tables before file metadata resolution.
        records.clear()
        nodes.clear()

        processed = 0
        stack = [root]
        while stack and not self._cancel:
            parent = stack.pop()
            kept_children = []
            for child in parent.children:
                if self._cancel:
                    break
                child.path = os.path.join(parent.path, child.name)
                if child.is_dir:
                    if id(child) in reparse_dirs:
                        # The MFT flag alone cannot tell a junction from a
                        # real OneDrive folder, so ask the filesystem.
                        try:
                            if is_link(os.stat(long_path(child.path), follow_symlinks=False)):
                                continue
                        except OSError:
                            stats.inaccessible += 1
                            continue
                    stats.folders += 1
                    kept_children.append(child)
                    stack.append(child)
                else:
                    try:
                        st = os.stat(long_path(child.path), follow_symlinks=False)
                        if is_link(st):
                            continue
                        if not statmod.S_ISREG(st.st_mode):
                            stats.inaccessible += 1
                            continue
                        if is_online_only(st):
                            stats.online_only += 1
                            continue
                        child.size = int(st.st_size)
                        child.mtime = st.st_mtime
                        child.mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
                        stats.files += 1
                        kept_children.append(child)
                    except (OSError, PermissionError):
                        stats.inaccessible += 1
                processed += 1
                if processed % 500 == 0:
                    self._emit(processed, f"Resolving file metadata from MFT tree… {processed:,} items")
            parent.children = kept_children

        root.recalc_size()
        return root, stats


# ------------------------------ Duplicate worker ------------------------------
class DuplicateCancelled(Exception):
    pass


@dataclass(slots=True)
class DuplicateScanResult:
    groups: List[List[EntryNode]]
    skipped: int = 0


QUICK_CHECK_BYTES = 64 * 1024


def content_digest(path: str, cancel_cb=None, limit: Optional[int] = None) -> str:
    """Return a BLAKE2b digest, checking cancellation between read chunks.

    With *limit*, only that many leading bytes are read. That can prove two
    files differ, but never that they match.
    """
    def identity(st):
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    def version(st):
        return (st.st_size, st.st_mtime_ns)
    path = long_path(path)
    before = os.stat(path, follow_symlinks=False)
    if not statmod.S_ISREG(before.st_mode) or is_link(before):
        raise OSError("Not a regular file or is a link")
    if is_online_only(before):
        raise OSError("File is stored online only; reading it would download it")
    h = hashlib.blake2b(digest_size=16)
    with open(path, "rb") as fh:
        # os.stat and os.fstat may report device/file IDs differently on
        # Windows, so IDs are only compared between two os.stat results.
        if version(os.fstat(fh.fileno())) != version(before):
            raise OSError("File changed before hashing")
        while True:
            if cancel_cb and cancel_cb():
                raise DuplicateCancelled()
            chunk = fh.read(1024 * 1024 if limit is None else limit)
            if not chunk:
                break
            h.update(chunk)
            if limit is not None:
                break
        if version(os.fstat(fh.fileno())) != version(before):
            raise OSError("File changed during hashing")
    if identity(os.stat(path, follow_symlinks=False)) != identity(before):
        raise OSError("File replaced during hashing")
    return h.hexdigest()


class DuplicateWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, root: EntryNode, use_hash: bool):
        super().__init__()
        self.root = root
        self.use_hash = use_hash
        self._cancel = False

    def stop(self):
        self._cancel = True

    @staticmethod
    def _mtime_ns(node: EntryNode) -> int:
        return node.mtime_ns or int(node.mtime * 1_000_000_000)

    @staticmethod
    def _is_repeat_link(st, seen: set) -> bool:
        """True if another hard link to the same data was already seen.

        Extra hard links use no extra space, so they are not duplicates.
        """
        if st.st_nlink < 2 or not st.st_ino:
            return False
        key = (st.st_dev, st.st_ino)
        if key in seen:
            return True
        seen.add(key)
        return False

    def run(self):
        try:
            seen_links: set = set()
            files = []
            for f in self.root.all_files():
                if self._cancel:
                    self.cancelled.emit()
                    return
                files.append(f)
            groups: List[List[EntryNode]] = []
            skipped = 0

            if self.use_hash:
                by_size: Dict[int, List[EntryNode]] = defaultdict(list)
                for f in files:
                    if self._cancel:
                        self.cancelled.emit()
                        return
                    by_size[f.size].append(f)
                candidates = [g for g in by_size.values() if len(g) > 1]
                total = sum(len(g) for g in candidates)
                done = 0
                by_hash: Dict[Tuple[int, str], List[EntryNode]] = defaultdict(list)

                def digest_of(f: EntryNode, limit: Optional[int] = None) -> Optional[str]:
                    """Digest a file, or count it as skipped and return None."""
                    nonlocal skipped
                    try:
                        before = os.stat(long_path(f.path), follow_symlinks=False)
                        if int(before.st_size) != f.size:
                            raise OSError("File changed since the disk scan")
                        digest = content_digest(f.path, lambda: self._cancel, limit)
                        after = os.stat(long_path(f.path), follow_symlinks=False)
                        if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                            raise OSError("File changed during hashing")
                    except OSError:
                        skipped += 1
                        return None
                    f.mtime = after.st_mtime
                    f.mtime_ns = after.st_mtime_ns
                    return digest

                for same_size in candidates:
                    # Most same-size files already differ near the start, so
                    # only those with matching beginnings are read in full.
                    quick: Dict[str, List[EntryNode]] = defaultdict(list)
                    for f in same_size:
                        if self._cancel:
                            raise DuplicateCancelled()
                        done += 1
                        if done % 8 == 0 or done == total:
                            self.progress.emit(done, f"Checking duplicate candidates… {done:,}/{total:,}")
                        try:
                            st = os.stat(long_path(f.path), follow_symlinks=False)
                        except OSError:
                            skipped += 1
                            continue
                        if self._is_repeat_link(st, seen_links):
                            continue
                        digest = digest_of(f, QUICK_CHECK_BYTES)
                        if digest is not None:
                            quick[digest].append(f)
                    for digest, group in quick.items():
                        if len(group) < 2:
                            continue
                        if group[0].size <= QUICK_CHECK_BYTES:
                            by_hash[(group[0].size, digest)].extend(group)
                            continue
                        for f in group:
                            self.progress.emit(done, f"Comparing contents ({human_size(f.size)})… {done:,}/{total:,}")
                            full = digest_of(f)
                            if full is not None:
                                by_hash[(f.size, full)].append(f)
                groups = [g for g in by_hash.values() if len(g) > 1]
            else:
                # Fast mode follows the documented name + size + modified-time
                # signature, but preserves nanosecond timestamp precision when
                # the filesystem provides it instead of truncating to seconds.
                by_sig: Dict[Tuple[str, int, int], List[EntryNode]] = defaultdict(list)
                total = len(files)
                for i, f in enumerate(files, 1):
                    if self._cancel:
                        self.cancelled.emit()
                        return
                    try:
                        st = os.stat(long_path(f.path), follow_symlinks=False)
                        current_size = int(st.st_size)
                        current_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
                        if current_size != f.size:
                            skipped += 1
                            continue
                        if self._is_repeat_link(st, seen_links):
                            continue
                        f.mtime = st.st_mtime
                        f.mtime_ns = current_ns
                        sig = (f.name.casefold(), current_size, current_ns)
                        by_sig[sig].append(f)
                    except (OSError, PermissionError):
                        skipped += 1
                    if i % 1000 == 0 or i == total:
                        self.progress.emit(i, f"Comparing duplicate metadata… {i:,}/{total:,}")
                groups = [g for g in by_sig.values() if len(g) > 1]

            if self._cancel:
                self.cancelled.emit()
                return
            groups.sort(key=lambda g: g[0].size * (len(g) - 1), reverse=True)
            self.finished.emit(DuplicateScanResult(groups, skipped))
        except DuplicateCancelled:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc))


# ------------------------------ Ring chart ------------------------------
@dataclass(slots=True)
class Sector:
    node: EntryNode
    path: QPainterPath
    depth: int
    start: float
    sweep: float
    top_index: int
    truncated: bool


class RingChart(QWidget):
    nodeSelected = Signal(object)
    nodeActivated = Signal(object)
    goUpRequested = Signal()
    contextRequested = Signal(object, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.root: Optional[EntryNode] = None
        self.display_root: Optional[EntryNode] = None
        self.filter_exts: Tuple[str, ...] = ()
        self.duplicates_only = False
        self.max_levels = 5
        self.min_angle = 2.0
        self.sectors: List[Sector] = []
        self.hovered: Optional[Sector] = None
        self.selected: Optional[EntryNode] = None
        self.animation_fraction = 1.0
        self._size_cache: Dict[int, int] = {}
        self.setMouseTracking(True)
        self.setMinimumSize(560, 520)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.anim = QVariantAnimation(self)
        self.anim.setDuration(600)
        self.anim.setStartValue(0.0)
        self.anim.setEndValue(1.0)
        self.anim.setEasingCurve(QEasingCurve.OutCubic)
        self.anim.valueChanged.connect(self._anim_value)

    def _anim_value(self, value):
        self.animation_fraction = float(value)
        self.update()

    def invalidate_size_cache(self):
        self._size_cache.clear()

    def set_root(self, root: Optional[EntryNode], animate=True):
        # A different scan tree invalidates every cached aggregate. Navigating
        # within the same tree can safely retain filtered aggregates.
        if root is not None and self.root is not None:
            old_top = self.root
            while old_top.parent:
                old_top = old_top.parent
            new_top = root
            while new_top.parent:
                new_top = new_top.parent
            if old_top is not new_top:
                self.invalidate_size_cache()
        elif root is not self.display_root:
            self.invalidate_size_cache()
        self.root = root
        self.display_root = root
        self.selected = None
        self.hovered = None
        self.sectors.clear()
        self.anim.stop()
        if animate:
            self.animation_fraction = 0.0
            self.anim.stop()
            self.anim.start()
        else:
            self.animation_fraction = 1.0
        self.update()

    def set_filter(self, extensions: Tuple[str, ...], duplicates_only=False):
        normalized = tuple(parse_extensions(",".join(extensions)))
        changed = normalized != self.filter_exts or bool(duplicates_only) != self.duplicates_only
        self.filter_exts = normalized
        self.duplicates_only = bool(duplicates_only)
        if changed:
            self.invalidate_size_cache()
        self.update()

    def _effective_size(self, node: EntryNode) -> int:
        # The common unfiltered case is O(1): scanner-calculated directory
        # totals are already available and should never be recomputed in paint.
        if not self.filter_exts and not self.duplicates_only:
            return node.size
        cache = self._size_cache
        stack = [node]
        while stack:
            n = stack[-1]
            if id(n) in cache:
                stack.pop()
            elif not n.is_dir:
                ok = (n.is_duplicate or not self.duplicates_only) and (
                    not self.filter_exts or n.name.lower().endswith(self.filter_exts)
                )
                cache[id(n)] = n.size if ok else 0
                stack.pop()
            else:
                pending = [c for c in n.children if id(c) not in cache]
                if pending:
                    stack.extend(pending)
                else:
                    cache[id(n)] = sum(cache[id(c)] for c in n.children)
                    stack.pop()
        return cache[id(node)]

    def effective_size(self, node: EntryNode) -> int:
        return self._effective_size(node)

    @staticmethod
    def _sector_path(center: QPointF, inner: float, outer: float, start_deg: float, sweep_deg: float) -> QPainterPath:
        # Qt arc angles: 0 at 3 o'clock, positive counterclockwise.
        outer_rect = QRectF(center.x() - outer, center.y() - outer, outer * 2, outer * 2)
        inner_rect = QRectF(center.x() - inner, center.y() - inner, inner * 2, inner * 2)
        p = QPainterPath()
        p.arcMoveTo(outer_rect, start_deg)
        p.arcTo(outer_rect, start_deg, sweep_deg)
        end_rad = math.radians(start_deg + sweep_deg)
        p.lineTo(center.x() + inner * math.cos(end_rad), center.y() - inner * math.sin(end_rad))
        p.arcTo(inner_rect, start_deg + sweep_deg, -sweep_deg)
        p.closeSubpath()
        return p

    def _collect_sectors(self, center: QPointF, inner0: float, ring_w: float):
        self.sectors.clear()
        root = self.display_root
        if not root:
            return
        root_size = self._effective_size(root)
        if root_size <= 0:
            return

        def walk(parent: EntryNode, depth: int, start: float, sweep: float, top_index: int):
            if depth > self.max_levels:
                return
            children = []
            total = self._effective_size(parent)
            if total <= 0:
                return
            for child in parent.children:
                size = self._effective_size(child)
                if size <= 0:
                    continue
                child_sweep = sweep * (size / total)
                children.append((child, child_sweep))
            angle = start
            for idx, (child, sw) in enumerate(children):
                if abs(sw) < self.min_angle:
                    angle += sw
                    continue
                ti = idx if depth == 1 else top_index
                truncated = (
                    depth == self.max_levels
                    and child.is_dir
                    and any(self._effective_size(gc) > 0 for gc in child.children)
                )
                inner = inner0 + (depth - 1) * ring_w
                outer = inner + ring_w - 2.0
                path = self._sector_path(center, inner, outer, angle, sw * self.animation_fraction)
                self.sectors.append(Sector(child, path, depth, angle, sw, ti, truncated))
                if child.is_dir and depth < self.max_levels:
                    walk(child, depth + 1, angle, sw, ti)
                angle += sw

        walk(root, 1, 90.0, -360.0, 0)

    def _color_for(self, sector: Sector) -> QColor:
        n = sector.node
        if not n.is_dir:
            if n.is_duplicate:
                return QColor(135, 145, 160)
            return QColor(205, 213, 225)
        hue = (sector.top_index * 47 + 25) % 360
        sat = max(125, 205 - sector.depth * 8)
        light = min(205, 120 + sector.depth * 14)
        return QColor.fromHsl(hue, sat, light)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(self.rect(), QColor("#071426"))
        center = QPointF(self.width() * 0.53, self.height() * 0.50)
        diameter = min(self.width() * 0.92, self.height() * 0.92)
        center_r = max(46.0, diameter * 0.095)
        ring_w = max(24.0, (diameter * 0.5 - center_r - 16) / self.max_levels)
        self._collect_sectors(center, center_r + 8, ring_w)

        guide_pen = QPen(QColor(35, 78, 112, 100), 1)
        p.setPen(guide_pen)
        for i in range(self.max_levels + 1):
            r = center_r + 8 + i * ring_w
            p.drawEllipse(center, r, r)

        for sec in self.sectors:
            sweep = sec.sweep * self.animation_fraction
            if abs(sweep) < 0.05:
                continue
            outer = center_r + 6 + sec.depth * ring_w
            color = self._color_for(sec)
            if self.hovered and self.hovered.node is sec.node:
                color = color.lighter(125)
            if self.selected is sec.node:
                color = color.lighter(140)
            p.setBrush(color)
            p.setPen(QPen(QColor(6, 19, 36, 180), 1.2))
            p.drawPath(sec.path)
            if sec.truncated and self.animation_fraction > 0.92:
                arc_r = outer - 5
                rect = QRectF(center.x() - arc_r, center.y() - arc_r, arc_r * 2, arc_r * 2)
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(QColor(235, 247, 255, 210), 2.0, Qt.DashLine))
                p.drawArc(rect, int(sec.start * 16), int(sec.sweep * 16))

        p.setBrush(QColor("#0e8fb5"))
        p.setPen(QPen(QColor("#31c5e8"), 2))
        p.drawEllipse(center, center_r, center_r)
        if self.display_root:
            size = self._effective_size(self.display_root)
            p.setPen(QColor("#e8fbff"))
            f = QFont(self.font())
            f.setBold(True)
            f.setPointSize(max(9, int(center_r / 6)))
            p.setFont(f)
            p.drawText(QRectF(center.x()-center_r, center.y()-20, center_r*2, 22), Qt.AlignCenter, human_size(size))
            f.setBold(False)
            f.setPointSize(max(7, int(center_r / 8)))
            p.setFont(f)
            p.setPen(QColor("#b9ddea"))
            p.drawText(
                QRectF(center.x()-center_r+6, center.y()+4, center_r*2-12, 28),
                Qt.AlignCenter | Qt.TextWordWrap,
                elide_middle(self.display_root.name, 18),
            )
        else:
            p.setPen(QColor("#a9c7d6"))
            p.drawText(QRectF(center.x()-90, center.y()-10, 180, 20), Qt.AlignCenter, "Select a disk or folder")

        if self.display_root and self._effective_size(self.display_root) == 0:
            p.setPen(QColor("#d8e7ef"))
            p.setFont(QFont(self.font().family(), 11))
            p.drawText(
                self.rect().adjusted(0, 80, 0, 0),
                Qt.AlignHCenter | Qt.AlignTop,
                "No files match the current filter",
            )

    def _center_and_r(self):
        diameter = min(self.width() * 0.92, self.height() * 0.92)
        center_r = max(46.0, diameter * 0.095)
        center = QPointF(self.width() * 0.53, self.height() * 0.50)
        return center, center_r

    def mouseMoveEvent(self, event):
        pt = event.position()
        found = None
        for sec in reversed(self.sectors):
            if sec.path.contains(pt):
                found = sec
                break
        if (found.node if found else None) is not (self.hovered.node if self.hovered else None):
            self.hovered = found
            self.update()
        if found:
            n = found.node
            tip = f"{n.name}\n{human_size(self._effective_size(n))}\n{n.path}"
            if n.is_duplicate:
                tip += "\nDuplicate candidate"
            self.setToolTip(tip)
        else:
            self.setToolTip("")

    def contextMenuEvent(self, event):
        for sec in reversed(self.sectors):
            if sec.path.contains(QPointF(event.pos())):
                self.selected = sec.node
                self.nodeSelected.emit(sec.node)
                self.update()
                self.contextRequested.emit(sec.node, event.globalPos())
                return

    def leaveEvent(self, event):
        if self.hovered:
            self.hovered = None
            self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        center, center_r = self._center_and_r()
        dx = event.position().x() - center.x()
        dy = event.position().y() - center.y()
        if dx*dx + dy*dy <= center_r*center_r:
            self.goUpRequested.emit()
            return
        for sec in reversed(self.sectors):
            if sec.path.contains(event.position()):
                self.selected = sec.node
                self.nodeSelected.emit(sec.node)
                if sec.node.is_dir:
                    self.nodeActivated.emit(sec.node)
                self.update()
                return


# ------------------------------ Dialogs ------------------------------
class FilterConfigDialog(QDialog):
    RESERVED = {f.name.casefold() for f in DEFAULT_FILTERS} | {"duplicate files", "add filter…", "configure filters…"}

    def __init__(self, custom: Dict[str, List[str]], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Configure Filters")
        self.resize(520, 360)
        self.custom = {k: list(v) for k, v in custom.items()}
        layout = QVBoxLayout(self)
        self.list = QListWidget()
        layout.addWidget(self.list)
        row = QHBoxLayout()
        for text, slot in (("Add", self.add_filter), ("Edit", self.edit_filter), ("Remove", self.remove_filter)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            row.addWidget(b)
        row.addStretch(1)
        layout.addLayout(row)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.refresh()

    def refresh(self):
        self.list.clear()
        for name, exts in sorted(self.custom.items()):
            self.list.addItem(f"{name}    ({', '.join(exts)})")

    def _prompt(self, old_name="", old_exts=""):
        d = QDialog(self)
        d.setWindowTitle("Filter")
        form = QFormLayout(d)
        name = QLineEdit(old_name)
        exts = QLineEdit(old_exts)
        exts.setPlaceholderText(".jpg, .png, .webp")
        form.addRow("Filter name", name)
        form.addRow("File extensions", exts)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(d.accept)
        buttons.rejected.connect(d.reject)
        form.addRow(buttons)
        if d.exec() != QDialog.Accepted:
            return None
        n = name.text().strip()
        parsed = parse_extensions(exts.text())
        if not n or not parsed:
            QMessageBox.warning(self, "Filter", "Enter a name and at least one extension.")
            return None
        taken = self.RESERVED | {k.casefold() for k in self.custom if k != old_name}
        if n.casefold() in taken:
            QMessageBox.warning(self, "Filter", f"A filter named “{n}” already exists. Choose another name.")
            return None
        return n, parsed

    def add_filter(self):
        data = self._prompt()
        if data:
            self.custom[data[0]] = data[1]
            self.refresh()

    def _selected_name(self):
        row = self.list.currentRow()
        if row < 0:
            return None
        return sorted(self.custom.keys())[row]

    def edit_filter(self):
        key = self._selected_name()
        if not key:
            return
        data = self._prompt(key, ", ".join(self.custom[key]))
        if data:
            del self.custom[key]
            self.custom[data[0]] = data[1]
            self.refresh()

    def remove_filter(self):
        key = self._selected_name()
        if key:
            del self.custom[key]
            self.refresh()


class SettingsDialog(QDialog):
    def __init__(self, settings: QSettings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle("Settings")
        self.resize(480, 360)
        form = QFormLayout(self)
        self.engine = QComboBox()
        self.engine.addItems(["Auto", "Native", "MFT"])
        self.engine.setCurrentText(settings.value("scan/engine", "Auto"))
        self.min_angle = QSpinBox()
        self.min_angle.setRange(1, 12)
        self.min_angle.setSuffix("°")
        self.min_angle.setValue(int(settings.value("chart/min_angle", 2)))
        self.auto_duplicates = QCheckBox("Run duplicate scan automatically after every scan")
        self.auto_duplicates.setChecked(settings.value("duplicates/auto_scan", False, bool))
        self.hash_default = QCheckBox("Verify duplicate candidates by content hash")
        self.hash_default.setChecked(settings.value("duplicates/hash", False, bool))
        self.exclude_system = QCheckBox("Exclude Windows system files")
        self.exclude_system.setChecked(settings.value("scan/exclude_system", False, bool))
        self.save_history = QCheckBox("Remember folder sizes to show what changed")
        self.save_history.setChecked(settings.value("history/save", True, bool))
        self.exclude_exts = QLineEdit(settings.value("scan/exclude_exts", ""))
        self.exclude_exts.setPlaceholderText(".tmp, .bak")
        form.addRow("Scan engine", self.engine)
        form.addRow("Minimum chart sector", self.min_angle)
        form.addRow("Duplicate detection", self.auto_duplicates)
        form.addRow("Duplicate method", self.hash_default)
        form.addRow("Scan history", self.save_history)
        form.addRow("Exclusions", self.exclude_system)
        form.addRow("Excluded extensions", self.exclude_exts)
        note = QLabel("MFT mode uses NTFS FSCTL_ENUM_USN_DATA and is available only when scanning an NTFS drive root. Auto may fall back to the native file enumerator if MFT access is unavailable. This fallback affects only the disk scan engine; duplicate detection still runs afterward when enabled.")
        note.setWordWrap(True)
        note.setObjectName("muted")
        form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def save(self):
        self.settings.setValue("scan/engine", self.engine.currentText())
        self.settings.setValue("chart/min_angle", self.min_angle.value())
        self.settings.setValue("duplicates/auto_scan", self.auto_duplicates.isChecked())
        self.settings.setValue("duplicates/hash", self.hash_default.isChecked())
        self.settings.setValue("history/save", self.save_history.isChecked())
        self.settings.setValue("scan/exclude_system", self.exclude_system.isChecked())
        self.settings.setValue("scan/exclude_exts", self.exclude_exts.text().strip())
        self.accept()


class DuplicateDialog(QDialog):
    def __init__(self, groups: List[List[EntryNode]], parent=None):
        super().__init__(parent)
        self.groups = groups
        self.deleted_nodes: List[EntryNode] = []
        self.setWindowTitle("Duplicate Files")
        self.resize(950, 600)
        layout = QVBoxLayout(self)
        info = QLabel()
        wasted = sum(g[0].size * (len(g)-1) for g in groups)
        count = sum(len(g) for g in groups)
        info.setText(
            f"{len(groups):,} duplicate groups • {count:,} files • up to {human_size(wasted)} recoverable\n"
            "Files are content-verified again immediately before deletion."
        )
        layout.addWidget(info)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Delete", "Group", "Size", "Modified", "Path"])
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        layout.addWidget(self.table, 1)
        self.leave_shortcut = QCheckBox("Leave a .lnk shortcut at each deleted duplicate pointing to the file kept")
        layout.addWidget(self.leave_shortcut)
        row = QHBoxLayout()
        select_all = QPushButton("Select all except one per group")
        select_all.clicked.connect(self.select_extras)
        delete = QPushButton("Delete Selected")
        delete.setObjectName("danger")
        delete.clicked.connect(self.delete_selected)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        row.addWidget(select_all)
        row.addStretch(1)
        row.addWidget(delete)
        row.addWidget(close)
        layout.addLayout(row)
        self.populate()

    def populate(self):
        self.table.setRowCount(sum(len(g) for g in self.groups))
        r = 0
        for gi, group in enumerate(self.groups, 1):
            for node in group:
                chk = QTableWidgetItem()
                chk.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
                chk.setCheckState(Qt.Unchecked)
                chk.setData(Qt.UserRole, node)
                self.table.setItem(r, 0, chk)
                self.table.setItem(r, 1, QTableWidgetItem(str(gi)))
                self.table.setItem(r, 2, QTableWidgetItem(human_size(node.size)))
                self.table.setItem(r, 3, QTableWidgetItem(format_mtime(node.mtime)))
                self.table.setItem(r, 4, QTableWidgetItem(node.path))
                r += 1

    def select_extras(self):
        seen = set()
        for r in range(self.table.rowCount()):
            group = self.table.item(r, 1).text()
            chk = self.table.item(r, 0)
            if group in seen:
                chk.setCheckState(Qt.Checked)
            else:
                chk.setCheckState(Qt.Unchecked)
                seen.add(group)

    def _create_shortcut(self, shortcut_path: str, target: str):
        if sys.platform != "win32":
            return
        if os.path.lexists(shortcut_path):
            raise FileExistsError("Shortcut destination already exists")
        # Paths travel in environment variables, never in the script text: file
        # names may contain quote characters that PowerShell would act on.
        cmd = (
            "$ErrorActionPreference='Stop';$w=New-Object -ComObject WScript.Shell;"
            "$s=$w.CreateShortcut($env:SPACERINGS_LINK);"
            "$s.TargetPath=$env:SPACERINGS_TARGET;$s.Save()"
        )
        powershell = os.path.join(
            os.environ.get("SystemRoot", "C:\\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
        )
        result = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", cmd],
            env={**os.environ, "SPACERINGS_LINK": shortcut_path, "SPACERINGS_TARGET": target},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "PowerShell returned an error").strip()
            raise OSError(f"Shortcut creation failed: {detail}")

    @staticmethod
    def _verify_snapshot(node: EntryNode):
        st = os.stat(long_path(node.path), follow_symlinks=False)
        current_size = int(st.st_size)
        current_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
        expected_ns = node.mtime_ns or int(node.mtime * 1_000_000_000)
        if current_size != node.size or (expected_ns and current_ns != expected_ns):
            raise RuntimeError("file changed since it was scanned; rescan before deleting")

    def delete_selected(self):
        rows_by_group = defaultdict(list)
        keep_rows: Dict[str, int] = {}
        for r in range(self.table.rowCount()):
            group_id = self.table.item(r, 1).text()
            if self.table.item(r, 0).checkState() == Qt.Checked:
                rows_by_group[group_id].append(r)
            else:
                keep_rows.setdefault(group_id, r)
        if not rows_by_group:
            QMessageBox.information(self, "Duplicate Files", "Tick the files you want to delete first.")
            return

        for group_id in rows_by_group:
            if group_id not in keep_rows:
                QMessageBox.warning(self, "Duplicate Files", f"Group {group_id}: keep at least one file.")
                return

        def node_at(row: int) -> EntryNode:
            return self.table.item(row, 0).data(Qt.UserRole)

        total = sum(len(rows) for rows in rows_by_group.values())
        question = (
            f"Content will be verified again, then {total:,} selected duplicate file(s) "
            "will be moved to the Recycle Bin. Continue?"
        )
        protected = sum(is_system_location(node_at(r).path) for rows in rows_by_group.values() for r in rows)
        if protected:
            question = (
                f"WARNING: {protected:,} selected file(s) are inside Windows or Program Files. "
                "Programs often need their own copy, and removing them can break Windows or installed software.\n\n"
            ) + question
        if QMessageBox.question(
            self,
            "Delete duplicates",
            question,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No if protected else QMessageBox.Yes,
        ) != QMessageBox.Yes:
            return

        progress = QProgressDialog("Verifying duplicates…", "Cancel", 0, total, self)
        progress.setWindowTitle("Delete duplicates")
        progress.setWindowModality(Qt.WindowModal)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setMinimumDuration(400)
        progress.setValue(0)

        def cancelled() -> bool:
            # Called between read chunks, which keeps the window responsive.
            QApplication.processEvents()
            return progress.wasCanceled()

        failed = []
        warnings = []
        done = 0
        was_cancelled = False
        try:
            for group_id, rows in rows_by_group.items():
                keep_node = node_at(keep_rows[group_id])
                try:
                    self._verify_snapshot(keep_node)
                    keep_digest = content_digest(keep_node.path, cancelled)
                except DuplicateCancelled:
                    raise
                except Exception as exc:
                    for r in rows:
                        failed.append(f"{node_at(r).path}: retained copy could not be verified ({exc})")
                    done += len(rows)
                    progress.setValue(done)
                    continue

                for r in rows:
                    node = node_at(r)
                    old_path = node.path
                    progress.setLabelText(f"Verifying {elide_middle(old_path, 70)}")
                    try:
                        self._verify_snapshot(node)
                        if content_digest(old_path, cancelled) != keep_digest:
                            raise RuntimeError("content no longer matches the retained copy")
                        if cancelled():
                            raise DuplicateCancelled()
                        self._verify_snapshot(node)
                        self._verify_snapshot(keep_node)
                        recycle_path(old_path)
                        self.deleted_nodes.append(node)
                        if self.leave_shortcut.isChecked():
                            try:
                                self._create_shortcut(old_path + ".lnk", keep_node.path)
                            except Exception as exc:
                                warnings.append(f"{old_path}.lnk: {exc}")
                    except DuplicateCancelled:
                        raise
                    except Exception as exc:
                        failed.append(f"{old_path}: {exc}")
                    done += 1
                    progress.setValue(done)
        except DuplicateCancelled:
            was_cancelled = True
        finally:
            progress.close()
            progress.deleteLater()

        message_parts = []
        if self.deleted_nodes:
            message_parts.append(f"Moved {len(self.deleted_nodes):,} verified duplicate file(s) to the Recycle Bin.")
        if was_cancelled:
            message_parts.append("Cancelled. The remaining files were not touched.")
        if failed:
            more = f"\n…and {len(failed) - 12:,} more" if len(failed) > 12 else ""
            message_parts.append("Not deleted:\n" + "\n".join(failed[:12]) + more)
        if warnings:
            message_parts.append("Shortcut warnings:\n" + "\n".join(warnings[:8]))
        if failed or warnings:
            QMessageBox.warning(self, "Delete duplicates", "\n\n".join(message_parts))
        elif message_parts:
            QMessageBox.information(self, "Delete duplicates", "\n\n".join(message_parts))
        self.accept()


class FilesDialog(QDialog):
    """Search, sort and clean up every file below one folder."""

    MAX_ROWS = 1000
    SIZES = [("Any size", 0), ("Over 1 MB", 1 << 20), ("Over 10 MB", 10 << 20), ("Over 100 MB", 100 << 20), ("Over 1 GB", 1 << 30)]
    AGES = [("Any age", 0), ("Unchanged for 1 month", 30), ("Unchanged for 6 months", 182), ("Unchanged for 1 year", 365), ("Unchanged for 2 years", 730)]

    def __init__(self, folder: EntryNode, window: "MainWindow"):
        super().__init__(window)
        self.window_ = window
        # Sorted once; every search then keeps the largest-first order.
        self.files = sorted(folder.all_files(), key=lambda n: n.size, reverse=True)
        self.matches: List[EntryNode] = []
        self.setWindowTitle(f"Files in {folder.path}")
        self.resize(1000, 640)
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)

        page = QWidget()
        pv = QVBoxLayout(page)
        row = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search names, for example: backup or *.iso")
        self.search.setClearButtonEnabled(True)
        self.size_combo = QComboBox()
        for text, value in self.SIZES:
            self.size_combo.addItem(text, value)
        self.age_combo = QComboBox()
        for text, value in self.AGES:
            self.age_combo.addItem(text, value)
        row.addWidget(self.search, 1)
        row.addWidget(self.size_combo)
        row.addWidget(self.age_combo)
        pv.addLayout(row)
        self.table = self._make_table(["Name", "Size", "Modified", "Folder"], stretch=3)
        self.table.setColumnWidth(0, 300)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self.table.itemSelectionChanged.connect(self._update_summary)
        self.table.cellDoubleClicked.connect(lambda *_: self.show_in_folder())
        QShortcut(QKeySequence("Delete"), self.table, activated=self.delete_selected, context=Qt.WidgetShortcut)
        pv.addWidget(self.table, 1)
        self.summary = QLabel()
        self.summary.setObjectName("muted")
        pv.addWidget(self.summary)
        buttons = QHBoxLayout()
        self.show_btn = QPushButton("Show in Folder")
        self.show_btn.clicked.connect(self.show_in_folder)
        export = QPushButton("Export CSV…")
        export.clicked.connect(self.export)
        self.delete_btn = QPushButton("Delete Selected")
        self.delete_btn.setObjectName("danger")
        self.delete_btn.clicked.connect(self.delete_selected)
        buttons.addWidget(self.show_btn)
        buttons.addWidget(export)
        buttons.addStretch(1)
        buttons.addWidget(self.delete_btn)
        pv.addLayout(buttons)
        for b in (self.show_btn, export, self.delete_btn):
            b.setAutoDefault(False)
        self.tabs.addTab(page, "Largest files")

        self.types = self._make_table(["Type", "Files", "Total size", "Share"], stretch=0)
        self.types.cellDoubleClicked.connect(self._open_type)
        self.types.setToolTip("Double-click a type to list its files")
        self.tabs.addTab(self.types, "File types")

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self.refresh)
        self.search.textChanged.connect(lambda *_: self._timer.start())
        self.size_combo.currentIndexChanged.connect(self.refresh)
        self.age_combo.currentIndexChanged.connect(self.refresh)
        self.refresh()
        self._fill_types()

    @staticmethod
    def _make_table(headers: List[str], stretch: int) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.horizontalHeader().setSectionResizeMode(stretch, QHeaderView.Stretch)
        table.verticalHeader().setVisible(False)
        table.setShowGrid(False)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        for c in range(len(headers)):
            if c != stretch:
                table.setColumnWidth(c, 130)
        return table

    @staticmethod
    def _type_of(name: str) -> str:
        return os.path.splitext(name)[1].lower() or "(no extension)"

    def refresh(self):
        self._timer.stop()
        words = self.search.text().lower().split()
        min_size = self.size_combo.currentData()
        days = self.age_combo.currentData()
        cutoff = time.time() - days * 86400 if days else None

        def name_matches(name: str) -> bool:
            for word in words:
                if "*" in word or "?" in word:
                    if not fnmatch.fnmatchcase(name, word):
                        return False
                elif word not in name:
                    return False
            return True

        matches = []
        for f in self.files:
            if f.size < min_size:
                break  # largest first, so nothing after this can match
            if cutoff is not None and f.mtime > cutoff:
                continue
            if words and not name_matches(f.name.lower()):
                continue
            matches.append(f)
        self.matches = matches
        shown = matches[: self.MAX_ROWS]
        self.table.blockSignals(True)
        self.table.clearSelection()
        self.table.setRowCount(len(shown))
        for r, f in enumerate(shown):
            first = QTableWidgetItem(f.name)
            first.setData(Qt.UserRole, f)
            self.table.setItem(r, 0, first)
            self.table.setItem(r, 1, QTableWidgetItem(human_size(f.size)))
            self.table.setItem(r, 2, QTableWidgetItem(format_mtime(f.mtime)))
            self.table.setItem(r, 3, QTableWidgetItem(os.path.dirname(f.path)))
        self.table.blockSignals(False)
        self.table.scrollToTop()
        self._matches_text = f"{len(matches):,} files • {human_size(sum(f.size for f in matches))}"
        if len(matches) > len(shown):
            self._matches_text += f" • showing the {len(shown):,} largest"
        self._update_summary()

    def _fill_types(self):
        totals: Dict[str, List[int]] = defaultdict(lambda: [0, 0])
        for f in self.files:
            entry = totals[self._type_of(f.name)]
            entry[0] += 1
            entry[1] += f.size
        grand = sum(size for _, size in totals.values())
        rows = sorted(totals.items(), key=lambda kv: kv[1][1], reverse=True)[: self.MAX_ROWS]
        self.types.setRowCount(len(rows))
        for r, (ext, (count, size)) in enumerate(rows):
            for c, text in enumerate((ext, f"{count:,}", human_size(size), percent(size, grand))):
                self.types.setItem(r, c, QTableWidgetItem(text))

    def _open_type(self, row: int, _column: int):
        ext = self.types.item(row, 0).text()
        if ext.startswith("."):
            self.search.setText("*" + ext.replace(" ", "?"))
            self.refresh()
            self.tabs.setCurrentIndex(0)

    def selected_nodes(self) -> List[EntryNode]:
        rows = sorted(i.row() for i in self.table.selectionModel().selectedRows())
        return [self.table.item(r, 0).data(Qt.UserRole) for r in rows]

    def _update_summary(self):
        nodes = self.selected_nodes()
        text = self._matches_text
        if nodes:
            text += f"   |   {len(nodes):,} selected • {human_size(sum(n.size for n in nodes))}"
        self.summary.setText(text)
        self.show_btn.setEnabled(len(nodes) == 1)
        self.delete_btn.setEnabled(bool(nodes))

    def _context_menu(self, pos):
        nodes = self.selected_nodes()
        if not nodes:
            return
        menu = QMenu(self)
        if len(nodes) == 1:
            menu.addAction("Open", lambda: self.window_.run_file_action("Open", open_path, nodes[0]))
            menu.addAction("Show in Folder", self.show_in_folder)
        menu.addAction("Copy Path", lambda: QApplication.clipboard().setText("\n".join(n.path for n in nodes)))
        menu.addSeparator()
        menu.addAction("Delete…", self.delete_selected)
        menu.exec(self.table.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def show_in_folder(self):
        nodes = self.selected_nodes()
        if len(nodes) == 1:
            self.window_.run_file_action("Show in Folder", reveal_path, nodes[0])

    def delete_selected(self):
        deleted = {id(n) for n in self.window_.recycle_nodes(self.selected_nodes(), self)}
        if deleted:
            self.files = [f for f in self.files if id(f) not in deleted]
            self.refresh()
            self._fill_types()

    def export(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export CSV", "space-rings-files.csv", "CSV files (*.csv)")
        if not path:
            return
        try:
            export_csv(path, self.matches)
        except OSError as exc:
            QMessageBox.warning(self, "Export CSV", str(exc))
            return
        QMessageBox.information(self, "Export CSV", f"Saved {len(self.matches):,} files to:\n{path}")


class ChangesDialog(QDialog):
    """Show what grew or shrank since an earlier scan of the same place."""

    def __init__(self, root: EntryNode, engine: str, snapshots: List[Snapshot], parent=None):
        super().__init__(parent)
        self.root = root
        self.engine = engine
        self.now = snapshot_sizes(root)
        self.changes: List[Change] = []
        self.chosen = ""
        self.setWindowTitle(f"What changed in {root.path}")
        self.resize(900, 600)
        layout = QVBoxLayout(self)
        row = QHBoxLayout()
        row.addWidget(QLabel("Compare with"))
        self.combo = QComboBox()
        for snap in snapshots:
            self.combo.addItem(f"{format_mtime(snap.taken)}  •  {human_size(snap.size)}", snap)
        row.addWidget(self.combo)
        row.addStretch(1)
        clear = QPushButton("Clear History…")
        clear.setAutoDefault(False)
        clear.clicked.connect(self.clear_history)
        row.addWidget(clear)
        layout.addLayout(row)
        self.headline = QLabel()
        self.headline.setObjectName("selectionName")
        layout.addWidget(self.headline)
        self.table = FilesDialog._make_table(["Location", "Before", "Now", "Change"], stretch=0)
        self.table.cellDoubleClicked.connect(self._open_row)
        layout.addWidget(self.table, 1)
        self.note = QLabel()
        self.note.setObjectName("muted")
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.combo.currentIndexChanged.connect(self.refresh)
        self.refresh()

    def refresh(self):
        snap = self.combo.currentData()
        note = "Double-click a row to look inside. Changes under 2 MB are not listed."
        try:
            before = load_snapshot(snap.file)
        except (OSError, EOFError, ValueError, AttributeError):
            self.changes = []
            self.headline.setText("That earlier scan could not be read.")
            self.table.setRowCount(0)
            return
        self.changes = compare_sizes(before, self.now)[:1000]
        delta = self.root.size - snap.size
        when = format_mtime(snap.taken)
        if abs(delta) < 1024:
            self.headline.setText(f"No overall change since {when}")
        else:
            self.headline.setText(f"{'Grew' if delta > 0 else 'Shrank'} by {human_size(abs(delta))} since {when}")
        if snap.engine.startswith("Native") != self.engine.startswith("Native"):
            note += " The two scans used different engines, which can see different files, so some differences may not be real changes."
        self.note.setText(note)
        self.table.setRowCount(len(self.changes))
        for r, change in enumerate(self.changes):
            cells = (
                change.path,
                human_size(change.before) if change.before else "—",
                human_size(change.now) if change.now else "—",
                signed_size(change.delta),
            )
            for c, text in enumerate(cells):
                self.table.setItem(r, c, QTableWidgetItem(text))
            self.table.item(r, 0).setToolTip(change.path)
            self.table.item(r, 3).setForeground(QColor("#ff9a76" if change.delta > 0 else "#7fe0a8"))

    def _open_row(self, row: int, _column: int):
        self.chosen = self.changes[row].path
        self.accept()

    def clear_history(self):
        if QMessageBox.question(
            self, "Clear history", "Forget every earlier scan of all drives and folders? Your files are not affected.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) == QMessageBox.Yes:
            shutil.rmtree(history_dir(), ignore_errors=True)
            self.reject()


class TaskThread(QThread):
    """Run one function away from the window. It gets this thread to report to."""

    progress = Signal(int, str)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, work: Callable, parent=None):
        super().__init__(parent)
        self._work = work
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def cancelled(self) -> bool:
        return self._cancel

    def run(self):
        try:
            result = self._work(self)
        except DuplicateCancelled:
            return
        except Exception as exc:
            self.failed.emit(str(exc))
            return
        self.succeeded.emit(result)


class CleanupDialog(QDialog):
    """Suggest space that is usually safe to clear; nothing goes unasked."""

    def __init__(self, parent=None, finder: Optional[Callable] = None):
        super().__init__(parent)
        self.removed: List[CleanupItem] = []
        self.task: Optional[TaskThread] = None
        self._finder = finder or (lambda task: find_cleanup(
            os.environ, QStandardPaths.writableLocation(QStandardPaths.DownloadLocation), time.time(), task.cancelled))
        self.setWindowTitle("Cleanup suggestions")
        self.resize(1120, 640)
        layout = QVBoxLayout(self)
        intro = QLabel("Ticked items are usually safe to clear. They move to the Recycle Bin, so you can restore them. "
                       "The space is freed when you empty the Recycle Bin.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Item", "Size", "About"])
        self.tree.setColumnWidth(0, 380)
        self.tree.setColumnWidth(1, 100)
        self.tree.itemChanged.connect(lambda *_: self._timer.start())
        layout.addWidget(self.tree, 1)
        self.summary = QLabel()
        self.summary.setObjectName("muted")
        layout.addWidget(self.summary)
        self.bar = QProgressBar()
        layout.addWidget(self.bar)
        row = QHBoxLayout()
        for text, target in (("Open Recycle Bin", "shell:RecycleBinFolder"), ("Windows Storage Settings", "ms-settings:storagesense")):
            b = QPushButton(text)
            b.setAutoDefault(False)
            b.setEnabled(sys.platform == "win32")
            b.clicked.connect(lambda _=False, t=target: self._open_windows(t))
            row.addWidget(b)
        row.addStretch(1)
        self.clean_btn = QPushButton("Move to Recycle Bin")
        self.clean_btn.setObjectName("danger")
        self.clean_btn.setAutoDefault(False)
        self.clean_btn.clicked.connect(self.clean)
        row.addWidget(self.clean_btn)
        close = QPushButton("Close")
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        row.addWidget(close)
        layout.addLayout(row)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._update_summary)
        self.look()

    def _start(self, work: Callable, done: Callable):
        self.bar.show()
        self.clean_btn.setEnabled(False)
        self.tree.setEnabled(False)
        self.task = TaskThread(work, self)
        self.task.succeeded.connect(done)
        self.task.failed.connect(self._failed)
        self.task.progress.connect(self._progress)
        self.task.start()

    def _finish_task(self):
        if self.task:
            self.task.wait()
            self.task.deleteLater()
            self.task = None
        self.bar.hide()
        self.tree.setEnabled(True)

    def _failed(self, message: str):
        self._finish_task()
        self._update_summary()
        QMessageBox.warning(self, "Cleanup", message)

    def _progress(self, count: int, path: str):
        self.bar.setValue(count)
        self.summary.setText(f"Moving {elide_middle(path, 90)}")

    def look(self):
        self.bar.setRange(0, 0)
        self.summary.setText("Looking for space to clear…")
        self._start(self._finder, self._found)

    def _found(self, groups: List[CleanupGroup]):
        self._finish_task()
        self.tree.blockSignals(True)
        self.tree.clear()
        for group in groups:
            top = QTreeWidgetItem([group.title, human_size(group.size), group.detail])
            top.setData(0, Qt.UserRole, group)
            top.setToolTip(2, group.detail)
            self.tree.addTopLevelItem(top)
            if not group.items:
                continue
            top.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable | Qt.ItemIsAutoTristate)
            for item in group.items:
                child = QTreeWidgetItem([item.path, human_size(item.size), ""])
                child.setData(0, Qt.UserRole, item)
                child.setToolTip(0, item.path)
                child.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
                child.setCheckState(0, Qt.Checked if group.suggested else Qt.Unchecked)
                top.addChild(child)
        self.tree.blockSignals(False)
        self._update_summary()

    def selection(self) -> List[Tuple[CleanupGroup, List[CleanupItem]]]:
        out = []
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            items = [top.child(c).data(0, Qt.UserRole) for c in range(top.childCount()) if top.child(c).checkState(0) == Qt.Checked]
            if items:
                out.append((top.data(0, Qt.UserRole), items))
        return out

    def _update_summary(self):
        if self.task:
            return
        chosen = [i for _, items in self.selection() for i in items]
        if not self.tree.topLevelItemCount():
            self.summary.setText("Nothing to suggest. This PC is already tidy.")
        else:
            self.summary.setText(f"{len(chosen):,} items ticked • {human_size(sum(i.size for i in chosen))}")
        self.clean_btn.setEnabled(bool(chosen))

    def clean(self):
        chosen = self.selection()
        items = [i for _, group_items in chosen for i in group_items]
        if not items or self.task:
            return
        problem = recycle_problem()
        if problem:
            QMessageBox.warning(self, "Cleanup", problem)
            return
        busy = [g.title for g, _ in chosen if g.process and process_running(g.process)]
        if busy:
            QMessageBox.information(self, "Cleanup", "Close these browsers first, or untick them:\n\n" + "\n".join(busy))
            return
        groups = "\n".join(f"• {g.title}: {human_size(sum(i.size for i in its))}" for g, its in chosen)
        if QMessageBox.question(
            self, "Cleanup",
            f"Move {len(items):,} items ({human_size(sum(i.size for i in items))}) to the Recycle Bin?\n\n{groups}",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        self.bar.setRange(0, len(items))
        self._start(lambda task: clean_items(chosen, time.time(), task.cancelled, task.progress.emit), self._cleaned)

    def _cleaned(self, result):
        removed, failed = result
        self._finish_task()
        self.removed.extend(removed)
        text = f"Moved {len(removed):,} items ({human_size(sum(i.size for i in removed))}) to the Recycle Bin."
        if removed:
            text += "\n\nEmpty the Recycle Bin when you are ready to free the space."
        if failed:
            more = f"\n…and {len(failed) - 10:,} more" if len(failed) > 10 else ""
            text += "\n\nKept, usually because they are in use:\n" + "\n".join(failed[:10]) + more
        QMessageBox.information(self, "Cleanup", text)
        self.look()

    def _open_windows(self, target: str):
        try:
            os.startfile(target)  # type: ignore[attr-defined]
        except OSError as exc:
            QMessageBox.warning(self, "Cleanup", str(exc))

    def done(self, result: int):
        # Stop background work before the window goes away. Anything already
        # recycled is still recorded so the chart can be corrected.
        if self.task:
            task = self.task
            task.cancel()
            task.succeeded.disconnect()
            task.failed.disconnect()
            task.succeeded.connect(self._collect)
            QApplication.setOverrideCursor(Qt.WaitCursor)
            task.wait()
            QApplication.processEvents()
            QApplication.restoreOverrideCursor()
            self.task = None
        super().done(result)

    def _collect(self, result):
        if isinstance(result, tuple):
            self.removed.extend(result[0])


# ------------------------------ Helpers ------------------------------
def signed_size(delta: int) -> str:
    return ("+" if delta > 0 else "−" if delta < 0 else "") + human_size(abs(delta))


def percent(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole > 0 else ""


def export_csv(path: str, files: Iterable[EntryNode]):
    # utf-8-sig lets Excel recognise non-English names. Rows start with the
    # full path, so a file name can never be read as a spreadsheet formula.
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["Path", "Size (bytes)", "Size", "Modified"])
        for f in files:
            writer.writerow([f.path, f.size, human_size(f.size), format_mtime(f.mtime)])


def is_system_location(path: str) -> bool:
    if sys.platform != "win32":
        return False
    target = os.path.normcase(path)
    for var in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        base = os.environ.get(var)
        if base and target.startswith(os.path.normcase(base).rstrip("\\") + "\\"):
            return True
    return False


def recycle_problem(path: Optional[str] = None) -> str:
    """Explain why a file cannot be recycled safely, or return ""."""
    if send2trash is None:
        return "Recycle Bin support is unavailable because Send2Trash could not be loaded."
    if sys.platform == "win32":
        # Without pywin32, Send2Trash uses an older Windows API that can
        # silently delete permanently when an item cannot be recycled.
        if not send2trash.__module__.endswith(".modern"):
            return "Recycle Bin support needs the pywin32 package (pip install pywin32)."
        if path is not None:
            get_drive_type = ctypes.windll.kernel32.GetDriveTypeW
            get_drive_type.argtypes = [wintypes.LPCWSTR]
            get_drive_type.restype = wintypes.UINT
            if get_drive_type(os.path.splitdrive(os.path.abspath(path))[0] + "\\") != 3:  # DRIVE_FIXED
                return "This drive has no Recycle Bin (network or removable), so deletion would be permanent."
    return ""


def recycle_path(path: str):
    problem = recycle_problem(path)
    if problem:
        raise RuntimeError(problem + " Nothing was deleted.")
    send2trash(path)
    if os.path.lexists(long_path(path)):
        raise RuntimeError("Windows did not move the item to the Recycle Bin.")


def open_path(path: str):
    if sys.platform == "win32":
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def reveal_path(path: str):
    """Open the containing folder with the item selected."""
    if sys.platform != "win32":
        open_path(os.path.dirname(path))
        return
    if not os.path.lexists(path):
        raise FileNotFoundError("This item no longer exists.")
    explorer = os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "explorer.exe")
    # Explorer needs exactly this quoting; Windows paths cannot contain quotes.
    subprocess.Popen(f'"{explorer}" /select,"{path}"')


def is_admin() -> bool:
    return sys.platform == "win32" and bool(ctypes.windll.shell32.IsUserAnAdmin())


def restart_as_admin(scan_path: str) -> bool:
    """Start an elevated copy that scans *scan_path*. False if declined."""
    args = [scan_path] if getattr(sys, "frozen", False) else [os.path.abspath(__file__), scan_path]
    os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"  # the copy must unpack its own files
    execute = ctypes.windll.shell32.ShellExecuteW
    execute.argtypes = [wintypes.HWND] + [wintypes.LPCWSTR] * 4 + [ctypes.c_int]
    execute.restype = ctypes.c_void_p
    result = execute(None, "runas", sys.executable, subprocess.list2cmdline(args), None, 1)
    return (result or 0) > 32


def show_properties(path: str):
    if sys.platform != "win32":
        QMessageBox.information(None, "Properties", "Windows Properties is available in the Windows build.")
        return

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_ulong), ("fMask", ctypes.c_ulong), ("hwnd", ctypes.c_void_p),
            ("lpVerb", ctypes.c_wchar_p), ("lpFile", ctypes.c_wchar_p), ("lpParameters", ctypes.c_wchar_p),
            ("lpDirectory", ctypes.c_wchar_p), ("nShow", ctypes.c_int), ("hInstApp", ctypes.c_void_p),
            ("lpIDList", ctypes.c_void_p), ("lpClass", ctypes.c_wchar_p), ("hkeyClass", ctypes.c_void_p),
            ("dwHotKey", ctypes.c_ulong), ("hIconOrMonitor", ctypes.c_void_p), ("hProcess", ctypes.c_void_p),
        ]
    SEE_MASK_INVOKEIDLIST = 0x0000000C
    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = SEE_MASK_INVOKEIDLIST
    sei.lpVerb = "properties"
    sei.lpFile = path
    sei.nShow = 1
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
        raise OSError("Unable to open Windows Properties.")


def enumerate_sources():
    out = []
    if sys.platform == "win32":
        try:
            partitions = psutil.disk_partitions(all=False) if psutil else []
        except OSError:
            partitions = []
        if partitions:
            for p in partitions:
                if p.device and p.device not in [x[0] for x in out]:
                    out.append((p.device, p.mountpoint, p.fstype))
        else:
            bitmask = ctypes.windll.kernel32.GetLogicalDrives()
            for i in range(26):
                if bitmask & (1 << i):
                    drive = f"{chr(65+i)}:\\"
                    out.append((drive, drive, ""))
    else:
        out.append(("/", "/", ""))
    return out


# ------------------------------ Main window ------------------------------
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.settings = QSettings(ORG_NAME, APP_NAME)
        self.root: Optional[EntryNode] = None
        self.current: Optional[EntryNode] = None
        self.selected: Optional[EntryNode] = None
        self.scan_thread: Optional[QThread] = None
        self.scan_worker: Optional[ScanWorker] = None
        self.dup_thread: Optional[QThread] = None
        self.dup_worker: Optional[DuplicateWorker] = None
        self.duplicate_groups: List[List[EntryNode]] = []
        self.duplicates_scanned = False
        self._dup_show_results = True
        self._dup_method_name = "Fast metadata"
        self._dup_skipped = 0
        self._last_scan_engine = ""
        self._auto_dup_pending = False
        self._closing = False
        self._restore_path = ""
        self._snapshot = ""
        self._scan_options: dict = {}
        self._pending_options: dict = {}
        self.history: List[EntryNode] = []
        self.history_index = -1
        self.custom_filters = self._load_custom_filters()
        self._active_filter = "All Files"

        self.setWindowTitle(f"{APP_NAME} {VERSION}")
        self.resize(1320, 820)
        self.setMinimumSize(1000, 650)
        icon_path = Path(__file__).with_name("space_rings.ico")
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

        self._build_ui()
        self._apply_style()
        self.refresh_sources()

    # ----- UI -----
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Toolbar
        toolbar = QFrame()
        toolbar.setObjectName("toolbar")
        tb = QHBoxLayout(toolbar)
        tb.setContentsMargins(20, 10, 20, 10)
        tb.setSpacing(9)
        self.back_btn = self._tool_button("◀", "Back", self.go_back)
        self.forward_btn = self._tool_button("▶", "Forward", self.go_forward)
        disks_btn = self._tool_button("▣", "Disks", self.refresh_sources)
        scan_btn = self._tool_button("◎", "Scan", self.scan_selected_source)
        rescan_btn = self._tool_button("↻", "Rescan", self.rescan)
        rescan_btn.setToolTip("Scan the same location again (F5)")
        files_btn = self._tool_button("☰", "Files", lambda: self.show_files())
        files_btn.setToolTip("Find the largest and oldest files in this folder (Ctrl+F)")
        changes_btn = self._tool_button("Δ", "Changes", self.show_changes)
        changes_btn.setToolTip("See what grew or shrank since an earlier scan")
        cleanup_btn = self._tool_button("✦", "Cleanup", self.show_cleanup)
        cleanup_btn.setToolTip("Suggest space that is usually safe to clear")
        settings_btn = self._tool_button("⚙", "Settings", self.open_settings)
        help_btn = self._tool_button("?", "Help", self.show_help)
        for b in (self.back_btn, self.forward_btn, disks_btn, scan_btn, rescan_btn, files_btn, changes_btn, cleanup_btn, settings_btn, help_btn):
            tb.addWidget(b)
        tb.addStretch(1)
        self.filter_combo = QComboBox()
        self.filter_combo.setMinimumWidth(190)
        self.filter_combo.currentIndexChanged.connect(self.apply_filter)
        tb.addWidget(QLabel("Filter"))
        tb.addWidget(self.filter_combo)
        outer.addWidget(toolbar)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        outer.addWidget(splitter, 1)

        # Left panel
        left = QFrame()
        left.setObjectName("panel")
        left.setMinimumWidth(290)
        left.setMaximumWidth(390)
        lv = QVBoxLayout(left)
        lv.setContentsMargins(18, 18, 14, 16)
        source_title = QLabel("SOURCES")
        source_title.setObjectName("sectionTitle")
        lv.addWidget(source_title)
        self.source_list = QListWidget()
        self.source_list.setObjectName("sourceList")
        self.source_list.itemDoubleClicked.connect(lambda _: self.scan_selected_source())
        self.source_list.currentItemChanged.connect(self._source_changed)
        lv.addWidget(self.source_list, 0)
        browse = QPushButton("Choose Folder…")
        browse.clicked.connect(self.choose_folder)
        lv.addWidget(browse)
        lv.addSpacing(12)
        self.path_label = QLabel("No scan selected")
        self.path_label.setWordWrap(True)
        self.path_label.setObjectName("pathLabel")
        lv.addWidget(self.path_label)
        self.capacity_label = QLabel("")
        self.capacity_label.setObjectName("muted")
        lv.addWidget(self.capacity_label)
        lv.addSpacing(12)
        top_title = QLabel("TOP LIST")
        top_title.setObjectName("sectionTitle")
        lv.addWidget(top_title)
        self.top_table = QTableWidget(0, 3)
        self.top_table.setHorizontalHeaderLabels(["Name", "Size", "%"])
        self.top_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.top_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.top_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.top_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.top_table.customContextMenuRequested.connect(self._top_context_menu)
        self.top_table.verticalHeader().setVisible(False)
        self.top_table.setShowGrid(False)
        self.top_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.top_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.top_table.cellClicked.connect(self.top_clicked)
        self.top_table.cellDoubleClicked.connect(self.top_double_clicked)
        lv.addWidget(self.top_table, 1)
        self.dup_btn = QPushButton("Duplicates: not scanned")
        self.dup_btn.clicked.connect(self.duplicate_button_clicked)
        lv.addWidget(self.dup_btn)
        splitter.addWidget(left)

        # Center chart
        center_frame = QFrame()
        center_frame.setObjectName("chartPanel")
        cv = QVBoxLayout(center_frame)
        cv.setContentsMargins(0, 0, 0, 0)
        self.chart = RingChart()
        self.chart.nodeSelected.connect(self.set_selected)
        self.chart.nodeActivated.connect(self.navigate_to)
        self.chart.goUpRequested.connect(self.go_up)
        self.chart.contextRequested.connect(self._node_menu)
        cv.addWidget(self.chart, 1)
        splitter.addWidget(center_frame)

        # Right panel
        right = QFrame()
        right.setObjectName("panel")
        right.setMinimumWidth(230)
        right.setMaximumWidth(290)
        rv = QVBoxLayout(right)
        rv.setContentsMargins(14, 18, 18, 16)
        sel_title = QLabel("SELECTION")
        sel_title.setObjectName("sectionTitle")
        rv.addWidget(sel_title)
        self.sel_name = QLabel("Nothing selected")
        self.sel_name.setWordWrap(True)
        self.sel_name.setObjectName("selectionName")
        rv.addWidget(self.sel_name)
        self.sel_info = QLabel("")
        self.sel_info.setWordWrap(True)
        self.sel_info.setObjectName("muted")
        rv.addWidget(self.sel_info)
        rv.addSpacing(12)
        for label, icon, handler in (
            ("Open", "📂", self.open_selected),
            ("Show in Folder", "📁", self.reveal_selected),
            ("Properties", "ⓘ", self.properties_selected),
            ("Delete", "🗑", self.delete_selected),
        ):
            b = QPushButton(f"{icon}   {label}")
            if label == "Delete":
                b.setObjectName("danger")
            b.setMinimumHeight(44)
            b.clicked.connect(handler)
            rv.addWidget(b)
        rv.addSpacing(12)
        dup_label = QLabel("DUPLICATE SCAN")
        dup_label.setObjectName("sectionTitle")
        rv.addWidget(dup_label)
        self.hash_radio = QRadioButton("Scan with Hash")
        self.fast_radio = QRadioButton("Scan without Hash")
        use_hash = self.settings.value("duplicates/hash", False, bool)
        self.hash_radio.setChecked(use_hash)
        self.fast_radio.setChecked(not use_hash)
        rv.addWidget(self.hash_radio)
        rv.addWidget(self.fast_radio)
        dup_scan = QPushButton("Find Duplicate Files")
        dup_scan.clicked.connect(lambda: self.find_duplicates(show_results=True))
        rv.addWidget(dup_scan)
        rv.addStretch(1)
        splitter.addWidget(right)
        splitter.setSizes([320, 760, 250])

        # Status area
        status = QFrame()
        status.setObjectName("status")
        sh = QHBoxLayout(status)
        sh.setContentsMargins(18, 7, 18, 7)
        self.status_label = QLabel("Ready")
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setMaximumWidth(220)
        self.progress.hide()
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.cancel_work)
        self.cancel_btn.hide()
        sh.addWidget(self.status_label, 1)
        self.admin_btn = QPushButton("Restart as administrator for a faster scan")
        self.admin_btn.clicked.connect(self.restart_elevated)
        self.admin_btn.hide()
        sh.addWidget(self.admin_btn)
        sh.addWidget(self.progress)
        sh.addWidget(self.cancel_btn)
        outer.addWidget(status)

        for keys, handler in (
            ("F5", self.rescan),
            ("Ctrl+F", lambda: self.show_files()),
            ("Backspace", self.go_up),
            ("Alt+Left", self.go_back),
            ("Alt+Right", self.go_forward),
            ("Delete", self.delete_selected),
        ):
            QShortcut(QKeySequence(keys), self, activated=handler)

        self.populate_filter_combo()
        self._update_nav_buttons()

    def _tool_button(self, icon_text, caption, handler):
        b = QToolButton()
        b.setText(f"{icon_text}\n{caption}")
        b.setToolButtonStyle(Qt.ToolButtonTextOnly)
        b.setMinimumSize(64, 56)
        b.clicked.connect(handler)
        return b

    def _apply_style(self):
        self.setStyleSheet("""
            QMainWindow, QWidget { background:#081728; color:#dcecf4; font-family:'Segoe UI'; font-size:10pt; }
            #toolbar { background:#0b2036; border-bottom:1px solid #163a55; }
            #panel { background:#0a192b; border-right:1px solid #143750; }
            #chartPanel { background:#071426; }
            #status { background:#091b2f; border-top:1px solid #15415d; }
            #sectionTitle { color:#53c3e6; font-size:9pt; font-weight:700; letter-spacing:1px; padding:3px 0 6px 0; border-bottom:2px solid #1684aa; }
            #pathLabel { color:#65d4f2; font-size:13pt; font-weight:600; }
            #selectionName { color:#ecf9ff; font-size:12pt; font-weight:600; }
            #muted { color:#8fb0c1; }
            QPushButton, QToolButton { background:#0d2840; color:#d8f3ff; border:1px solid #1a6b8e; border-radius:4px; padding:7px 10px; }
            QPushButton:hover, QToolButton:hover { background:#123a58; border-color:#2db4df; }
            QPushButton:pressed, QToolButton:pressed { background:#0a2136; }
            QPushButton#danger { border-color:#994e62; background:#2b1721; color:#ffd7df; }
            QPushButton#danger:hover { background:#47202d; border-color:#df6b82; }
            QComboBox, QLineEdit, QSpinBox { background:#071522; color:#dcedf5; border:1px solid #24617d; border-radius:3px; padding:6px; }
            QComboBox QAbstractItemView { background:#0b2134; selection-background-color:#175474; }
            QListWidget, QTableWidget, QTreeWidget { background:#081726; alternate-background-color:#0b1d30; border:1px solid #173b53; color:#d9e8ef; }
            QListWidget::item:selected, QTableWidget::item:selected, QTreeWidget::item:selected { background:#144d6b; }
            QTabWidget::pane { border:1px solid #173b53; }
            QTabBar::tab { background:#0a192b; color:#8fb0c1; padding:8px 18px; border:1px solid #173b53; }
            QTabBar::tab:selected { background:#0d2a42; color:#68c9e7; }
            QMenu { background:#0b2134; border:1px solid #24617d; }
            QMenu::item { padding:6px 24px; }
            QMenu::item:selected { background:#175474; }
            QPushButton:disabled, QToolButton:disabled { color:#4f6b7a; border-color:#17384c; }
            QHeaderView::section { background:#0d2a42; color:#68c9e7; border:none; padding:6px; }
            QProgressBar { border:1px solid #1c5c79; background:#071522; text-align:center; color:#dcecf4; height:14px; }
            QProgressBar::chunk { background:#23a8cf; }
            QLabel, QRadioButton, QCheckBox { background:transparent; }
            QRadioButton, QCheckBox { color:#cce0ea; spacing:7px; }
            QRadioButton::indicator, QCheckBox::indicator, QTableWidget::indicator, QTreeWidget::indicator { width:12px; height:12px; border:1px solid #2db4df; background:#071522; }
            QRadioButton::indicator { border-radius:7px; }
            QRadioButton::indicator:checked, QCheckBox::indicator:checked, QTableWidget::indicator:checked, QTreeWidget::indicator:checked { background:#2db4df; }
            QTreeWidget::item { padding:3px 0; }
            QTreeWidget::indicator:indeterminate { background:#17607a; }
            QSplitter::handle { background:#14354b; width:1px; }
        """)

    # ----- Sources / scan -----
    def refresh_sources(self):
        self.source_list.clear()
        for device, mount, fs in enumerate_sources():
            item = QListWidgetItem(f"{device}    {fs}")
            item.setData(Qt.UserRole, mount)
            self.source_list.addItem(item)
        folder = QListWidgetItem("Choose folder…")
        folder.setData(Qt.UserRole, "__folder__")
        self.source_list.addItem(folder)
        if self.source_list.count():
            self.source_list.setCurrentRow(0)

    def _source_changed(self, current, previous):
        if not current:
            return
        path = current.data(Qt.UserRole)
        if path and path != "__folder__" and os.path.exists(path):
            self.path_label.setText(path)
            try:
                usage = shutil.disk_usage(path)
                self.capacity_label.setText(f"{human_size(usage.used)} used • {human_size(usage.free)} free • {human_size(usage.total)} total")
            except OSError:
                self.capacity_label.setText("")

    def choose_folder(self):
        path = QFileDialog.getExistingDirectory(self, "Choose folder to scan", self.settings.value("last_folder", os.path.expanduser("~")))
        if path:
            self.settings.setValue("last_folder", path)
            self.start_scan(path)

    def scan_selected_source(self):
        item = self.source_list.currentItem()
        if not item:
            return
        path = item.data(Qt.UserRole)
        if path == "__folder__":
            self.choose_folder()
        elif path:
            self.start_scan(path)

    def rescan(self):
        """Scan the same location again and return to the folder being viewed."""
        if self.root and self.current:
            self.start_scan(self.root.path, self.current.path)
        else:
            self.scan_selected_source()

    def restart_elevated(self):
        if not self.root:
            return
        try:
            started = restart_as_admin(self.root.path)
        except Exception as exc:
            QMessageBox.warning(self, "Restart as administrator", str(exc))
            return
        if started:
            self.close()

    def start_scan(self, path: str, restore_path: str = ""):
        if self._closing:
            return
        if self.scan_thread is not None:
            QMessageBox.information(self, "Scan", "A disk scan is already running.")
            return
        if self.dup_thread is not None:
            QMessageBox.information(
                self,
                "Scan",
                "A duplicate scan is running. Cancel it before starting a new disk scan.",
            )
            return
        engine = self.settings.value("scan/engine", "Auto")
        exclude = tuple(e.strip() for e in str(self.settings.value("scan/exclude_exts", "")).split(",") if e.strip())
        exclude_system = self.settings.value("scan/exclude_system", False, bool)
        self._auto_dup_pending = False
        self._restore_path = restore_path
        self.admin_btn.hide()
        self.progress.show()
        self.cancel_btn.show()
        self.status_label.setText(f"Starting {engine} scan: {path}")
        self.scan_thread = QThread(self)
        self.scan_worker = ScanWorker(path, engine, exclude, exclude_system, self.settings.value("history/save", True, bool))
        self._pending_options = self.scan_worker.options()
        self.scan_worker.moveToThread(self.scan_thread)
        self.scan_thread.started.connect(self.scan_worker.run)
        self.scan_worker.progress.connect(self.scan_progress)
        self.scan_worker.finished.connect(self.scan_finished)
        self.scan_worker.failed.connect(self.scan_failed)
        self.scan_worker.cancelled.connect(self.scan_cancelled)
        self.scan_worker.finished.connect(self.scan_thread.quit)
        self.scan_worker.failed.connect(self.scan_thread.quit)
        self.scan_worker.cancelled.connect(self.scan_thread.quit)
        self.scan_thread.finished.connect(self.scan_worker.deleteLater)
        self.scan_thread.finished.connect(self._scan_thread_finished)
        self.scan_thread.finished.connect(self.scan_thread.deleteLater)
        self.scan_thread.start()

    def scan_progress(self, count, text):
        self.status_label.setText(f"{text} • {count:,} items")

    def _clear_duplicate_state(self, reset_filter=False):
        for group in self.duplicate_groups:
            for node in group:
                node.is_duplicate = False
        self.duplicate_groups = []
        self.duplicates_scanned = False
        self._dup_skipped = 0
        self.chart.invalidate_size_cache()
        if reset_filter:
            data = self.filter_combo.currentData()
            if data and data[0] == "duplicates":
                self.filter_combo.blockSignals(True)
                self.filter_combo.setCurrentIndex(0)
                self.filter_combo.blockSignals(False)
                self._active_filter = self.filter_combo.currentText()
                self.chart.set_filter((), False)
        self.dup_btn.setText("Duplicates: not scanned")

    def scan_finished(self, root: EntryNode, stats: ScanStats):
        self.root = root
        self.current = root
        self.selected = None
        self._clear_duplicate_state(reset_filter=True)
        self.history = [root]
        self.history_index = 0
        self.chart.min_angle = float(self.settings.value("chart/min_angle", 2))
        self.chart.set_root(root)
        self.path_label.setText(root.path)
        try:
            usage = shutil.disk_usage(root.path)
            self.capacity_label.setText(f"{human_size(root.size)} scanned • {human_size(usage.free)} free")
        except OSError:
            self.capacity_label.setText(f"{human_size(root.size)} scanned")
        self.populate_top_list()
        self.set_selected(None)
        self.progress.hide()
        self.cancel_btn.hide()
        self._last_scan_engine = stats.engine
        self._snapshot = stats.snapshot
        self._scan_options = self._pending_options
        earlier = self._earlier_snapshots()
        changed = f" • {signed_size(root.size - earlier[0].size)} since last scan" if earlier and root.size != earlier[0].size else ""
        self.status_label.setToolTip(stats.fallback_reason)
        self.status_label.setText(
            f"Scan complete • {stats.files:,} files • {stats.folders:,} folders • {human_size(root.size)} • {stats.elapsed:.1f}s • {stats.engine} • {stats.inaccessible:,} skipped/inaccessible"
            + (f" • {stats.online_only:,} online-only not counted" if stats.online_only else "")
            + changed
        )
        self._update_nav_buttons()
        self.admin_btn.setVisible(bool(stats.fallback_reason) and sys.platform == "win32" and not is_admin())
        self._restore_folder()
        self._auto_dup_pending = self.settings.value("duplicates/auto_scan", False, bool)

    def _restore_folder(self):
        wanted, self._restore_path = self._restore_path, ""
        if not wanted or not self.root:
            return
        node = self.root
        while node.path != wanted:
            node = next((c for c in node.children if c.is_dir and (wanted + os.sep).startswith(c.path + os.sep)), None)
            if node is None:
                return  # the folder no longer exists; stay at the top
        if node is not self.root:
            self.navigate_to(node)

    def scan_failed(self, message):
        self._auto_dup_pending = False
        self.progress.hide()
        self.cancel_btn.hide()
        self.status_label.setText("Scan failed")
        if not self._closing:
            QMessageBox.critical(self, "Scan failed", message)

    def scan_cancelled(self):
        self._auto_dup_pending = False
        self.progress.hide()
        self.cancel_btn.hide()
        self.status_label.setText("Scan cancelled")

    def _scan_thread_finished(self):
        self.scan_worker = None
        self.scan_thread = None
        if self._auto_dup_pending and self.root and not self._closing:
            self._auto_dup_pending = False
            self.find_duplicates(show_results=False)
        self._finish_close_if_ready()

    def cancel_work(self):
        requested = False
        if self.scan_worker and self.scan_thread and self.scan_thread.isRunning():
            self.scan_worker.stop()
            requested = True
        if self.dup_worker and self.dup_thread and self.dup_thread.isRunning():
            self.dup_worker.stop()
            requested = True
        if requested:
            self.status_label.setText("Cancelling…")

    # ----- Navigation -----
    def navigate_to(self, node: EntryNode, push=True):
        if not node or not node.is_dir:
            return
        self.current = node
        self.chart.set_root(node)
        self.path_label.setText(node.path)
        self.capacity_label.setText(f"{human_size(node.size)} in folder")
        self.populate_top_list()
        self.set_selected(node)
        if push:
            if self.history_index < len(self.history) - 1:
                self.history = self.history[: self.history_index + 1]
            self.history.append(node)
            self.history_index += 1
        self._update_nav_buttons()

    def go_up(self):
        if self.current and self.current.parent:
            self.navigate_to(self.current.parent)

    def go_back(self):
        if self.history_index > 0:
            self.history_index -= 1
            self.navigate_to(self.history[self.history_index], push=False)

    def go_forward(self):
        if self.history_index + 1 < len(self.history):
            self.history_index += 1
            self.navigate_to(self.history[self.history_index], push=False)

    def _update_nav_buttons(self):
        self.back_btn.setEnabled(self.history_index > 0)
        self.forward_btn.setEnabled(0 <= self.history_index < len(self.history) - 1)

    # ----- Top list -----
    def populate_top_list(self):
        nodes = self._filtered_children(self.current)[:250] if self.current else []
        total = self._display_size(self.current) if self.current else 0
        self.top_table.setRowCount(len(nodes))
        for r, node in enumerate(nodes):
            size = self._display_size(node)
            nitem = QTableWidgetItem(("📁 " if node.is_dir else "  ") + node.name)
            nitem.setData(Qt.UserRole, node)
            nitem.setToolTip(node.name)
            self.top_table.setItem(r, 0, nitem)
            self.top_table.setItem(r, 1, QTableWidgetItem(human_size(size)))
            self.top_table.setItem(r, 2, QTableWidgetItem(percent(size, total)))

    def _display_size(self, node: EntryNode) -> int:
        # Share the chart's cached filtered aggregate instead of traversing
        # every descendant again for every top-list row.
        return self.chart.effective_size(node)

    def _filtered_children(self, node):
        vals = [(c, self._display_size(c)) for c in node.children]
        vals = [(c, s) for c, s in vals if s > 0]
        vals.sort(key=lambda cs: cs[1], reverse=True)
        return [c for c, _ in vals]

    def top_clicked(self, row, col):
        item = self.top_table.item(row, 0)
        if item:
            self.set_selected(item.data(Qt.UserRole))

    def top_double_clicked(self, row, col):
        item = self.top_table.item(row, 0)
        if item:
            node = item.data(Qt.UserRole)
            if node.is_dir:
                self.navigate_to(node)
            else:
                self.set_selected(node)
                self.open_selected()

    # ----- Filters -----
    def _load_custom_filters(self):
        raw = self.settings.value("filters/custom", "{}")
        try:
            data = json.loads(raw)
            filters = {str(k): parse_extensions(",".join(map(str, v))) for k, v in data.items()}
            return {k: v for k, v in filters.items() if v}
        except Exception:
            return {}

    def _save_custom_filters(self):
        self.settings.setValue("filters/custom", json.dumps(self.custom_filters))

    def populate_filter_combo(self):
        self.filter_combo.blockSignals(True)
        self.filter_combo.clear()
        for f in DEFAULT_FILTERS:
            self.filter_combo.addItem(f.name, ("filter", f.extensions))
        for name, exts in sorted(self.custom_filters.items()):
            self.filter_combo.addItem(name, ("filter", tuple(exts)))
        self.filter_combo.addItem("Duplicate Files", ("duplicates", ()))
        self.filter_combo.insertSeparator(self.filter_combo.count())
        self.filter_combo.addItem("Add filter…", ("add", ()))
        self.filter_combo.addItem("Configure filters…", ("config", ()))
        # Restore the applied filter, not the current entry: that can be the
        # "Add filter…" command itself, which would reopen the dialog forever.
        ix = self.filter_combo.findText(self._active_filter)
        self.filter_combo.setCurrentIndex(ix if ix >= 0 else 0)
        self.filter_combo.blockSignals(False)

    def _current_filter_spec(self):
        data = self.filter_combo.currentData()
        if not data:
            return (), False
        kind, exts = data
        return tuple(exts), kind == "duplicates"

    def apply_filter(self):
        data = self.filter_combo.currentData()
        if not data:
            return
        kind, exts = data
        if kind in ("add", "config"):
            dlg = FilterConfigDialog(self.custom_filters, self)
            if kind == "add":
                QTimer.singleShot(0, dlg.add_filter)
            if dlg.exec() == QDialog.Accepted:
                self.custom_filters = dlg.custom
                self._save_custom_filters()
            self.populate_filter_combo()
            self.apply_filter()
            return
        if kind == "duplicates" and self.root and not self.duplicates_scanned:
            # A running or newly started scan applies this filter when it ends.
            if self.dup_thread is None:
                if QMessageBox.question(self, "Duplicate filter", "Duplicates have not been scanned yet. Scan now?") == QMessageBox.Yes:
                    self.find_duplicates()
                if self.dup_thread is None:
                    self.filter_combo.setCurrentIndex(max(0, self.filter_combo.findText(self._active_filter)))
            return
        self._active_filter = self.filter_combo.currentText()
        self.chart.set_filter(tuple(exts), kind == "duplicates")
        self.populate_top_list()

    # ----- Selection operations -----
    def set_selected(self, node: Optional[EntryNode]):
        self.selected = node
        if not node:
            self.sel_name.setText("Nothing selected")
            self.sel_info.setText("")
            return
        self.sel_name.setText(node.name)
        kind = "Folder" if node.is_dir else "File"
        dup = "\nDuplicate candidate" if node.is_duplicate else ""
        self.sel_info.setText(f"{kind} • {human_size(node.size)}{dup}\n{node.path}")

    def run_file_action(self, title: str, action, node: Optional[EntryNode]):
        if not node:
            return
        try:
            action(node.path)
        except Exception as exc:
            QMessageBox.warning(self, title, str(exc))

    def open_selected(self):
        self.run_file_action("Open", open_path, self.selected)

    def reveal_selected(self):
        self.run_file_action("Show in Folder", reveal_path, self.selected)

    def properties_selected(self):
        self.run_file_action("Properties", show_properties, self.selected)

    def _node_menu(self, node: EntryNode, global_pos):
        menu = QMenu(self)
        if node.is_dir:
            menu.addAction("Look Inside", lambda: self.navigate_to(node))
            menu.addAction("List Files…", lambda: self.show_files(node))
        menu.addAction("Open", self.open_selected)
        menu.addAction("Show in Folder", self.reveal_selected)
        menu.addAction("Copy Path", lambda: QApplication.clipboard().setText(node.path))
        menu.addAction("Properties", self.properties_selected)
        menu.addSeparator()
        menu.addAction("Delete…", self.delete_selected)
        menu.exec(global_pos)
        menu.deleteLater()

    def _top_context_menu(self, pos):
        item = self.top_table.itemAt(pos)
        if item:
            node = self.top_table.item(item.row(), 0).data(Qt.UserRole)
            self.set_selected(node)
            self._node_menu(node, self.top_table.viewport().mapToGlobal(pos))

    def _earlier_snapshots(self) -> List[Snapshot]:
        if not self.root:
            return []
        return [s for s in list_snapshots(self.root.path, self._scan_options) if s.file != self._snapshot]

    def _find_folder(self, path: str) -> Optional[EntryNode]:
        """Find the closest scanned folder at or above *path*."""
        node = self.root
        target = os.path.normcase(path) + os.sep
        while node:
            deeper = next((c for c in node.children if c.is_dir and target.startswith(os.path.normcase(c.path) + os.sep)), None)
            if deeper is None:
                return node
            node = deeper
        return None

    def show_changes(self):
        if not self.root:
            QMessageBox.information(self, "Changes", "Scan a drive or folder first.")
            return
        earlier = self._earlier_snapshots()
        if not earlier:
            text = ("There is no earlier scan of this location to compare with yet.\n\n"
                    "Space Rings remembers folder sizes after each scan. Scan here again later to see what changed.")
            if not self.settings.value("history/save", True, bool):
                text = "Scan history is turned off. Turn it on in Settings, then scan now and again later to see what changed."
            QMessageBox.information(self, "Changes", text)
            return
        dialog = ChangesDialog(self.root, self._last_scan_engine, earlier, self)
        dialog.exec()
        if dialog.chosen:
            folder = self._find_folder(os.path.join(self.root.path, dialog.chosen))
            if folder and folder is not self.current:
                self.navigate_to(folder)
        dialog.deleteLater()

    def show_cleanup(self):
        if self.scan_thread is not None or self.dup_thread is not None:
            QMessageBox.information(self, "Cleanup", "Wait for background scanning to finish.")
            return
        dialog = CleanupDialog(self)
        dialog.exec()
        nodes = []
        if self.root:
            for item in dialog.removed:
                path = os.path.normcase(item.path)
                folder = self._find_folder(os.path.dirname(item.path))
                nodes.extend(c for c in (folder.children if folder else []) if os.path.normcase(c.path) == path)
        if nodes:
            self._apply_deleted_nodes(nodes)
        if dialog.removed:
            size = human_size(sum(i.size for i in dialog.removed))
            self.status_label.setText(f"Moved {len(dialog.removed):,} item(s) to the Recycle Bin • {size} • empty it to free the space")
        dialog.deleteLater()

    def show_files(self, folder: Optional[EntryNode] = None):
        folder = folder or self.current
        if not folder:
            QMessageBox.information(self, "Files", "Scan a drive or folder first.")
            return
        if self.scan_thread is not None:
            QMessageBox.information(self, "Files", "Wait for the disk scan to finish.")
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            dialog = FilesDialog(folder, self)
        finally:
            QApplication.restoreOverrideCursor()
        dialog.exec()
        dialog.deleteLater()

    @staticmethod
    def _is_within(node: Optional[EntryNode], ancestor: EntryNode) -> bool:
        cur = node
        while cur:
            if cur is ancestor:
                return True
            cur = cur.parent
        return False

    def _apply_deleted_nodes(self, nodes: List[EntryNode]):
        if not nodes:
            return
        unique_nodes = []
        seen_ids = set()
        for node in nodes:
            if id(node) not in seen_ids:
                unique_nodes.append(node)
                seen_ids.add(id(node))
        nodes = unique_nodes
        deleted_set = seen_ids

        # Work out a valid view before detaching directory nodes from parents.
        new_current = self.current
        for node in nodes:
            if self._is_within(new_current, node):
                new_current = node.parent or self.root

        parents = {id(n.parent): n.parent for n in nodes if n.parent}
        for parent in parents.values():
            parent.children = [c for c in parent.children if id(c) not in deleted_set]
        for node in nodes:
            parent = node.parent
            if not parent:
                continue
            delta = node.size
            cur = parent
            while cur:
                cur.size = max(0, cur.size - delta)
                cur = cur.parent

        # Remove deleted directories and descendants from navigation history.
        # The position moves with them, so Back and Forward stay correct.
        def is_deleted(node: Optional[EntryNode]) -> bool:
            while node:
                if id(node) in deleted_set:
                    return True
                node = node.parent
            return False

        kept_history = []
        position = -1
        for i, hist in enumerate(self.history):
            if not is_deleted(hist) and not (kept_history and kept_history[-1] is hist):
                kept_history.append(hist)
            if i <= self.history_index:
                position = len(kept_history) - 1
        self.history = kept_history

        self._clear_duplicate_state(reset_filter=True)
        self.chart.invalidate_size_cache()

        if new_current is None or any(id(new_current) == did for did in deleted_set):
            new_current = self.root
        if new_current:
            self.current = new_current
            self.chart.set_root(new_current, animate=False)
            self.path_label.setText(new_current.path)
            self.capacity_label.setText(f"{human_size(new_current.size)} in folder")
            if position < 0 or self.history[position] is not new_current:
                position += 1
                self.history.insert(position, new_current)
            self.history_index = position
        else:
            self.history_index = -1

        self.set_selected(None)
        self.populate_top_list()
        self._update_nav_buttons()
        self.chart.update()

    def delete_selected(self):
        if self.selected:
            self.recycle_nodes([self.selected], self)

    @staticmethod
    def _recycle_node(node: EntryNode):
        st = os.stat(long_path(node.path), follow_symlinks=False)
        if is_link(st):
            raise RuntimeError("Selection is now a link; rescan before deleting.")
        if statmod.S_ISDIR(st.st_mode) != node.is_dir:
            raise RuntimeError("Selection changed type; rescan before deleting.")
        if not node.is_dir:
            DuplicateDialog._verify_snapshot(node)
        recycle_path(node.path)

    def recycle_nodes(self, nodes: List[EntryNode], parent: QWidget) -> List[EntryNode]:
        """Confirm, move nodes to the Recycle Bin and return those that went."""
        if not nodes:
            return []
        if self.scan_thread is not None or self.dup_thread is not None or self._closing:
            QMessageBox.information(parent, "Delete", "Wait for background scanning to finish.")
            return []
        if any(n is self.root for n in nodes):
            QMessageBox.information(parent, "Delete", "The scanned drive or folder itself cannot be deleted here.")
            return []
        size = human_size(sum(n.size for n in nodes))
        if len(nodes) == 1:
            kind = "folder" if nodes[0].is_dir else "file"
            msg = f"Move this {kind} to the Recycle Bin?\n\n{nodes[0].path}\n\n{size}"
        else:
            listed = "\n".join(n.path for n in nodes[:8])
            more = f"\n…and {len(nodes) - 8:,} more" if len(nodes) > 8 else ""
            msg = f"Move these {len(nodes):,} items to the Recycle Bin?\n\n{listed}{more}\n\n{size}"
        if any(is_system_location(n.path) for n in nodes):
            msg = "WARNING: this includes items inside Windows or Program Files. Removing them can break Windows or installed software.\n\n" + msg
        if QMessageBox.question(parent, "Delete", msg, QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return []
        deleted, failed = [], []
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for node in nodes:
                try:
                    self._recycle_node(node)
                    deleted.append(node)
                except Exception as exc:
                    failed.append(f"{node.path}: {exc}")
        finally:
            QApplication.restoreOverrideCursor()
        if deleted:
            self._apply_deleted_nodes(deleted)
            freed = human_size(sum(n.size for n in deleted))
            self.status_label.setText(f"Moved {len(deleted):,} item(s) to the Recycle Bin • {freed} • duplicate results cleared")
        if failed:
            more = f"\n…and {len(failed) - 12:,} more" if len(failed) > 12 else ""
            QMessageBox.warning(parent, "Delete", "Not deleted:\n" + "\n".join(failed[:12]) + more)
        return deleted

    # ----- Duplicates -----
    def _show_duplicate_results(self):
        if self.scan_thread is not None or self.dup_thread is not None or self._closing:
            return
        if not self.duplicates_scanned:
            self.find_duplicates(show_results=True)
            return
        if not self.duplicate_groups:
            QMessageBox.information(
                self,
                "Duplicates",
                f"No duplicate groups were found with {self._dup_method_name.lower()}.",
            )
            return
        dlg = DuplicateDialog(self.duplicate_groups, self)
        dlg.exec()
        if dlg.deleted_nodes:
            self._apply_deleted_nodes(dlg.deleted_nodes)
            self.status_label.setText(
                f"Moved {len(dlg.deleted_nodes):,} duplicate file(s) to the Recycle Bin • results invalidated"
            )

    def duplicate_button_clicked(self):
        self._show_duplicate_results()

    def find_duplicates(self, show_results=True):
        if self._closing:
            return
        if not self.root:
            QMessageBox.information(self, "Duplicates", "Scan a drive or folder first.")
            return
        if self.scan_thread is not None:
            QMessageBox.information(self, "Duplicates", "Wait for the disk scan to finish before scanning duplicates.")
            return
        if self.dup_thread is not None:
            return

        use_hash = self.hash_radio.isChecked()
        self.settings.setValue("duplicates/hash", use_hash)
        self._dup_show_results = bool(show_results)
        self._dup_method_name = "Content hash" if use_hash else "Fast metadata"
        self._clear_duplicate_state(reset_filter=False)
        self.progress.show()
        self.cancel_btn.show()
        self.dup_btn.setText(f"Duplicates: scanning ({self._dup_method_name})…")
        self.status_label.setText(f"Preparing duplicate scan • {self._dup_method_name}…")
        self.dup_thread = QThread(self)
        self.dup_worker = DuplicateWorker(self.root, use_hash)
        self.dup_worker.moveToThread(self.dup_thread)
        self.dup_thread.started.connect(self.dup_worker.run)
        self.dup_worker.progress.connect(self.duplicate_progress)
        self.dup_worker.finished.connect(self.duplicates_finished)
        self.dup_worker.failed.connect(self.duplicates_failed)
        self.dup_worker.cancelled.connect(self.duplicates_cancelled)
        self.dup_worker.finished.connect(self.dup_thread.quit)
        self.dup_worker.failed.connect(self.dup_thread.quit)
        self.dup_worker.cancelled.connect(self.dup_thread.quit)
        self.dup_thread.finished.connect(self.dup_worker.deleteLater)
        self.dup_thread.finished.connect(self._dup_thread_finished)
        self.dup_thread.finished.connect(self.dup_thread.deleteLater)
        self.dup_thread.start()

    def duplicate_progress(self, count, message):
        self.status_label.setText(message)

    def duplicates_finished(self, result: DuplicateScanResult):
        groups = result.groups
        for group in groups:
            for node in group:
                node.is_duplicate = True
        self.duplicate_groups = groups
        self.duplicates_scanned = True
        self._dup_skipped = result.skipped
        self.progress.hide()
        self.cancel_btn.hide()
        count = sum(len(g) for g in groups)
        wasted = sum(g[0].size * (len(g)-1) for g in groups)
        self.dup_btn.setText(f"Duplicates: {count:,} files • {human_size(wasted)}")
        skipped = f" • {result.skipped:,} unreadable/changed skipped" if result.skipped else ""
        self.status_label.setText(
            f"Duplicate scan complete ({self._dup_method_name}) • {len(groups):,} groups • "
            f"up to {human_size(wasted)} recoverable{skipped} • Disk engine: {self._last_scan_engine}"
        )
        self.chart.invalidate_size_cache()
        exts, dup_only = self._current_filter_spec()
        self._active_filter = self.filter_combo.currentText()
        self.chart.set_filter(exts, dup_only)
        self.populate_top_list()
        self.chart.update()

    def duplicates_failed(self, message):
        self._clear_duplicate_state(reset_filter=True)
        self.populate_top_list()
        self.progress.hide()
        self.cancel_btn.hide()
        self.dup_btn.setText("Duplicates: scan failed")
        self.status_label.setText("Duplicate scan failed")
        if not self._closing:
            QMessageBox.warning(self, "Duplicate scan", message)

    def duplicates_cancelled(self):
        self._clear_duplicate_state(reset_filter=True)
        self.populate_top_list()
        self.progress.hide()
        self.cancel_btn.hide()
        self.dup_btn.setText("Duplicates: not scanned")
        self.status_label.setText("Duplicate scan cancelled")
        self.chart.update()

    def _dup_thread_finished(self):
        self.dup_worker = None
        self.dup_thread = None
        if self._dup_show_results and self.duplicates_scanned and not self._closing:
            self._show_duplicate_results()
        self._finish_close_if_ready()

    # ----- Settings/help -----
    def open_settings(self):
        d = SettingsDialog(self.settings, self)
        if d.exec() == QDialog.Accepted:
            self.chart.min_angle = float(self.settings.value("chart/min_angle", 2))
            use_hash = self.settings.value("duplicates/hash", False, bool)
            self.hash_radio.setChecked(use_hash)
            self.fast_radio.setChecked(not use_hash)
            self.chart.update()

    def show_help(self):
        QMessageBox.information(
            self,
            f"{APP_NAME} {VERSION}",
            "Space Rings is a Windows disk-space analyzer with a five-level rings chart.\n\n"
            "• Double-click a disk source or press Scan.\n"
            "• Click chart sectors to drill into folders; click the center disc to go up.\n"
            "• Use the Filter menu to isolate file types or duplicate candidates.\n"
            "• Duplicate scan can use a fast metadata signature or content hashing.\n"
            "• Files (Ctrl+F) finds the largest, oldest or matching files, shows file types and exports CSV.\n"
            "• Changes shows what grew or shrank since an earlier scan of the same place.\n"
            "• Cleanup suggests space that is usually safe to clear and always asks first.\n"
            "• Right-click a sector or list row for more actions.\n"
            "• F5 rescans, Backspace goes up, Alt+Left and Alt+Right go back and forward, Delete recycles.\n"
            "• Open, inspect Properties, or move selected items to the Recycle Bin.\n\n"
            "MFT mode uses NTFS/USN enumeration when scanning a Windows NTFS drive root and falls back safely in Auto mode."
        )

    def _finish_close_if_ready(self):
        if not self._closing:
            return
        scan_running = self.scan_thread is not None
        dup_running = self.dup_thread is not None
        if not scan_running and not dup_running:
            QTimer.singleShot(0, self.close)

    def closeEvent(self, event):
        scan_running = self.scan_thread is not None
        dup_running = self.dup_thread is not None
        if scan_running or dup_running:
            self._closing = True
            if self.scan_worker and self.scan_thread and self.scan_thread.isRunning():
                self.scan_worker.stop()
            if self.dup_worker and self.dup_thread and self.dup_thread.isRunning():
                self.dup_worker.stop()
            self.status_label.setText("Cancelling background work before exit…")
            event.ignore()
            return
        event.accept()


def main():
    if "--self-check" in sys.argv:
        # Used by the build to prove safe recycling works in the packaged EXE.
        sys.exit(1 if recycle_problem() else 0)
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(ORG_NAME)
    app.setApplicationVersion(VERSION)
    win = MainWindow()
    win.show()
    # A folder or drive given on the command line is scanned straight away.
    start_path = next((a for a in sys.argv[1:] if os.path.isdir(a)), None)
    if start_path:
        QTimer.singleShot(0, lambda: win.start_scan(start_path))
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
