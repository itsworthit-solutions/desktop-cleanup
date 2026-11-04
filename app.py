"""Desktop Cleanup: local web app for auditing and recycling files.

Run:  python app.py            (opens http://127.0.0.1:8766 in your browser)
Pure stdlib. Binds to localhost only. Never deletes permanently: all removals go to the Recycle Bin
through the Windows shell, and each one is written to the undo log.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import datetime as dt
import glob as globmod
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
PORT = int(os.environ.get("CLEANUP_PORT", "8766"))
os.makedirs(SNAPS, exist_ok=True)

LOCK = threading.Lock()
STATE = {
    "scanning": False,
    "progress": "",
    "scan": None,          # last scan result (dict)
    "previous": None,      # previous snapshot (dict) for growth diff
    "claude": {"busy": False, "last": None, "error": None},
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


def load_config():
    cfg = dict(scanner.DEFAULT_CONFIG)
    cfg.update(jload(CONFIG, {}))
    return cfg


def snapshots():
    files = sorted(globmod.glob(os.path.join(SNAPS, "*.json")))
    return files


def load_latest_snapshots():
    files = snapshots()
    if files:
        STATE["scan"] = jload(files[-1], None)
    if len(files) > 1:
        STATE["previous"] = jload(files[-2], None)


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


def send_to_recycle_bin(paths: list[str]) -> int:
    """Move paths to the Recycle Bin. Returns the shell result code (0 = ok)."""
    if not paths:
        return 0
    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = "\0".join(paths) + "\0\0"
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    return ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))


def expand_finding_paths(f: dict) -> list[str]:
    """A 'glob' finding (GoPro sidecars) expands to the matching files inside its folder."""
    if f.get("kind") == "glob":
        out = []
        for pat in f.get("glob", []):
            out.extend(globmod.glob(os.path.join(globmod.escape(f["path"]), "**", pat), recursive=True))
        return sorted(set(out))
    if f.get("kind") == "list":
        return list(f.get("files", []))
    return [f["path"]]


def recycle_findings(ids: list[str]) -> dict:
    scan = STATE["scan"] or {}
    by_id = {f["id"]: f for f in scan.get("findings", [])}
    done, failed, freed = [], [], 0
    for fid in ids:
        f = by_id.get(fid)
        if not f or f.get("action") != "recycle" or f.get("kind") == "bin":
            failed.append({"id": fid, "error": "not recyclable"})
            continue
        paths = [p for p in expand_finding_paths(f) if os.path.exists(p)]
        if not paths:
            failed.append({"id": fid, "error": "already gone"})
            continue
        rc = send_to_recycle_bin(paths)
        rec = {"when": dt.datetime.now().isoformat(timespec="seconds"), "id": fid, "category": f["category"],
               "path": f["path"], "bytes": f["bytes"], "count": len(paths), "rc": rc}
        with open(UNDO, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        if rc == 0:
            f["recycled"] = rec["when"]
            freed += f["bytes"]
            done.append(fid)
        else:
            failed.append({"id": fid, "error": f"shell error {rc}"})
    if STATE["scan"]:
        files = snapshots()
        if files:
            jsave(files[-1], STATE["scan"])
    return {"done": done, "failed": failed, "freed": freed, "space": scanner.drive_space()}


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


CLAUDE_SYSTEM = (
    "You are reviewing a disk cleanup audit for the user's own Windows laptop. "
    "You receive JSON findings (id, category, path, bytes, reason, confidence). "
    "Answer in two parts. Part 1: a short plain-English summary (max 6 sentences) of what is safe, what to check, and the biggest wins. "
    "Part 2: a JSON array, inside a ```json fence, with one object per finding you have a view on: "
    '{"id": "...", "verdict": "delete"|"keep"|"ask", "reason": "<= 20 words"}. '
    "Prefer 'ask' when a file could be irreplaceable (personal video, photos, project files). "
    "Never suggest permanent deletion; the app only uses the Recycle Bin. Do not run tools."
)


def ask_claude(question: str, findings: list[dict]) -> dict:
    exe = find_claude()
    if not exe:
        return {"error": "Claude CLI not found. Install Claude Code (https://claude.com/claude-code) or set claude_path in config.json."}
    compact = [{k: f.get(k) for k in ("id", "category", "path", "bytes", "reason", "confidence", "rule")}
               for f in findings if not f.get("hidden") and not f.get("recycled")]
    prompt = (question.strip() or "Review these findings and recommend what to recycle.") + \
        "\n\nFindings JSON:\n" + json.dumps(compact, indent=0)
    cmd = [exe, "-p", "--output-format", "json", "--system-prompt", CLAUDE_SYSTEM]
    try:
        p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                           timeout=240, cwd=DATA)
    except subprocess.TimeoutExpired:
        return {"error": "Claude did not answer within 4 minutes."}
    except OSError as e:
        return {"error": f"Could not start the Claude CLI: {e}"}
    out = p.stdout.strip()
    try:
        j = json.loads(out)
        text = j.get("result", "")
        if j.get("is_error"):
            if "login" in text.lower():
                return {"error": "The Claude CLI is not signed in. Run this once in a terminal, then try again:\n"
                                 f'"{exe}" login', "exe": exe}
            return {"error": text or "Claude returned an error."}
    except ValueError:
        text = out or p.stderr.strip() or "No answer."
    verdicts = {}
    import re
    m = re.search(r"```json\s*(\[.*?\])\s*```", text, re.S)
    if m:
        try:
            for v in json.loads(m.group(1)):
                if isinstance(v, dict) and v.get("id"):
                    verdicts[v["id"]] = v
        except ValueError:
            pass
    summary = text[:m.start()].strip() if m else text
    return {"summary": summary, "verdicts": verdicts, "raw": text, "exe": exe,
            "when": dt.datetime.now().isoformat(timespec="seconds")}


def claude_thread(question: str):
    try:
        scan = STATE["scan"] or {}
        res = ask_claude(question, scan.get("findings", []))
        STATE["claude"]["last"] = res
        STATE["claude"]["error"] = res.get("error")
        if STATE["scan"] and res.get("verdicts"):
            for f in STATE["scan"]["findings"]:
                v = res["verdicts"].get(f["id"])
                if v:
                    f["claude"] = {"verdict": v.get("verdict"), "reason": v.get("reason")}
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

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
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
            self._json(load_config())
        elif u.path == "/api/claude":
            self._json(STATE["claude"])
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        b = self._body()
        if u.path == "/api/scan":
            if STATE["scanning"]:
                self._json({"ok": False, "error": "A scan is already running."})
                return
            cfg = load_config()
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
            res = recycle_findings(ids)
            res["ok"] = not res["failed"]
            self._json(res)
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
            for k in ("tree_roots", "media_roots", "archive_roots", "duplicate_roots", "downloads_min_age_days", "claude_path"):
                if k in b:
                    saved[k] = b[k]
            jsave(CONFIG, saved)
            self._json({"ok": True, "config": load_config()})
        elif u.path == "/api/claude":
            if STATE["claude"]["busy"]:
                self._json({"ok": False, "error": "Claude is already thinking."})
                return
            if not STATE["scan"]:
                self._json({"ok": False, "error": "Run a scan first."})
                return
            STATE["claude"]["busy"] = True
            STATE["claude"]["error"] = None
            threading.Thread(target=claude_thread, args=(b.get("question", ""),), daemon=True).start()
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
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
