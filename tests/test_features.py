"""Tests for the 1.1 features."""
import csv
import os
import sys
import time
import unittest
from unittest.mock import patch

from test_audit_fixes import Base
from test_regression import app, duplicates, scan, wait_for
from PySide6.QtWidgets import QFileDialog, QMessageBox


class Features(Base):
    def setUp(self):
        super().setUp()
        (self.data / "sub").mkdir()
        (self.data / "sub" / "inner").mkdir()
        self.big = self.data / "sub" / "Big Backup.iso"
        self.big.write_bytes(b"x" * (2 << 20))
        self.old = self.data / "sub" / "inner" / "old.txt"
        self.old.write_bytes(b"y" * 500)
        os.utime(self.old, (time.time() - 400 * 86400,) * 2)
        (self.data / "new.txt").write_bytes(b"z" * 100)

    def window(self):
        root, stats = scan(self.data)
        win = app.MainWindow()
        self.addCleanup(win.close)
        win.scan_finished(root, stats)
        return win

    def names(self, dialog):
        return [n.name for n in dialog.matches]

    def test_file_search(self):
        win = self.window()
        d = app.FilesDialog(win.root, win)
        self.assertEqual(self.names(d), ["Big Backup.iso", "old.txt", "new.txt"])
        for text, expected in (("backup big", ["Big Backup.iso"]), ("*.TXT", ["old.txt", "new.txt"]), ("nothing", [])):
            d.search.setText(text)
            d.refresh()
            self.assertEqual(self.names(d), expected)
        d.search.clear()
        d.size_combo.setCurrentIndex(1)
        self.assertEqual(self.names(d), ["Big Backup.iso"])
        d.size_combo.setCurrentIndex(0)
        d.age_combo.setCurrentIndex(3)
        self.assertEqual(self.names(d), ["old.txt"])

    def test_file_types(self):
        win = self.window()
        d = app.FilesDialog(win.root, win)
        rows = [[d.types.item(r, c).text() for c in range(3)] for r in range(d.types.rowCount())]
        self.assertEqual(rows, [[".iso", "1", "2.00 MB"], [".txt", "2", "600 B"]])
        d._open_type(1, 0)
        self.assertEqual(self.names(d), ["old.txt", "new.txt"])

    def test_delete_several_updates_everything(self):
        win = self.window()
        d = app.FilesDialog(win.root, win)
        d.table.selectAll()

        def recycle(path):
            if path.endswith("new.txt"):
                raise RuntimeError("in use")
            os.remove(path)

        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
                patch.object(QMessageBox, "warning") as warning, patch.object(app, "recycle_path", side_effect=recycle):
            d.delete_selected()
        self.assertIn("in use", warning.call_args.args[2])
        self.assertEqual(self.names(d), ["new.txt"])
        self.assertEqual(win.root.size, 100)

    def test_delete_declined(self):
        win = self.window()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No), patch.object(app, "recycle_path") as recycle:
            self.assertEqual(win.recycle_nodes(list(win.root.all_files()), win), [])
        recycle.assert_not_called()

    def test_export(self):
        win = self.window()
        d = app.FilesDialog(win.root, win)
        out = str(self.path / "out.csv")
        with patch.object(QFileDialog, "getSaveFileName", return_value=(out, "")), patch.object(QMessageBox, "information"):
            d.export()
        with open(out, encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.reader(fh))
        self.assertEqual(rows[1][:2], [str(self.big), str(2 << 20)])
        self.assertEqual(len(rows), 4)

    def test_rescan_returns_to_folder(self):
        win = self.window()
        win.settings.setValue("scan/engine", "Native")
        inner = str(self.data / "sub" / "inner")
        win.navigate_to(next(n for n in win.root._folders() if n.path == inner))
        win.rescan()
        wait_for(lambda: win.scan_thread is None)
        self.assertEqual(win.current.path, inner)
        self.old.unlink()
        (self.data / "sub" / "inner").rmdir()
        win.rescan()
        wait_for(lambda: win.scan_thread is None)
        self.assertIs(win.current, win.root)

    def test_quick_check_never_reports_false_duplicates(self):
        size = app.QUICK_CHECK_BYTES * 2
        for name, tail in (("a", b"1"), ("b", b"1"), ("c", b"2")):
            (self.data / name).write_bytes(b"s" * (size - 1) + tail)
        (self.data / "d").write_bytes(b"d" * size)
        calls = []
        real = app.content_digest

        def spy(path, cancel=None, limit=None):
            calls.append((os.path.basename(path), limit))
            return real(path, cancel, limit)

        root, _ = scan(self.data)
        with patch.object(app, "content_digest", spy):
            groups = duplicates(root).groups
        self.assertEqual([sorted(n.name for n in g) for g in groups], [["a", "b"]])
        self.assertNotIn(("d", None), calls)  # ruled out without a full read

    @unittest.skipUnless(sys.platform == "win32", "needs Windows")
    def test_restart_as_admin_arguments(self):
        with patch.object(app.ctypes.windll.shell32, "ShellExecuteW") as execute:
            execute.return_value = 42
            self.assertTrue(app.restart_as_admin("C:\\my files\\"))
            self.assertEqual(execute.call_args.args[1], "runas")
            self.assertTrue(execute.call_args.args[3].endswith('"C:\\my files\\\\"'))
            execute.return_value = 5
            self.assertFalse(app.restart_as_admin("C:\\"))


if __name__ == "__main__":
    unittest.main()
