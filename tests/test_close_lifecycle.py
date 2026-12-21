"""不连接远端、不操作真实计划任务；工作边界用可控事件触发。"""
import ast
import asyncio
import ctypes
from ctypes import wintypes
from contextlib import closing
import json
import os
from pathlib import Path
import queue
import tempfile
import threading
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from shopmap.lifecycle import CloseController, Workers, checkpoint, stopping
from shopmap.process_state import GuiInstance, ProcessState


def temp_directory():
    base = Path("E:/Temp/opencode")
    return tempfile.TemporaryDirectory(dir=base if base.is_dir() else None)


class WorkerTests(unittest.TestCase):
    def test_current_operation_finishes_but_next_does_not_start(self):
        jobs, entered, finish = Workers(), threading.Event(), threading.Event()
        trace = []
        def work():
            for row in range(3):
                checkpoint()
                trace.append(("start", row))
                entered.set()
                if not finish.wait(3):
                    raise AssertionError("test synchronization timed out")
                trace.append(("writeback", row))
        thread = jobs.start(work)
        self.assertTrue(entered.wait(2))
        jobs.request_stop()
        self.assertIsNone(jobs.start(lambda: trace.append("unexpected")))
        self.assertTrue(jobs.active())
        finish.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(trace, [("start", 0), ("writeback", 0)])
        self.assertEqual(jobs.active(), [])
        self.assertFalse(stopping())  # CLI/主线程不受另一个工作线程令牌影响

    def test_publish_keeps_current_result_stops_next_platform_and_row(self):
        from shopmap.publish import executor as ex
        from shopmap.publish_gui import PublishPanel
        jobs = Workers()
        panel = PublishPanel.__new__(PublishPanel)
        panel.q = queue.Queue()
        panel.by_rid = {"first": {"recordId": "first"}, "next": {"recordId": "next"}}
        written = []
        def execute(row, platform, **_kw):
            jobs.request_stop()
            written.append((row["recordId"], platform, "confirmed-work-id"))
            return {"ok": True, "work_id": "confirmed-work-id"}
        with patch.object(ex, "execute_platform", side_effect=execute) as submit, \
             patch.object(ex, "kuanhao_of", return_value="KF1"), \
             patch.object(ex, "account_for", return_value="main"):
            thread = jobs.start(panel._worker, (
                [("first", ["tmall", "douyin"]), ("next", ["tmall"])], False, True))
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(submit.call_count, 1)
        self.assertEqual(written, [("first", ex.PLATFORM_ORDER[0], "confirmed-work-id")])
        messages = list(panel.q.queue)
        result = next(value for kind, value in messages if kind == "result")
        self.assertEqual(result[2], "成功")
        self.assertIn("confirmed-work-id", result[3])
        self.assertEqual(messages[-1][0], "stopped")

    def test_content_save_finishes_readback_before_stopping_next_chunk(self):
        from shopmap import content_review, dws_client as api
        from shopmap.settings import MAIN_FIELD
        jobs = Workers()
        items = [{"recordId": str(i), "标题": "title", "正文": "body"} for i in range(21)]
        storage, queried = {}, []
        def write(rows):
            for row in rows:
                storage[row["recordId"]] = row
            jobs.request_stop()
        def read(ids, fields, **_kw):
            queried.append(ids)
            return [storage[rid] for rid in ids]
        with patch.object(api, "update_main_rows", side_effect=write) as submit, \
             patch.object(api, "read_records", side_effect=read):
            thread = jobs.start(content_review.save, (items,))
            thread.join(3)
        self.assertFalse(thread.is_alive())
        submit.assert_called_once()
        self.assertEqual(len(storage), api.WRITE_CHUNK)
        self.assertEqual(queried, [[str(i) for i in range(api.WRITE_CHUNK)]])
        self.assertEqual(storage["0"]["cells"][MAIN_FIELD["标题"]], "title")

    def test_gui_workers_have_one_registration_lane(self):
        root = Path(__file__).resolve().parents[1] / "shopmap"
        for name in ("app.py", "gui.py", "importer_gui.py", "publish_gui.py",
                     "review_gui.py", "update_notice.py"):
            tree = ast.parse((root / name).read_text(encoding="utf-8-sig"))
            direct = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                      and isinstance(n.func, ast.Attribute) and n.func.attr == "Thread"]
            self.assertEqual(direct, [], name)

    def test_import_stops_after_submitted_group_is_read_back(self):
        from shopmap import material_importer as mi
        jobs = Workers()
        with temp_directory() as folder:
            items = [mi.VideoItem(Path(folder) / f"KF1 ({i}).mp4", f"clip{i}", "KF1")
                     for i in range(21)]
            field = mi.MAIN_FIELD["视频路径"]
            rows = [{"recordId": f"r{i}", "cells": {field: item.abs_path}}
                    for i, item in enumerate(items[:20])]
            def submit(*_args, **_kw):
                jobs.request_stop()
                return {}
            with patch.object(mi, "work_dir", return_value=Path(folder)), \
                 patch.object(mi.dws, "read_table_rows", side_effect=[[], rows]) as read, \
                 patch.object(mi.dws, "write_rows", side_effect=submit) as write:
                thread = jobs.start(lambda: mi.import_items(items, dry_run=False))
                thread.join(3)
            self.assertFalse(thread.is_alive())
            write.assert_called_once()
            self.assertEqual(len(write.call_args.args[0]), 20)
            self.assertEqual(read.call_count, 2)
            with closing(sqlite3.connect(Path(folder) / "import_pending.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM pending").fetchone()[0], 0)

    def test_reviewed_plan_stops_after_first_chunk_readback(self):
        from shopmap.publish import batch
        from shopmap import dws_client as api
        jobs, storage, reads = Workers(), {}, []
        stamp = 1896066000000
        plan = [{"recordId": str(i), "ms": stamp, "text": batch.dws._cmp_key(stamp)}
                for i in range(21)]
        def write(rows):
            storage.update((row["recordId"], row) for row in rows)
            jobs.request_stop()
        def read(ids, _fields):
            reads.append(ids)
            return [storage[rid] for rid in ids]
        with patch.object(api, "update_main_rows", side_effect=write) as submit, \
             patch.object(api, "read_records", side_effect=read):
            thread = jobs.start(batch.write_reviewed_plan, (plan, [], []))
            thread.join(3)
        self.assertFalse(thread.is_alive())
        submit.assert_called_once()
        self.assertEqual(list(storage), [str(i) for i in range(20)])
        self.assertEqual(reads, [[str(i) for i in range(20)]])

    def test_duplicate_record_across_content_chunks_rejected_before_writing(self):
        from shopmap import content_review, dws_client as api
        items = [{"recordId": str(i), "标题": "a", "正文": "b"} for i in range(21)]
        items[-1]["recordId"] = "0"
        with patch.object(api, "update_main_rows") as write:
            with self.assertRaises(api.DwsError):
                content_review.save(items)
            write.assert_not_called()


class UpdateLifecycleTests(unittest.TestCase):
    def notice(self):
        from shopmap.update_notice import UpdateNotice
        app = SimpleNamespace(
            workers=Workers(), _foot_busy=False, env_step=SimpleNamespace(_busy=False),
            tab_map=SimpleNamespace(running=False), tab_import=SimpleNamespace(running=False),
            sched_step=SimpleNamespace(_busy=False),
            review_step=SimpleNamespace(saving=False, _loading=False, _changed=lambda: []),
            tab_publish=SimpleNamespace(running=False, _loading=False), grab_current=lambda: None,
            close_controller=Mock(), destroy=Mock())
        notice = UpdateNotice.__new__(UpdateNotice)
        notice.app, notice.package, notice.release = app, Path("test-update.exe"), object()
        notice.render = Mock()
        return notice

    def test_install_is_gated_by_registered_workers_and_exit_request(self):
        from shopmap import software_update
        notice = self.notice()
        entered, finish = threading.Event(), threading.Event()
        thread = notice.app.workers.start(lambda: (entered.set(), finish.wait(3)))
        self.assertTrue(entered.wait(2))
        try:
            with patch.object(software_update, "launch_update") as install:
                notice.install()
                self.assertEqual(notice.state, "ready")
                install.assert_not_called()
                notice.app.workers.request_stop()
                finish.set()
                thread.join(3)
                notice.install()
                install.assert_not_called()
                notice.app.destroy.assert_not_called()
        finally:
            finish.set()
            thread.join(3)

    def test_eligible_update_releases_tray_and_hands_package_to_installer(self):
        from shopmap import software_update
        notice = self.notice()
        package = notice.package
        with patch.object(software_update, "launch_update") as install:
            notice.install()
        install.assert_called_once_with(notice.release, package)
        notice.app.close_controller.dispose.assert_called_once()
        notice.app.destroy.assert_called_once()
        self.assertIsNone(notice.package)

    def test_update_completion_is_queued_to_ui_and_followup_cannot_start_when_stopping(self):
        notice = self.notice()
        callbacks = []
        notice.app._ui = callbacks.append
        completed = Mock()
        operation = Mock(return_value="downloaded")
        notice.run(operation, completed, daemon=False)
        for thread in tuple(notice.app.workers._threads):
            thread.join(3)
        operation.assert_called_once()
        completed.assert_not_called()
        self.assertEqual(len(callbacks), 1)
        callbacks[0]()
        completed.assert_called_once_with("downloaded")
        notice.app.workers.request_stop()
        notice.run(operation, completed)
        self.assertEqual(operation.call_count, 1)


class ProcessTests(unittest.TestCase):
    def test_duplicate_open_requests_original_window_and_releases_on_close(self):
        with temp_directory() as folder:
            first, second = GuiInstance(folder), GuiInstance(folder)
            self.assertTrue(first.acquire_or_restore())
            try:
                self.assertFalse(second.acquire_or_restore())
                self.assertTrue(first.consume_restore())
                self.assertFalse(first.consume_restore())
            finally:
                first.close()
                second.close()
            third = GuiInstance(folder)
            try:
                self.assertTrue(third.acquire_or_restore())
            finally:
                third.close()

    def test_paused_state_and_active_recheck_lease_are_independent(self):
        with temp_directory() as folder:
            state, other = ProcessState(folder), ProcessState(folder)
            lease = state.recheck_lease()
            self.assertTrue(lease.acquire())
            try:
                other.pause()
                self.assertTrue(state.paused())
                self.assertFalse(other.recheck_idle())
            finally:
                lease.release()
            self.assertTrue(other.recheck_idle())
            other.resume()
            self.assertFalse(state.paused())

    def test_permission_error_is_not_treated_as_no_pause(self):
        with temp_directory() as folder:
            state = ProcessState(folder)
            with patch.object(Path, "stat", side_effect=PermissionError("denied")):
                with self.assertRaises(PermissionError):
                    state.paused()


class FakeRoot:
    def __init__(self):
        self.workers = Workers()
        self.hidden = False
        self.destroyed = False
        self.scheduled = []
    def protocol(self, *_args): pass
    def after(self, delay, action): self.scheduled.append((delay, action))
    def withdraw(self): self.hidden = True
    def deiconify(self): self.hidden = False
    def lift(self): pass
    def focus_force(self): pass
    def title(self, text): self.heading = text
    def destroy(self): self.destroyed = True


class ControllerTests(unittest.TestCase):
    def controller(self, *, tray_error=False, pause=None, idle=None):
        app = FakeRoot()
        instance = SimpleNamespace(consume_restore=Mock(return_value=False))
        tray = Mock()
        def factory(*_args):
            if tray_error:
                raise OSError("no tray")
            return tray
        close = CloseController(app, instance, pause=pause or Mock(),
                                idle=idle or Mock(return_value=True), tray_factory=factory)
        close._show_exiting = lambda: setattr(close, "_exit_text", Mock())
        self.addCleanup(close.dispose)
        return app, close, instance, tray

    def test_hide_keeps_work_running_and_restore_keeps_same_root(self):
        app, close, instance, _ = self.controller()
        started, end = threading.Event(), threading.Event()
        trace = []
        def work():
            started.set()
            end.wait(3)
            trace.append("finished")
        thread = app.workers.start(work)
        self.assertTrue(started.wait(2))
        self.assertTrue(close.hide())
        self.assertTrue(app.hidden)
        self.assertFalse(app.workers.stop.is_set())
        end.set()
        thread.join(3)
        instance.consume_restore.return_value = True
        close._tick()
        self.assertFalse(app.hidden)
        self.assertEqual(trace, ["finished"])
        self.assertFalse(app.destroyed)

    def test_cancel_has_no_side_effect(self):
        pause = Mock()
        app, close, _, _ = self.controller(pause=pause)
        close.dialog = Mock()
        close.choose("cancel")
        self.assertFalse(app.hidden)
        self.assertFalse(close.exiting)
        self.assertFalse(app.workers.stop.is_set())
        pause.assert_not_called()

    def test_tray_failure_keeps_window_recoverable(self):
        app, close, _, _ = self.controller(tray_error=True)
        with patch("tkinter.messagebox.showwarning") as warning:
            self.assertFalse(close.hide())
        warning.assert_called_once()
        self.assertFalse(app.hidden)
        self.assertFalse(app.destroyed)

    def test_waits_for_worker_and_external_recheck_then_destroys(self):
        idle = Mock(return_value=False)
        app, close, _, _ = self.controller(idle=idle)
        entered, finish = threading.Event(), threading.Event()
        thread = app.workers.start(lambda: (entered.set(), finish.wait(3)))
        self.assertTrue(entered.wait(2))
        close.request_exit()
        close._pause_thread.join(3)
        close._tick()
        self.assertFalse(app.destroyed)
        self.assertIn("正在退出", app.heading)
        idle.return_value = True
        close._tick()
        self.assertFalse(app.destroyed)
        finish.set()
        thread.join(3)
        close._tick()
        self.assertTrue(app.destroyed)

    def test_pause_failure_visible_and_retryable(self):
        pause = Mock(side_effect=[PermissionError("计划任务无权限"), None])
        app, close, _, _ = self.controller(pause=pause)
        close.request_exit()
        close._pause_thread.join(3)
        close._tick()
        self.assertFalse(app.destroyed)
        self.assertIn("无权限", close.error)
        close.retry_pause()
        close._pause_thread.join(3)
        close._tick()
        self.assertTrue(app.destroyed)

    def test_no_force_termination_api_in_new_lifecycle_modules(self):
        root = Path(__file__).resolve().parents[1] / "shopmap"
        for name in ("lifecycle.py", "process_state.py", "windows_tray.py"):
            source = (root / name).read_text(encoding="utf-8")
            for forbidden in ("taskkill", "TerminateProcess", "os._exit", "Stop-Process"):
                self.assertNotIn(forbidden, source)


class RecheckLifecycleTests(unittest.TestCase):
    def test_current_recheck_finishes_and_next_is_not_started(self):
        from shopmap.publish import recheck
        with temp_directory() as folder:
            state, records = ProcessState(folder), []
            rows = [{"recordId": "one"}, {"recordId": "two"}]
            def check(row, _rows):
                self.assertFalse(state.recheck_idle())
                state.pause()
                records.append(row["recordId"])
                return "已完整回写"
            with patch.object(recheck, "log_dir", return_value=Path(folder)), \
                 patch.object(recheck.ex.dws, "read_rows", return_value=rows) as read, \
                 patch.object(recheck, "pending", return_value=True), \
                 patch.object(recheck, "recheck_row", side_effect=check):
                self.assertEqual(recheck.run_once(state), 0)
                self.assertEqual(recheck.run_once(state), 0)
                read.assert_called_once()
            self.assertEqual(records, ["one"])
            self.assertTrue(state.recheck_idle())
            self.assertIn("已完整回写", (Path(folder) / "光合自动复查.log").read_text("utf-8"))

    def test_pause_resume_and_ensure_never_invoke_powershell(self):
        from shopmap.publish import recheck
        with temp_directory() as folder:
            state = ProcessState(folder)
            with patch("subprocess.run", side_effect=AssertionError("绝不应调用 subprocess.run / powershell")), \
                 patch("subprocess.Popen", side_effect=AssertionError("绝不应调用 subprocess.Popen / powershell")):
                recheck.pause_recheck(state)
                self.assertTrue(state.paused())
                recheck.ensure_task(state=state)
                self.assertTrue(state.paused())  # CLI 不会隐式撤销完全退出暂停
                recheck.ensure_task(resume=True, state=state)
                self.assertFalse(state.paused())
                recheck.pause_task(state)
                self.assertTrue(state.paused())
                recheck.resume_recheck(state)
                self.assertFalse(state.paused())

    def test_stopping_startup_worker_cannot_clear_pause_marker(self):
        from shopmap.publish import recheck
        with temp_directory() as folder:
            state, jobs = ProcessState(folder), Workers()
            state.pause()
            jobs.request_stop()
            # 在已停止的工作线程上下文中，resume_recheck / ensure_task 不应误清除暂停标记
            entered = threading.Event()
            def run_while_stopping():
                from shopmap import lifecycle
                lifecycle._local.stop = jobs.stop
                try:
                    recheck.ensure_task(resume=True, state=state)
                    recheck.resume_recheck(state=state)
                finally:
                    del lifecycle._local.stop
                    entered.set()
            thread = threading.Thread(target=run_while_stopping)
            thread.start()
            thread.join(3)
            self.assertTrue(entered.is_set())
            self.assertTrue(state.paused())

    def test_in_app_scheduler_30min_interval_pause_resume_and_reentrancy(self):
        from shopmap.publish import recheck
        with temp_directory() as folder:
            state, jobs = ProcessState(folder), Workers()
            now = [1000.0]
            entered, release = threading.Event(), threading.Event()
            runs = []

            def fake_runner(st):
                runs.append(now[0])
                entered.set()
                release.wait(3)
                return 0

            scheduler = recheck.RecheckScheduler(
                state=state,
                workers=jobs,
                runner=fake_runner,
                interval_sec=recheck.RECHECK_INTERVAL_SEC,
                startup_delay_sec=30.0,
                min_gap_sec=60.0,
                clock=lambda: now[0],
            )
            with patch("subprocess.run", side_effect=AssertionError("禁止调用 powershell")):
                # 启动延迟未到不触发
                self.assertFalse(scheduler.poll())
                now[0] += 30.0
                # 到期触发一次，且并发重入 poll() 被阻止
                self.assertTrue(scheduler.poll())
                self.assertTrue(entered.wait(2))
                self.assertTrue(scheduler.running)
                self.assertFalse(scheduler.poll())
                release.set()
                for t in tuple(jobs._threads):
                    t.join(3)
                self.assertFalse(scheduler.running)
                self.assertEqual(len(runs), 1)

                # 未满 30 分钟不自动触发
                now[0] += 1799.0
                self.assertFalse(scheduler.poll())
                # 满 30 分钟且未暂停 -> 自动触发第 2 次
                now[0] += 1.0
                entered.clear()
                self.assertTrue(scheduler.poll())
                for t in tuple(jobs._threads):
                    t.join(3)
                self.assertEqual(len(runs), 2)

                # 暂停后即使超过 30 分钟也不触发
                scheduler.pause()
                now[0] += 3600.0
                self.assertFalse(scheduler.poll())
                self.assertEqual(len(runs), 2)

                # 恢复并由发布完成触发 trigger_soon（受 min_gap_sec 节流约束）
                scheduler.resume()
                scheduler.trigger_soon(delay_sec=10.0)
                now[0] += 10.0
                self.assertTrue(scheduler.poll())
                for t in tuple(jobs._threads):
                    t.join(3)
                self.assertEqual(len(runs), 3)

                # 刚跑完 5 秒内再次 trigger_soon，受 60s 节流保护不会立刻重跑
                scheduler.trigger_soon(delay_sec=5.0)
                now[0] += 10.0
                self.assertFalse(scheduler.poll())
                now[0] += 55.0
                self.assertTrue(scheduler.poll())
                for t in tuple(jobs._threads):
                    t.join(3)
                self.assertEqual(len(runs), 4)

    def test_tray_hidden_keeps_scheduler_ticking_and_exit_disposes_it(self):
        from shopmap.publish import recheck
        with temp_directory() as folder:
            state = ProcessState(folder)
            now = [500.0]
            app = FakeRoot()
            runs = []
            scheduler = recheck.RecheckScheduler(
                state=state,
                workers=app.workers,
                runner=lambda st: (runs.append(now[0]), 0)[1],
                interval_sec=1800.0,
                startup_delay_sec=10.0,
                clock=lambda: now[0],
            )
            close = CloseController(
                app,
                SimpleNamespace(consume_restore=lambda: False),
                pause=lambda: (scheduler.dispose(), recheck.pause_recheck(state)),
                idle=state.recheck_idle,
                tray_factory=lambda *_args: Mock(),
                recheck_scheduler=scheduler,
            )
            close._show_exiting = lambda: setattr(close, "_exit_text", Mock())
            self.addCleanup(close.dispose)
            self.assertTrue(close.hide())
            self.assertTrue(app.hidden)
            now[0] += 10.0
            close._tick()
            for t in tuple(app.workers._threads):
                t.join(3)
            self.assertEqual(len(runs), 1)
            close.request_exit()
            close._pause_thread.join(3)
            close._tick()
            self.assertTrue(app.destroyed)
            self.assertTrue(state.paused())

    def test_recheck_module_has_zero_powershell_references(self):
        source = (Path(__file__).resolve().parents[1] / "shopmap" / "publish" / "recheck.py").read_text("utf-8")
        for forbidden in ("powershell", "Register-ScheduledTask", "Disable-ScheduledTask", "Schedule.Service"):
            self.assertNotIn(forbidden, source)


@unittest.skipUnless(os.name == "nt", "真实归属检查要求 Windows Job Object")
class OwnedProcessTests(unittest.TestCase):
    def run_tree(self, mode):
        from shopmap import owned_process as owned
        observed, handles = [], {}
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.restype = wintypes.BOOL
        external = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, creationflags=0x08000000)
        original_query, original_comm = owned._WinJob.active_processes, subprocess.Popen.communicate
        try:
            with temp_directory() as folder:
                ready = Path(folder) / "descendants.json"
                root_pid = Path(folder) / "root.txt"
                child = (
                    "import subprocess,sys,os,json,time\n"
                    "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
                    f"open({str(ready)!r},'w').write(json.dumps([os.getpid(),p.pid]))\n"
                    "time.sleep(60)\n")
                root = (
                    "import subprocess,sys,os,time\n"
                    f"open({str(root_pid)!r},'w').write(str(os.getpid()))\n"
                    f"p=subprocess.Popen([sys.executable,'-c',{child!r}])\n"
                    f"while not os.path.exists({str(ready)!r}): time.sleep(.01)\n"
                    "print('ROOT_READY',flush=True)\n"
                    + ("" if mode == "normal" else "time.sleep(60)\n"))

                def accounting(job):
                    value = original_query(job)
                    observed.append(value)
                    if ready.exists():
                        pids = json.loads(ready.read_text()) + [int(root_pid.read_text())]
                        for pid in pids:
                            if pid not in handles:
                                handle = kernel.OpenProcess(0x101000, False, pid)
                                if handle:
                                    handles[pid] = handle
                    return value

                def communicate_then_fail(proc, *args, **kwargs):
                    deadline = time.monotonic() + 5
                    while not ready.exists():
                        if time.monotonic() > deadline:
                            raise AssertionError("受控子孙未启动")
                        time.sleep(.02)
                    while True:
                        try:
                            json.loads(ready.read_text())
                            break
                        except json.JSONDecodeError:
                            if time.monotonic() > deadline:
                                raise AssertionError("受控进程的归属文件未写完整")
                            time.sleep(.01)
                    raise ValueError("注入调用层异常")

                with patch.object(owned._WinJob, "active_processes", accounting), \
                     patch.object(subprocess.Popen, "communicate",
                                  communicate_then_fail if mode == "exception" else original_comm):
                    cmd = [sys.executable, "-c", root]
                    if mode == "normal":
                        result = owned.run(cmd, capture_output=True, text=True, timeout=5,
                                           creationflags=0x08000000)
                        self.assertEqual(result.returncode, 0)
                        self.assertIn("ROOT_READY", result.stdout)
                    elif mode == "exception":
                        with self.assertRaisesRegex(ValueError, "注入调用层异常"):
                            owned.run(cmd, capture_output=True, text=True, timeout=5,
                                      creationflags=0x08000000)
                    else:
                        with self.assertRaises(subprocess.TimeoutExpired) as caught:
                            owned.run(cmd, capture_output=True, text=True, timeout=2,
                                      creationflags=0x08000000)
                        self.assertEqual(caught.exception.timeout, 2)
                self.assertTrue(ready.exists())
                descendants = json.loads(ready.read_text())
                self.assertTrue(set(descendants).issubset(handles), "清理前取得两个后代的真实句柄")
                self.assertGreaterEqual(max(observed), 2)
                self.assertEqual(observed[-1], 0, observed)
                for handle in handles.values():
                    # Job 计数归零与内核句柄进入 signaled 状态可能相差一个调度片。
                    self.assertEqual(kernel.WaitForSingleObject(handle, 3000), 0)
                self.assertIsNone(external.poll(), "独立外部进程不受 Job 清理影响")
                self.assertEqual(owned.pending_errors(), [])
                print(f"JOB {mode}: child/grandchild exited; ActiveProcesses=0; external alive")
        finally:
            owned.retry_cleanup()
            for handle in handles.values():
                kernel.CloseHandle(handle)
            external.stdin.close()
            external.wait(timeout=3)

    def test_timeout_cleans_only_owned_child_and_grandchildren(self):
        self.run_tree("timeout")

    def test_normal_return_also_cleans_remaining_descendants_and_pipe_handles(self):
        self.run_tree("normal")

    def test_exception_cleans_only_owned_descendants(self):
        self.run_tree("exception")

    def test_assignment_failure_kills_uncontained_command(self):
        from shopmap import owned_process as owned
        with temp_directory() as folder:
            marker = Path(folder) / "must-not-exist"
            with patch.object(owned._WinJob, "assign", side_effect=OSError("注入入组失败")):
                with self.assertRaisesRegex(OSError, "注入入组失败"):
                    owned.run([sys.executable, "-c", f"import time; time.sleep(5); open({str(marker)!r},'w').write('ran')"],
                              timeout=3, creationflags=0x08000000)
            self.assertFalse(marker.exists())
            self.assertEqual(owned.pending_errors(), [])

    def test_short_lived_process_exiting_before_assign_does_not_fail_cleanup(self):
        from shopmap import owned_process as owned
        original_assign = owned._WinJob.assign

        def delayed_assign(job, proc):
            # 模拟短命子进程在 AssignProcessToJobObject 之前已经自然退出
            proc.wait(timeout=5)
            return original_assign(job, proc)

        with patch.object(owned._WinJob, "assign", delayed_assign):
            res = owned.run([sys.executable, "-c", "print('FAST_EXIT')"],
                            capture_output=True, text=True, timeout=5, creationflags=0x08000000)
        self.assertEqual(res.returncode, 0)
        self.assertIn("FAST_EXIT", res.stdout)
        self.assertEqual(owned.pending_errors(), [])

    def test_owned_process_has_no_suspended_or_thread_enumeration_apis(self):
        source = (Path(__file__).resolve().parents[1] / "shopmap" / "owned_process.py").read_text("utf-8")
        for forbidden in ("CREATE_SUSPENDED", "CreateToolhelp32Snapshot", "Thread32First",
                          "Thread32Next", "OpenThread", "ResumeThread"):
            self.assertNotIn(forbidden, source)

    def test_cleanup_failure_is_reported_and_keeps_exit_gate_until_retry(self):
        from shopmap import owned_process as owned
        app = FakeRoot()
        close = CloseController(app, SimpleNamespace(consume_restore=lambda: False),
                                pause=lambda: None, idle=lambda: True,
                                tray_factory=lambda *_args: Mock())
        close._show_exiting = lambda: setattr(close, "_exit_text", Mock())
        self.addCleanup(close.dispose)
        try:
            with patch.object(owned._WinJob, "finish", side_effect=OSError("注入清理失败")):
                with self.assertRaises(owned.ProcessCleanupError):
                    owned.run([sys.executable, "-c", "pass"], timeout=3, creationflags=0x08000000)
                self.assertIn("注入清理失败", owned.pending_errors()[0])
                close.request_exit()
                close._pause_thread.join(3)
                close._tick()
                self.assertFalse(app.destroyed)
                self.assertIn("注入清理失败", close.error)
            close.retry_pause()
            close._pause_thread.join(3)
            close._tick()
            self.assertEqual(owned.pending_errors(), [])
            self.assertTrue(app.destroyed)
        finally:
            owned.retry_cleanup()


class DirectBrowserCleanupTests(unittest.TestCase):
    def test_browser_is_closed_even_if_context_close_raises(self):
        from shopmap import shop_login
        context = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("context close failed")))
        browser = SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock())
        manager = AsyncMock()
        manager.__aenter__.return_value = SimpleNamespace(chromium=SimpleNamespace(
            launch=AsyncMock(return_value=browser)))
        with temp_directory() as folder, \
             patch("patchright.async_api.async_playwright", return_value=manager), \
             patch.object(shop_login, "chromium_path", return_value="fake-no-browser"), \
             patch.object(shop_login, "work_dir", return_value=Path(folder)), \
             patch.object(shop_login, "TABS", []):
            with self.assertRaisesRegex(RuntimeError, "context close failed"):
                asyncio.run(shop_login.login(keep_minutes=0))
        context.close.assert_awaited_once()
        browser.close.assert_awaited_once()

    def test_browser_is_closed_when_creating_context_fails(self):
        from shopmap import shop_login
        browser = SimpleNamespace(new_context=AsyncMock(side_effect=RuntimeError("new context failed")),
                                  close=AsyncMock())
        manager = AsyncMock()
        manager.__aenter__.return_value = SimpleNamespace(chromium=SimpleNamespace(
            launch=AsyncMock(return_value=browser)))
        with temp_directory() as folder, \
             patch("patchright.async_api.async_playwright", return_value=manager), \
             patch.object(shop_login, "chromium_path", return_value="fake-no-browser"), \
             patch.object(shop_login, "work_dir", return_value=Path(folder)):
            with self.assertRaisesRegex(RuntimeError, "new context failed"):
                asyncio.run(shop_login.login(keep_minutes=0))
        browser.close.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
