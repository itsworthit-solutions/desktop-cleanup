"""Desktop Cleanup: local web app for auditing and recycling files.

Run:  python app.py            (opens http://127.0.0.1:8766 in your browser)
Claude: the Setup tab chooses between the Claude Code CLI (plan usage) and an Anthropic API key.
Pure stdlib. Binds to localhost only. Never deletes permanently: all removals go to the Recycle Bin
through the Windows shell, and each one is written to the undo log.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import datetime as dt
import glob as globmod
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import scanner

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "DesktopCleanup")
SNAPS = os.path.join(DATA, "snapshots")
RULES = os.path.join(DATA, "rules.json")
CONFIG = os.path.join(DATA, "config.json")
UNDO = os.path.join(DATA, "undo.jsonl")
CLAUDE_LAST = os.path.join(DATA, "claude_last.json")
PORT = int(os.environ.get("CLEANUP_PORT", "8766"))
os.makedirs(SNAPS, exist_ok=True)

LOCK = threading.Lock()
STATE = {
    "scanning": False,
    "progress": "",
    "scan": None,          # last scan result (dict)
    "previous": None,      # previous snapshot (dict) for growth diff
    "claude": {"busy": False, "last": None, "error": None, "explain": {}, "explain_busy": set(),
               "api_messages": [], "api_system": None},
    "recycle": {"busy": False, "phase": "", "item": "", "detail": "", "files_done": 0, "files_total": 0,
                "bytes_freed": 0, "items": [], "result": None, "cancel": False},
}


# ---------------------------------------------------------------- persistence

def jload(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def jsave(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1)
    os.replace(tmp, path)


SCAN_KEYS = ("tree_roots", "tree_depth", "media_roots", "archive_roots", "duplicate_roots", "downloads_min_age_days")
SETUP_KEYS = ("claude_path", "claude_mode", "anthropic_api_key", "claude_model", "setup_done")


def load_config():
    cfg = dict(scanner.DEFAULT_CONFIG)
    cfg.update(jload(CONFIG, {}))
    return cfg


def scan_config():
    """Config for a scan: scanner keys only. Never the API key."""
    cfg = load_config()
    return {k: cfg[k] for k in SCAN_KEYS if k in cfg}


def public_config():
    """Config as the page may see it: the API key is replaced by a marker."""
    cfg = load_config()
    if cfg.get("anthropic_api_key"):
        cfg["anthropic_api_key"] = "set"
    return cfg


def snapshots():
    files = sorted(globmod.glob(os.path.join(SNAPS, "*.json")))
    return files


def load_latest_snapshots():
    files = snapshots()
    if files:
        STATE["scan"] = jload(files[-1], None)
        if STATE["scan"]:   # a rule made after the scan is not in the snapshot
            scanner.apply_rules(STATE["scan"]["findings"], jload(RULES, {"rules": []}).get("rules", []))
    if len(files) > 1:
        STATE["previous"] = jload(files[-2], None)
    saved = jload(CLAUDE_LAST, None)
    if saved:
        STATE["claude"]["last"] = saved.get("last")
        STATE["claude"]["explain"] = saved.get("explain") or {}


# ---------------------------------------------------------------- recycle

FO_DELETE = 3
FOF_ALLOWUNDO = 0x40
FOF_NOCONFIRMATION = 0x10
FOF_SILENT = 0x4
FOF_NOERRORUI = 0x400


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wt.HWND), ("wFunc", wt.UINT), ("pFrom", wt.LPCWSTR), ("pTo", wt.LPCWSTR),
        ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wt.BOOL),
        ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wt.LPCWSTR),
    ]


RC_TOO_BIG = 1000   # app-defined: larger than the Recycle Bin's limit for its drive
RC_NO_BIN = 1001    # app-defined: on a drive without a Recycle Bin, or the size can't be read
RC_LEFT = 0x402
_BIN_CAP: dict[str, int | None] = {}


def fixed_drive(path: str) -> str | None:
    """Root of the fixed drive that holds path. None for network drives and USB sticks: Windows has no Recycle Bin
    there and deletes for good."""
    real = os.path.realpath(path)
    buf = ctypes.create_unicode_buffer(len(real) + 4)
    k = ctypes.windll.kernel32
    if k.GetVolumePathNameW(real, buf, len(buf)) and k.GetDriveTypeW(buf.value) == 3:
        return buf.value
    return None


def recycle_bin_capacity(drive: str) -> int | None:
    """Max Recycle Bin size in bytes for a drive root, or None when unknown."""
    if drive in _BIN_CAP:
        return _BIN_CAP[drive]
    cap = None
    try:
        buf = ctypes.create_unicode_buffer(64)
        if ctypes.windll.kernel32.GetVolumeNameForVolumeMountPointW(drive, buf, 64):
            guid = buf.value.rstrip("\\").rsplit("\\", 1)[-1]   # Volume{...}
            guid = guid[len("Volume"):] if guid.startswith("Volume") else guid
            import winreg
            key = os.path.join(r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume", guid)
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                mb, _ = winreg.QueryValueEx(k, "MaxCapacity")
                nuke, _ = (0, 0)
                try:
                    nuke, _ = winreg.QueryValueEx(k, "NukeOnDelete")
                except OSError:
                    pass
                cap = 0 if nuke else int(mb) * MB_
    except Exception:
        cap = None
    _BIN_CAP[drive] = cap
    return cap


MB_ = 1024 ** 2


def not_for_bin(paths: list[str]) -> dict[str, int]:
    """path -> reason code, for everything Windows would delete for good instead of recycling."""
    out = {}
    for p in paths:
        if not os.path.lexists(p):
            continue
        drive, now = fixed_drive(p), scanner.stamp(p)
        if not drive or not now:
            out[p] = RC_NO_BIN
            continue
        cap = recycle_bin_capacity(drive)
        if cap is not None and now[1] > cap:
            out[p] = RC_TOO_BIG
    return out


def send_to_recycle_bin(paths: list[str]) -> int:
    """Move paths to the Recycle Bin. Returns the shell result code (0 = ok).
    Items the Recycle Bin can't take are never passed to the shell (Windows would delete them permanently);
    the call recycles the rest and returns RC_TOO_BIG or RC_NO_BIN."""
    if not paths:
        return 0
    refused = not_for_bin(paths)
    rc_refused = max(refused.values(), default=0)
    paths = [p for p in paths if p not in refused]
    if not paths:
        return rc_refused
    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = "\0".join(paths) + "\0\0"
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc == 0 and op.fAnyOperationsAborted:
        rc = 0x75
    return rc or rc_refused


def expand_finding_paths(f: dict) -> list[str]:
    """A 'glob' (GoPro sidecars) or 'list' finding stands for the files the scan counted, nothing else."""
    if f.get("kind") in ("glob", "list"):
        return list(f.get("files", []))
    return [f["path"]]


NEW_SCAN = {"error": "changed since the scan", "title": "Changed since the scan",
            "hint": "This item, or the copy that stays, is not what the scan saw. Nothing was recycled. Run a new scan."}
LAST_COPY = {"error": "last copy", "title": "This is the copy that stays",
             "hint": "Another item was recycled because this one exists. Run a new scan if you want to recycle it too."}


def check_again(f: dict, paths: list[str], findings: list[dict]) -> dict | None:
    """A scan can be days old: compare the disk with it right before recycling. Returns the problem, or None."""
    seen, keeps = f.get("seen") or {}, f.get("keeps") or {}
    for p in paths:
        old = seen.get(p)
        if not old or (scanner.stamp(p) if len(old) > 1 else [os.path.normcase(os.path.realpath(p))]) != old:
            return NEW_SCAN
    if any(not old or scanner.stamp(p) != old for p, old in keeps.items()):
        return NEW_SCAN
    needed = [s[0] for g in findings if g.get("tried") for s in (g.get("keeps") or {}).values()]
    if any(n == seen[p][0] or n.startswith(os.path.join(seen[p][0], "")) for p in paths for n in needed):
        return LAST_COPY
    return None


SHELL_ERRORS = {
    2: ("Already gone", "The file or folder no longer exists. Run a new scan."),
    3: ("Already gone", "The folder no longer exists. Run a new scan."),
    5: ("Access denied", "Windows refused. It is a system folder or owned by another user. Start the app as administrator (right-click run.cmd > Run as administrator), or use Windows Disk Cleanup for system folders."),
    32: ("File in use", "A running program holds the file open. Close the app that uses it (browser, Explorer, Adobe, Zoom) and try again. Files that were free were recycled; locked ones were skipped."),
    0x75: ("Cancelled", "The operation was cancelled."),
    0x78: ("Access denied", "Windows refused access to the source. Start the app as administrator, or use Disk Cleanup for system folders."),
    0x7C: ("Path rejected", "The Windows shell rejected the path (a protected or system folder, or an invalid name). Open it in Explorer and clean it by hand, or use Disk Cleanup."),
    0x81: ("Path too long", "The path is longer than Windows allows for this operation. Open it in Explorer and delete the deepest folders first."),
    1000: ("Too big for the Recycle Bin", "The file or folder is larger than the Recycle Bin's size limit for its drive, so Windows would delete it permanently instead of recycling it. The app skipped it. To recycle it anyway: right-click the Recycle Bin > Properties, raise the maximum size for that drive, then try again. Or delete it by hand in Explorer."),
    1001: ("No Recycle Bin here", "This is on a network drive or a USB stick, or its size could not be read. Windows could delete it permanently instead of recycling it, so the app skipped it. Delete it by hand in Explorer if you are sure."),
    0x402: ("Unknown shell error", "The shell reported an unspecified error. Open the folder in Explorer and try there."),
}


def explain_rc(rc: int) -> dict:
    title, hint = SHELL_ERRORS.get(rc, ("Shell error %d" % rc, "Open the folder in Explorer and try there. If it is a system folder, use Disk Cleanup."))
    return {"code": rc, "title": title, "hint": hint}


def is_locked(p: str) -> bool:
    """True when another process holds the file open (or it is read-only for us)."""
    try:
        fd = os.open(p, os.O_RDWR)
        os.close(fd)
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def count_files(folder: str) -> int:
    return sum(len(fn) for _, _, fn in scanner.own_folders(folder))


def recycle_contents(folder: str, progress=None) -> dict:
    """Recycle every file inside a folder, one directory at a time, skipping locked files.
    Empty subfolders are removed afterwards. The folder itself stays (apps expect it).
    progress(detail, files_advanced, bytes_freed) is called per batch; it returns True to cancel."""
    ok = fail = 0
    last_rc = 0
    freed = 0
    locked = []
    cancelled = False
    _BIN_CAP.clear()   # the limit may have been changed since the last run
    for dp, dn, fn in scanner.own_folders(folder):
        if cancelled:
            break
        files = []
        for f in fn:
            p = os.path.join(dp, f)
            try:
                freed_candidate = os.stat(p).st_size
            except OSError:
                continue
            files.append((p, freed_candidate))
        for i in range(0, len(files), 200):
            chunk = files[i:i + 200]
            if progress and progress(dp, 0, 0):
                cancelled = True
                break
            rc = send_to_recycle_bin([p for p, _ in chunk])
            if rc == 0 and not any(os.path.lexists(p) for p, _ in chunk):
                ok += len(chunk)
                b = sum(s for _, s in chunk)
                freed += b
                if progress:
                    progress(dp, len(chunk), b)
                continue
            # retry one by one to isolate locked files
            for p, s in chunk:
                if not os.path.lexists(p):
                    ok += 1
                    freed += s
                    if progress:
                        progress(p, 1, s)
                    continue
                # rc 0 and still there: the app that owns it made it again, so leave it alone
                r1 = send_to_recycle_bin([p]) if rc else RC_LEFT
                if progress:
                    progress(p, 1, s if r1 == 0 else 0)
                if r1 == 0 and not os.path.lexists(p):
                    ok += 1
                    freed += s
                else:
                    fail += 1
                    last_rc = r1 or rc
                    if is_locked(p):
                        last_rc = 32          # a sharing violation explains it better than the shell's generic code
                    if len(locked) < 8:
                        locked.append(p)
        for d in dn:
            try:
                os.rmdir(os.path.join(dp, d))
            except OSError:
                pass
    return {"ok": ok, "fail": fail, "rc": last_rc, "freed": freed, "locked": locked, "cancelled": cancelled}


CONTENT_CATEGORIES = {"Caches and temp"}


def _rprog(**kw):
    STATE["recycle"].update(kw)


def recycle_findings(ids: list[str]) -> dict:
    scan = STATE["scan"] or {}
    by_id = {f["id"]: f for f in scan.get("findings", [])}
    done, failed, freed = [], [], 0
    partial = []
    R = STATE["recycle"]
    _BIN_CAP.clear()   # the limit may have been changed since the last run
    # phase 1: count the work so the bar has a total
    _rprog(phase="Counting files", item="", detail="", files_done=0, files_total=0, bytes_freed=0,
           items=[{"id": i, "name": (by_id.get(i) or {}).get("name", i), "status": "waiting"} for i in ids])
    total = 0
    for fid in ids:
        f = by_id.get(fid)
        if not f:
            continue
        if f.get("kind") == "dir" and f.get("category") in CONTENT_CATEGORIES and os.path.isdir(f["path"]):
            _rprog(detail=f["path"])
            total += count_files(f["path"])
        else:
            total += max(1, len(expand_finding_paths(f)))
        _rprog(files_total=total)
    _rprog(phase="Recycling")

    def item_status(fid, status):
        for it in R["items"]:
            if it["id"] == fid:
                it["status"] = status

    def cb(detail, n, b):
        R["files_done"] += n
        R["bytes_freed"] += b
        R["detail"] = detail
        return R["cancel"]

    def refused(f, paths):
        problem = check_again(f, paths, scan["findings"])
        if problem:
            item_status(f["id"], "failed")
            failed.append({"id": f["id"], "name": f["name"], "path": f["path"], **problem})
        else:
            f["tried"] = True
        return problem

    for fid in ids:
        if R["cancel"]:
            item_status(fid, "stopped")
            continue
        f = by_id.get(fid)
        item_status(fid, "working")
        _rprog(item=(f or {}).get("name", fid), detail=(f or {}).get("path", ""))
        if not f or f.get("hidden"):
            item_status(fid, "failed")
            failed.append({"id": fid, "name": f["name"] if f else fid, "path": f["path"] if f else "", "error": "not offered",
                           "title": "Not in the list", "hint": "A rule hides this item." if f else "This item is not in the latest scan. Reload the page and tick it again."})
            continue
        if f.get("action") != "recycle" or f.get("kind") == "bin":
            failed.append({"id": fid, "name": f["name"], "path": f["path"], "error": "not recyclable",
                           "title": "Not recyclable", "hint": "This item is a manual step or information only."})
            continue
        if f.get("kind") == "dir" and f.get("category") in CONTENT_CATEGORIES and os.path.isdir(f["path"]):
            if refused(f, [f["path"]]):
                continue
            r = recycle_contents(f["path"], cb)
            rec = {"when": dt.datetime.now().isoformat(timespec="seconds"), "id": fid, "category": f["category"],
                   "path": f["path"], "bytes": r["freed"], "count": r["ok"], "skipped": r["fail"], "rc": r["rc"]}
            with open(UNDO, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
            freed += r["freed"]
            if r.get("cancelled"):
                f["bytes"] = max(0, f["bytes"] - r["freed"])
                f["partial"] = f"{r['ok']} files recycled, stopped by you"
                item_status(fid, "stopped")
                partial.append({"id": fid, "name": f["name"], "path": f["path"], "ok": r["ok"], "fail": r["fail"],
                                "freed": r["freed"], "locked": r["locked"], "code": 0, "title": "Stopped", "hint": "You stopped the run. Tick it again to continue where it left off."})
            elif r["ok"] and not r["fail"]:
                f["recycled"] = rec["when"]
                done.append(fid)
                item_status(fid, "done")
            elif r["ok"]:
                item_status(fid, "partial")
                f["bytes"] = max(0, f["bytes"] - r["freed"])
                f["partial"] = f"{r['ok']} files recycled, {r['fail']} skipped"
                e = explain_rc(r["rc"])
                partial.append({"id": fid, "name": f["name"], "path": f["path"], "ok": r["ok"], "fail": r["fail"],
                                "freed": r["freed"], "locked": r["locked"], **e})
            else:
                item_status(fid, "failed")
                e = explain_rc(r["rc"])
                failed.append({"id": fid, "name": f["name"], "path": f["path"], "error": f"shell error {r['rc']}", "locked": r["locked"], **e})
            continue
        paths = [p for p in expand_finding_paths(f) if os.path.exists(p)]
        if not paths:
            item_status(fid, "failed")
            failed.append({"id": fid, "name": f["name"], "path": f["path"], "error": "already gone", **explain_rc(2)})
            continue
        if refused(f, paths):
            continue
        rc = send_to_recycle_bin(paths)
        if rc == 0 and any(os.path.exists(p) for p in paths):
            rc = RC_LEFT
        cb(f["path"], len(paths), f["bytes"] if rc == 0 else 0)
        rec = {"when": dt.datetime.now().isoformat(timespec="seconds"), "id": fid, "category": f["category"],
               "path": f["path"], "bytes": f["bytes"], "count": len(paths), "rc": rc}
        with open(UNDO, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        if rc == 0:
            f["recycled"] = rec["when"]
            freed += f["bytes"]
            done.append(fid)
            item_status(fid, "done")
        else:
            item_status(fid, "failed")
            failed.append({"id": fid, "name": f["name"], "path": f["path"], "error": f"shell error {rc}", **explain_rc(rc)})
    if STATE["scan"]:
        files = snapshots()
        if files:
            jsave(files[-1], STATE["scan"])
    return {"done": done, "failed": failed, "partial": partial, "freed": freed, "space": scanner.drive_space(), "cancelled": R["cancel"]}


def recycle_thread(ids: list[str]):
    R = STATE["recycle"]
    try:
        R["result"] = recycle_findings(ids)
    except Exception as e:  # pragma: no cover
        R["result"] = {"done": [], "failed": [{"id": "", "name": "Recycle run", "path": "", "error": repr(e), "title": "Unexpected error", "hint": "Try again. If it repeats, report the error text."}], "partial": [], "freed": 0, "space": scanner.drive_space()}
    finally:
        R["phase"] = "Finished"
        R["busy"] = False


# ---------------------------------------------------------------- manual steps

def process_running(*names: str) -> list[str]:
    try:
        p = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, errors="replace", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return list(names)   # not known: act as if they run, so nothing is recycled under an open browser
    if p.returncode or not p.stdout.strip():
        return list(names)
    out = p.stdout.lower()
    return [n for n in names if f'"{n.lower()}"' in out]


def browser_exe(name: str) -> str | None:
    """Full path of chrome.exe / msedge.exe from the App Paths registry or the usual folders."""
    try:
        import winreg
        key = os.path.join(r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths", name)
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(root, key) as k:
                    v, _ = winreg.QueryValueEx(k, None)
                    if v and os.path.exists(v):
                        return v
            except OSError:
                continue
    except Exception:
        pass
    sub = os.path.join("Google", "Chrome", "Application", "chrome.exe") if name == "chrome.exe" else os.path.join("Microsoft", "Edge", "Application", "msedge.exe")
    for base in (os.environ.get("PROGRAMFILES", ""), os.environ.get("PROGRAMFILES(X86)", ""), os.environ.get("LOCALAPPDATA", "")):
        c = os.path.join(base, sub)
        if base and os.path.exists(c):
            return c
    return shutil.which(name)


def run_elevated(exe: str, args: str) -> bool:
    """Launch with a UAC prompt. Returns True when the prompt was accepted and the process started."""
    r = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, args, None, 1)
    return int(r) > 32


def empty_recycle_bin() -> int:
    SHERB_NOCONFIRMATION, SHERB_NOPROGRESSUI, SHERB_NOSOUND = 1, 2, 4
    return int(ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, SHERB_NOCONFIRMATION | SHERB_NOPROGRESSUI | SHERB_NOSOUND))


def manual_items() -> list[dict]:
    """Manual-step findings with a computed state and the buttons the page should show."""
    scan = STATE["scan"] or {}
    out = []
    browsers = process_running("chrome.exe", "msedge.exe", "firefox.exe")
    for f in scan.get("findings", []):
        if f.get("action") != "command" or f.get("recycled"):
            continue
        it = {"id": f["id"], "name": f["name"], "path": f["path"], "bytes": f["bytes"], "reason": f["reason"],
              "command": f.get("command"), "claude": f.get("claude"), "buttons": [], "state": ""}
        p = f["path"].lower()
        if f.get("kind") == "bin":
            n, items = scanner.recycle_bin_size()
            it["bytes"] = n
            it["state"] = f"{items} items, {scanner.fmt_bytes(n)}" if n else "Empty"
            it["buttons"] = [{"op": "open_bin", "label": "Open Recycle Bin"},
                             {"op": "empty_bin", "label": "Empty Recycle Bin (permanent)", "danger": True, "confirm": "This deletes everything in the Recycle Bin for good. Continue?"}]
        elif "google\\chrome" in p or "microsoft\\edge" in p:
            running = "chrome.exe" in browsers if "chrome" in p else "msedge.exe" in browsers
            it["state"] = "Browser is open: close it first, or clear from its settings" if running else "Browser is closed: the app can recycle this now"
            it["buttons"] = [{"op": "open_clear", "label": "Open the browser's Delete browsing data page"}]
            it["buttons"].append({"op": "recycle_if_closed", "label": "Recycle now (browser closed)", "primary": not running, "disabled": running})
        elif p.endswith("hiberfil.sys"):
            en = scanner.hibernate_enabled()
            it["state"] = "Hibernation is off; the file goes at the next restart" if en is False else "Hibernation is on"
            it["buttons"] = [{"op": "hibernate_off", "label": "Turn hibernation off (asks for admin)", "primary": en is not False, "disabled": en is False},
                             {"op": "restart_hint", "label": "I restarted; check again"}]
        elif "windows.old" in p or "softwaredistribution" in p:
            it["state"] = "System folder: Windows Disk Cleanup handles it"
            it["buttons"] = [{"op": "cleanmgr", "label": "Open Disk Cleanup (asks for admin)", "primary": True}]
        else:
            it["buttons"] = [{"op": "explorer", "label": "Show in Explorer"}]
        out.append(it)
    return out


def manual_run(fid: str, op: str) -> dict:
    scan = STATE["scan"] or {}
    f = next((x for x in scan.get("findings", []) if x["id"] == fid), None)
    if not f:
        return {"ok": False, "error": "Unknown item. Run a scan."}
    buttons = next((it["buttons"] for it in manual_items() if it["id"] == fid), [])
    if op not in [b["op"] for b in buttons]:
        return {"ok": False, "error": "This item has no such action."}
    if op == "open_bin":
        subprocess.Popen(["explorer", "shell:RecycleBinFolder"])
        return {"ok": True, "message": "Opened the Recycle Bin."}
    if op == "empty_bin":
        before, items = scanner.recycle_bin_size()
        rc = empty_recycle_bin()
        after, _ = scanner.recycle_bin_size()
        if rc == 0 or after < before:
            with open(UNDO, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"when": dt.datetime.now().isoformat(timespec="seconds"), "id": fid, "category": "System",
                                     "path": "Recycle Bin (emptied, permanent)", "bytes": before - after, "count": items, "rc": 0}) + "\n")
            f["recycled"] = dt.datetime.now().isoformat(timespec="seconds")
            return {"ok": True, "message": f"Emptied the Recycle Bin: {scanner.fmt_bytes(before - after)} freed.", "freed": before - after}
        return {"ok": False, "error": f"Windows refused (code {rc}). Open the Recycle Bin and empty it there."}
    if op == "open_clear":
        p = f["path"]
        edge = "msedge" in p.lower() or "microsoft\\edge" in p.lower()
        # profile folder from the cache path: ...\User Data\<Profile>\Cache
        import re as _re
        m = _re.search(r"User Data\\([^\\]+)\\", p, _re.I)
        profile = m.group(1) if m else "Default"
        exe = browser_exe("msedge.exe" if edge else "chrome.exe")
        url = ("edge" if edge else "chrome") + "://settings/clearBrowserData"
        if not exe:
            return {"ok": False, "error": "Could not find the browser executable. Open the browser and paste this in the address bar: " + url}
        subprocess.Popen([exe, f"--profile-directory={profile}", url])
        return {"ok": True, "message": f"Opened the Delete browsing data page in profile '{profile}'. Pick 'All time', tick only 'Cached images and files', then delete."}
    if op == "recycle_if_closed":
        p = f["path"].lower()
        exe = "msedge.exe" if ("msedge" in p or "microsoft\\edge" in p) else "chrome.exe"
        if process_running(exe):
            return {"ok": False, "error": f"{exe} is still running. Close every window (check the tray too) and click again."}
        R = STATE["recycle"]
        with LOCK:
            busy, R["busy"] = R["busy"], True
        if busy:
            return {"ok": False, "error": "A recycle run is already in progress."}
        try:
            r = recycle_contents(f["path"])
        finally:
            R["busy"] = False
        with open(UNDO, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"when": dt.datetime.now().isoformat(timespec="seconds"), "id": fid, "category": f["category"],
                                 "path": f["path"], "bytes": r["freed"], "count": r["ok"], "skipped": r["fail"], "rc": r["rc"]}) + "\n")
        if r["ok"]:
            f["recycled"] = dt.datetime.now().isoformat(timespec="seconds")
        return {"ok": r["ok"] > 0, "message": f"{r['ok']} files recycled ({scanner.fmt_bytes(r['freed'])}), {r['fail']} skipped.", "freed": r["freed"],
                "error": None if r["ok"] else explain_rc(r["rc"])["hint"]}
    if op == "hibernate_off":
        started = run_elevated("powercfg.exe", "/h off")
        if not started:
            return {"ok": False, "error": "The admin prompt was declined or failed. Run 'powercfg /h off' in an administrator terminal."}
        time.sleep(2)
        en = scanner.hibernate_enabled()
        gone = not os.path.exists("C:\\hiberfil.sys")
        if gone:
            f["recycled"] = dt.datetime.now().isoformat(timespec="seconds")
        return {"ok": True, "message": "Hibernation is off." + (" The file is gone." if gone else " The file disappears at the next restart.") if en is False
                else "Command sent. Click 'check again' in a moment."}
    if op == "restart_hint":
        gone = not os.path.exists("C:\\hiberfil.sys")
        if gone:
            f["recycled"] = dt.datetime.now().isoformat(timespec="seconds")
            return {"ok": True, "message": "hiberfil.sys is gone."}
        return {"ok": False, "error": "hiberfil.sys is still there. Restart Windows, then check again. If it stays, run 'powercfg /h off' in an administrator terminal."}
    if op == "cleanmgr":
        started = run_elevated("cleanmgr.exe", "/d C:")
        return {"ok": started, "message": "Disk Cleanup opened. Tick 'Windows Update Cleanup' and 'Previous Windows installation(s)'." if started
                else None, "error": None if started else "The admin prompt was declined."}
    if op == "explorer":
        subprocess.Popen(["explorer", f["path"]] if os.path.isdir(f["path"]) else ["explorer", "/select,", f["path"]])
        return {"ok": True, "message": "Opened in Explorer."}
    return {"ok": False, "error": "Unknown action."}


# ---------------------------------------------------------------- scan thread

def run_scan_thread(config: dict):
    def prog(msg):
        STATE["progress"] = msg
    try:
        rules = jload(RULES, {"rules": []}).get("rules", [])
        res = scanner.run_scan(config, rules, progress=prog)
        with LOCK:
            STATE["previous"] = STATE["scan"]
            STATE["scan"] = res
            # the last review talks about the findings of the old scan
            STATE["claude"].update(last=None, explain={}, api_messages=[], api_system=None)
            jsave(CLAUDE_LAST, {"last": None, "explain": {}})
        name = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + ".json"
        jsave(os.path.join(SNAPS, name), res)
        # keep the last 30 snapshots
        for old in snapshots()[:-30]:
            try:
                os.remove(old)
            except OSError:
                pass
    except Exception as e:  # pragma: no cover
        STATE["progress"] = f"Scan failed: {e!r}"
    finally:
        STATE["scanning"] = False


# ---------------------------------------------------------------- claude cli

def find_claude() -> str | None:
    cfg = jload(CONFIG, {})
    cands = [cfg.get("claude_path")] if cfg.get("claude_path") else []
    cands += [shutil.which("claude"), shutil.which("claude.cmd"), shutil.which("claude.exe")]
    local = os.environ.get("LOCALAPPDATA", "")
    cands += globmod.glob(os.path.join(local, "Claude-Data", "*", "claude-code", "*", "*", "claude.exe"))
    cands += [os.path.join(os.path.expanduser("~"), ".local", "bin", "claude.exe"),
              os.path.join(os.environ.get("APPDATA", ""), "npm", "claude.cmd")]
    for c in cands:
        if c and os.path.exists(c):
            return c
    return None


CONTEXT = os.path.join(DATA, "context.json")

CLAUDE_SYSTEM = (
    "You review a disk cleanup audit for the user's own Windows laptop. You receive findings as JSON "
    "(id, category, path, bytes, reason, confidence) plus standing context notes the user wrote earlier. "
    "Reply with ONE JSON object inside a ```json fence and nothing else:\n"
    "{\n"
    '  "summary": "<markdown, max 8 short lines: biggest wins first, what is safe, what needs a check>",\n'
    '  "verdicts": [{"id": "f1", "verdict": "delete"|"keep"|"ask", "reason": "<= 15 words"}],\n'
    '  "questions": [{"id": "q1", "text": "<one clear question>", "options": ["...", "..."], "applies_to": ["f12", "f13"]}]\n'
    "}\n"
    "Rules: give a verdict for every finding. Use 'delete' only when the item is clearly re-creatable or redundant "
    "(caches, installers, exact duplicates, sidecar files, an older export next to a newer one). "
    "Use 'ask' when the answer depends on something only the user knows (is this a working copy, is this project finished, "
    "do you still need this export) and add a question for it with 2 to 4 short multiple-choice options; group findings "
    "that share the same question. Respect the context notes: when a note already answers a question, do not ask it again. "
    "After the user answers, update the verdicts and return questions only for what is still unclear. "
    "Never suggest permanent deletion; the app only uses the Recycle Bin. Do not run tools."
)


def load_context() -> list[dict]:
    return jload(CONTEXT, {"notes": []}).get("notes", [])


def save_context(notes: list[dict]):
    jsave(CONTEXT, {"notes": notes})


def _parse_claude_json(text: str) -> dict | None:
    import re
    m = re.search(r"```json\s*(\{.*?\})\s*```", text, re.S)
    cands = [m.group(1)] if m else []
    s, e = text.find("{"), text.rfind("}")
    if s >= 0 and e > s:
        cands.append(text[s:e + 1])
    for c in cands:
        try:
            j = json.loads(c)
            if isinstance(j, dict):
                return j
        except ValueError:
            continue
    return None


def ask_claude(question: str, findings: list[dict], answers: list[dict] | None = None,
               resume: str | None = None) -> dict:
    notes = load_context()
    if resume:
        prompt = "The user answered your questions:\n" + "\n".join(
            f"- Q: {a.get('text','')}\n  A: {a.get('answer','')}" for a in answers or []) + \
            "\n\nReturn the updated JSON object (summary, verdicts for every finding, remaining questions only)."
        r = run_claude(None, prompt, resume=resume, timeout=300)
    else:
        compact = [{k: f.get(k) for k in ("id", "category", "path", "bytes", "reason", "confidence", "rule")}
                   for f in findings if not f.get("hidden") and not f.get("recycled")]
        parts = []
        if notes:
            parts.append("Standing context notes from the user:\n" + "\n".join(f"- {n.get('text')}" for n in notes))
        if answers:
            parts.append("Answers the user just gave:\n" + "\n".join(f"- Q: {a.get('text','')}\n  A: {a.get('answer','')}" for a in answers))
        parts.append((question.strip() or "Review these findings and recommend what to recycle."))
        parts.append("Findings JSON:\n" + json.dumps(compact, indent=0))
        prompt = "\n\n".join(parts)
        r = run_claude(CLAUDE_SYSTEM, prompt, resume=None, timeout=300)
    if r.get("error"):
        return r
    text = r.get("text", "")
    parsed = _parse_claude_json(text) or {}
    verdicts = {}
    for v in parsed.get("verdicts", []) or []:
        if isinstance(v, dict) and v.get("id"):
            verdicts[v["id"]] = {"verdict": v.get("verdict", "ask"), "reason": v.get("reason", "")}
    questions = [q for q in (parsed.get("questions") or []) if isinstance(q, dict) and q.get("text")]
    for i, q in enumerate(questions):
        q.setdefault("id", f"q{i+1}")
        q["options"] = [str(o) for o in (q.get("options") or [])][:4]
        q["applies_to"] = [str(a) for a in (q.get("applies_to") or [])]
    summary = parsed.get("summary") if parsed else text
    return {"summary": summary or "", "verdicts": verdicts, "questions": questions, "raw": text, "exe": r.get("exe"),
            "mode": r.get("mode"), "session_id": r.get("session_id"), "when": dt.datetime.now().isoformat(timespec="seconds")}


CLI_LOCK = threading.Lock()
DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_MODELS = {"claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
SETUP_PROMPT_FILE = os.path.join(HERE, "SETUP_WITH_CLAUDE.md")


def claude_settings() -> tuple[str, str, str]:
    """(mode, api_key, model). mode is 'cli' (Claude Code, plan usage) or 'api' (Anthropic API key)."""
    cfg = jload(CONFIG, {})
    mode = str(cfg.get("claude_mode") or "cli").lower()
    if mode not in ("cli", "api"):
        mode = "cli"
    key = str(cfg.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY") or "")
    model = str(cfg.get("claude_model") or DEFAULT_MODEL)
    return mode, key, model


def claude_status() -> dict:
    mode, key, model = claude_settings()
    exe = find_claude()
    sdk = importlib.util.find_spec("anthropic") is not None
    if mode == "api":
        ready = bool(key) and sdk
        hint = ("Install the SDK once: py -3 -m pip install anthropic" if not sdk else
                "Add your Anthropic API key in Setup, or set the ANTHROPIC_API_KEY environment variable." if not key else "")
    else:
        ready = bool(exe)
        hint = "" if exe else "Install Claude Code from claude.com/claude-code, sign in once with 'claude login', then reload."
    return {"mode": mode, "exe": exe, "api_key_set": bool(key),
            "api_key_env": bool(os.environ.get("ANTHROPIC_API_KEY")) and not jload(CONFIG, {}).get("anthropic_api_key"),
            "sdk_installed": sdk, "model": model, "ready": ready, "hint": hint}


def run_claude(system: str | None, prompt: str, resume: str | None = None, timeout: int = 300,
               persist: bool = True) -> dict:
    """One Claude turn through the configured backend.
    Returns {"text", "session_id", "mode", "exe"} or {"error"}.
    resume: a CLI session id, or "api" to continue the stored API conversation."""
    mode, key, model = claude_settings()
    if mode == "api":
        return _run_claude_api(system, prompt, resume, timeout, persist, key, model)
    return _run_claude_cli(system, prompt, resume, timeout)


def _run_claude_cli(system, prompt, resume, timeout):
    exe = find_claude()
    if not exe:
        return {"error": "Claude Code CLI not found. Install it from https://claude.com/claude-code, or set its path in the Setup tab."}
    cmd = [exe, "-p", "--output-format", "json"] + (["--resume", resume] if resume else ["--system-prompt", system or ""])
    try:
        with CLI_LOCK:
            p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                               timeout=timeout, cwd=DATA)
    except subprocess.TimeoutExpired:
        return {"error": f"Claude did not answer within {timeout // 60} minutes."}
    except OSError as e:
        return {"error": f"Could not start the Claude CLI: {e}"}
    out = p.stdout.strip()
    session_id = None
    try:
        j = json.loads(out)
        text = j.get("result", "")
        session_id = j.get("session_id")
        if j.get("is_error"):
            if "login" in text.lower():
                return {"error": "The Claude CLI is not signed in. Run this once in a terminal, then try again:\n"
                                 f'& "{exe}" login', "exe": exe}
            return {"error": text or "Claude returned an error."}
    except ValueError:
        text = out or p.stderr.strip() or "No answer."
    return {"text": text, "session_id": session_id, "mode": "cli", "exe": exe}


def _run_claude_api(system, prompt, resume, timeout, persist, key, model):
    try:
        import anthropic
    except ImportError:
        return {"error": "The Anthropic SDK is not installed. Run once in a terminal:\npy -3 -m pip install anthropic\nThen restart the app."}
    if not key:
        return {"error": "No API key. Add it in the Setup tab or set the ANTHROPIC_API_KEY environment variable."}
    C = STATE["claude"]
    if resume == "api" and C["api_messages"]:
        messages = list(C["api_messages"])
        system = C["api_system"]
    else:
        messages = []
    messages.append({"role": "user", "content": prompt})
    kwargs = {}
    if model in FALLBACK_MODELS:
        kwargs = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    try:
        client = anthropic.Anthropic(api_key=key, timeout=float(timeout), max_retries=2)
        with CLI_LOCK:
            resp = client.beta.messages.create(model=model, max_tokens=16000, system=system or "", messages=messages, **kwargs)
    except anthropic.AuthenticationError:
        return {"error": "The API key was rejected. Check it in the Setup tab (console.anthropic.com > API keys)."}
    except anthropic.PermissionDeniedError as e:
        return {"error": f"The API key is not allowed to do this: {e.message}"}
    except anthropic.NotFoundError:
        return {"error": f"Model '{model}' was not found. Change the model in the Setup tab."}
    except anthropic.RateLimitError:
        return {"error": "Rate limited by the API. Wait a minute and try again, or check your credit balance."}
    except anthropic.APIStatusError as e:
        return {"error": f"API error {e.status_code}: {e.message}"}
    except anthropic.APIConnectionError:
        return {"error": "Could not reach api.anthropic.com. Check the internet connection."}
    except Exception as e:  # pragma: no cover
        return {"error": f"Unexpected error: {e!r}"}
    if resp.stop_reason == "refusal":
        return {"error": "Claude declined to answer this request."}
    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    if persist:
        C["api_system"] = system
        C["api_messages"] = messages + [{"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in resp.content]}]
    return {"text": text, "session_id": "api", "mode": "api", "exe": None, "model": model}


def test_claude() -> dict:
    t0 = time.time()
    r = run_claude("Reply with the single word OK.", "Connection test.", None, timeout=120, persist=False)
    if r.get("error"):
        return {"ok": False, "error": r["error"]}
    return {"ok": True, "seconds": round(time.time() - t0, 1), "mode": r.get("mode"), "model": r.get("model"), "text": r.get("text", "")[:80]}


def setup_prompt() -> str:
    try:
        with open(SETUP_PROMPT_FILE, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def explain_question(qid: str, text: str, applies_to: list[str], findings: list[dict], resume: str | None) -> dict:
    """Ask Claude for background on the files behind one question. Does not change verdicts."""
    by_id = {f["id"]: f for f in findings}
    items = [by_id[i] for i in applies_to if i in by_id]
    listing = "\n".join(f"- {f['path']} ({scanner.fmt_bytes(f['bytes'])}) [{f['category']}] {f['reason']}" for f in items[:40])
    ask = ("The user wants background before answering this question: \"" + text + "\"\n"
           "Files involved:\n" + listing + "\n\n"
           "Explain in plain Markdown, max 10 short lines: what these files are, what created them, which apps use them, "
           "what happens if they are recycled, and how to tell whether they are still needed. "
           "Do not return JSON, do not change your verdicts, do not run tools.")
    if resume == "api":
        resume = None   # API mode: a one-shot question, the review conversation stays untouched
    r = run_claude("You are a helpful Windows storage expert.", ask, resume=resume, timeout=180, persist=False)
    if r.get("error"):
        return r
    return {"text": r.get("text", ""), "when": dt.datetime.now().isoformat(timespec="seconds")}


def explain_thread(qid: str, text: str, applies_to: list[str]):
    try:
        scan_at_start = STATE["scan"]
        scan = scan_at_start or {}
        last = STATE["claude"].get("last") or {}
        res = explain_question(qid, text, applies_to, scan.get("findings", []), last.get("session_id"))
        if res.get("error") and last.get("session_id"):
            res = explain_question(qid, text, applies_to, scan.get("findings", []), None)
        if STATE["scan"] is not scan_at_start:
            return   # a new scan finished meanwhile: this answer is about the old one
        STATE["claude"]["explain"][qid] = res
        jsave(CLAUDE_LAST, {"last": STATE["claude"].get("last"), "explain": STATE["claude"]["explain"]})
    finally:
        STATE["claude"]["explain_busy"].discard(qid)


def claude_thread(question: str, answers: list[dict] | None, save_notes: bool):
    try:
        scan_at_start = STATE["scan"]
        scan = scan_at_start or {}
        last = STATE["claude"].get("last") or {}
        resume = last.get("session_id") if answers else None
        if not answers:
            STATE["claude"]["explain"] = {}
        if answers and save_notes:
            notes = load_context()
            for a in answers:
                if a.get("answer"):
                    notes.append({"text": f"{a.get('text','')} -> {a.get('answer','')}",
                                  "when": dt.datetime.now().isoformat(timespec="seconds")})
            save_context(notes[-200:])
        res = ask_claude(question, scan.get("findings", []), answers, resume)
        if res.get("error") and resume:
            res = ask_claude(question, scan.get("findings", []), answers, None)   # session expired: start over
        if STATE["scan"] is not scan_at_start:
            STATE["claude"]["error"] = "A new scan finished while Claude was thinking. Ask again."
            return
        STATE["claude"]["last"] = res
        STATE["claude"]["error"] = res.get("error")
        if not res.get("error"):
            jsave(CLAUDE_LAST, {"last": res, "explain": STATE["claude"]["explain"]})
        if STATE["scan"] and res.get("verdicts"):
            for f in STATE["scan"]["findings"]:
                v = res["verdicts"].get(f["id"])
                if v:
                    f["claude"] = v
            files = snapshots()
            if files:
                jsave(files[-1], STATE["scan"])
    finally:
        STATE["claude"]["busy"] = False


# ---------------------------------------------------------------- http

with open(os.path.join(HERE, "page.html"), encoding="utf-8") as fh:
    PAGE = fh.read()


class H(BaseHTTPRequestHandler):
    server_version = "DesktopCleanup/1"

    def log_message(self, fmt, *args):  # quieter console
        if "/api/status" not in (args[0] if args else ""):
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            return {}

    def _from_here(self) -> bool:
        """Only the app's own page and programs on this PC (which send no Origin) get an answer."""
        port = self.server.server_address[1]
        hosts = ["127.0.0.1", "localhost"] if port == 80 else [f"127.0.0.1:{port}", f"localhost:{port}"]
        origin = self.headers.get("Origin")
        if (self.headers.get("Host") or "").lower() in hosts and (origin is None or origin.lower() in [f"http://{h}" for h in hosts]):
            return True
        self._json({"ok": False, "error": "Open the app at http://127.0.0.1:%d/" % port}, 403)
        return False

    def do_GET(self):
        if not self._from_here():
            return
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif u.path == "/api/status":
            self._json({
                "scanning": STATE["scanning"], "progress": STATE["progress"],
                "claude_busy": STATE["claude"]["busy"], "claude_error": STATE["claude"]["error"],
                "space": scanner.drive_space(), "has_scan": STATE["scan"] is not None,
                "scan_when": (STATE["scan"] or {}).get("when"),
                "claude_exe": find_claude(),
                "claude": claude_status(),
                "explain_busy": sorted(STATE["claude"]["explain_busy"]),
            })
        elif u.path == "/api/scan":
            scan = STATE["scan"]
            if not scan:
                self._json({"scan": None})
                return
            out = dict(scan)
            out["growth"] = scanner.diff_trees(STATE["previous"], scan)
            self._json({"scan": out})
        elif u.path == "/api/history":
            rows = []
            for f in snapshots():
                s = jload(f, None)
                if s:
                    tot = sum(x["bytes"] for x in s.get("findings", []) if not x.get("hidden"))
                    rows.append({"when": s["when"], "free": s["space"]["free"], "findings": len(s.get("findings", [])),
                                 "findings_bytes": tot, "home_bytes": (s["trees"][0]["bytes"] if s.get("trees") else 0)})
            undo = []
            try:
                with open(UNDO, encoding="utf-8") as fh:
                    undo = [json.loads(l) for l in fh if l.strip()][-100:]
            except OSError:
                pass
            self._json({"snapshots": rows, "undo": undo[::-1]})
        elif u.path == "/api/rules":
            self._json(jload(RULES, {"rules": []}))
        elif u.path == "/api/config":
            self._json(public_config())
        elif u.path == "/api/setup":
            cfg = jload(CONFIG, {})
            self._json({"status": claude_status(), "config": public_config(), "first_run": not cfg.get("setup_done"),
                        "prompt": setup_prompt(), "data_dir": DATA})
        elif u.path == "/api/claude":
            c = dict(STATE["claude"])
            c["explain_busy"] = sorted(c["explain_busy"])
            self._json(c)
        elif u.path == "/api/context":
            self._json({"notes": load_context()})
        elif u.path == "/api/manual":
            self._json({"items": manual_items()})
        elif u.path == "/api/recycle":
            self._json(STATE["recycle"])
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        b = self._body()
        if not self._from_here():
            return
        if u.path == "/api/scan":
            if STATE["scanning"]:
                self._json({"ok": False, "error": "A scan is already running."})
                return
            cfg = scan_config()
            if b.get("archive_roots") is not None:
                cfg["archive_roots"] = [p for p in b["archive_roots"] if p]
                saved = jload(CONFIG, {})
                saved["archive_roots"] = cfg["archive_roots"]
                jsave(CONFIG, saved)
            STATE["scanning"] = True
            STATE["progress"] = "Starting"
            threading.Thread(target=run_scan_thread, args=(cfg,), daemon=True).start()
            self._json({"ok": True})
        elif u.path == "/api/recycle":
            ids = [str(i) for i in b.get("ids", [])]
            if not ids:
                self._json({"ok": False, "error": "nothing selected"})
                return
            R = STATE["recycle"]
            with LOCK:
                busy = R["busy"]
                if not busy:
                    R.update({"busy": True, "cancel": False, "result": None, "phase": "Starting", "item": "", "detail": "",
                              "files_done": 0, "files_total": 0, "bytes_freed": 0, "items": []})
            if busy:
                self._json({"ok": False, "error": "A recycle run is already in progress."})
                return
            threading.Thread(target=recycle_thread, args=(ids,), daemon=True).start()
            self._json({"ok": True})
        elif u.path == "/api/recycle/stop":
            STATE["recycle"]["cancel"] = True
            self._json({"ok": True})
        elif u.path == "/api/rules":
            rules = b.get("rules")
            if not isinstance(rules, list):
                self._json({"ok": False, "error": "rules must be a list"})
                return
            jsave(RULES, {"rules": rules})
            if STATE["scan"]:
                for f in STATE["scan"]["findings"]:
                    f.pop("hidden", None)
                    f.pop("rule", None)
                scanner.apply_rules(STATE["scan"]["findings"], rules)
            self._json({"ok": True})
        elif u.path == "/api/config":
            saved = jload(CONFIG, {})
            for k in SCAN_KEYS + SETUP_KEYS:
                if k not in b:
                    continue
                v = b[k]
                if k == "claude_mode":
                    v = "api" if str(v).lower() == "api" else "cli"
                if k in ("claude_path", "claude_model", "anthropic_api_key") and not str(v or "").strip():
                    saved.pop(k, None)      # empty field = back to the default / env var
                    continue
                if k == "downloads_min_age_days":
                    try:
                        v = max(0, int(v))
                    except (TypeError, ValueError):
                        continue
                saved[k] = v
            jsave(CONFIG, saved)
            self._json({"ok": True, "config": public_config(), "status": claude_status()})
        elif u.path == "/api/claude/test":
            if STATE["claude"]["busy"]:
                self._json({"ok": False, "error": "Claude is busy with a review. Try again in a moment."})
                return
            self._json(test_claude())
        elif u.path == "/api/claude":
            if STATE["claude"]["busy"]:
                self._json({"ok": False, "error": "Claude is already thinking."})
                return
            if not STATE["scan"]:
                self._json({"ok": False, "error": "Run a scan first."})
                return
            STATE["claude"]["busy"] = True
            STATE["claude"]["error"] = None
            answers = [a for a in (b.get("answers") or []) if isinstance(a, dict)]
            threading.Thread(target=claude_thread, args=(b.get("question", ""), answers, bool(b.get("save_notes", True))), daemon=True).start()
            self._json({"ok": True})
        elif u.path == "/api/manual":
            res = manual_run(str(b.get("id", "")), str(b.get("op", "")))
            if STATE["scan"]:
                files = snapshots()
                if files:
                    jsave(files[-1], STATE["scan"])
            res["space"] = scanner.drive_space()
            self._json(res)
        elif u.path == "/api/explain":
            qid, text = str(b.get("qid", "")), str(b.get("text", ""))
            if not qid or not text:
                self._json({"ok": False, "error": "missing question"})
                return
            if qid in STATE["claude"]["explain_busy"]:
                self._json({"ok": True, "already": True})
                return
            STATE["claude"]["explain_busy"].add(qid)
            threading.Thread(target=explain_thread, args=(qid, text, [str(a) for a in b.get("applies_to", [])]), daemon=True).start()
            self._json({"ok": True})
        elif u.path == "/api/context":
            notes = b.get("notes")
            if not isinstance(notes, list):
                self._json({"ok": False, "error": "notes must be a list"})
                return
            save_context([n for n in notes if isinstance(n, dict) and n.get("text")])
            self._json({"ok": True})
        elif u.path == "/api/open":
            p = b.get("path", "")
            if os.path.exists(p):
                subprocess.Popen(["explorer", "/select,", p] if os.path.isfile(p) else ["explorer", p])
                self._json({"ok": True})
            else:
                self._json({"ok": False, "error": "path not found"})
        else:
            self._json({"error": "not found"}, 404)


def main():
    load_latest_snapshots()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    url = f"http://127.0.0.1:{PORT}/"
    print(f"Desktop Cleanup at {url}  (data in {DATA})")
    st = claude_status()
    if not st["ready"]:
        print("Claude is not connected yet: " + st["hint"] + "  (see the Setup tab)")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
