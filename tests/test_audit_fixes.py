"""Regression tests for the audit fixes, plus checks that need real Windows."""
import ctypes
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_regression import QT, app, duplicates, scan, wait_for
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QDialog, QMessageBox

WINDOWS = sys.platform == "win32"


def tree(depth):
    root = node = app.EntryNode("r", "r", True)
    for _ in range(depth):
        child = app.EntryNode("d", "d", True)
        node.add_child(child)
        node = child
    node.add_child(app.EntryNode("x.png", "x.png", False, 7))
    return root


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.path = Path(os.path.realpath(tmp.name))
        QSettings.setDefaultFormat(QSettings.IniFormat)
        QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(self.path / "settings"))
        QSettings(app.ORG_NAME, app.APP_NAME).clear()
        self.data = self.path / "data"
        self.data.mkdir()


class AuditFixes(Base):
    def test_filter_dialog_opens_once(self):
        win = app.MainWindow()
        win.filter_combo.setCurrentIndex(win.filter_combo.findText("Images"))
        for entry in ("Add filter…", "Configure filters…"):
            opened = []

            def fake_exec(dialog):
                opened.append(1)
                if len(opened) > 3:
                    raise RuntimeError("dialog reopened")
                return QDialog.Rejected

            with patch.object(app.FilterConfigDialog, "exec", fake_exec), patch.object(app.QTimer, "singleShot"):
                win.filter_combo.setCurrentIndex(win.filter_combo.findText(entry))
            self.assertEqual(len(opened), 1)
            self.assertEqual(win.filter_combo.currentText(), "Images")
        win.close()

    def test_very_deep_tree(self):
        root = tree(5000)
        self.assertEqual(root.recalc_size(), 7)
        root.sort_recursive()
        chart = app.RingChart()
        chart.set_root(root, False)
        chart.set_filter((".png",))
        self.assertEqual(chart.effective_size(root), 7)

    def test_unrepresentable_date(self):
        with patch.object(app.time, "localtime", side_effect=OSError(22, "Invalid argument")):
            self.assertEqual(app.format_mtime(-5e9), "Unknown")

    def test_hard_links_are_not_duplicates(self):
        (self.data / "a").write_bytes(b"x" * 50)
        os.link(self.data / "a", self.data / "b")
        root, _ = scan(self.data)
        self.assertEqual(duplicates(root, True).groups, [])
        (self.data / "c").write_bytes(b"x" * 50)
        root, _ = scan(self.data)
        self.assertEqual([len(g) for g in duplicates(root, True).groups], [2])

    def test_shortcut_never_puts_names_in_script(self):
        evil = "C:\\a\u2019;calc;\u2019.lnk"
        done = SimpleNamespace(returncode=0)
        with patch.object(app.sys, "platform", "win32"), patch.object(app.subprocess, "run", return_value=done) as run:
            app.DuplicateDialog([])._create_shortcut(evil, "C:\\t")
        self.assertNotIn("calc", " ".join(run.call_args.args[0]))
        self.assertEqual(run.call_args.kwargs["env"]["SPACERINGS_LINK"], evil)

    def test_mft_without_root_record(self):
        root_ref = 5 | 5 << 48
        records = {9 | 1 << 48: (root_ref, "folder", 0x10)}
        worker = app.ScanWorker(str(self.data), "MFT", (), False)
        with patch.object(app.MFTScanner, "enumerate_records", return_value=records):
            root, stats = worker._scan_mft()
        self.assertEqual([c.name for c in root.children], ["folder"])

    def test_extensions(self):
        self.assertEqual(app.parse_extensions("*.JPG, png;.tar.gz  jpg"), [".jpg", ".png", ".tar.gz"])
        chart = app.RingChart()
        chart.set_filter((".tar.gz",))
        self.assertEqual(chart.effective_size(app.EntryNode("x.TAR.GZ", "", False, 10)), 10)

    def test_link_and_online_only_classification(self):
        def st(attrs, tag=0):
            return SimpleNamespace(st_mode=0o100644, st_file_attributes=attrs, st_reparse_tag=tag)
        self.assertTrue(app.is_link(st(0x400, 0xA0000003)))    # junction
        self.assertTrue(app.is_link(st(0x400)))                # unknown reparse point
        self.assertFalse(app.is_link(st(0x400, 0x9000001A)))   # OneDrive
        self.assertFalse(app.is_link(st(0x20)))
        self.assertTrue(app.is_online_only(st(0x400000)))
        self.assertFalse(app.is_online_only(st(0x20)))

    def test_online_only_file_is_never_read(self):
        path = self.data / "cloud"
        path.write_bytes(b"x")
        with patch.object(app, "is_online_only", return_value=True), patch("builtins.open") as opened:
            with self.assertRaisesRegex(OSError, "online only"):
                app.content_digest(str(path))
            opened.assert_not_called()
            _, stats = scan(self.data)
        self.assertEqual((stats.files, stats.online_only), (0, 1))

    def test_recycle_detects_silent_failure(self):
        path = self.data / "a"
        path.write_bytes(b"x")
        with patch.object(app, "recycle_problem", return_value=""), patch.object(app, "send2trash"):
            with self.assertRaisesRegex(RuntimeError, "did not move"):
                app.recycle_path(str(path))

    def test_history_position_survives_deletion(self):
        (self.data / "A").mkdir()
        (self.data / "A" / "f").write_bytes(b"x" * 9)
        (self.data / "g").write_bytes(b"x")
        root, stats = scan(self.data)
        win = app.MainWindow()
        win.scan_finished(root, stats)
        folder = next(n for n in root.children if n.is_dir)
        win.navigate_to(folder)
        win.go_up()
        self.assertEqual(win.history_index, 2)
        win._apply_deleted_nodes([next(n for n in root.children if not n.is_dir)])
        self.assertEqual(win.history_index, 2)
        win.go_back()
        self.assertIs(win.current, folder)
        win.close()

    def test_cancelled_duplicate_scan_refreshes_top_list(self):
        (self.data / "a.png").write_bytes(b"x")
        (self.data / "b.bin").write_bytes(b"x")
        root, stats = scan(self.data)
        win = app.MainWindow()
        win.scan_finished(root, stats)
        win.filter_combo.setCurrentIndex(win.filter_combo.findText("Images"))
        self.assertEqual(win.top_table.rowCount(), 1)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            win.filter_combo.setCurrentIndex(win.filter_combo.findText("Duplicate Files"))
        win.cancel_work()
        win._dup_show_results = False
        wait_for(lambda: win.dup_thread is None)
        if not win.duplicates_scanned:
            self.assertEqual(win.top_table.rowCount(), 2)
        win.duplicates_cancelled()
        self.assertEqual(win.top_table.rowCount(), 2)
        win.close()

    def test_cancel_while_verifying_deletes_nothing(self):
        for name in "ab":
            (self.data / name).write_bytes(b"same")
        root, _ = scan(self.data)
        dialog = app.DuplicateDialog(duplicates(root).groups)
        dialog.select_extras()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
                patch.object(QMessageBox, "information") as info, \
                patch.object(app.QProgressDialog, "wasCanceled", return_value=True), \
                patch.object(app, "recycle_path") as recycle:
            dialog.delete_selected()
        recycle.assert_not_called()
        self.assertIn("Cancelled", info.call_args.args[2])


@unittest.skipUnless(WINDOWS, "needs Windows")
class RealWindows(Base):
    def test_long_paths_scan_and_hash(self):
        deep = self.data
        while len(str(deep)) < 300:
            deep = deep / ("n" * 40)
        os.makedirs(app.long_path(str(deep)))
        for name in ("a", "b"):
            with open(app.long_path(str(deep / name)), "wb") as fh:
                fh.write(b"12345")
        root, stats = scan(self.data)
        self.assertEqual((root.size, stats.files, stats.inaccessible), (10, 2, 0))
        result = duplicates(root)
        self.assertEqual((len(result.groups), result.skipped), (1, 0))

    def test_junction_not_followed(self):
        target = self.path / "target"
        target.mkdir()
        (target / "big").write_bytes(b"x" * 100)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(self.data / "j"), str(target)], check=True, capture_output=True)
        root, _ = scan(self.data)
        self.assertEqual((root.size, root.children), (0, []))

    def test_pre_1970_file_in_duplicate_dialog(self):
        for name in "ab":
            (self.data / name).write_bytes(b"x")
            os.utime(self.data / name, (-5e8, -5e8))
        root, _ = scan(self.data)
        groups = duplicates(root).groups
        self.assertEqual(len(groups), 1)
        app.DuplicateDialog(groups)

    def test_shortcut_with_quote_characters(self):
        target = self.data / "it\u2019s target.txt"
        target.write_text("x")
        link = self.data / "a\u2019;exit 9;\u2019 'b'.lnk"
        app.DuplicateDialog([])._create_shortcut(str(link), str(target))
        self.assertTrue(link.exists())

    def test_real_recycle_bin(self):
        self.assertEqual(app.recycle_problem(str(self.data)), "")
        victim = self.data / "recycle me.txt"
        victim.write_text("x")
        app.recycle_path(str(victim))
        self.assertFalse(victim.exists())

    def test_drive_without_recycle_bin_is_refused(self):
        self.assertIn("no Recycle Bin", app.recycle_problem("\\\\localhost\\C$\\x"))

    @unittest.skipUnless(os.environ.get("SPACERINGS_NTFS_ROOT"), "needs a scratch NTFS volume and administrator rights")
    def test_real_mft_matches_native(self):
        volume = os.environ["SPACERINGS_NTFS_ROOT"]
        base = Path(volume) / "sample"
        (base / "sub").mkdir(parents=True, exist_ok=True)
        (base / "one.bin").write_bytes(b"x" * 1000)
        (base / "sub" / "two.bin").write_bytes(b"x" * 234)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(base / "loop"), str(base / "sub")], capture_output=True)
        root, stats = scan(volume, "MFT")
        self.assertEqual(stats.engine, "NTFS MFT/USN")
        found = next(n for n in root.children if n.name == "sample")
        native, _ = scan(base)
        self.assertEqual(found.size, 1234)
        self.assertEqual(sorted(n.path for n in found.all_files()), sorted(n.path for n in native.all_files()))


if __name__ == "__main__":
    unittest.main()
