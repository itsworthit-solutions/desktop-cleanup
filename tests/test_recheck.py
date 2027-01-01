"""Right before recycling the app looks again. Real files in a temp folder; the Windows shell is a stand-in."""
import ctypes
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if "app" not in sys.modules:   # app.py makes its data folder on import: keep the real one out of the tests
    os.environ["LOCALAPPDATA"] = tempfile.mkdtemp(prefix="cleanup-test-")
import app  # noqa: E402
import scanner  # noqa: E402

MB = 1024 ** 2


class RecheckTests(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="cleanup-files-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.drive_type, self.cap, self.aborted, self.binned = 3, None, False, []
        windll = mock.MagicMock()
        windll.shell32.SHFileOperationW.side_effect = self.shell
        windll.kernel32.GetVolumePathNameW.side_effect = self.volume
        windll.kernel32.GetDriveTypeW.side_effect = lambda root: self.drive_type
        for p in (mock.patch.object(ctypes, "windll", windll, create=True),
                  mock.patch.object(ctypes, "byref", lambda x: x),
                  mock.patch.object(app, "recycle_bin_capacity", lambda path: self.cap),
                  mock.patch.object(app, "snapshots", return_value=[]),
                  mock.patch.object(scanner, "drive_space", return_value={"drive": "C:\\", "free": 1, "total": 2}),
                  mock.patch.object(scanner, "dir_size", self.dir_size)):
            p.start()
            self.addCleanup(p.stop)
        if os.name != "nt":   # Linux has no file attributes
            real = os.stat

            class Stat:
                st_file_attributes = 0

                def __init__(self, st):
                    self.st = st

                def __getattr__(self, name):
                    return getattr(self.st, name)
            p = mock.patch.object(os, "stat", lambda *a, **k: Stat(real(*a, **k)))
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(app.STATE.update, scan=None)
        app.STATE["recycle"]["cancel"] = False

    # ---- stand-ins
    def shell(self, op):
        if self.aborted:
            op.fAnyOperationsAborted = 1
            return 0
        # pFrom reads back only up to the first NUL, so the app's list is taken from the patched call below
        for p in self.sent:
            self.binned.append(os.path.basename(p))
            shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
        return 0

    @staticmethod
    def volume(path, buf, size):
        buf.value = "C:\\"
        return 1

    @staticmethod
    def dir_size(path):
        return sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fn in os.walk(path) for f in fn)

    def file(self, *parts, size=MB, head=b"", mtime=1_700_000_000):
        p = os.path.join(self.dir, *parts)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(head)
            fh.truncate(size)
        os.utime(p, (mtime, mtime))
        return p

    def recycle(self, findings, *picked):
        app.STATE["scan"] = {"findings": findings}
        real = app.send_to_recycle_bin

        def send(paths):
            refused = getattr(app, "not_for_bin", app.__dict__.get("too_big_for_bin"))(paths)
            self.sent = [p for p in paths if p not in refused]
            return real(paths)
        with mock.patch.object(app, "send_to_recycle_bin", send):
            return app.recycle_findings([f["id"] for f in picked or findings])

    def titles(self, r):
        return [x["title"] for x in r["failed"]]

    def downloads(self):
        F = scanner.Findings()
        scanner.scan_downloads(F, self.dir, 0, min_bytes=1)
        return {f["name"]: f for f in F.items}

    # ---- changed since the scan
    def test_unchanged_items_are_recycled(self):
        self.file("a.zip")
        self.file("drive-download-1", "x.bin")
        r = self.recycle(list(self.downloads().values()))
        self.assertEqual((len(r["done"]), r["failed"]), (2, []))
        self.assertEqual(sorted(self.binned), ["a.zip", "drive-download-1"])

    def test_changed_items_stay(self):
        for change in (lambda: self.file("a.zip", size=MB + 1), lambda: self.file("a.zip", mtime=1_700_000_100),
                       lambda: self.file("d", "new.bin")):
            self.file("a.zip")
            self.file("d", "x.bin")
            found = self.downloads()
            change()
            r = self.recycle(list(found.values()))
            self.assertEqual(self.titles(r), ["Changed since the scan"])
            shutil.rmtree(os.path.join(self.dir, "d"), ignore_errors=True)

    def test_item_from_an_older_version_needs_a_new_scan(self):
        self.file("a.zip")
        f = self.downloads()["a.zip"]
        f.pop("seen", None)
        self.assertEqual(self.titles(self.recycle([f])), ["Changed since the scan"])

    # ---- one copy always stays
    def test_copy_that_stays_must_still_be_there(self):
        keep = self.file("film.mov")
        self.file("film (1).mov")
        f = self.downloads()["film (1).mov"]
        self.assertEqual(f["confidence"], "safe")
        os.remove(keep)
        self.assertEqual(self.titles(self.recycle([f])), ["Changed since the scan"])

    def test_zip_and_its_folder_never_go_together(self):
        for order in (1, -1):
            self.file("photos.zip")
            self.file("photos", "a.jpg")
            found = sorted(self.downloads().values(), key=lambda f: f["name"])[::order]
            self.assertEqual(len(found), 2)
            r = self.recycle(found)
            self.assertEqual((len(r["done"]), len(r["failed"])), (1, 1))

    def test_two_copies_that_name_each_other(self):
        self.file("film (1).mov", mtime=1_700_000_000)
        self.file("film.mov", mtime=1_700_000_100)
        F = scanner.Findings()
        scanner.scan_downloads(F, self.dir, 0, min_bytes=1)
        scanner.scan_duplicates(F, [self.dir], min_bytes=1)
        self.assertEqual(len([f for f in F.items if "opy" in f["reason"]]), 1)
        self.recycle([f for f in F.items if f["name"] == "film (1).mov" or f.get("duplicate_of")])
        self.assertEqual(len(os.listdir(self.dir)), 1)

    def test_same_name_but_other_size_or_empty_folder_is_not_safe(self):
        self.file("r.zip", size=MB)
        self.file("r (1).zip", size=9 * MB)
        self.file("s.zip")
        os.mkdir(os.path.join(self.dir, "s"))
        found = self.downloads()
        self.assertEqual([found[n]["confidence"] for n in ("r (1).zip", "s.zip")], ["review", "review"])

    def test_overlapping_folders_do_not_make_a_file_its_own_copy(self):
        self.file("Videos", "film.mov", size=101 * MB)
        sub = os.path.join(self.dir, "Videos")
        F = scanner.Findings()
        scanner.scan_duplicates(F, [self.dir, sub], min_bytes=1)
        scanner.scan_media(F, [sub], [self.dir])
        self.assertEqual(F.items, [])

    # ---- only what the scan counted
    def test_sidecars_in_subfolders_stay(self):
        self.file("GX1.LRV", size=6 * MB)
        other = self.file("sub", "GX2.LRV")
        F = scanner.Findings()
        scanner.scan_media(F, [self.dir])
        self.recycle(F.items)
        self.assertEqual(self.binned, ["GX1.LRV"])
        self.assertTrue(os.path.exists(other))

    def test_links_inside_a_cache_folder_are_not_entered(self):
        mine = self.file("elsewhere", "thesis.doc")
        self.file("Temp", "sub", "t.tmp")
        link = os.path.join(self.dir, "Temp", "link")
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(os.path.dirname(mine), link)
        else:   # os.walk skips a symlink by itself, so a plain folder stands in for the junction
            self.file("Temp", "link", "thesis.doc")
            mine = os.path.join(link, "thesis.doc")
            p = mock.patch.object(scanner, "is_link", lambda path: path == link, create=True)
            p.start()
            self.addCleanup(p.stop)
        temp = os.path.join(self.dir, "Temp")
        f = scanner.Findings().add("Caches and temp", temp, MB, "r", "safe")
        self.recycle([f])
        self.assertTrue(os.path.exists(mine))
        self.assertEqual((self.binned, os.listdir(temp)), (["t.tmp"], ["link"]))

    # ---- the Recycle Bin must be able to take it
    def test_drive_without_a_recycle_bin(self):
        self.file("a.zip")
        self.drive_type = 2
        self.assertEqual(self.titles(self.recycle(list(self.downloads().values()))), ["No Recycle Bin here"])
        self.assertEqual(self.binned, [])

    def test_folder_larger_than_the_recycle_bin(self):
        self.file("d", "x.bin", size=3 * MB)
        self.cap = 2 * MB
        self.assertEqual(self.titles(self.recycle(list(self.downloads().values()))), ["Too big for the Recycle Bin"])
        self.assertEqual(self.binned, [])

    def test_aborted_is_not_done(self):
        self.file("a.zip")
        self.file("Temp", "t.tmp")
        self.aborted = True
        temp = scanner.Findings().add("Caches and temp", os.path.join(self.dir, "Temp"), MB, "r", "safe")
        temp["id"] = "temp"
        r = self.recycle([self.downloads()["a.zip"], temp])
        self.assertEqual((r["done"], r["freed"], self.titles(r)), ([], 0, ["Cancelled", "Cancelled"]))


if __name__ == "__main__":
    unittest.main()
