import queue
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from shopmap import __version__, diag, dws_client as dws, importer_gui, runlog


class ErrorReportsTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(diag, "log_dir", return_value=self.root))
        self.enterContext(patch.object(runlog, "log_dir", return_value=self.root))
        self.enterContext(patch.object(runlog, "_SESSION_FILE", None))
        self.desktop = self.root / "重定向的桌面"
        self.desktop.mkdir()
        self.enterContext(patch.object(diag, "_desktop_folder", return_value=self.desktop))
        self.enterContext(patch.object(diag, "_last_report_folder", None))

    def test_schedule_failure_and_popup_share_one_useful_file(self):
        request = subprocess.CompletedProcess([], 1, "", "connection reset by peer")
        def fail(*args):
            dws.run(["aitable", "record", "update"], allow_write=True)
        step = SimpleNamespace(q=queue.Queue(), img_var=Mock(), ai_var=Mock(),
                               app=SimpleNamespace(
                                   sched_step=SimpleNamespace(_pv_payload=[{"days": [1, 2]}]),
                                   workers=SimpleNamespace(start=lambda target, *a, **kw: target(*a)),
                               ))
        plan = [{"recordId": "r1"}, {"recordId": "r2"}]
        with patch.object(importer_gui.pb, "write_reviewed_plan", side_effect=fail), \
             patch.object(dws, "dws_binary", return_value="dws.exe"), \
             patch.object(dws.subprocess, "run", return_value=request) as run:
            importer_gui.ImportStep._write_plan(step, plan, {}, [], ai_pairs=[], scanned_items=[])
        _, (_, exc) = list(step.q.queue)[-1]
        popup = diag.body(exc, "写入失败")
        report, = self.desktop.glob("一键分发工具-错误日志_*.txt")
        self.assertIn(str(report), popup)
        contents = report.read_text("utf-8-sig")
        for part in (__version__, "尝试 1/1", "退出码 1", "连接被中途断开", "计划 2 条",
                     "任务 2 天", "importer_gui.py:", "dws_client.py:", "aitable record update"):
            self.assertIn(part, contents)
        run.assert_called_once()

    def test_raw_response_and_process_command_not_exported(self):
        try:
            raise subprocess.TimeoutExpired(["secret-command", "sensitive-value"], 20)
        except subprocess.TimeoutExpired as cause:
            try:
                raise dws.DwsError("Token: sensitive-value",
                                   {"error": {"code": "Forbidden", "message": "sensitive-value"}}) from cause
            except dws.DwsError as exc:
                diag.report_hint("测试", exc)
        report, = self.desktop.glob("*.txt")
        text = report.read_text("utf-8-sig")
        self.assertIn("Forbidden", text)
        self.assertIn("TimeoutExpired", text)
        self.assertNotIn("sensitive-value", text)
        self.assertNotIn("secret-command", text)

    def test_repeated_errors_do_not_overwrite_and_file_failure_keeps_original(self):
        for _ in range(2):
            diag.body(RuntimeError("错误甲"), "测试")
        self.assertEqual(len(list(self.desktop.glob("*.txt"))), 2)
        with patch.object(diag, "_desktop_folder", side_effect=PermissionError), \
             patch.object(diag, "_archive_folder", side_effect=PermissionError):
            message = diag.body(RuntimeError("错误乙"), "测试")
        self.assertIn("错误乙", message)
        self.assertIn("未能保存", message)

    def test_unavailable_desktop_falls_back_and_opens_actual_folder(self):
        self.desktop.rmdir()
        hint = diag.report_hint("读表失败", ValueError("异常"))
        path, = (self.root / "errors").glob("*.txt")
        self.assertIn(str(path), hint)
        self.assertEqual(diag.error_folder(), path.parent)
