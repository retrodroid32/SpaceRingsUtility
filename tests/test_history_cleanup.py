"""Tests for scan comparison and cleanup suggestions."""
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_audit_fixes import Base
from test_regression import app, scan, wait_for
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox

MB = 1 << 20
LATER = 60 * 86400


class HistoryBase(Base):
    def setUp(self):
        super().setUp()
        p = patch.object(app, "history_dir", lambda: str(self.path / "history"))
        p.start()
        self.addCleanup(p.stop)

    def put(self, relative, size):
        path = self.data.joinpath(*relative.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as fh:
            fh.truncate(size)
        return path


class Changes(HistoryBase):
    def compare(self, before, now):
        j = lambda d: {k.replace("/", os.sep): v for k, v in d.items()}
        return [(c.path.replace(os.sep, "/"), c.delta) for c in app.compare_sizes(j(before), j(now))]

    def test_names_the_cause_not_every_parent(self):
        before = {"": 100 * MB, "Users": 90 * MB, "Users/Me": 80 * MB, "Users/Me/Videos": 50 * MB}
        now = {"": 200 * MB, "Users": 190 * MB, "Users/Me": 180 * MB, "Users/Me/Videos": 150 * MB}
        self.assertEqual(self.compare(before, now), [("Users/Me/Videos", 100 * MB)])

    def test_split_growth_keeps_parent_and_ignores_noise(self):
        before = {"": 0, "a": 0, "tiny": 5 * MB}
        now = {"": 0, "a": 100 * MB, "a/x": 50 * MB, "a/y": 50 * MB, "tiny": 6 * MB}
        self.assertEqual(sorted(self.compare(before, now)), [("a", 100 * MB), ("a/x", 50 * MB), ("a/y", 50 * MB)])

    def test_opposite_child_does_not_hide_parent(self):
        self.assertEqual(self.compare({"a": 50 * MB, "a/x": 40 * MB}, {"a": 60 * MB, "a/x": 0}),
                         [("a/x", -40 * MB), ("a", 10 * MB)])

    def test_end_to_end(self):
        self.put("keep/a.bin", 20 * MB)
        win = app.MainWindow()
        self.addCleanup(win.close)
        win.settings.setValue("scan/engine", "Native")
        win.start_scan(str(self.data))
        wait_for(lambda: win.scan_thread is None)
        with patch.object(QMessageBox, "information") as info:
            win.show_changes()
        self.assertIn("no earlier scan", info.call_args.args[2])
        self.put("keep/deep/new.bin", 30 * MB)
        win.rescan()
        wait_for(lambda: win.scan_thread is None)
        self.assertIn("+30.00 MB since last scan", win.status_label.text())
        dialog = app.ChangesDialog(win.root, "Native", win._earlier_snapshots(), win)
        self.assertEqual([c.path for c in dialog.changes], [os.path.join("keep", "deep", "new.bin")])
        self.assertIn("Grew by 30.00 MB", dialog.headline.text())

        def choose(d):
            d._open_row(0, 0)

        with patch.object(app.ChangesDialog, "exec", choose):
            win.show_changes()
        self.assertEqual(win.current.name, "deep")

    def test_only_matching_exclusions_and_damaged_files(self):
        self.put("a.bin", MB)
        root, _ = scan(self.data)
        first = app.save_snapshot(root, "Native", {"x": 1})
        app.save_snapshot(root, "Native", {"x": 2})
        self.assertEqual([s.file for s in app.list_snapshots(root.path, {"x": 1})], [first])
        Path(first).write_bytes(b"\x1f\x8bbroken")
        self.assertEqual(app.list_snapshots(root.path, {"x": 1}), [])

    def test_old_snapshots_are_pruned(self):
        root, _ = scan(self.data)
        with patch.object(app, "SNAPSHOTS_KEPT", 3):
            for _ in range(5):
                app.save_snapshot(root, "Native", {})
                time.sleep(0.02)
        self.assertEqual(len(app.list_snapshots(root.path, {})), 3)

    def test_history_can_be_turned_off(self):
        win = app.MainWindow()
        self.addCleanup(win.close)
        win.settings.setValue("scan/engine", "Native")
        win.settings.setValue("history/save", False)
        win.start_scan(str(self.data))
        wait_for(lambda: win.scan_thread is None)
        self.assertFalse(os.path.exists(app.history_dir()))


class Cleanup(HistoryBase):
    def setUp(self):
        super().setUp()
        self.env = {
            "TEMP": str(self.data / "local" / "Temp"),
            "LOCALAPPDATA": str(self.data / "local"),
            "SystemRoot": str(self.data / "win"),
            "USERPROFILE": str(self.data),
        }
        self.put("local/Temp/old/one.tmp", 1000)
        self.put("win/Temp/w.log", 300)
        self.put("local/Google/Chrome/User Data/Default/Preferences", 5)
        self.put("local/Google/Chrome/User Data/Default/Login Data", 5)
        self.put("local/Google/Chrome/User Data/Default/Cache/data_1", 700)
        self.put("downloads/setup.exe", 400)
        self.put("downloads/photo.jpg", 400)

    def find(self, now=None):
        groups = app.find_cleanup(self.env, str(self.data / "downloads"), now or time.time() + LATER, lambda: False)
        return {g.title: g for g in groups if g.items}

    def test_suggestions(self):
        found = self.find()
        names = {t: [os.path.basename(i.path) for i in g.items] for t, g in found.items()}
        self.assertEqual(names, {
            "Your temporary files": ["old"],
            "Windows temporary files": ["w.log"],
            "Google Chrome cache": ["Cache"],
            "Old installers in Downloads": ["setup.exe"],
        })
        self.assertFalse(found["Old installers in Downloads"].suggested)

    def test_recent_files_are_left_alone(self):
        old_date = time.time() - LATER  # e.g. just unpacked from an old archive
        os.utime(self.data / "local" / "Temp" / "old" / "one.tmp", (old_date, old_date))
        self.assertEqual(list(self.find(now=time.time())), ["Google Chrome cache"])

    def test_misconfigured_temp_is_refused(self):
        for bad in (str(self.data), str(self.data / "local"), os.path.abspath(os.sep), "relative", ""):
            self.env["TEMP"] = bad
            self.assertNotIn("Your temporary files", self.find(), bad)

    def test_links_are_ignored(self):
        target = self.put("precious/file", 10).parent
        try:
            os.symlink(target, self.data / "local" / "Temp" / "link", target_is_directory=True)
        except OSError:
            self.skipTest("cannot create links here")
        self.assertEqual([os.path.basename(i.path) for i in self.find()["Your temporary files"].items], ["old"])

    def test_items_are_checked_again_before_cleaning(self):
        group = self.find()["Your temporary files"]
        cache = self.find()["Google Chrome cache"]
        with patch.object(app, "recycle_path") as recycle, patch.object(app, "process_running", return_value=True):
            removed, failed = app.clean_items([(group, group.items), (cache, cache.items)], time.time(), lambda: False, lambda *_: None)
        recycle.assert_not_called()
        self.assertEqual((removed, len(failed)), ([], 2))

    def test_dialog_cleans_only_ticked_items_and_updates_chart(self):
        win = app.MainWindow()
        self.addCleanup(win.close)
        root, stats = scan(self.data)
        win.scan_finished(root, stats)
        size = root.size
        finder = lambda task: list(self.find().values())
        gone = []

        def recycle(path):
            gone.append(os.path.basename(path))

        def run(dialog):
            wait_for(lambda: dialog.task is None)
            self.assertFalse(any(g.title.startswith("Old installers") for g, _ in dialog.selection()))
            dialog.clean()
            wait_for(lambda: dialog.task is None and dialog.removed)
            dialog.done(0)

        real = app.CleanupDialog
        real_clean = app.clean_items
        with patch.object(app, "CleanupDialog", lambda parent: real(parent, finder)), patch.object(real, "exec", run), \
                patch.object(app, "clean_items", lambda sel, now, c, p: real_clean(sel, now + LATER, c, p)), \
                patch.object(app, "recycle_problem", return_value=""), patch.object(app, "process_running", return_value=False), \
                patch.object(app, "recycle_path", side_effect=recycle), \
                patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), patch.object(QMessageBox, "information"):
            win.show_cleanup()
        self.assertEqual(sorted(gone), ["Cache", "old", "w.log"])
        self.assertEqual(win.root.size, size - 2000)

    def test_closing_while_looking_stops_the_search(self):
        def slow(task):
            while not task.cancelled():
                time.sleep(0.005)
            raise app.DuplicateCancelled()

        dialog = app.CleanupDialog(None, slow)
        dialog.done(0)
        self.assertIsNone(dialog.task)

    @unittest.skipUnless(sys.platform == "win32", "needs Windows")
    def test_real_windows_locations_and_folder_recycling(self):
        app.find_cleanup(os.environ, os.path.expanduser("~\\Downloads"), time.time(), lambda: False)
        before = app.recycle_bin_size()
        group = self.find()["Your temporary files"]
        removed, failed = app.clean_items([(group, group.items)], time.time() + LATER, lambda: False, lambda *_: None)
        self.assertEqual((len(removed), failed), (1, []))
        self.assertFalse(os.path.exists(removed[0].path))
        self.assertGreater(app.recycle_bin_size(), before)


if __name__ == "__main__":
    unittest.main()
