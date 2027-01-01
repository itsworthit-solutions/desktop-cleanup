"""The app acts only on what the user picked, from the app's own page. Windows calls are replaced by stand-ins."""
import ctypes
import http.client
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if "app" not in sys.modules:   # app.py makes its data folder on import: keep the real one out of the tests
    os.environ["LOCALAPPDATA"] = tempfile.mkdtemp(prefix="cleanup-test-")
import app  # noqa: E402
import scanner  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(ctypes, "windll", mock.MagicMock(), create=True),
                  mock.patch.object(app.scanner, "drive_space", return_value={"drive": "C:\\", "free": 1, "total": 2}),
                  mock.patch.object(app, "send_to_recycle_bin", return_value=0)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(app.STATE.update, scan=None, previous=None)
        self.addCleanup(app.STATE["recycle"].update, busy=False)
        self.addCleanup(app.STATE["claude"].update, last=None, explain={})

    @staticmethod
    def finding(**extra):
        return {"id": "f1", "name": "a.zip", "path": os.path.join(ROOT, "README.md"), "bytes": 1, "kind": "file", "category": "Downloads",
                "reason": "r", "confidence": "safe", "action": "recycle", **extra}


class RequestTests(Base):
    def setUp(self):
        super().setUp()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), app.H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        p = mock.patch.object(app.H, "log_message")
        p.start()
        self.addCleanup(p.stop)

    def ask(self, method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(c.close)
        c.request(method, path, body, {k.replace("_", "-"): v for k, v in headers.items()})
        r = c.getresponse()
        return r.status, json.loads(r.read())

    def test_other_origin_or_host_is_refused(self):
        with mock.patch.object(app, "recycle_thread") as thread:
            for headers in ({"Origin": "https://example.org"}, {"Origin": "null"}, {"Host": "example.org:%d" % self.port}):
                with self.subTest(headers):
                    self.assertEqual(self.ask("POST", "/api/recycle", '{"ids": ["f1"]}', **headers)[0], 403)
                    self.assertEqual(self.ask("GET", "/api/rules", **headers)[0], 403)
            thread.assert_not_called()

    def test_own_page_and_local_programs_still_work(self):
        for host in ("127.0.0.1", "localhost"):
            own = "%s:%d" % (host, self.port)
            self.assertEqual(self.ask("POST", "/api/context", '{"notes": []}', Host=own, Origin="http://" + own), (200, {"ok": True}))
        self.assertEqual(self.ask("POST", "/api/context", '{"notes": []}'), (200, {"ok": True}))   # curl: no Origin


class PickedTests(Base):
    def test_ids_of_two_scans_never_match(self):
        def ids():
            F = scanner.Findings()
            return {F.add("Downloads", "p%d" % i, 1, "r")["id"] for i in range(5)}
        a, b = ids(), ids()
        self.assertEqual((len(a), len(b)), (5, 5))
        self.assertFalse(a & b)

    def test_new_scan_clears_the_old_review(self):
        app.STATE["claude"]["last"] = {"verdicts": {"f1": {"verdict": "delete"}}, "session_id": "s"}
        with mock.patch.object(scanner, "run_scan", return_value={"findings": [], "trees": []}):
            app.run_scan_thread({})
        self.assertIsNone(app.STATE["claude"]["last"])
        self.assertIsNone(app.jload(app.CLAUDE_LAST, {})["last"])

    def test_answer_about_the_old_scan_is_dropped(self):
        app.STATE["scan"] = {"findings": [self.finding()]}

        def slow(*a, **k):
            app.STATE["scan"] = {"findings": [self.finding(id="new")]}
            return {"text": "{}"}
        with mock.patch.object(app, "run_claude", side_effect=slow):
            app.claude_thread("", None, False)
            self.assertIsNone(app.STATE["claude"]["last"])
            app.explain_thread("q1", "text", [])
            self.assertEqual(app.STATE["claude"]["explain"], {})

    def test_rule_still_hides_after_a_restart(self):
        f = self.finding()
        for path, data in ((app.RULES, {"rules": [{"match": f["path"], "action": "skip"}]}),
                           (os.path.join(app.SNAPS, "99990101-000000.json"), {"findings": [f]})):
            app.jsave(path, data)
            self.addCleanup(os.remove, path)
        app.load_latest_snapshots()
        self.assertTrue(app.STATE["scan"]["findings"][0]["hidden"])

    def test_hidden_and_unknown_items_are_not_recycled(self):
        app.STATE["scan"] = {"findings": [self.finding(hidden=True)]}
        r = app.recycle_findings(["f1", "f99"])
        self.assertEqual([x["title"] for x in r["failed"]], ["Not in the list"] * 2)
        app.send_to_recycle_bin.assert_not_called()

    def test_manual_runs_only_the_actions_of_the_item(self):
        app.STATE["scan"] = {"findings": [self.finding(), self.finding(id="f2", action="command", path="C:\\Windows.old")]}
        with mock.patch.object(app, "process_running", return_value=[]), mock.patch.object(app, "recycle_contents") as rc, \
                mock.patch.object(app, "empty_recycle_bin") as empty, mock.patch.object(app, "run_elevated", return_value=True):
            for fid in ("f1", "f2"):
                for op in ("recycle_if_closed", "empty_bin"):
                    self.assertFalse(app.manual_run(fid, op)["ok"])
            rc.assert_not_called()
            empty.assert_not_called()
            self.assertTrue(app.manual_run("f2", "cleanmgr")["ok"])

    def test_browser_counts_as_open_when_windows_cannot_tell(self):
        with mock.patch.object(app.subprocess, "run", side_effect=OSError):
            self.assertEqual(app.process_running("chrome.exe"), ["chrome.exe"])
        for code in (0, 1):
            with mock.patch.object(app.subprocess, "run", return_value=mock.Mock(returncode=code, stdout="")):
                self.assertEqual(app.process_running("chrome.exe"), ["chrome.exe"])
        with mock.patch.object(app.subprocess, "run", return_value=mock.Mock(returncode=0, stdout='"chrome.exe","1"')):
            self.assertEqual(app.process_running("chrome.exe", "msedge.exe"), ["chrome.exe"])

    def test_page_never_puts_raw_text_in_a_click_handler(self):
        handlers = re.findall(r'on(?:click|input)="(.*?)"(?:>| )', app.PAGE)
        self.assertGreater(len(handlers), 20)
        bad = [h for h in handlers if re.search(r"\$\{esc\((?:f|p|it)\.path|\$\{esc\((?:q\.|p\.id|o\b)|JSON\.stringify\(q", h)]
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
