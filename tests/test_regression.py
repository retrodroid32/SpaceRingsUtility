"""Run with: python -m unittest discover -s tests -v (Qt offscreen)."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import ctypes
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from PySide6.QtCore import QSettings, QPointF, Qt
from PySide6.QtWidgets import QApplication, QMessageBox
import app

_HISTORY = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
app.history_dir = lambda: _HISTORY.name  # never touch the real scan history

QT = QApplication.instance() or QApplication([])
QT.setQuitOnLastWindowClosed(False)

def wait_for(predicate, seconds=10):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        QT.processEvents()
        if predicate():
            return
        time.sleep(.005)
    raise AssertionError("Timed out waiting for Qt background operation")

def scan(path, engine="Native", extensions=()):
    worker = app.ScanWorker(str(path), engine, extensions, False)
    result, errors = [], []
    worker.finished.connect(lambda *args: result.append(args))
    worker.failed.connect(errors.append)
    worker.run()
    if errors:
        raise RuntimeError(errors[0])
    return result[0]

def duplicates(root, use_hash=True):
    worker = app.DuplicateWorker(root, use_hash)
    result, errors = [], []
    worker.finished.connect(result.append)
    worker.failed.connect(errors.append)
    worker.run()
    if errors:
        raise RuntimeError(errors[0])
    return result[0]

class Regression(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        QSettings.setDefaultFormat(QSettings.IniFormat)
        QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(self.path/"settings"))
        QSettings(app.ORG_NAME, app.APP_NAME).clear()
        self.data = self.path/"data"
        self.data.mkdir()
        (self.data/"A").mkdir()
        (self.data/"B").mkdir()
        self.a = self.data/"A"/"match.bin"
        self.b = self.data/"B"/"match.bin"
        self.a.write_bytes(b"abcdefgh")
        self.b.write_bytes(b"abcdefgh")
        ts = 1700000000123456700
        for p in (self.a,self.b): os.utime(p,ns=(ts,ts))
        (self.data/"different.bin").write_bytes(b"12345678")
        (self.data/"zero1").touch()
        (self.data/"zero2").touch()
        (self.data/"image.png").write_bytes(b"x"*20)

    def tearDown(self):
        self.tmp.cleanup()

    def test_native_totals_and_exclusion(self):
        r,s = scan(self.data)
        self.assertEqual((r.size,s.files,s.folders), (44,6,2))
        r,s = scan(self.data,extensions=(".bin",))
        self.assertEqual((r.size,s.files), (20,3))

    def test_hash_and_empty_files(self):
        r,_=scan(self.data)
        result=duplicates(r)
        self.assertEqual(sorted((g[0].size,len(g)) for g in result.groups), [(0,2),(8,2)])
        self.assertEqual(result.skipped,0)

    def test_fast_metadata_and_nanosecond_precision(self):
        r,_=scan(self.data)
        self.assertEqual(len(duplicates(r,False).groups),1)
        os.utime(self.b,ns=(1700000000124456700,1700000000124456700))
        r,_=scan(self.data)
        self.assertEqual(len(duplicates(r,False).groups),0)

    def test_missing_file_counted(self):
        r,_=scan(self.data)
        self.b.unlink()
        self.assertEqual(duplicates(r).skipped,1)

    def test_worker_cancel_and_chunk_cancel(self):
        r,_=scan(self.data)
        w=app.DuplicateWorker(r,True); terminal=[]
        w.cancelled.connect(lambda:terminal.append("cancel"))
        w.finished.connect(lambda *_:terminal.append("finished"))
        w.stop(); w.run()
        self.assertEqual(terminal,["cancel"])
        calls=[]
        def cancel():
            calls.append(1)
            return len(calls)>1
        with self.assertRaises(app.DuplicateCancelled):
            app.content_digest(str(self.a),cancel)

    def test_auto_mft_fallback_and_explicit_failure(self):
        with patch.object(app.MFTScanner,"can_scan",return_value=True), patch.object(app.ScanWorker,"_scan_mft",side_effect=OSError("mock access denied")):
            r,s=scan(self.data,"Auto")
            self.assertEqual(r.size,44)
            self.assertIn("fallback",s.engine)
            self.assertIn("access denied",s.fallback_reason)
            with self.assertRaisesRegex(RuntimeError,"access denied"):
                scan(self.data,"MFT")

    def test_mft_record_parser_64bit_handle_and_errors(self):
        import struct
        from unittest.mock import Mock
        handle = 0x123456781
        error = [0]
        def record(frn,parent,attrs,name):
            b=name.encode("utf-16-le")
            length=60+len(b)
            return struct.pack("<IHHQQqqIIIIHH",length,2,0,frn,parent,0,0,0,0,0,attrs,len(b),60)+b
        batch=struct.pack("<Q",99)+record(5,5,16,"")+record(9,5,0,"test.txt")
        kernel=Mock()
        kernel.CreateFileW.return_value=handle
        def run_batch(mode):
            calls=[]
            def ioctl(h,code,med,medsize,out,size,returned,overlapped):
                self.assertEqual(h,handle)
                calls.append(h)
                if len(calls)==1:
                    data=batch if mode!="malformed" else batch[:-1]
                    ctypes.memmove(out,data,len(data))
                    returned._obj.value=len(data)
                    return 1
                error[0]=38 if mode=="ok" else 5
                return 0
            kernel.DeviceIoControl.side_effect=ioctl
            with patch.object(app.MFTScanner,"_kernel32",return_value=kernel), patch.object(ctypes,"set_last_error",side_effect=lambda v:error.__setitem__(0,v),create=True), patch.object(ctypes,"get_last_error",side_effect=lambda:error[0],create=True), patch.object(ctypes,"FormatError",return_value="mock Win32 error",create=True):
                return app.MFTScanner.enumerate_records("C:\\",lambda:False,lambda *_:None)
        self.assertEqual(run_batch("ok")[5],(5,"",16))
        self.assertEqual(kernel.CloseHandle.call_args.args,(handle,))
        with self.assertRaises(OSError):
            run_batch("denied")
        with self.assertRaises(RuntimeError):
            run_batch("malformed")

    def test_shutdown_while_scanning(self):
        win=app.MainWindow()
        win.settings.setValue("scan/engine","Native")
        win.settings.setValue("duplicates/auto_scan",False)
        win.show()
        win.start_scan(str(self.data))
        win.close()
        wait_for(lambda:win.scan_thread is None and not win.isVisible())

    def test_recycle_fails_closed(self):
        with patch.object(app,"send2trash",None):
            with self.assertRaises(RuntimeError):
                app.recycle_path(str(self.a))
        self.assertTrue(self.a.exists())

    def test_chart_filter_geometry_and_render(self):
        r,_=scan(self.data)
        chart=app.RingChart()
        chart.resize(800,630)
        chart.set_root(r,False)
        chart.show(); QT.processEvents()
        self.assertTrue(chart.grab().size().width()>0)
        self.assertTrue(chart.sectors)
        chart.set_filter((".png",))
        self.assertEqual(chart.effective_size(r),20)
        self.assertEqual(chart.effective_size(r),20)
        chart.set_filter(())
        self.assertEqual(chart.effective_size(r),44)
        chart.close()

    def test_metadata_false_match_not_deleted(self):
        self.b.write_bytes(b"87654321")
        ts=1700000000123456700
        os.utime(self.b,ns=(ts,ts))
        r,_=scan(self.data)
        g=duplicates(r,False).groups
        self.assertEqual(len(g),1)
        dlg=app.DuplicateDialog(g)
        dlg.select_extras()
        with patch.object(QMessageBox,"question",return_value=QMessageBox.Yes), patch.object(QMessageBox,"warning"), patch.object(app,"recycle_path") as trash:
            dlg.delete_selected()
            trash.assert_not_called()
        self.assertTrue(self.b.exists())

    def test_verified_deletion_and_current_folder_navigation(self):
        r,_=scan(self.data)
        g=[x for x in duplicates(r).groups if x[0].size==8]
        dlg=app.DuplicateDialog(g); dlg.select_extras()
        with patch.object(QMessageBox,"question",return_value=QMessageBox.Yes), patch.object(QMessageBox,"information"), patch.object(app,"recycle_path") as trash:
            dlg.delete_selected()
            trash.assert_called_once()
        self.assertEqual(len(dlg.deleted_nodes),1)
        win=app.MainWindow()
        win.scan_finished(r,app.ScanStats())
        folder=next(n for n in r.children if n.is_dir)
        win.navigate_to(folder)
        size=folder.size
        win._apply_deleted_nodes([folder])
        self.assertIs(win.current,r)
        self.assertEqual(r.size,44-size)
        self.assertNotIn(folder,win.history)
        win.close()

    def test_real_qt_threads_automatic_duplicate_scan_and_repeat(self):
        win=app.MainWindow()
        win.settings.setValue("scan/engine","Native")
        win.settings.setValue("duplicates/auto_scan",True)
        win.hash_radio.setChecked(True)
        win.show()
        win.start_scan(str(self.data))
        wait_for(lambda: win.duplicates_scanned and win.scan_thread is None and win.dup_thread is None)
        self.assertEqual(len(win.duplicate_groups),2)
        self.assertIn("Content hash",win.status_label.text())
        self.assertTrue(any(f.is_duplicate for f in win.root.all_files()))
        win.start_scan(str(self.data))
        wait_for(lambda: win.duplicates_scanned and win.scan_thread is None and win.dup_thread is None)
        self.assertEqual(len(win.duplicate_groups),2)
        win.close()

    def test_zero_result_is_complete_and_cancel_then_restart(self):
        win=app.MainWindow()
        win.settings.setValue("scan/engine","Native")
        win.settings.setValue("duplicates/auto_scan",False)
        win.start_scan(str(self.data))
        wait_for(lambda:win.scan_thread is None)
        win.fast_radio.setChecked(True)
        os.utime(self.b,ns=(1700000000124456700,1700000000124456700))
        win.find_duplicates(False)
        wait_for(lambda:win.dup_thread is None)
        self.assertTrue(win.duplicates_scanned)
        self.assertEqual(win.duplicate_groups,[])
        win.hash_radio.setChecked(True)
        win.find_duplicates(False)
        win.cancel_work()
        wait_for(lambda:win.dup_thread is None)
        win.find_duplicates(False)
        wait_for(lambda:win.dup_thread is None)
        self.assertTrue(win.duplicates_scanned)
        win.close()

if __name__ == "__main__":
    unittest.main()
