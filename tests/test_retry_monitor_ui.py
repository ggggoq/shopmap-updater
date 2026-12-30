# -*- coding: utf-8 -*-
"""Phase 1B 静默 GUI 与全入口监控接线单测（所有 Tk 窗 withdraw、零弹窗、零写桌面）。"""
from __future__ import annotations

import io
import queue
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from shopmap import content_review, diag, dws_client, gui, importer_gui, launcher, review_gui, runlog, ui_mode, updater
from shopmap.app import App, EnvStep, MonitorBanner
from shopmap.lifecycle import WorkStopped, Workers
from shopmap.publish import batch as pb, executor as ex, recheck, rowstore
from shopmap.publish_gui import PublishPanel
from shopmap.retry_monitor import (
    MonitorHandle,
    MonitorHub,
    MonitorSnapshot,
    MonitorStopped,
    PendingWritebackStore,
    WritebackStoreError,
)
from shopmap.settings import MAIN_FIELD
from shopmap.update_notice import UpdateNotice


def _make_hidden_root() -> tk.Tk:
    root = tk.Tk()
    root.withdraw()
    return root


def _safe_destroy(root: tk.Misc) -> None:
    try:
        if root.winfo_exists():
            root.destroy()
    except tk.TclError:
        pass


def _pump(root: tk.Misc, rounds: int = 8, delay: float = 0.005) -> None:
    for _ in range(rounds):
        try:
            root.update_idletasks()
            root.update()
        except tk.TclError:
            break
        if delay:
            time.sleep(delay)


class _SilentTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.fake_desktop = self.tmp / "fake_desktop"
        self.fake_desktop.mkdir(parents=True, exist_ok=True)
        self.enterContext(patch.object(diag, "_desktop_folder", return_value=self.fake_desktop))
        self.enterContext(patch.object(diag, "log_dir", return_value=self.tmp / "logs"))
        self.enterContext(patch.object(runlog, "log_dir", return_value=self.tmp / "logs"))
        self.enterContext(patch.object(runlog, "_SESSION_FILE", None))
        self._prev_headless = ui_mode.is_headless()
        ui_mode.set_headless(True)
        self.addCleanup(lambda: ui_mode.set_headless(self._prev_headless))


class MonitorBannerUiTests(_SilentTestCase):
    """验收 MonitorBanner 空闲 0px 隐藏、状态色/倒计时/按钮交互、跨线程安全、销毁安全与托盘隐藏通知。"""

    def test_banner_hidden_when_idle_and_first_round_running_then_shows_waiting_and_buttons(self):
        root = _make_hidden_root()
        self.addCleanup(_safe_destroy, root)
        hub = MonitorHub()
        vis_events: list[bool] = []
        banner = MonitorBanner(root, hub, on_visibility_change=vis_events.append)
        _pump(root, 4)

        # 1) 空闲状态默认不 pack，占 0px
        self.assertEqual(banner.winfo_manager(), "")
        self.assertFalse(banner._visible)

        # 2) 首轮正常 running / 首轮 done 保持 0px 隐藏
        handle = hub.create_handle("publish", "发布执行")
        hub.update(MonitorSnapshot(
            task_id=handle.task_id, kind="publish", title="发布执行",
            phase="running", round_no=1, done_count=1, total_count=5, active=True,
        ))
        _pump(root, 4)
        self.assertEqual(banner.winfo_manager(), "")

        # 3) 断网进入 waiting，立即显示琥珀色状态条、倒计时与「立即重试」「停止监控」
        hub.update(MonitorSnapshot(
            task_id=handle.task_id, kind="publish", title="发布执行",
            phase="waiting", round_no=1, done_count=2, total_count=5,
            retryable_count=3, countdown_sec=15,
            reason="网络中断，等待自动重试",
            active=True, can_retry_now=True, can_stop=True,
        ))
        _pump(root, 5)
        self.assertEqual(banner.winfo_manager(), "pack")
        self.assertTrue(banner._visible)
        self.assertIn("第 1 轮", banner.title_lbl.cget("text"))
        self.assertIn("2/5", banner.title_lbl.cget("text"))
        self.assertIn("待重试 3", banner.title_lbl.cget("text"))
        self.assertIn("15 秒后自动重试", banner.detail_lbl.cget("text"))
        self.assertTrue(banner.btn_retry._enabled)
        self.assertTrue(banner.btn_stop._enabled)
        self.assertFalse(banner.btn_close._enabled)

        # 点击「立即重试」
        banner.btn_retry._click()
        self.assertTrue(handle.retry_now_event.is_set())

        # 点击「停止监控」
        banner.btn_stop._click()
        self.assertTrue(handle.cancel_event.is_set())

        # 4) 终态 stopped 后启用「关闭」，点击关闭收起隐藏
        hub.finish(handle.task_id, MonitorSnapshot(
            task_id=handle.task_id, kind="publish", title="发布执行",
            phase="stopped", round_no=2, done_count=2, total_count=5,
            reason="已停止监控", active=False,
        ))
        _pump(root, 5)
        self.assertEqual(banner.winfo_manager(), "pack")
        self.assertTrue(banner.btn_close._enabled)
        self.assertFalse(banner.btn_stop._enabled)
        banner.btn_close._click()
        _pump(root, 4)
        self.assertEqual(banner.winfo_manager(), "")
        self.assertFalse(banner._visible)

    def test_banner_cross_thread_updates_and_post_destroy_safety(self):
        root = _make_hidden_root()
        self.addCleanup(_safe_destroy, root)
        hub = MonitorHub()
        banner = MonitorBanner(root, hub)
        handle = hub.create_handle("publish", "跨线程测试")
        errors: list[BaseException] = []

        def _spam_from_worker():
            try:
                for sec in range(30, 0, -1):
                    hub.update(MonitorSnapshot(
                        task_id=handle.task_id, kind="publish", title="跨线程测试",
                        phase="waiting", round_no=2, done_count=1, total_count=4,
                        retryable_count=3, countdown_sec=sec,
                        reason="断网重试中", active=True, can_retry_now=True, can_stop=True,
                    ))
                    time.sleep(0.002)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        th = threading.Thread(target=_spam_from_worker, daemon=True)
        th.start()
        _pump(root, 20, delay=0.005)
        th.join(3)
        _pump(root, 12, delay=0.008)

        self.assertEqual(errors, [])
        self.assertEqual(banner.winfo_manager(), "pack")
        self.assertIn("1 秒后自动重试", banner.detail_lbl.cget("text"))

        # 销毁后后台继续推送快照，绝不抛出 TclError / RuntimeError
        banner.unsubscribe()
        root.destroy()
        for idx in range(5):
            hub.update(MonitorSnapshot(
                task_id=handle.task_id, kind="publish", title="销毁后",
                phase="waiting", round_no=2, countdown_sec=idx, active=True,
            ))
        self.assertEqual(errors, [])

    def test_hidden_window_queues_notice_on_multiround_done_and_paused_login(self):
        # 轻量验证 App._on_monitor_snapshot_ui 在隐藏托盘态排队通知（不依赖真实托盘）
        fake_app = App.__new__(App)
        fake_app._hidden_notices = []
        fake_app._monitor_notified_keys = set()
        fake_app.close_controller = SimpleNamespace(is_hidden=lambda: True)

        # 首轮 done 不排队托盘通知
        fake_app._on_monitor_snapshot_ui(MonitorSnapshot(
            task_id="t1", kind="publish", title="发布执行",
            phase="done", round_no=1, done_count=3, total_count=3, active=False,
        ))
        self.assertEqual(fake_app._hidden_notices, [])

        # 第 2 轮 done 排队通知且去重
        snap_done = MonitorSnapshot(
            task_id="t2", kind="publish", title="发布执行",
            phase="done", round_no=2, done_count=5, total_count=5, active=False,
        )
        fake_app._on_monitor_snapshot_ui(snap_done)
        fake_app._on_monitor_snapshot_ui(snap_done)
        self.assertEqual(len(fake_app._hidden_notices), 1)
        self.assertIn("已完成", fake_app._hidden_notices[0][0])

        # paused_login 排队红色登录失效通知
        fake_app._on_monitor_snapshot_ui(MonitorSnapshot(
            task_id="t3", kind="publish", title="发布执行",
            phase="paused_login", round_no=1, reason="光合 cookie 失效", active=False,
        ))
        self.assertEqual(len(fake_app._hidden_notices), 2)
        self.assertIn("登录失效", fake_app._hidden_notices[1][0])


class PublishPanelMonitoredLoopTests(_SilentTestCase):
    """验收 PublishPanel 多轮自动监控闭环、6 分流防重、登录失效隔离、停止监控与刷新锁。"""

    def _make_panel(self, rids: list[str], *, hub: MonitorHub | None = None, workers: Workers | None = None):
        by_rid = {
            rid: {
                "recordId": rid,
                "cells": {
                    MAIN_FIELD["款号"]: f"KH_{rid}",
                    MAIN_FIELD["标题"]: f"标题_{rid}",
                },
            }
            for rid in rids
        }
        app = SimpleNamespace(
            workers=workers or Workers(),
            monitor_hub=hub or MonitorHub(),
            status=Mock(),
            status_done=Mock(),
            mark_done=Mock(),
            notify_publish_finished=Mock(),
            after=Mock(),
        )
        panel = PublishPanel.__new__(PublishPanel)
        panel.app = app
        panel.monitor_hub = app.monitor_hub
        panel._monitor_handle = None
        panel._retry_backoff_delays = (0.01, 0.02)
        panel._writeback_store = PendingWritebackStore(self.tmp / "pending_writeback.json")
        panel.by_rid = by_rid
        panel.q = queue.Queue()
        panel.running = False
        panel._loading = False
        panel._pct = 0
        panel.res_table = SimpleNamespace(clear=Mock(), add=Mock(), upsert=Mock())
        panel.rtree = SimpleNamespace(order=[], vals={}, clear=Mock(), add=Mock(), upsert=Mock())
        from shopmap.publish_gui import ResShim
        panel.rtree = ResShim()
        panel.res_hint = SimpleNamespace(configure=Mock())
        panel.log_state = SimpleNamespace(configure=Mock())
        panel.log = SimpleNamespace(insert=Mock(), line=Mock())
        panel.btn_run = SimpleNamespace(state=Mock())
        panel.btn_stop_monitor = SimpleNamespace(state=Mock())
        panel.btn_reload6 = SimpleNamespace(state=Mock())
        panel.btn_reload7 = SimpleNamespace(state=Mock())
        panel._reload_btns = [panel.btn_reload6, panel.btn_reload7]
        panel._set_pct = lambda pct: setattr(panel, "_pct", int(pct))
        return panel

    def test_mixed_multiround_loop_zero_duplicate_publish_and_clears_writeback_store(self):
        # 将 r_net1/r_net2/r_net3 置于末尾：第 1 轮里前 5 条先分别命中成功/补写/待核对/硬拒审/退出码 5，
        # 随后 r_net1 + r_net2 连续 2 次网络异常触发本轮熔断，r_net3 暂缓留队；第 2 轮全部闭环！
        rids = ["r_ok", "r_wb", "r_recheck", "r_reject", "r_exit5", "r_net1", "r_net2", "r_net3"]
        panel = self._make_panel(rids)
        exec_calls: list[tuple[str, list[str]]] = []
        write_cells_calls: list[tuple[str, dict]] = []
        recheck_calls: list[str] = []

        wb_cells = {
            ex.PLATFORMS["tmall"]["workid"]: "W_WB_001",
            ex.PLATFORMS["tmall"]["status"]: "已发布",
            ex.PLATFORMS["tmall"]["fail"]: "",
        }
        server_rows = {
            rid: {"recordId": rid, "cells": dict(row["cells"])}
            for rid, row in panel.by_rid.items()
        }
        call_count_by_rid: dict[str, int] = {}

        def fake_execute_row(row, *, platforms, **_kw):
            rid = row["recordId"]
            exec_calls.append((rid, list(platforms)))
            c = call_count_by_rid.get(rid, 0) + 1
            call_count_by_rid[rid] = c
            if rid == "r_ok":
                return {"tmall": {"ok": True, "work_id": "W_OK"}}
            if rid == "r_net1":
                if c == 1:
                    return {"tmall": {
                        "ok": False, "error": "连接超时1",
                        "pause_account": True, "pause_kind": "network", "pause_reason": "连接超时1",
                    }}
                return {"tmall": {"ok": True, "work_id": "W_NET1"}}
            if rid == "r_net2":
                if c == 1:
                    return {"tmall": {
                        "ok": False, "error": "连接超时2",
                        "pause_account": True, "pause_kind": "network", "pause_reason": "连接超时2",
                    }}
                return {"tmall": {"ok": True, "work_id": "W_NET2"}}
            if rid == "r_net3":
                # 第 1 轮应因 r_net1+r_net2 连续 2 次熔断而暂缓，第 2 轮才首次执行并成功
                return {"tmall": {"ok": True, "work_id": "W_NET3"}}
            if rid == "r_wb":
                return {"tmall": {
                    "ok": True,
                    "work_id": "W_WB_001",
                    "display_status": "已发布·待补录",
                    "error": "钉钉写回断网",
                    "writeback_cells": dict(wb_cells),
                }}
            if rid == "r_recheck":
                return {"tmall": {
                    "ok": False,
                    "display_status": "待核对",
                    "error": "已提交待核对",
                    "submit_attempted": True,
                }}
            if rid == "r_reject":
                return {"tmall": {
                    "ok": False,
                    "error": "视频硬拒审：内容违规",
                    "pause_account": False,
                }}
            if rid == "r_exit5":
                return {"tmall": {
                    "ok": False,
                    "error": "安全软件拦截，退出码 5",
                    "pause_account": True,
                    "pause_kind": "network",
                }}
            raise AssertionError(rid)

        def fake_read_records(ids, *_a, **_k):
            return [
                {"recordId": rid, "cells": dict(server_rows[rid]["cells"])}
                for rid in ids
                if rid in server_rows
            ]

        def fake_write_cells(rid: str, cells: dict, *, allow_write: bool, allow_replay: bool = True):
            self.assertTrue(allow_write)
            self.assertFalse(allow_replay)
            write_cells_calls.append((rid, dict(cells)))
            server_rows[rid]["cells"].update(cells)
            return {
                "dry": False,
                "recordId": rid,
                "verified": True,
                "skipped": [],
                "row": {"recordId": rid, "cells": dict(server_rows[rid]["cells"])},
            }

        def fake_recheck_row(row: dict, _rows: list[dict]):
            recheck_calls.append(row["recordId"])
            row["cells"][ex.PLATFORMS["tmall"]["workid"]] = "W_RECHECK_OK"
            server_rows[row["recordId"]]["cells"][ex.PLATFORMS["tmall"]["workid"]] = "W_RECHECK_OK"
            return "已确认 W_RECHECK_OK"

        picked = [(rid, ["tmall"]) for rid in rids]
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=fake_execute_row), \
             patch.object(dws_client, "read_records", side_effect=fake_read_records), \
             patch.object(rowstore, "write_cells", side_effect=fake_write_cells), \
             patch.object(recheck, "recheck_row", side_effect=fake_recheck_row):
            summary = panel._run_rows_monitored(picked, False, True, io.StringIO())

        # 精确校验防重：r_ok / r_wb / r_recheck / r_reject / r_exit5 全程各仅执行 1 次（第 2 轮零重发）
        self.assertEqual(call_count_by_rid["r_ok"], 1)
        self.assertEqual(call_count_by_rid["r_wb"], 1)
        self.assertEqual(call_count_by_rid["r_recheck"], 1)
        self.assertEqual(call_count_by_rid["r_reject"], 1)
        self.assertEqual(call_count_by_rid["r_exit5"], 1)
        # r_net1/r_net2 执行 2 次（第 1 轮断网 + 第 2 轮成功）；r_net3 第 1 轮熔断暂缓，第 2 轮接力仅执行 1 次！
        self.assertEqual(call_count_by_rid["r_net1"], 2)
        self.assertEqual(call_count_by_rid["r_net2"], 2)
        self.assertEqual(call_count_by_rid["r_net3"], 1)
        # 补写仅调用 rowstore.write_cells，绝不重发，且落盘队列最终清空
        self.assertEqual(len(write_cells_calls), 1)
        self.assertEqual(write_cells_calls[0][0], "r_wb")
        self.assertEqual(panel._writeback_store.count(), 0)
        # 只读反查仅调 1 次即命中核销
        self.assertEqual(recheck_calls, ["r_recheck"])
        # 终态与汇总准确（6 成功 + 2 终态失败 = 8，含失败时不宣称全部成功）
        self.assertEqual(summary["phase"], "failed")
        self.assertEqual(summary["rounds"], 2)
        self.assertEqual(summary["done"], 6)
        self.assertEqual(summary["blocked"], 2)
        self.assertEqual(summary["retryable"], 0)
        self.assertIn("成功 6", summary["summary"])
        self.assertIn("失败或驳回 2", summary["summary"])
        self.assertFalse(panel.monitor_hub.is_busy())

        # 消费 _poll 验证同 (rid, key) 原地更新无重复行且有阻断时不调 mark_done(7)
        panel.q.put(("done", summary))
        panel._poll()
        self.assertEqual(len(panel.rtree.order), 8)
        statuses = {panel.rtree.vals[iid][0]: panel.rtree.vals[iid][2] for iid in panel.rtree.order}
        for ok_rid in ("r_ok", "r_net1", "r_net2", "r_net3", "r_wb", "r_recheck"):
            self.assertEqual(statuses[f"KH_{ok_rid}"], "成功")
        self.assertEqual(statuses["KH_r_reject"], "失败")
        self.assertEqual(statuses["KH_r_exit5"], "失败")
        panel.app.mark_done.assert_not_called()

    def test_readonly_recheck_caps_at_3_rounds_without_republish_or_infinite_loop(self):
        panel = self._make_panel(["r_pend"])
        exec_n = {"n": 0}
        recheck_n = {"n": 0}

        def fake_exec(*_a, **_k):
            exec_n["n"] += 1
            return {"tmall": {"ok": False, "display_status": "待核对", "error": "暂未找到", "submit_attempted": True}}

        def fake_recheck(_row, _rows):
            recheck_n["n"] += 1
            return "待复查：暂无匹配"

        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=fake_exec), \
             patch.object(recheck, "recheck_row", side_effect=fake_recheck):
            summary = panel._run_rows_monitored([("r_pend", ["tmall"])], False, True, io.StringIO())

        self.assertEqual(exec_n["n"], 1)       # 绝不重发视频
        self.assertEqual(recheck_n["n"], 3)    # 严格封顶 3 轮只读反查
        self.assertEqual(summary["phase"], "done")
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(summary["retryable"], 0)

    def test_login_failure_pauses_only_expired_account_and_other_platform_completes(self):
        rids = ["r1", "r2", "r3"]
        panel = self._make_panel(rids)
        calls: list[tuple[str, list[str]]] = []

        def fake_exec(row, *, platforms, **_kw):
            rid = row["recordId"]
            calls.append((rid, list(platforms)))
            outs = {}
            for p in platforms:
                if p == "tmall":
                    outs[p] = {
                        "ok": False, "error": "光合 cookie 已失效",
                        "pause_account": True, "pause_kind": "login",
                        "pause_reason": "光合登录态已过期",
                    }
                else:
                    outs[p] = {"ok": True, "work_id": f"DY_{rid}"}
            return outs

        picked = [(rid, ["tmall", "douyin"]) for rid in rids]
        with patch.object(ex, "account_for", side_effect=lambda _r, k: "光合主号" if k == "tmall" else "抖音号"), \
             patch.object(ex, "execute_row", side_effect=fake_exec):
            summary = panel._run_rows_monitored(picked, False, True, io.StringIO())

        # r1 触发光合登录失效后，r2/r3 不再调 tmall，但 douyin 全部发完！
        self.assertEqual(calls, [("r1", ["tmall", "douyin"]), ("r2", ["douyin"]), ("r3", ["douyin"])])
        self.assertEqual(summary["rounds"], 1)  # 绝不死循环
        self.assertEqual(summary["phase"], "paused_login")
        self.assertEqual(summary["done"], 3)
        self.assertEqual(summary["blocked"], 3)
        self.assertIn(("tmall", "光合主号"), summary["paused_login_accounts"])
        self.assertFalse(panel.monitor_hub.is_busy())

    def test_stop_monitor_fast_without_setting_global_workers_stop_and_restores_reload_lock(self):
        workers = Workers()
        panel = self._make_panel(["r1"], workers=workers)
        panel._retry_backoff_delays = (30.0, 60.0)
        waiting_entered = threading.Event()

        def on_snap(snap: MonitorSnapshot):
            if snap.phase == "waiting":
                waiting_entered.set()

        panel.monitor_hub.subscribe(on_snap)

        def fake_exec(*_a, **_k):
            return {"tmall": {
                "ok": False, "error": "网络断开",
                "pause_account": True, "pause_kind": "network", "pause_reason": "网络断开",
            }}

        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=fake_exec):
            panel._go([("r1", ["tmall"])], False, True)
            # 运行期间：刷新主表按钮必须被禁用，停止监控按钮启用
            panel.btn_reload6.state.assert_called_with(["disabled"])
            panel.btn_reload7.state.assert_called_with(["disabled"])
            panel.btn_stop_monitor.state.assert_called_with(["!disabled"])
            self.assertTrue(panel.running)

            self.assertTrue(waiting_entered.wait(3.0), "未进入 waiting 状态")
            t0 = time.monotonic()
            panel._stop_monitor()
            for th in tuple(workers._threads):
                th.join(3.0)
            elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 0.5)
        self.assertFalse(workers.stop.is_set(), "停止监控绝不可置位全局 workers.stop")
        self.assertFalse(panel.monitor_hub.is_busy())

        # 消费队列验证按钮/刷新锁恢复并调用 notify_publish_finished
        panel._poll()
        self.assertFalse(panel.running)
        panel.btn_reload6.state.assert_called_with(["!disabled"])
        panel.btn_reload7.state.assert_called_with(["!disabled"])
        panel.btn_stop_monitor.state.assert_called_with(["disabled"])
        panel.btn_run.state.assert_called_with(["!disabled"])
        panel.app.notify_publish_finished.assert_called_once()


class WriteEntriesWiringTests(_SilentTestCase):
    """验收 ImportStep._write_plan / _worker、ReviewStep.save、MapStep._worker 接入 *_with_retry 与 MonitorStopped 复位。"""

    def test_import_write_plan_uses_retry_apis_and_resets_on_monitor_stopped(self):
        hub = MonitorHub()
        jobs = Workers()
        sched_step = SimpleNamespace(
            _busy=True,
            writing=True,
            _plan=[],
            _pv_payload=({"base_date": "2026-12-30", "days": ["2026-12-30"]}, {}),
            summary=SimpleNamespace(configure=Mock()),
            _after_write=Mock(),
        )

        def set_busy(label, *, writing=False):
            sched_step._busy = bool(label)
            sched_step.writing = writing

        sched_step._set_busy = set_busy
        app = SimpleNamespace(
            workers=jobs,
            monitor_hub=hub,
            sched_step=sched_step,
            status=Mock(),
            status_done=Mock(),
            toast=Mock(),
            after=Mock(),
        )
        step = importer_gui.ImportStep.__new__(importer_gui.ImportStep)
        step.app = app
        step.monitor_hub = hub
        step.q = queue.Queue()
        step.log = SimpleNamespace(insert=Mock())
        step.img_var = SimpleNamespace(get=lambda: True)
        step.ai_var = SimpleNamespace(get=lambda: True)
        step._retry_backoff_delays = (0.01,)
        step._create_cooldown_sec = 0.01

        snaps: list[MonitorSnapshot] = []
        hub.subscribe(snaps.append)

        fake_item = SimpleNamespace(abs_path="E:/v1.mp4", kuanhao="KF01")
        plan = [{"recordId": "pending:E:/v1.mp4", "款号": "KF01", "视频": "E:/v1.mp4", "day": "2026-12-30", "text": "2026-12-30 10:00"}]

        def fake_import(items, **kw):
            self.assertIn("cancel_event", kw)
            if kw.get("on_status"):
                kw["on_status"](MonitorSnapshot(task_id="inner", kind="import", title="素材导入", phase="reconciling", round_no=2, active=True))
            return {"created": 1, "updates": [], "rid_by_path": {"E:/v1.mp4": "rec_real"}, "new_ids": ["rec_real"], "new_aligned": ["rec_real"], "plan": items}

        def fake_attach(rid, pic, **kw):
            self.assertIn("cancel_event", kw)
            return True

        def fake_ai(rids, **kw):
            self.assertIn("cancel_event", kw)
            return True

        def fake_write_plan(p, kw_use, ai_use, **kw):
            self.assertIn("cancel_event", kw)
            return {"written": len(p), "verified": True, "rounds": 2}

        with patch.object(importer_gui.mi, "import_items_with_retry", side_effect=fake_import) as m_imp, \
             patch.object(importer_gui.mi, "shim_status", return_value=(True, "ok")), \
             patch.object(importer_gui.mi, "catalog_pics", return_value={}), \
             patch.object(importer_gui.mi, "resolve_pic", return_value=(self.tmp / "p.jpg", "本地缓存")), \
             patch.object(importer_gui.mi, "attach_pic_with_retry", side_effect=fake_attach) as m_pic, \
             patch.object(importer_gui.mi, "run_ai_with_retry", side_effect=fake_ai) as m_ai, \
             patch.object(pb, "write_reviewed_plan_with_retry", side_effect=fake_write_plan) as m_wp, \
             patch.object(importer_gui.platpref, "save"), \
             patch.object(importer_gui.batchlog, "save"):
            step._write_plan(plan, {"pending:E:/v1.mp4": {"tmall": True}}, [], ai_pairs=[], scanned_items=[fake_item])
            for th in tuple(jobs._threads):
                th.join(3)
            step._poll()

        m_imp.assert_called_once()
        m_pic.assert_called_once()
        m_ai.assert_called_once()
        m_wp.assert_called_once()
        self.assertFalse(hub.is_busy())
        self.assertFalse(sched_step.writing)
        self.assertFalse(sched_step._busy)
        self.assertTrue(any(s.phase == "reconciling" for s in snaps))

        # 再测 MonitorStopped 优雅收尾且 writing / _busy 复位、不弹错误框
        sched_step._set_busy("写入中…", writing=True)
        plan2 = [{"recordId": "rec_2", "款号": "KF02", "day": "2026-12-30", "text": "2026-12-30 11:00"}]
        with patch.object(pb, "write_reviewed_plan_with_retry", side_effect=MonitorStopped()), \
             patch.object(ui_mode, "warn") as m_warn, \
             patch.object(ui_mode, "error") as m_err:
            step._write_plan(plan2, {"rec_2": {"tmall": True}}, [], ai_pairs=[], scanned_items=[])
            for th in tuple(jobs._threads):
                th.join(3)
            step._poll()
        self.assertFalse(hub.is_busy())
        self.assertFalse(sched_step.writing)
        self.assertFalse(sched_step._busy)
        m_warn.assert_not_called()
        m_err.assert_not_called()

    def test_import_worker_uses_retry_api_and_resets_running_on_monitor_stopped(self):
        hub = MonitorHub()
        jobs = Workers()
        app = SimpleNamespace(
            workers=jobs,
            monitor_hub=hub,
            status=Mock(),
            status_done=Mock(),
            after=Mock(),
        )
        step = importer_gui.ImportStep.__new__(importer_gui.ImportStep)
        step.app = app
        step.monitor_hub = hub
        step.q = queue.Queue()
        step.running = True
        step.log = SimpleNamespace(insert=Mock())
        step.btn_next = SimpleNamespace(state=Mock())
        step._retry_backoff_delays = (0.01,)
        step._create_cooldown_sec = 0.01

        fake_item = SimpleNamespace(abs_path="E:/v2.mp4", kuanhao="KF02")
        with patch.object(importer_gui.mi, "import_items_with_retry", side_effect=MonitorStopped()) as m_imp, \
             patch.object(ui_mode, "error") as m_err:
            step._worker([fake_item], False, False)
            step._poll()

        m_imp.assert_called_once()
        self.assertFalse(step.running)
        self.assertFalse(hub.is_busy())
        step.btn_next.state.assert_called_with(["!disabled"])
        m_err.assert_not_called()

    def test_review_save_uses_save_with_retry_and_resets_saving_on_monitor_stopped(self):
        hub = MonitorHub()
        jobs = Workers()
        ui_callbacks: list = []
        app = SimpleNamespace(
            workers=jobs,
            monitor_hub=hub,
            status=Mock(),
            status_done=Mock(),
            toast=Mock(),
            _ui=ui_callbacks.append,
        )
        step = review_gui.ReviewStep.__new__(review_gui.ReviewStep)
        step.app = app
        step.monitor_hub = hub
        step.saving = False
        step._rows = [{"recordId": "r1", "标题": "旧标题", "正文": "旧正文"}]
        step.btn_save = SimpleNamespace(_enabled=True, state=Mock(), set_text=Mock(), set_command=Mock())
        step.count_chip = SimpleNamespace(set=Mock())
        step._changed = lambda: [{"recordId": "r1", "标题": "新标题", "正文": "新正文", "_kw": "KF1"}]

        with patch.object(content_review, "save_with_retry", side_effect=MonitorStopped()) as m_save, \
             patch.object(ui_mode, "error") as m_err:
            step.save()
            for th in tuple(jobs._threads):
                th.join(3)
            for fn in list(ui_callbacks):
                fn()

        m_save.assert_called_once()
        self.assertFalse(step.saving)
        self.assertFalse(hub.is_busy())
        step.btn_save.state.assert_called_with(["!disabled"])
        m_err.assert_not_called()

    def test_map_worker_uses_update_with_retry_and_resets_running_on_monitor_stopped(self):
        hub = MonitorHub()
        jobs = Workers()
        app = SimpleNamespace(
            workers=jobs,
            monitor_hub=hub,
            status=Mock(),
            status_done=Mock(),
            after=Mock(),
        )
        step = gui.MapStep.__new__(gui.MapStep)
        step.app = app
        step.monitor_hub = hub
        step.q = queue.Queue()
        step.running = True
        step.card = SimpleNamespace(winfo_exists=lambda: True)
        step.log = SimpleNamespace(insert=Mock())
        step.btn_run = SimpleNamespace(state=Mock(), set_text=Mock())

        with patch.object(updater, "update_with_retry", side_effect=MonitorStopped()) as m_upd:
            step._worker(self.tmp / "tb.xlsx", False)
            step._poll()

        m_upd.assert_called_once()
        self.assertFalse(step.running)
        self.assertFalse(hub.is_busy())
        step.btn_run.state.assert_called_with(["!disabled"])


class EnvRecheckAndGatesTests(_SilentTestCase):
    """验收 EnvStep.recheck 清旧日志、UpdateNotice.install 监控门禁与 launcher 复查互斥。"""

    def test_env_step_recheck_clears_old_log_immediately(self):
        root = _make_hidden_root()
        self.addCleanup(_safe_destroy, root)
        from shopmap import theme as T

        log_box = T.LogBox(root, h=80)
        log_box.insert("end", "✘ 光合登录态 失败\n=== 自检结束 · 1 项未通过 ===\n")
        self.assertIn("自检结束", log_box.get("1.0", "end"))

        env = EnvStep.__new__(EnvStep)
        env._busy = False
        env.log = log_box
        env.btn_next = SimpleNamespace(set_text=Mock(), state=Mock())
        env.app = SimpleNamespace(
            status=Mock(),
            status_done=Mock(),
            workers=SimpleNamespace(start=Mock(return_value=object())),  # 不真正起线程，只验收启动瞬间清日志
        )

        env.recheck()
        content = log_box.get("1.0", "end")
        self.assertNotIn("自检结束", content)
        self.assertIn("正在重新自检环境…", content)

    def test_update_notice_install_blocks_before_freeze_when_monitor_busy(self):
        from shopmap import software_update

        freeze_mock = Mock(return_value=True)
        app = SimpleNamespace(
            is_monitor_busy=lambda: True,
            workers=SimpleNamespace(
                stop=threading.Event(),
                active=lambda: (),
                freeze_admission=freeze_mock,
                unfreeze_admission=Mock(),
            ),
            _foot_busy=False,
            env_step=SimpleNamespace(_busy=False),
            tab_map=SimpleNamespace(running=False),
            tab_import=SimpleNamespace(running=False),
            sched_step=SimpleNamespace(_busy=False),
            review_step=SimpleNamespace(saving=False, _loading=False, _changed=lambda: []),
            tab_publish=SimpleNamespace(running=False, _loading=False),
            grab_current=lambda: None,
            close_controller=Mock(),
            destroy=Mock(),
        )
        notice = UpdateNotice.__new__(UpdateNotice)
        notice.app = app
        notice.package = self.tmp / "pkg.exe"
        notice.release = object()
        notice.render = Mock()
        notice.visible = False
        notice.state = "ready"
        notice.error = ""
        notice._ready_note = ""

        with patch.object(software_update, "launch_update") as m_launch:
            notice.install()

        freeze_mock.assert_not_called()
        m_launch.assert_not_called()
        app.destroy.assert_not_called()
        self.assertTrue(notice.visible)
        self.assertIn("自动监控重试任务正在运行", notice._ready_note)
        self.assertIn("停止监控", notice._ready_note)

    def test_launcher_recheck_busy_check_respects_monitor_busy(self):
        idle_app = SimpleNamespace(
            workers=SimpleNamespace(active=lambda: ()),
            is_monitor_busy=lambda: False,
        )
        busy_app = SimpleNamespace(
            workers=SimpleNamespace(active=lambda: ()),
            is_monitor_busy=lambda: True,
        )
        self.assertFalse(launcher._is_app_busy_for_recheck(idle_app))
        self.assertTrue(launcher._is_app_busy_for_recheck(busy_app))


class Wave2RedTeamGateTests(_SilentTestCase):
    """Wave 2 红队与 oracle 门禁测试：P0-01/06、PROBE-J、P1-02/04/06/07/08/09/10。"""

    def _make_publish_panel(self, rids: list[str], *, hub: MonitorHub | None = None, workers: Workers | None = None):
        from shopmap.publish_gui import ResShim
        by_rid = {
            rid: {
                "recordId": rid,
                "cells": {
                    MAIN_FIELD["款号"]: f"KH_{rid}",
                    MAIN_FIELD["标题"]: f"标题_{rid}",
                    MAIN_FIELD["视频路径"]: f"E:/videos/{rid}.mp4",
                    MAIN_FIELD["定时发布"]: "2026-12-30 12:00",
                },
            }
            for rid in rids
        }
        app = SimpleNamespace(
            workers=workers or Workers(),
            monitor_hub=hub or MonitorHub(),
            status=Mock(),
            status_done=Mock(),
            mark_done=Mock(),
            notify_publish_finished=Mock(),
            after=Mock(),
        )
        panel = PublishPanel.__new__(PublishPanel)
        panel.app = app
        panel.monitor_hub = app.monitor_hub
        panel._monitor_handle = None
        panel._retry_backoff_delays = (0.01, 0.02)
        panel._writeback_store = PendingWritebackStore(self.tmp / f"wb_{len(rids)}_{time.time_ns()}.json")
        panel.by_rid = by_rid
        panel.q = queue.Queue()
        panel.running = False
        panel._loading = False
        panel._pct = 0
        panel.res_table = SimpleNamespace(clear=Mock(), add=Mock(), upsert=Mock())
        panel.rtree = ResShim()
        panel.res_hint = SimpleNamespace(configure=Mock())
        panel.log_state = SimpleNamespace(configure=Mock())
        panel.log = SimpleNamespace(insert=Mock(), line=Mock())
        panel.btn_run = SimpleNamespace(state=Mock())
        panel.btn_stop_monitor = SimpleNamespace(state=Mock())
        panel.btn_reload6 = SimpleNamespace(state=Mock())
        panel.btn_reload7 = SimpleNamespace(state=Mock())
        panel._reload_btns = [panel.btn_reload6, panel.btn_reload7]
        panel._set_pct = lambda pct: setattr(panel, "_pct", int(pct))
        return panel

    def test_p0_01_06_writeback_failures_conflicts_corrupt_never_republish_or_delete_queue(self):
        pf = ex.PLATFORMS["tmall"]
        wb_cells = {pf["workid"]: "W_LOCAL", pf["status"]: "已发布", pf["fail"]: ""}

        # 1) 网络超时：绝不上传、队列保留（第 2 轮前由用户停止）
        panel1 = self._make_publish_panel(["r_net"])
        panel1._writeback_store.record("r_net", "tmall", "W_LOCAL", wb_cells, title="t")
        panel1._retry_backoff_delays = (5.0,)
        handle1 = panel1.monitor_hub.acquire_exclusive("publish", "发布执行", backoff_delays=(5.0,))
        assert handle1 is not None
        panel1._monitor_handle = handle1

        def stop_on_wait(snap: MonitorSnapshot):
            if snap.phase == "waiting":
                handle1.request_stop()

        panel1.monitor_hub.subscribe(stop_on_wait)
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row") as m_exec, \
             patch.object(dws_client, "read_records", return_value=[{"recordId": "r_net", "cells": {}}]), \
             patch.object(rowstore, "write_cells", side_effect=dws_client.DwsNetworkError("timeout")):
            panel1._run_rows_monitored([("r_net", ["tmall"])], False, True, io.StringIO(), handle=handle1)
        m_exec.assert_not_called()
        self.assertEqual(panel1._writeback_store.count(), 1)

        # 2) 记录已被删除：绝不上传、队列保留
        panel2 = self._make_publish_panel(["r_del"])
        panel2._writeback_store.record("r_del", "tmall", "W_LOCAL", wb_cells, title="t")
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row") as m_exec2, \
             patch.object(dws_client, "read_records", return_value=[]):
            s2 = panel2._run_rows_monitored([("r_del", ["tmall"])], False, True, io.StringIO())
        m_exec2.assert_not_called()
        self.assertEqual(panel2._writeback_store.count(), 1)
        self.assertEqual(s2["blocked"], 1)

        # 3) 关键字段被 skipped：绝不上传、队列保留
        panel3 = self._make_publish_panel(["r_skip"])
        panel3._writeback_store.record("r_skip", "tmall", "W_LOCAL", wb_cells, title="t")
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row") as m_exec3, \
             patch.object(dws_client, "read_records", return_value=[{"recordId": "r_skip", "cells": {}}]), \
             patch.object(rowstore, "write_cells", return_value={"verified": True, "skipped": [pf["workid"]]}):
            s3 = panel3._run_rows_monitored([("r_skip", ["tmall"])], False, True, io.StringIO())
        m_exec3.assert_not_called()
        self.assertEqual(panel3._writeback_store.count(), 1)
        self.assertEqual(s3["blocked"], 1)

        # 4) 作品 ID 冲突：绝不覆盖、绝不上传、结果表标明冲突、队列保留
        panel4 = self._make_publish_panel(["r_conf"])
        panel4._writeback_store.record("r_conf", "tmall", "W_LOCAL", wb_cells, title="t")
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row") as m_exec4, \
             patch.object(dws_client, "read_records", return_value=[{"recordId": "r_conf", "cells": {pf["workid"]: "W_OTHER"}}]), \
             patch.object(rowstore, "write_cells") as m_wc4:
            s4 = panel4._run_rows_monitored([("r_conf", ["tmall"])], False, True, io.StringIO())
        m_exec4.assert_not_called()
        m_wc4.assert_not_called()
        self.assertEqual(panel4._writeback_store.count(), 1)
        self.assertEqual(s4["conflicts"], 1)
        panel4._poll()
        self.assertEqual(panel4.rtree.vals[panel4.rtree.order[0]][2], "作品ID冲突·未覆盖·需人工核对")

        # 5) pending_writeback.json 损坏：立即抛 WritebackStoreError 阻断发布，上传器 0 次调用
        panel5 = self._make_publish_panel(["r_bad"])
        panel5._writeback_store.path.write_text("{corrupt-json", encoding="utf-8")
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row") as m_exec5:
            with self.assertRaises(WritebackStoreError):
                panel5._run_rows_monitored([("r_bad", ["tmall"])], False, True, io.StringIO())
        m_exec5.assert_not_called()
        self.assertFalse(panel5.monitor_hub.is_busy())

    def test_probe_j_double_network_outage_cleans_prewrite_verified_before_retry(self):
        pf = ex.PLATFORMS["tmall"]
        panel = self._make_publish_panel(["r_j"])
        cleanup_cells = {pf["status"]: "失败", pf["fail"]: "断网未提交"}
        expected_mark = f"{ex._SUBMIT_MARK}2026-12-30 12:00 [0123456789abcdef] #run_probe_j"
        server_row = {"recordId": "r_j", "cells": dict(panel.by_rid["r_j"]["cells"])}
        server_row["cells"][pf["status"]] = "发布中"
        server_row["cells"][pf["fail"]] = expected_mark

        events: list[str] = []
        exec_calls = {"n": 0}
        cleaned_once = {"done": False}

        def fake_exec(_row, **_kw):
            exec_calls["n"] += 1
            events.append(f"exec_{exec_calls['n']}")
            if exec_calls["n"] == 1:
                return {"tmall": {
                    "ok": False,
                    "work_id": "",
                    "error": "提交前断网且写回失败又断网",
                    "pause_account": True,
                    "pause_kind": "network",
                    "pause_reason": "连接超时",
                    "display_status": "预写待清理·网络失败",
                    "submit_attempted": False,
                    "cleanup_cells": dict(cleanup_cells),
                    "cleanup_expected_mark": expected_mark,
                }}
            return {"tmall": {"ok": True, "work_id": "W_PROBE_J"}}

        def fake_write_cells(rid: str, cells: dict, *, allow_write: bool, allow_replay: bool = True):
            self.assertTrue(allow_write)
            self.assertFalse(allow_replay)
            self.assertEqual(rid, "r_j")
            self.assertEqual(cells, cleanup_cells)
            events.append("cleanup")
            cleaned_once["done"] = True
            server_row["cells"].update(cells)
            return {"dry": False, "recordId": rid, "verified": True, "skipped": [], "row": dict(server_row)}

        def fake_read_records(ids, *_a, **_k):
            if not cleaned_once["done"]:
                events.append("read_before_cleanup")
            elif "read_after_cleanup" not in events:
                events.append("read_after_cleanup")
            else:
                events.append("reread")
            return [{"recordId": "r_j", "cells": dict(server_row["cells"])}] if "r_j" in ids else []

        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=fake_exec), \
             patch.object(rowstore, "write_cells", side_effect=fake_write_cells), \
             patch.object(dws_client, "read_records", side_effect=fake_read_records):
            summary = panel._run_rows_monitored([("r_j", ["tmall"])], False, True, io.StringIO())

        self.assertEqual(
            events,
            ["exec_1", "read_before_cleanup", "cleanup", "read_after_cleanup", "reread", "exec_2"],
        )
        self.assertEqual(summary["phase"], "done")
        self.assertEqual(summary["done"], 1)
        self.assertEqual(summary["blocked"], 0)

    def test_p1_02_exclusive_lock_blocks_all_write_entries_and_stale_banner_click_never_stops_new_task(self):
        hub = MonitorHub()
        active_pub = hub.acquire_exclusive("publish", "发布执行")
        self.assertIsNotNone(active_pub)

        # 1) MapStep._start 被原子拦截
        xlsx = self.tmp / "tb.xlsx"
        xlsx.write_bytes(b"fake")
        map_step = gui.MapStep.__new__(gui.MapStep)
        map_step.monitor_hub = hub
        map_step.running = False
        map_step.taobao_var = SimpleNamespace(get=lambda: str(xlsx))
        map_step.dry_var = SimpleNamespace(get=lambda: False)
        map_step.app = SimpleNamespace(workers=SimpleNamespace(start=Mock()))
        with patch.object(ui_mode, "warn") as m_w1:
            map_step._start()
        map_step.app.workers.start.assert_not_called()
        self.assertFalse(map_step.running)
        m_w1.assert_called_once()

        # 2) ImportStep._start 被原子拦截
        imp_step = importer_gui.ImportStep.__new__(importer_gui.ImportStep)
        imp_step.monitor_hub = hub
        imp_step.running = False
        imp_step.items = [SimpleNamespace(_iid="i1")]
        imp_step.checked = {"i1": True}
        imp_step.q = queue.Queue()
        imp_step.app = SimpleNamespace(workers=SimpleNamespace(start=Mock()))
        with patch.object(ui_mode, "warn") as m_w2:
            imp_step._start()
        imp_step.app.workers.start.assert_not_called()
        self.assertFalse(imp_step.running)
        m_w2.assert_called_once()

        # 3) ImportStep._write_plan 被原子拦截并复位 sched_step 忙碌态
        sched_step = SimpleNamespace(_busy=True, writing=True, _pv_payload=({"days": ["d1"]}, {}))
        imp_step.app = SimpleNamespace(workers=SimpleNamespace(start=Mock()), sched_step=sched_step)
        imp_step.img_var = SimpleNamespace(get=lambda: False)
        imp_step.ai_var = SimpleNamespace(get=lambda: False)
        with patch.object(ui_mode, "warn") as m_w3:
            imp_step._write_plan([{"recordId": "r1"}], {}, [], ai_pairs=[], scanned_items=[])
        imp_step.app.workers.start.assert_not_called()
        self.assertFalse(sched_step._busy)
        self.assertFalse(sched_step.writing)
        m_w3.assert_called_once()

        # 4) ReviewStep.save 被原子拦截
        rev_step = review_gui.ReviewStep.__new__(review_gui.ReviewStep)
        rev_step.monitor_hub = hub
        rev_step.saving = False
        rev_step.btn_save = SimpleNamespace(_enabled=True, state=Mock())
        rev_step._changed = lambda: [{"recordId": "r1", "标题": "新", "正文": "正", "_kw": "K1"}]
        rev_step.app = SimpleNamespace(workers=SimpleNamespace(start=Mock()))
        with patch.object(ui_mode, "warn") as m_w4:
            rev_step.save()
        rev_step.app.workers.start.assert_not_called()
        self.assertFalse(rev_step.saving)
        m_w4.assert_called_once()

        # 5) 模拟旧任务刚结束、新任务已启动，点击绑定旧 task_id 的 Banner 停止/立即重试绝不误伤新任务
        root = _make_hidden_root()
        self.addCleanup(_safe_destroy, root)
        banner = MonitorBanner(root, hub)
        assert active_pub is not None
        hub.update(MonitorSnapshot(
            task_id=active_pub.task_id, kind="publish", title="旧发布",
            phase="waiting", round_no=1, countdown_sec=10, active=True,
            can_retry_now=True, can_stop=True,
        ))
        _pump(root, 4)
        self.assertEqual(banner._bound_task_id, active_pub.task_id)

        # 旧任务结束，立刻启动新任务；趁 Banner 尚未泵刷新仍绑定旧 task_id 时分别测试点停止与点立即重试
        old_tid = active_pub.task_id
        hub.finish(old_tid, MonitorSnapshot(
            task_id=old_tid, kind="publish", title="旧发布", phase="done", active=False,
        ))
        new_handle = hub.acquire_exclusive("review_save", "新保存任务")
        assert new_handle is not None
        banner._on_stop()
        self.assertFalse(new_handle.cancel_event.is_set(), "旧 Banner 点停止绝不可误停新任务")
        # 刷新后 Banner 已切换绑定至新任务；再还原为旧绑定 ID 独立测试 _on_retry_now
        self.assertEqual(banner._bound_task_id, new_handle.task_id)
        banner._bound_task_id = old_tid
        banner._on_retry_now()
        self.assertFalse(new_handle.retry_now_event.is_set(), "旧 Banner 点立即重试绝不可误唤醒新任务")
        hub.finish(new_handle.task_id)

    def test_p1_04_subtask_failure_keeps_parent_handle_alive_and_stoppable(self):
        hub = MonitorHub()
        jobs = Workers()
        sched_step = SimpleNamespace(
            _busy=True,
            writing=True,
            _plan=[],
            _pv_payload=({"base_date": "2026-12-30", "days": ["2026-12-30"]}, {}),
            summary=SimpleNamespace(configure=Mock()),
            _after_write=Mock(),
        )
        sched_step._set_busy = lambda label, *, writing=False: (
            setattr(sched_step, "_busy", bool(label)),
            setattr(sched_step, "writing", writing),
        )
        app = SimpleNamespace(
            workers=jobs, monitor_hub=hub, sched_step=sched_step,
            status=Mock(), status_done=Mock(), toast=Mock(), after=Mock(),
        )
        step = importer_gui.ImportStep.__new__(importer_gui.ImportStep)
        step.app = app
        step.monitor_hub = hub
        step.q = queue.Queue()
        step.log = SimpleNamespace(insert=Mock())
        step.img_var = SimpleNamespace(get=lambda: True)
        step.ai_var = SimpleNamespace(get=lambda: False)
        step._retry_backoff_delays = (0.01,)

        pic2_waiting = threading.Event()
        parent_alive_after_pic1 = {"ok": False, "tid": ""}

        def fake_attach(rid, _p, *, cancel_event=None, on_status=None, **_kw):
            if rid == "rec_1":
                if on_status:
                    on_status(MonitorSnapshot(
                        task_id="sub-pic-1", kind="import", title="上传主图 rec_1",
                        phase="failed", reason="图片格式无效", active=False,
                    ))
                return False
            # rec_2 时核查父句柄仍活着且可停止
            cur = hub.current_snapshot()
            parent_alive_after_pic1["ok"] = bool(cur and cur.active and hub.get_handle(cur.task_id) is not None)
            parent_alive_after_pic1["tid"] = cur.task_id if cur else ""
            pic2_waiting.set()
            assert cancel_event is not None
            if cancel_event.wait(3.0):
                raise MonitorStopped()
            return True

        plan = [
            {"recordId": "rec_1", "款号": "K1", "待补主图": True, "day": "2026-12-30", "text": "2026-12-30 10:00"},
            {"recordId": "rec_2", "款号": "K2", "待补主图": True, "day": "2026-12-30", "text": "2026-12-30 11:00"},
        ]
        with patch.object(importer_gui.mi, "shim_status", return_value=(True, "ok")), \
             patch.object(importer_gui.mi, "catalog_pics", return_value={}), \
             patch.object(importer_gui.mi, "resolve_pic", return_value=(self.tmp / "a.jpg", "本地缓存")), \
             patch.object(importer_gui.mi, "attach_pic_with_retry", side_effect=fake_attach), \
             patch.object(pb, "write_reviewed_plan_with_retry") as m_wp:
            step._write_plan(plan, {"rec_1": {"tmall": True}, "rec_2": {"tmall": True}}, [], ai_pairs=[], scanned_items=[])
            self.assertTrue(pic2_waiting.wait(3.0))
            self.assertTrue(parent_alive_after_pic1["ok"], "第 1 条主图失败绝不可注销父句柄")
            self.assertTrue(hub.request_stop(parent_alive_after_pic1["tid"]))
            for th in tuple(jobs._threads):
                th.join(3.0)
            step._poll()

        m_wp.assert_not_called()
        self.assertFalse(hub.is_busy())
        self.assertFalse(sched_step.writing)

    def test_p1_06_reread_before_round2_blocks_already_published_or_changed_row(self):
        pf = ex.PLATFORMS["tmall"]
        panel = self._make_publish_panel(["r_other", "r_changed"])
        exec_round_calls: list[str] = []

        def fake_exec(row, **_kw):
            exec_round_calls.append(row["recordId"])
            return {"tmall": {
                "ok": False, "error": "第1轮提交前断网",
                "pause_account": True, "pause_kind": "network", "pause_reason": "断网",
            }}

        def fake_read_records(ids, *_a, **_k):
            out = []
            for rid in ids:
                cells = dict(panel.by_rid[rid]["cells"])
                if rid == "r_other":
                    cells[pf["workid"]] = "W_PUBLISHED_ELSEWHERE"
                elif rid == "r_changed":
                    cells[MAIN_FIELD["视频路径"]] = "E:/videos/DIFFERENT.mp4"
                out.append({"recordId": rid, "cells": cells})
            return out

        # 给每个行不同账号避免第 1 轮 2 次熔断跳过 r_changed，确保两条第 1 轮都试发且都进入第 2 轮重读校验
        with patch.object(ex, "account_for", side_effect=lambda r, _p: f"acc_{r['recordId']}"), \
             patch.object(ex, "execute_row", side_effect=fake_exec), \
             patch.object(dws_client, "read_records", side_effect=fake_read_records):
            summary = panel._run_rows_monitored(
                [("r_other", ["tmall"]), ("r_changed", ["tmall"])], False, True, io.StringIO(),
            )

        # 第 1 轮各调 1 次；第 2 轮重读后两条全部被拦下，第 2 轮上传器调用严格 == 0！
        self.assertEqual(exec_round_calls, ["r_other", "r_changed"])
        self.assertEqual(summary["rounds"], 2)
        self.assertEqual(summary["done"], 1)     # r_other 确认他端已发布
        self.assertEqual(summary["blocked"], 1)  # r_changed 字段漂移交人工

    def test_p1_07_audit_rejected_and_blocked_batch_never_marked_success_or_done7(self):
        pf = ex.PLATFORMS["tmall"]
        panel = self._make_publish_panel(["r_aud1", "r_aud2"])

        def fake_exec(row, **_kw):
            rid = row["recordId"]
            if rid == "r_aud1":
                return {"tmall": {
                    "ok": False,
                    "work_id": "W_AUD1",
                    "audit_rejected": True,
                    "display_status": "审核未通过",
                    "error": "作品id=W_AUD1；公域审核不通过",
                }}
            return {"tmall": {
                "ok": False,
                "display_status": "待核对",
                "error": "已提交待核对",
                "submit_attempted": True,
            }}

        def fake_recheck(row, _rows):
            row["cells"][pf["workid"]] = "W_AUD2"
            row["cells"][pf["status"]] = "公域审核不通过"
            row["cells"][pf["fail"]] = "光合作品已确认；公域审核不通过。不要重发。"
            return "已确认 W_AUD2 光合作品已确认；公域审核不通过。不要重发。"

        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=fake_exec), \
             patch.object(recheck, "recheck_row", side_effect=fake_recheck):
            summary = panel._run_rows_monitored(
                [("r_aud1", ["tmall"]), ("r_aud2", ["tmall"])], False, True, io.StringIO(),
            )

        self.assertEqual(summary["done"], 0)
        self.assertEqual(summary["audit_rejected"], 2)
        self.assertEqual(summary["blocked"], 2)
        self.assertEqual(summary["phase"], "failed")
        self.assertNotIn("全部成功", summary["summary"])
        panel.q.put(("done", summary))
        panel._poll()
        statuses = {panel.rtree.vals[iid][0]: panel.rtree.vals[iid][2] for iid in panel.rtree.order}
        self.assertEqual(statuses["KH_r_aud1"], "审核未通过")
        self.assertEqual(statuses["KH_r_aud2"], "审核未通过")
        panel.app.mark_done.assert_not_called()

    def test_p1_09_start_failure_runlog_crash_and_workstopped_reset_all_locks(self):
        # 1) PublishPanel._go：workers.start 返回 None 与 runlog.start_batch 抛异常均释放锁并复位按钮
        panel = self._make_publish_panel(["r1"])
        panel.app.workers = SimpleNamespace(stop=threading.Event(), start=Mock(return_value=None))
        panel._go([("r1", ["tmall"])], False, True)
        self.assertFalse(panel.monitor_hub.is_busy())
        self.assertFalse(panel.running)
        panel.btn_run.state.assert_called_with(["!disabled"])
        panel.btn_reload7.state.assert_called_with(["!disabled"])

        with patch.object(runlog, "start_batch", side_effect=RuntimeError("disk full")):
            panel._go([("r1", ["tmall"])], False, True)
        self.assertFalse(panel.monitor_hub.is_busy())
        self.assertFalse(panel.running)

        # 2) PublishPanel._worker：线程内抛 WorkStopped -> hub 终态为 stopped 而非 failed
        snaps: list[MonitorSnapshot] = []
        panel.monitor_hub.subscribe(snaps.append)
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=WorkStopped()):
            with self.assertRaises(WorkStopped):
                panel._worker([("r1", ["tmall"])], False, True)
        self.assertFalse(panel.monitor_hub.is_busy())
        self.assertEqual(snaps[-1].phase, "stopped")

        # 3) MapStep._start：workers.start 返回 None 必释放锁与复位 running
        hub2 = MonitorHub()
        xlsx = self.tmp / "tb2.xlsx"
        xlsx.write_bytes(b"x")
        mstep = gui.MapStep.__new__(gui.MapStep)
        mstep.monitor_hub = hub2
        mstep.running = False
        mstep.q = queue.Queue()
        mstep.state = {}
        mstep.taobao_var = SimpleNamespace(get=lambda: str(xlsx))
        mstep.dry_var = SimpleNamespace(get=lambda: True)
        mstep.btn_run = SimpleNamespace(state=Mock(), set_text=Mock())
        mstep.app = SimpleNamespace(
            workers=SimpleNamespace(stop=threading.Event(), start=Mock(return_value=None)),
            status=Mock(), status_done=Mock(),
        )
        mstep._start()
        self.assertFalse(hub2.is_busy())
        self.assertFalse(mstep.running)

        # 4) ReviewStep.save：workers.start 返回 None 必释放锁与复位 saving
        hub3 = MonitorHub()
        rstep = review_gui.ReviewStep.__new__(review_gui.ReviewStep)
        rstep.monitor_hub = hub3
        rstep.saving = False
        rstep.btn_save = SimpleNamespace(_enabled=True, state=Mock())
        rstep.count_chip = SimpleNamespace(set=Mock())
        rstep._changed = lambda: [{"recordId": "r1", "标题": "t", "正文": "b", "_kw": "K"}]
        rstep.app = SimpleNamespace(
            workers=SimpleNamespace(stop=threading.Event(), start=Mock(return_value=None)),
            status=Mock(), status_done=Mock(),
        )
        rstep.save()
        self.assertFalse(hub3.is_busy())
        self.assertFalse(rstep.saving)
        rstep.btn_save.state.assert_called_with(["!disabled"])

    def test_p1_10_stop_monitor_mid_row_blocks_second_platform_immediately(self):
        panel = self._make_publish_panel(["r_both"])
        called_platforms: list[str] = []

        def fake_exec_platform(_row, key, **_kw):
            called_platforms.append(key)
            if key == "tmall":
                # 模拟用户在光合发布中途点击「停止监控」
                panel._stop_monitor()
                return {"ok": True, "work_id": "W_TMALL_DONE"}
            raise AssertionError("点停止监控后绝不可再启动同行抖音平台")

        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_platform", side_effect=fake_exec_platform):
            summary = panel._run_rows_monitored([("r_both", ["tmall", "douyin"])], False, True, io.StringIO())

        self.assertEqual(called_platforms, ["tmall"])
        self.assertEqual(summary["phase"], "stopped")
        self.assertFalse(panel.app.workers.stop.is_set())
        self.assertFalse(panel.monitor_hub.is_busy())

    def test_wave3b_commit_false_still_enforces_writeback_guard_and_corrupt_block(self):
        pf = ex.PLATFORMS["tmall"]
        wb_cells = {pf["workid"]: "W_NO_COMMIT", pf["status"]: "已发布", pf["fail"]: ""}

        # 1) commit=False, dry=False 存在有效 pending_writeback.json：绝不调上传器、绝不写钉钉
        panel1 = self._make_publish_panel(["r_nc"])
        panel1._writeback_store.record("r_nc", "tmall", "W_NO_COMMIT", wb_cells, title="t")
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row") as m_exec1, \
             patch.object(rowstore, "write_cells") as m_wc1:
            summary1 = panel1._run_rows_monitored([("r_nc", ["tmall"])], False, False, io.StringIO())
        m_exec1.assert_not_called()
        m_wc1.assert_not_called()
        self.assertEqual(summary1["done"], 0)
        self.assertEqual(summary1["blocked"], 1)
        self.assertEqual(panel1._writeback_store.count(), 1)

        # 2) commit=False, dry=False 且 pending_writeback.json 损坏：立即抛 WritebackStoreError 阻断上传
        panel2 = self._make_publish_panel(["r_nc_bad"])
        panel2._writeback_store.path.write_text("{corrupt-json-commit-false", encoding="utf-8")
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row") as m_exec2:
            with self.assertRaises(WritebackStoreError):
                panel2._run_rows_monitored([("r_nc_bad", ["tmall"])], False, False, io.StringIO())
        m_exec2.assert_not_called()
        self.assertFalse(panel2.monitor_hub.is_busy())

    def test_wave3b_probe_j_ownership_mismatch_and_skipped_column_block_upload(self):
        pf = ex.PLATFORMS["tmall"]
        cleanup_cells = {pf["status"]: "失败", pf["fail"]: "断网未提交"}
        old_mark = f"{ex._SUBMIT_MARK}2026-12-30 12:00 [0123456789abcdef] #run_OLD"
        other_mark = f"{ex._SUBMIT_MARK}2026-12-30 12:05 [0123456789abcdef] #run_OTHER"

        # 1) 服务端被其他任务写入新 _SUBMIT_MARK → write_cells 调用 0 次、第 2 轮上传器调用 0 次
        panel1 = self._make_publish_panel(["r_other_mark"])
        exec_n1 = {"n": 0}

        def fake_exec1(_row, **_kw):
            exec_n1["n"] += 1
            return {"tmall": {
                "ok": False, "work_id": "", "error": "断网",
                "pause_account": True, "pause_kind": "network", "pause_reason": "超时",
                "display_status": "预写待清理·网络失败", "submit_attempted": False,
                "cleanup_cells": dict(cleanup_cells), "cleanup_expected_mark": old_mark,
            }}

        server_cells1 = dict(panel1.by_rid["r_other_mark"]["cells"])
        server_cells1[pf["status"]] = "发布中"
        server_cells1[pf["fail"]] = other_mark
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=fake_exec1), \
             patch.object(dws_client, "read_records", return_value=[{"recordId": "r_other_mark", "cells": server_cells1}]), \
             patch.object(rowstore, "write_cells") as m_wc1:
            s1 = panel1._run_rows_monitored([("r_other_mark", ["tmall"])], False, True, io.StringIO())
        m_wc1.assert_not_called()
        self.assertEqual(exec_n1["n"], 1)  # 仅第 1 轮调用，第 2 轮 0 次上传
        self.assertEqual(s1["blocked"], 1)
        panel1._poll()
        self.assertIn("保护标记或状态已变", panel1.rtree.vals[panel1.rtree.order[0]][3])

        # 2) 服务端已有 work_id → write_cells 调用 0 次、第 2 轮上传器调用 0 次
        panel2 = self._make_publish_panel(["r_has_wid"])
        exec_n2 = {"n": 0}

        def fake_exec2(_row, **_kw):
            exec_n2["n"] += 1
            return {"tmall": {
                "ok": False, "work_id": "", "error": "断网",
                "pause_account": True, "pause_kind": "network", "pause_reason": "超时",
                "display_status": "预写待清理·网络失败", "submit_attempted": False,
                "cleanup_cells": dict(cleanup_cells), "cleanup_expected_mark": old_mark,
            }}

        server_cells2 = dict(panel2.by_rid["r_has_wid"]["cells"])
        server_cells2[pf["workid"]] = "W_OTHER_DONE"
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=fake_exec2), \
             patch.object(dws_client, "read_records", return_value=[{"recordId": "r_has_wid", "cells": server_cells2}]), \
             patch.object(rowstore, "write_cells") as m_wc2:
            s2 = panel2._run_rows_monitored([("r_has_wid", ["tmall"])], False, True, io.StringIO())
        m_wc2.assert_not_called()
        self.assertEqual(exec_n2["n"], 1)
        self.assertEqual(s2["done"], 1)

        # 3) 归属匹配但 write_cells 返回 skipped=[status_col] → 绝不放行第 2 轮上传
        panel3 = self._make_publish_panel(["r_skip_col"])
        exec_n3 = {"n": 0}

        def fake_exec3(_row, **_kw):
            exec_n3["n"] += 1
            return {"tmall": {
                "ok": False, "work_id": "", "error": "断网",
                "pause_account": True, "pause_kind": "network", "pause_reason": "超时",
                "display_status": "预写待清理·网络失败", "submit_attempted": False,
                "cleanup_cells": dict(cleanup_cells), "cleanup_expected_mark": old_mark,
            }}

        server_cells3 = dict(panel3.by_rid["r_skip_col"]["cells"])
        server_cells3[pf["status"]] = "发布中"
        server_cells3[pf["fail"]] = old_mark
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=fake_exec3), \
             patch.object(dws_client, "read_records", return_value=[{"recordId": "r_skip_col", "cells": server_cells3}]), \
             patch.object(rowstore, "write_cells", return_value={"verified": True, "skipped": [pf["status"]]}) as m_wc3:
            s3 = panel3._run_rows_monitored([("r_skip_col", ["tmall"])], False, True, io.StringIO())
        m_wc3.assert_called_once()
        self.assertEqual(exec_n3["n"], 1)  # 清理跳列，绝不放行第 2 轮上传
        self.assertEqual(s3["blocked"], 1)

    def test_wave3b_audit_rejected_on_writeback_done_and_other_client_workid(self):
        pf = ex.PLATFORMS["tmall"]

        # 1) 审核未通过记录写回断网进补写队列，下轮补写成功 -> UI 标「审核未通过」、计入阻断、不调 mark_done(7)
        panel1 = self._make_publish_panel(["r_wb_rej"])
        rej_cells = {
            pf["workid"]: "W_WB_REJ",
            pf["status"]: "公域审核不通过",
            pf["fail"]: "光合作品已确认；公域审核不通过。不要重发。",
        }
        panel1._writeback_store.record("r_wb_rej", "tmall", "W_WB_REJ", rej_cells, title="t")
        srv1 = {"recordId": "r_wb_rej", "cells": dict(panel1.by_rid["r_wb_rej"]["cells"])}

        def fake_wc1(rid, cells, *, allow_write, allow_replay=True):
            self.assertFalse(allow_replay)
            srv1["cells"].update(cells)
            return {"dry": False, "recordId": rid, "verified": True, "skipped": [], "row": dict(srv1)}

        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row") as m_exec1, \
             patch.object(dws_client, "read_records", side_effect=lambda ids, *a, **k: [dict(srv1, cells=dict(srv1["cells"]))]), \
             patch.object(rowstore, "write_cells", side_effect=fake_wc1):
            s1 = panel1._run_rows_monitored([("r_wb_rej", ["tmall"])], False, True, io.StringIO())
        m_exec1.assert_not_called()
        self.assertEqual(s1["done"], 0)
        self.assertEqual(s1["audit_rejected"], 1)
        self.assertEqual(s1["blocked"], 1)
        self.assertEqual(s1["phase"], "failed")
        panel1.q.put(("done", s1))
        panel1._poll()
        self.assertEqual(panel1.rtree.vals[panel1.rtree.order[0]][2], "审核未通过")
        panel1.app.mark_done.assert_not_called()

        # 2) 第 2 轮重读发现他端已有 work_id 且状态为「审核未通过」-> UI 标「审核未通过」、计入阻断、不调 mark_done(7)
        panel2 = self._make_publish_panel(["r_other_rej"])
        exec_n2 = {"n": 0}

        def fake_exec2(_row, **_kw):
            exec_n2["n"] += 1
            return {"tmall": {
                "ok": False, "error": "第1轮提交前断网",
                "pause_account": True, "pause_kind": "network", "pause_reason": "断网",
            }}

        fresh_rej_cells = dict(panel2.by_rid["r_other_rej"]["cells"])
        fresh_rej_cells[pf["workid"]] = "W_OTHER_REJ"
        fresh_rej_cells[pf["status"]] = "审核未通过"
        fresh_rej_cells[pf["fail"]] = "内容违规被驳回"
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=fake_exec2), \
             patch.object(dws_client, "read_records", return_value=[{"recordId": "r_other_rej", "cells": fresh_rej_cells}]):
            s2 = panel2._run_rows_monitored([("r_other_rej", ["tmall"])], False, True, io.StringIO())
        self.assertEqual(exec_n2["n"], 1)
        self.assertEqual(s2["done"], 0)
        self.assertEqual(s2["audit_rejected"], 1)
        self.assertEqual(s2["blocked"], 1)
        self.assertEqual(s2["phase"], "failed")
        panel2.q.put(("done", s2))
        panel2._poll()
        self.assertEqual(panel2.rtree.vals[panel2.rtree.order[0]][2], "审核未通过")
        panel2.app.mark_done.assert_not_called()

    def test_wave3b_init_exception_after_acquire_never_leaks_handle(self):
        hub = MonitorHub()
        panel = self._make_publish_panel(["r_boom"], hub=hub)

        with patch.object(PublishPanel, "_task_identity", side_effect=RuntimeError("init boom")):
            with self.assertRaisesRegex(RuntimeError, "init boom"):
                panel._run_rows_monitored([("r_boom", ["tmall"])], False, True, io.StringIO())

        self.assertFalse(hub.is_busy(), "拿锁后初始化抛异常绝不可泄漏独占句柄")
        self.assertIsNone(panel._monitor_handle)
        next_handle = hub.acquire_exclusive("map_update", "后续任务可立即拿锁")
        self.assertIsNotNone(next_handle)
        assert next_handle is not None
        hub.finish(next_handle.task_id)

    def test_wave4b_case2_probe_j_upgraded_pending_note_containing_mark_blocks_cleanup(self):
        """Case #2：服务端行已升级为 需人工处理 + 光合提交结果待核对：<expected_mark>（仍含子串），绝不误过清理。"""
        pf = ex.PLATFORMS["tmall"]
        panel = self._make_publish_panel(["r_upg"])
        expected_mark = f"{ex._SUBMIT_MARK}2026-12-30 12:00 [0123456789abcdef] #run_UPG"
        cleanup_cells = {pf["status"]: "失败", pf["fail"]: "断网未提交"}
        exec_n = {"n": 0}

        def fake_exec(_row, **_kw):
            exec_n["n"] += 1
            return {"tmall": {
                "ok": False, "work_id": "", "error": "提交前断网",
                "pause_account": True, "pause_kind": "network", "pause_reason": "超时",
                "display_status": "预写待清理·网络失败", "submit_attempted": False,
                "cleanup_cells": dict(cleanup_cells), "cleanup_expected_mark": expected_mark,
            }}

        upgraded_cells = dict(panel.by_rid["r_upg"]["cells"])
        upgraded_cells[pf["status"]] = "需人工处理"
        upgraded_cells[pf["fail"]] = f"光合提交结果待核对：{expected_mark}"

        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=fake_exec), \
             patch.object(dws_client, "read_records", return_value=[{"recordId": "r_upg", "cells": upgraded_cells}]), \
             patch.object(rowstore, "write_cells") as m_wc:
            summary = panel._run_rows_monitored([("r_upg", ["tmall"])], False, True, io.StringIO())

        m_wc.assert_not_called()
        self.assertEqual(exec_n["n"], 1)  # 第 2 轮上传器调用严格 == 0
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(summary["done"], 0)

    def test_wave4b_case3_protected_writes_pass_allow_replay_false_and_timeout_then_other_mark_blocks(self):
        """Case #3：PROBE-J 清理与补写均传 allow_replay=False；首次清理超时后服务端出现他人标记，下轮阻断且不上传。"""
        pf = ex.PLATFORMS["tmall"]
        panel = self._make_publish_panel(["r_c3_clean", "r_c3_wb"])
        expected_mark = f"{ex._SUBMIT_MARK}2026-12-30 12:00 [0123456789abcdef] #run_C3"
        other_mark = f"{ex._SUBMIT_MARK}2026-12-30 12:03 [0123456789abcdef] #run_OTHER"
        cleanup_cells = {pf["status"]: "失败", pf["fail"]: "断网未提交"}
        wb_cells = {pf["workid"]: "W_C3", pf["status"]: "已发布", pf["fail"]: ""}
        panel._writeback_store.record("r_c3_wb", "tmall", "W_C3", wb_cells, title="t")

        server_clean = dict(panel.by_rid["r_c3_clean"]["cells"])
        server_clean[pf["status"]] = "发布中"
        server_clean[pf["fail"]] = expected_mark
        server_wb = dict(panel.by_rid["r_c3_wb"]["cells"])

        replay_flags: list[tuple[str, bool]] = []
        exec_calls: list[str] = []
        clean_write_n = {"n": 0}

        def fake_exec(row, **_kw):
            exec_calls.append(row["recordId"])
            return {"tmall": {
                "ok": False, "work_id": "", "error": "断网",
                "pause_account": True, "pause_kind": "network", "pause_reason": "超时",
                "display_status": "预写待清理·网络失败", "submit_attempted": False,
                "cleanup_cells": dict(cleanup_cells), "cleanup_expected_mark": expected_mark,
            }}

        def fake_write_cells(rid: str, cells: dict, *, allow_write: bool, allow_replay: bool = True):
            self.assertTrue(allow_write)
            replay_flags.append((rid, allow_replay))
            if rid == "r_c3_wb":
                server_wb.update(cells)
                return {"dry": False, "recordId": rid, "verified": True, "skipped": [], "row": {"recordId": rid, "cells": dict(server_wb)}}
            # r_c3_clean：首次清理写超时，且超时期间服务端被他人写入新标记（底层 allow_replay=False 不盲重放）
            clean_write_n["n"] += 1
            server_clean[pf["fail"]] = other_mark
            raise dws_client.DwsNetworkError("cleanup write timeout")

        def fake_read_records(ids, *_a, **_k):
            out = []
            for rid in ids:
                if rid == "r_c3_clean":
                    out.append({"recordId": rid, "cells": dict(server_clean)})
                elif rid == "r_c3_wb":
                    out.append({"recordId": rid, "cells": dict(server_wb)})
            return out

        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=fake_exec), \
             patch.object(dws_client, "read_records", side_effect=fake_read_records), \
             patch.object(rowstore, "write_cells", side_effect=fake_write_cells):
            summary = panel._run_rows_monitored(
                [("r_c3_clean", ["tmall"]), ("r_c3_wb", ["tmall"])], False, True, io.StringIO(),
            )

        # 两处受保护写入均严格传递 allow_replay=False
        self.assertIn(("r_c3_wb", False), replay_flags)
        self.assertIn(("r_c3_clean", False), replay_flags)
        # 清理仅尝试 1 次（下轮重读发现他人标记直接阻断，不再写、不再上传）
        self.assertEqual(clean_write_n["n"], 1)
        self.assertEqual(exec_calls, ["r_c3_clean"])
        self.assertEqual(summary["done"], 1)     # r_c3_wb 补写成功
        self.assertEqual(summary["blocked"], 1)  # r_c3_clean 阻断交人工

    def test_wave4b_case7_server_audit_rejected_same_workid_not_overwritten_and_ui_marks_rejected(self):
        """Case #7：本地补写队列为旧「成功」+ W7，服务端同 W7 已变为「审核未通过」-> 0 次 write_cells、UI 标「审核未通过」、不调 mark_done(7)。"""
        pf = ex.PLATFORMS["tmall"]
        panel = self._make_publish_panel(["r_c7"])
        old_success_cells = {pf["workid"]: "W7", pf["status"]: "成功", pf["fail"]: ""}
        panel._writeback_store.record("r_c7", "tmall", "W7", old_success_cells, title="t7")

        server_rejected_cells = dict(panel.by_rid["r_c7"]["cells"])
        server_rejected_cells[pf["workid"]] = "W7"
        server_rejected_cells[pf["status"]] = "审核未通过"
        server_rejected_cells[pf["fail"]] = "公域审核不通过：视频含违规内容"

        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row") as m_exec, \
             patch.object(dws_client, "read_records", return_value=[{"recordId": "r_c7", "cells": server_rejected_cells}]), \
             patch.object(rowstore, "write_cells") as m_wc:
            summary = panel._run_rows_monitored([("r_c7", ["tmall"])], False, True, io.StringIO())

        m_exec.assert_not_called()
        m_wc.assert_not_called()
        self.assertEqual(panel._writeback_store.count(), 0)
        self.assertEqual(summary["done"], 0)
        self.assertEqual(summary["audit_rejected"], 1)
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(summary["phase"], "failed")
        panel.q.put(("done", summary))
        panel._poll()
        self.assertEqual(panel.rtree.vals[panel.rtree.order[0]][2], "审核未通过")
        panel.app.mark_done.assert_not_called()

    def test_wave5b_external_wb_audit_rejected_does_not_pollute_progress_and_blocks_mark_done7(self):
        """P1-2：选中 Row A 成功，同时待补写队列含未选中历史 Row B（服务端已审核未通过）-> 进度保持 1/1、标红驳回、摘要提醒且绝不调 mark_done(7)。"""
        pf = ex.PLATFORMS["tmall"]
        panel = self._make_publish_panel(["r_sel_a"])
        old_success_b = {pf["workid"]: "W_EXT_B", pf["status"]: "成功", pf["fail"]: ""}
        panel._writeback_store.record("r_ext_b", "tmall", "W_EXT_B", old_success_b, title="KH_HIST_B")

        server_b_rejected = {
            "recordId": "r_ext_b",
            "cells": {
                MAIN_FIELD["款号"]: "KH_HIST_B",
                pf["workid"]: "W_EXT_B",
                pf["status"]: "审核未通过",
                pf["fail"]: "公域审核不通过：历史作品驳回",
            },
        }
        snaps: list[MonitorSnapshot] = []
        panel.monitor_hub.subscribe(snaps.append)

        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", return_value={"tmall": {"ok": True, "work_id": "W_SEL_A"}}) as m_exec, \
             patch.object(dws_client, "read_records", side_effect=lambda ids, *a, **k: [dict(server_b_rejected)] if "r_ext_b" in ids else []), \
             patch.object(rowstore, "write_cells") as m_wc:
            summary = panel._run_rows_monitored([("r_sel_a", ["tmall"])], False, True, io.StringIO())

        m_exec.assert_called_once()
        m_wc.assert_not_called()  # 不覆盖服务端已驳回的历史行
        self.assertEqual(panel._writeback_store.count(), 0)
        # 选中任务进度 1/1 绝不被未选中历史条目污染
        final_snap = snaps[-1]
        self.assertEqual(final_snap.done_count, 1)
        self.assertEqual(final_snap.total_count, 1)
        self.assertEqual(final_snap.phase, "failed")
        self.assertEqual(summary["done"], 1)
        self.assertEqual(summary["blocked"], 0)
        self.assertEqual(summary["external_wb_audit_rejected"], 1)
        self.assertTrue(summary["has_blocking"])
        self.assertEqual(summary["phase"], "failed")
        self.assertIn("另含历史补写审核未通过 1 条", summary["summary"])

        panel.q.put(("done", summary))
        panel._poll()
        by_kh = {panel.rtree.vals[iid][0]: panel.rtree.vals[iid][2] for iid in panel.rtree.order}
        self.assertEqual(by_kh["KH_r_sel_a"], "成功")
        self.assertEqual(by_kh["KH_HIST_B"], "审核未通过")
        panel.app.mark_done.assert_not_called()


if __name__ == "__main__":
    unittest.main()
