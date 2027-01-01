"""Disk audit scanner for Desktop Cleanup.

Pure stdlib. Produces a list of findings and a folder size tree.
Every finding has: id, category, path, bytes, kind, reason, confidence, action.
  confidence: "safe" (can be recycled without much thought), "review" (look first), "keep" (informational)
  action:     "recycle" (app can send to Recycle Bin), "command" (user runs a command), "none"
Nothing in this module deletes anything.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import sys
import time
from collections import defaultdict

MB = 1024 ** 2
GB = 1024 ** 3
HOME = os.path.expanduser("~")
LOCAL = os.environ.get("LOCALAPPDATA", os.path.join(HOME, "AppData", "Local"))
ROAMING = os.environ.get("APPDATA", os.path.join(HOME, "AppData", "Roaming"))
WINDIR = os.environ.get("WINDIR", r"C:\Windows")
PROGRAMDATA = os.environ.get("PROGRAMDATA", r"C:\ProgramData")

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".mxf", ".m4v", ".webm", ".braw", ".360"}
INSTALLER_EXT = {".exe", ".msi", ".msix", ".appx", ".dmg", ".pkg"}
ARCHIVE_EXT = {".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".iso"}
GOPRO_SIDE_EXT = {".lrv", ".thm"}
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000  # OneDrive files-on-demand placeholder


def fmt_bytes(n: float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# ---------------------------------------------------------------- size walking

class Walker:
    """One pass over a tree, recording the size of every directory.

    Cloud placeholders (OneDrive files-on-demand) count as 0 bytes on disk.
    """

    def __init__(self, progress=None):
        self.dir_sizes: dict[str, int] = {}
        self.files_seen = 0
        self.errors = 0
        self.progress = progress
        self._last_tick = 0.0

    def walk(self, root: str) -> int:
        total = 0
        try:
            with os.scandir(root) as it:
                for e in it:
                    try:
                        if e.is_symlink():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            total += self.walk(e.path)
                        else:
                            st = e.stat(follow_symlinks=False)
                            if not (st.st_file_attributes & FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS):
                                total += st.st_size
                            self.files_seen += 1
                    except (PermissionError, FileNotFoundError, OSError):
                        self.errors += 1
        except (PermissionError, FileNotFoundError, NotADirectoryError, OSError):
            self.errors += 1
        self.dir_sizes[root] = total
        if self.progress and time.time() - self._last_tick > 0.25:
            self._last_tick = time.time()
            self.progress(root, self.files_seen)
        return total


def dir_size(path: str) -> int:
    if not os.path.isdir(path):
        return 0
    return Walker().walk(path)


def file_size(path: str) -> int:
    try:
        return os.stat(path).st_size
    except OSError:
        return 0


def is_link(path: str) -> bool:
    """A symlink, junction or mounted folder: what is inside belongs to another place."""
    try:
        return os.path.islink(path) or bool(getattr(os.lstat(path), "st_reparse_tag", 0) & 0x20000000)
    except OSError:
        return True


def _stop(e: OSError):
    raise e


def own_folders(root: str, onerror=None) -> list[tuple[str, list[str], list[str]]]:
    """os.walk from the deepest folder up, without the links inside root."""
    out = []
    for dp, dn, fn in os.walk(root, onerror=onerror):
        dn[:] = [d for d in dn if not is_link(os.path.join(dp, d))]
        out.append((dp, dn, fn))
    return out[::-1]


def stamp(path: str) -> list | None:
    """What an item looks like now: [real path, bytes, newest change, number of files].
    None when it is gone or can't be read in full. Recycling compares this with the scan."""
    try:
        real = os.path.normcase(os.path.realpath(path))
        if not os.path.isdir(path):
            st = os.stat(path)
            return [real, st.st_size, st.st_mtime, 1]
        stats = [os.lstat(os.path.join(dp, f)) for dp, _, fn in own_folders(path, _stop) for f in fn]
        return [real, sum(s.st_size for s in stats), max((s.st_mtime for s in stats), default=0), len(stats)]
    except OSError:
        return None


def same_file(a: str, b: str) -> bool:
    """One file under two names (overlapping folders, junctions, a mapped drive). In doubt: yes."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return True


def path_size(path: str) -> int:
    return dir_size(path) if os.path.isdir(path) else file_size(path)


def tree(walker: Walker, root: str, depth: int = 3, min_bytes: int = 100 * MB) -> dict:
    """Nested size tree from a finished walker."""
    def node(p: str, d: int) -> dict:
        n = {"path": p, "name": os.path.basename(p) or p, "bytes": walker.dir_sizes.get(p, 0), "children": []}
        if d < depth:
            kids = []
            try:
                with os.scandir(p) as it:
                    for e in it:
                        if e.is_dir(follow_symlinks=False) and e.path in walker.dir_sizes:
                            if walker.dir_sizes[e.path] >= min_bytes:
                                kids.append(node(e.path, d + 1))
            except OSError:
                pass
            kids.sort(key=lambda k: -k["bytes"])
            n["children"] = kids
        return n
    return node(root, 0)


# ---------------------------------------------------------------- windows bits

def recycle_bin_size(drive: str = "C:\\") -> tuple[int, int]:
    """(bytes, items) via SHQueryRecycleBinW."""
    class SHQUERYRBINFO(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("i64Size", ctypes.c_longlong), ("i64NumItems", ctypes.c_longlong)]
    info = SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(info)
    try:
        res = ctypes.windll.shell32.SHQueryRecycleBinW(drive, ctypes.byref(info))
        if res == 0:
            return int(info.i64Size), int(info.i64NumItems)
    except Exception:
        pass
    return 0, 0


def drive_space(drive: str = "C:\\") -> dict:
    free = ctypes.c_ulonglong(0)
    total = ctypes.c_ulonglong(0)
    ctypes.windll.kernel32.GetDiskFreeSpaceExW(drive, None, ctypes.byref(total), ctypes.byref(free))
    return {"drive": drive, "free": free.value, "total": total.value}


def hibernate_enabled() -> bool | None:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Power") as k:
            v, _ = winreg.QueryValueEx(k, "HibernateEnabled")
            return bool(v)
    except Exception:
        return None


# ---------------------------------------------------------------- findings

class Findings:
    def __init__(self):
        self.items: list[dict] = []
        self._n = 0
        self._scan = secrets.token_hex(3)   # an id from an earlier scan must never match a finding of this one

    def add(self, category: str, path: str, nbytes: int, reason: str, confidence: str = "review",
            action: str = "recycle", keeps: list[str] | None = None, **extra) -> dict:
        """keeps: the copies that make this item redundant. They must still be there when it is recycled."""
        self._n += 1
        f = {
            "id": f"f{self._scan}-{self._n}",
            "category": category,
            "path": path,
            "name": os.path.basename(path.rstrip("\\/")) or path,
            "bytes": int(nbytes),
            "kind": "dir" if os.path.isdir(path) else "file",
            "reason": reason,
            "confidence": confidence,
            "action": action,
        }
        f.update(extra)
        if action == "recycle":
            cache = category == "Caches and temp"   # changes all the time: only the place is compared
            f["seen"] = {p: [os.path.normcase(os.path.realpath(p))] if cache else stamp(p) for p in f.get("files") or [path]}
            f["keeps"] = {p: stamp(p) for p in keeps or []}
        self.items.append(f)
        return f


def _mtime(path: str) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def _age_days(path: str) -> int:
    return int((time.time() - _mtime(path)) / 86400)


def scan_junk(F: Findings, min_bytes: int = 20 * MB) -> None:
    """Known cache and temp locations. Sizes measured, nothing touched."""
    user = os.path.basename(HOME)
    spots = [
        # (path, reason, confidence)
        (os.path.join(LOCAL, "Temp"), "User temp folder. Apps recreate what they need.", "safe"),
        (os.path.join(WINDIR, "Temp"), "Windows temp folder.", "safe"),
        (os.path.join(WINDIR, "SoftwareDistribution", "Download"), "Windows Update download cache. Safe when no update is pending.", "review"),
        (os.path.join(LOCAL, "Microsoft", "Windows", "INetCache"), "Internet Explorer / Edge legacy cache.", "safe"),
        (os.path.join(LOCAL, "Microsoft", "Windows", "Explorer"), "Explorer thumbnail and icon cache. Rebuilt on use.", "review"),
        (os.path.join(LOCAL, "NVIDIA", "DXCache"), "NVIDIA DirectX shader cache. Rebuilt on play.", "safe"),
        (os.path.join(LOCAL, "NVIDIA", "GLCache"), "NVIDIA OpenGL shader cache.", "safe"),
        (os.path.join(LOCAL, "D3DSCache"), "Direct3D shader cache.", "safe"),
        (os.path.join(LOCAL, "CrashDumps"), "Application crash dumps.", "safe"),
        (os.path.join(LOCAL, "Google", "Chrome", "User Data", "Default", "Cache"), "Chrome HTTP cache. Clear from Chrome itself while it runs.", "safe"),
        (os.path.join(LOCAL, "Google", "Chrome", "User Data", "Default", "Code Cache"), "Chrome compiled JS cache.", "safe"),
        (os.path.join(LOCAL, "Google", "Chrome", "User Data", "Default", "Service Worker", "CacheStorage"), "Chrome site cache storage. Sites rebuild it.", "safe"),
        (os.path.join(LOCAL, "Microsoft", "Edge", "User Data", "Default", "Cache"), "Edge HTTP cache.", "safe"),
        (os.path.join(LOCAL, "Mozilla", "Firefox", "Profiles"), "Firefox profiles (includes cache).", "review"),
        (os.path.join(LOCAL, "Discord", "Cache"), "Discord cache.", "safe"),
        (os.path.join(ROAMING, "Code", "Cache"), "VS Code cache.", "safe"),
        (os.path.join(ROAMING, "Code", "CachedData"), "VS Code cached data.", "safe"),
        (os.path.join(LOCAL, "pip", "cache"), "pip download cache.", "safe"),
        (os.path.join(LOCAL, "npm-cache"), "npm cache.", "safe"),
        (os.path.join(ROAMING, "npm-cache"), "npm cache.", "safe"),
        (os.path.join(LOCAL, "Yarn", "Cache"), "Yarn cache.", "safe"),
        (os.path.join(LOCAL, "NuGet", "v3-cache"), "NuGet cache.", "safe"),
        (os.path.join(HOME, ".gradle", "caches"), "Gradle caches.", "safe"),
        (os.path.join(HOME, ".m2", "repository"), "Maven repository cache. Re-downloaded on build.", "review"),
        (os.path.join(HOME, ".cache"), "Generic cache folder (Hugging Face, pre-commit, etc.).", "review"),
        (os.path.join(PROGRAMDATA, "Package Cache"), "Visual Studio / installer package cache. Needed for repairs.", "keep"),
        (os.path.join(HOME, "Videos", "CacheClip"), "DaVinci Resolve render cache. Rebuilt when you open the project.", "safe"),
        (os.path.join(HOME, "Videos", "ProxyMedia"), "DaVinci Resolve proxy media. Regenerate from Resolve if needed.", "review"),
        (os.path.join(HOME, "Videos", ".gallery"), "DaVinci Resolve gallery stills.", "review"),
        (os.path.join(ROAMING, "Blackmagic Design", "DaVinci Resolve", "Support", "logs"), "Resolve logs.", "safe"),
        (os.path.join(ROAMING, "Adobe", "Common", "Media Cache Files"), "Adobe media cache files.", "safe"),
        (os.path.join(ROAMING, "Adobe", "Common", "Media Cache"), "Adobe media cache database.", "safe"),
        (os.path.join(ROAMING, "Zoom", "data"), "Zoom data and logs.", "review"),
        ("C:\\Windows.old", "Previous Windows installation. Removed by Disk Cleanup.", "command"),
    ]
    for path, reason, conf in spots:
        if not os.path.exists(path):
            continue
        n = path_size(path)
        if n < min_bytes:
            continue
        action = "recycle"
        cmd = None
        if conf == "command":
            action, conf, cmd = "command", "review", "cleanmgr.exe  (tick 'Previous Windows installation(s)')"
        if conf == "keep":
            action = "none"
        if "Chrome" in path or "Edge" in path:
            action, cmd = "command", "In the browser: Settings > Privacy > Delete browsing data > Cached images and files (All time)"
        F.add("Caches and temp", path, n, reason, conf, action, command=cmd)


def scan_system(F: Findings) -> None:
    rb, items = recycle_bin_size()
    if rb > 0:
        F.add("System", "Recycle Bin", rb, f"{items} items waiting in the Recycle Bin. Empty it to free the space.",
              "safe", "command", command="Right-click the Recycle Bin on the desktop > Empty Recycle Bin", kind="bin")
    hib = "C:\\hiberfil.sys"
    if os.path.exists(hib):
        n = file_size(hib)
        en = hibernate_enabled()
        if en is False:
            reason = "Hibernation is off in the registry but the file is still present. A restart removes it; if not, run the command again."
        else:
            reason = "Hibernation file. If you never use Hibernate or Fast Startup, turn it off to remove it."
        F.add("System", hib, n, reason, "review", "command", command="powercfg /h off   (admin terminal)")
    pf = "C:\\pagefile.sys"
    if os.path.exists(pf):
        F.add("System", pf, file_size(pf), "Virtual memory page file. Leave it unless you know your RAM needs.", "keep", "none")


def scan_downloads(F: Findings, folder: str | None = None, min_age_days: int = 60, min_bytes: int = 50 * MB) -> None:
    folder = folder or os.path.join(HOME, "Downloads")
    if not os.path.isdir(folder):
        return
    names = {}   # lower case name -> path
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for e in entries:
        names[e.name.lower()] = e.path
    dup_re = re.compile(r"^(.*?) \((\d+)\)(\.[^.]+)?$")
    for e in entries:
        try:
            is_dir = e.is_dir(follow_symlinks=False)
        except OSError:
            continue
        n = dir_size(e.path) if is_dir else file_size(e.path)
        if n < min_bytes:
            continue
        age = _age_days(e.path)
        ext = os.path.splitext(e.name)[1].lower()
        m = dup_re.match(e.name)
        if m and (m.group(1) + (m.group(3) or "")).lower() in names:
            first = names[(m.group(1) + (m.group(3) or "")).lower()]
            same = os.path.isdir(first) == is_dir and path_size(first) == n
            F.add("Downloads", e.path, n, f"Duplicate download: '{m.group(1)}{m.group(3) or ''}' also exists here{'' if same else ', with a different size'}.",
                  "safe" if same else "review", keeps=[first] if same else None)
        elif ext in INSTALLER_EXT:
            conf = "safe" if age >= min_age_days else "review"
            F.add("Downloads", e.path, n, f"Installer, {age} days old. Re-downloadable.", conf)
        elif ext in ARCHIVE_EXT:
            conf = "review"
            hint = ""
            base = os.path.splitext(e.name)[0].lower()
            folder = names.get(base)
            if folder and os.path.isdir(folder) and dir_size(folder):
                hint = " A folder with the same name exists next to it (already extracted)."
                conf = "safe"
            F.add("Downloads", e.path, n, f"Archive, {age} days old.{hint}", conf, keeps=[folder] if hint else None)
        elif is_dir and (age >= min_age_days):
            lower = e.name.lower()
            if lower.startswith(("drive-download", "takeout-", "photos-", "archive")) or re.search(r"-\d{8}T\d{6}Z", e.name):
                F.add("Downloads", e.path, n, f"Google Drive/Takeout/Photos export folder, {age} days old.", "review")
            elif re.search(r"(setup|installer|win64|x64|windows)", lower):
                F.add("Downloads", e.path, n, f"Looks like an unpacked installer, {age} days old.", "safe")
            else:
                F.add("Downloads", e.path, n, f"Folder in Downloads, {age} days old.", "review")
        elif age >= min_age_days:
            F.add("Downloads", e.path, n, f"Large file in Downloads, {age} days old ({ext or 'no extension'}).", "review")


def scan_media(F: Findings, roots: list[str], archive_roots: list[str] | None = None,
               min_bytes: int = 100 * MB) -> None:
    """GoPro sidecar files, older export versions, and files already present on an archive drive."""
    archive_index: dict[tuple[str, int], str] = {}
    for ar in archive_roots or []:
        if not os.path.isdir(ar):
            continue
        for dp, dn, fn in os.walk(ar):
            for f in fn:
                p = os.path.join(dp, f)
                archive_index[(f.lower(), file_size(p))] = p

    for root in roots:
        if not os.path.isdir(root):
            continue
        sidecar_dirs: dict[str, list[str]] = defaultdict(list)
        archived_dirs: dict[str, list] = defaultdict(list)   # dir -> [(path, bytes, archive_path)]
        for dp, dn, fn in os.walk(root):
            vids = []
            for f in fn:
                p = os.path.join(dp, f)
                ext = os.path.splitext(f)[1].lower()
                if ext in GOPRO_SIDE_EXT:
                    sidecar_dirs[dp].append(p)
                    continue
                if ext in VIDEO_EXT:
                    s = file_size(p)
                    vids.append((f, p, s, _mtime(p)))
                    if (f.lower(), s) in archive_index and not same_file(p, archive_index[(f.lower(), s)]):
                        archived_dirs[dp].append((p, s, archive_index[(f.lower(), s)]))
            # export versions: same directory, video files sharing a long prefix
            groups: dict[str, list] = defaultdict(list)
            for f, p, s, mt in vids:
                if s < min_bytes:
                    continue
                base = os.path.splitext(f)[0].lower()
                base = re.sub(r"[\s_-]*(v\d+|\(\d+\)|copy|final|4k|1080p?|short|export|render).*$", "", base).strip()
                base = re.sub(r"[\s_-]+", " ", base)
                if len(base) >= 6:
                    groups[base].append((f, p, s, mt))
            for base, lst in groups.items():
                if len(lst) < 2:
                    continue
                lst.sort(key=lambda t: -t[3])
                newest = lst[0]
                for f, p, s, mt in lst[1:]:
                    F.add("Export versions", p, s,
                          f"Older export next to newer '{newest[0]}' ({dt.datetime.fromtimestamp(newest[3]):%Y-%m-%d}).",
                          "review", "recycle", keeps=[newest[1]], newer=newest[1])
        for d, lst in archived_dirs.items():
            tot = sum(s for _, s, _ in lst)
            if tot < min_bytes:
                continue
            F.add("Already archived", d, tot,
                  f"{len(lst)} video files in this folder also exist on the archive drive with the same name and size "
                  f"(e.g. {os.path.dirname(lst[0][2])}). Recycle only if this local copy is not your working copy.",
                  "review", "recycle", kind="list", files=[p for p, _, _ in lst],
                  keeps=[a for _, _, a in lst], archive_dir=os.path.dirname(lst[0][2]))
        for d, files in sidecar_dirs.items():
            s = sum(file_size(p) for p in files)
            if s >= 5 * MB:
                F.add("GoPro sidecars", d, s, "LRV (low-res proxy) and THM (thumbnail) files in this folder. The camera makes them; editors do not need them.",
                      "safe", "recycle", kind="glob", files=files)


def scan_duplicates(F: Findings, roots: list[str], min_bytes: int = 50 * MB, progress=None) -> None:
    """Same size, then hash of first+last 1 MB. Good enough to flag; the page shows both paths."""
    by_size: dict[int, list[str]] = defaultdict(list)
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dp, dn, fn in os.walk(root):
            for f in fn:
                p = os.path.join(dp, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_size >= min_bytes and not (st.st_file_attributes & FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS):
                    by_size[st.st_size].append(p)
    for size, paths in by_size.items():
        if len(paths) < 2:
            continue
        by_hash: dict[str, list[str]] = defaultdict(list)
        for p in paths:
            try:
                h = hashlib.sha1()
                with open(p, "rb") as fh:
                    h.update(fh.read(MB))
                    if size > 2 * MB:
                        fh.seek(-MB, os.SEEK_END)
                        h.update(fh.read(MB))
                by_hash[h.hexdigest()].append(p)
            except OSError:
                continue
        for hval, ps in by_hash.items():
            if len(ps) < 2:
                continue
            ps.sort(key=lambda p: _mtime(p))
            keep = ps[0]
            for p in ps[1:]:
                if same_file(p, keep):
                    continue
                F.add("Duplicates", p, size, f"Same size and content sample as '{keep}'. The older copy is kept by default.",
                      "review", "recycle", keeps=[keep], duplicate_of=keep)


def scan_large_files(F: Findings, roots: list[str], min_bytes: int = 2 * GB, limit: int = 40) -> None:
    big = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dp, dn, fn in os.walk(root):
            for f in fn:
                p = os.path.join(dp, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_size >= min_bytes and not (st.st_file_attributes & FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS):
                    big.append((st.st_size, p, st.st_mtime))
    big.sort(reverse=True)
    for s, p, mt in big[:limit]:
        F.add("Large files", p, s, f"Large file, last changed {dt.datetime.fromtimestamp(mt):%Y-%m-%d}. Informational.", "keep", "recycle")


# ---------------------------------------------------------------- rules

def load_rules(path: str) -> list[dict]:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh).get("rules", [])
    except (OSError, ValueError):
        return []


def apply_rules(findings: list[dict], rules: list[dict]) -> None:
    """Rule: {"match": "path prefix or glob", "action": "skip|safe|keep", "note": "..."}"""
    import fnmatch
    for f in findings:
        for r in rules:
            m = r.get("match", "")
            if not m:
                continue
            p = f["path"].lower()
            ml = m.lower()
            hit = p.startswith(ml) or fnmatch.fnmatch(p, ml) or fnmatch.fnmatch(f["name"].lower(), ml)
            if hit:
                f["rule"] = r.get("note") or m
                a = r.get("action", "skip")
                if a == "skip":
                    f["hidden"] = True
                elif a in ("safe", "review", "keep"):
                    f["confidence"] = a
                break


# ---------------------------------------------------------------- full scan

DEFAULT_CONFIG = {
    "tree_roots": [HOME],
    "tree_depth": 3,
    "media_roots": [os.path.join(HOME, "Videos"), os.path.join(HOME, "Downloads")],
    "archive_roots": [],
    "duplicate_roots": [os.path.join(HOME, "Downloads"), os.path.join(HOME, "Videos")],
    "downloads_min_age_days": 60,
}


def run_scan(config: dict | None = None, rules: list[dict] | None = None, progress=None) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(config or {})
    t0 = time.time()
    F = Findings()

    def step(msg):
        if progress:
            progress(msg)

    step("Measuring folders")
    w = Walker(progress=lambda p, n: progress and progress(f"Measuring folders: {n:,} files") )
    trees = []
    for root in cfg["tree_roots"]:
        if os.path.isdir(root):
            w.walk(root)
            trees.append(tree(w, root, cfg.get("tree_depth", 3)))

    step("Checking caches and temp folders")
    scan_junk(F)
    step("Checking system files")
    scan_system(F)
    step("Auditing Downloads")
    scan_downloads(F, min_age_days=cfg.get("downloads_min_age_days", 60))
    step("Checking media folders")
    scan_media(F, cfg["media_roots"], cfg.get("archive_roots") or [])
    step("Looking for duplicates")
    scan_duplicates(F, cfg["duplicate_roots"])
    step("Listing large files")
    scan_large_files(F, cfg["tree_roots"])

    apply_rules(F.items, rules or [])
    space = drive_space()
    return {
        "when": dt.datetime.now().isoformat(timespec="seconds"),
        "seconds": round(time.time() - t0, 1),
        "space": space,
        "files_seen": w.files_seen,
        "errors": w.errors,
        "trees": trees,
        "findings": F.items,
        "config": cfg,
    }


def diff_trees(old: dict | None, new: dict) -> list[dict]:
    """Flat list of folders whose size changed since the previous snapshot."""
    if not old:
        return []
    def flat(t, out):
        out[t["path"]] = t["bytes"]
        for c in t.get("children", []):
            flat(c, out)
        return out
    o = {}
    n = {}
    for t in old.get("trees", []):
        flat(t, o)
    for t in new.get("trees", []):
        flat(t, n)
    rows = []
    for p, b in n.items():
        if p in o and abs(b - o[p]) >= 100 * MB:
            rows.append({"path": p, "before": o[p], "after": b, "delta": b - o[p]})
    rows.sort(key=lambda r: -abs(r["delta"]))
    return rows[:60]


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Scan and print findings as JSON.")
    ap.add_argument("--archive", action="append", default=[], help="Archive root to compare media against (repeatable)")
    ap.add_argument("--summary", action="store_true", help="Print a table instead of JSON")
    a = ap.parse_args()
    res = run_scan({"archive_roots": a.archive}, progress=lambda m: print(m, file=sys.stderr))
    if a.summary:
        print(f"Scanned {res['files_seen']:,} files in {res['seconds']}s; {len(res['findings'])} findings")
        for f in res["findings"]:
            print(f"{f['confidence']:6} {fmt_bytes(f['bytes']):>9}  [{f['category']}] {f['path']}  -- {f['reason']}")
    else:
        print(json.dumps(res, indent=1))
