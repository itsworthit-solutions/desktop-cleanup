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
CLAUDE_LAST = os.path.join(DATA, "claude_last.json")
PORT = int(os.environ.get("CLEANUP_PORT", "8766"))
os.makedirs(SNAPS, exist_ok=True)

LOCK = threading.Lock()
STATE = {
    "scanning": False,
    "progress": "",
    "scan": None,          # last scan result (dict)
    "previous": None,      # previous snapshot (dict) for growth diff
    "claude": {"busy": False, "last": None, "error": None, "explain": {}, "explain_busy": set()},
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
    exe = find_claude()
    if not exe:
        return {"error": "Claude CLI not found. Install Claude Code (https://claude.com/claude-code) or set claude_path in config.json."}
    notes = load_context()
    if answers and not resume:
        # no session to resume: fold the answers into the prompt
        pass
    if resume:
        prompt = "The user answered your questions:\n" + "\n".join(
            f"- Q: {a.get('text','')}\n  A: {a.get('answer','')}" for a in answers or []) + \
            "\n\nReturn the updated JSON object (summary, verdicts for every finding, remaining questions only)."
        cmd = [exe, "-p", "--output-format", "json", "--resume", resume]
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
        cmd = [exe, "-p", "--output-format", "json", "--system-prompt", CLAUDE_SYSTEM]
    try:
        with CLI_LOCK:
            p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                               timeout=300, cwd=DATA)
    except subprocess.TimeoutExpired:
        return {"error": "Claude did not answer within 5 minutes."}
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
    return {"summary": summary or "", "verdicts": verdicts, "questions": questions, "raw": text, "exe": exe,
            "session_id": session_id, "when": dt.datetime.now().isoformat(timespec="seconds")}


CLI_LOCK = threading.Lock()


def explain_question(qid: str, text: str, applies_to: list[str], findings: list[dict], resume: str | None) -> dict:
    """Ask Claude for background on the files behind one question. Does not change verdicts."""
    exe = find_claude()
    if not exe:
        return {"error": "Claude CLI not found."}
    by_id = {f["id"]: f for f in findings}
    items = [by_id[i] for i in applies_to if i in by_id]
    listing = "\n".join(f"- {f['path']} ({scanner.fmt_bytes(f['bytes'])}) [{f['category']}] {f['reason']}" for f in items[:40])
    ask = ("The user wants background before answering this question: \"" + text + "\"\n"
           "Files involved:\n" + listing + "\n\n"
           "Explain in plain Markdown, max 10 short lines: what these files are, what created them, which apps use them, "
           "what happens if they are recycled, and how to tell whether they are still needed. "
           "Do not return JSON, do not change your verdicts, do not run tools.")
    cmd = [exe, "-p", "--output-format", "json"] + (["--resume", resume] if resume else ["--system-prompt", "You are a helpful Windows storage expert."])
    try:
        with CLI_LOCK:
            p = subprocess.run(cmd, input=ask, capture_output=True, text=True, encoding="utf-8", timeout=180, cwd=DATA)
    except subprocess.TimeoutExpired:
        return {"error": "Claude did not answer within 3 minutes."}
    except OSError as e:
        return {"error": f"Could not start the Claude CLI: {e}"}
    try:
        j = json.loads(p.stdout.strip())
        txt = j.get("result", "")
        if j.get("is_error"):
            return {"error": txt or "Claude returned an error."}
    except ValueError:
        txt = p.stdout.strip() or p.stderr.strip() or "No answer."
    return {"text": txt, "when": dt.datetime.now().isoformat(timespec="seconds")}


def explain_thread(qid: str, text: str, applies_to: list[str]):
    try:
        scan = STATE["scan"] or {}
        last = STATE["claude"].get("last") or {}
        res = explain_question(qid, text, applies_to, scan.get("findings", []), last.get("session_id"))
        if res.get("error") and last.get("session_id"):
            res = explain_question(qid, text, applies_to, scan.get("findings", []), None)
        STATE["claude"]["explain"][qid] = res
        jsave(CLAUDE_LAST, {"last": STATE["claude"].get("last"), "explain": STATE["claude"]["explain"]})
    finally:
        STATE["claude"]["explain_busy"].discard(qid)


def claude_thread(question: str, answers: list[dict] | None, save_notes: bool):
    try:
        scan = STATE["scan"] or {}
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
            self._json(load_config())
        elif u.path == "/api/claude":
            c = dict(STATE["claude"])
            c["explain_busy"] = sorted(c["explain_busy"])
            self._json(c)
        elif u.path == "/api/context":
            self._json({"notes": load_context()})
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
            answers = [a for a in (b.get("answers") or []) if isinstance(a, dict)]
            threading.Thread(target=claude_thread, args=(b.get("question", ""), answers, bool(b.get("save_notes", True))), daemon=True).start()
            self._json({"ok": True})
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
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
