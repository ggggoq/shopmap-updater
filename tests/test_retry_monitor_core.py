# -*- coding: utf-8 -*-
"""Phase 1A + Phase 1.5 Wave 1 静默单测：
全面覆盖监控引擎、P0-02~06、P1-01/02/03/04/05/07/08/10、PROBE-J 与全写表差集重试。
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import openpyxl

from shopmap import activity, ailabel, content_review, diag, dws_client as dws
from shopmap import material_importer as mi
from shopmap import retry_monitor as rm
from shopmap import updater
from shopmap.lifecycle import Workers
from shopmap.publish import batch, doudian_hangche as ddh, executor as ex, login as pub_login
from shopmap.publish import mpau_runner
from shopmap.settings import MAIN_FIELD, MAP_FIELD


class RetryMonitorEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))

    def test_backoff_escalates_caps_and_resets_on_progress(self):
        h = rm.MonitorHandle(kind="publish", title="测试发布")
        self.assertEqual(rm.BACKOFF_DELAYS, (15, 30, 60, 120))
        self.assertEqual(h.next_backoff_delay(), 15.0)
        self.assertEqual(h.next_backoff_delay(), 30.0)
        self.assertEqual(h.next_backoff_delay(), 60.0)
        self.assertEqual(h.next_backoff_delay(), 120.0)
        self.assertEqual(h.next_backoff_delay(), 120.0)
        h.record_progress()
        self.assertEqual(h.backoff_index, 0)
        self.assertEqual(h.next_backoff_delay(), 15.0)
        self.assertEqual(h.next_backoff_delay(made_progress=True), 15.0)

    def test_wait_interruptible_wakes_within_250ms_on_cancel_global_stop_and_retry_now(self):
        workers = Workers()
        h1 = rm.MonitorHandle(kind="publish", title="t1")

        def _stop_soon():
            time.sleep(0.03)
            h1.request_stop()

        t = threading.Thread(target=_stop_soon)
        t.start()
        t0 = time.monotonic()
        res = h1.wait_interruptible(30.0, global_stop=workers.stop, tick_interval=0.2)
        dt = time.monotonic() - t0
        t.join()
        self.assertEqual(res, "stopped")
        self.assertLess(dt, 0.25)
        self.assertFalse(workers.stop.is_set())

        h2 = rm.MonitorHandle(kind="import", title="t2")
        gstop = threading.Event()

        def _gstop_soon():
            time.sleep(0.03)
            gstop.set()

        t2 = threading.Thread(target=_gstop_soon)
        t2.start()
        t0 = time.monotonic()
        res2 = h2.wait_interruptible(30.0, global_stop=gstop, tick_interval=0.2)
        dt2 = time.monotonic() - t0
        t2.join()
        self.assertEqual(res2, "stopped")
        self.assertLess(dt2, 0.25)

        h3 = rm.MonitorHandle(kind="write_plan", title="t3")
        ticks: list[int] = []

        def _retry_soon():
            time.sleep(0.04)
            h3.request_retry_now()

        t3 = threading.Thread(target=_retry_soon)
        t3.start()
        t0 = time.monotonic()
        res3 = h3.wait_interruptible(15.0, tick_cb=ticks.append, tick_interval=0.2)
        dt3 = time.monotonic() - t0
        t3.join()
        self.assertEqual(res3, "retry_now")
        self.assertLess(dt3, 0.25)
        self.assertTrue(len(ticks) >= 1 and ticks[0] >= 14)

    def test_monitor_hub_exclusive_targeted_controls_history_cap_and_subtask_forwarder(self):
        # P1-02 + P1-04 + P2-3
        hub = rm.MonitorHub(max_history=3)
        h1 = hub.acquire_exclusive("publish", "批量发布", total_count=5)
        self.assertIsNotNone(h1)
        assert h1 is not None
        # 互斥预占：存在活跃任务时必须返回 None
        self.assertIsNone(hub.acquire_exclusive("import", "并发导入"))

        # 定向控制绝不退化为操作其他活跃任务
        self.assertFalse(hub.request_stop("nonexistent-id"))
        self.assertFalse(hub.request_retry_now("nonexistent-id"))
        self.assertFalse(hub.request_stop(""))
        self.assertFalse(h1.cancel_event.is_set())
        self.assertFalse(h1.retry_now_event.is_set())

        # 子任务转发：子任务 done / failed 绝不提前终结父任务
        fwd = rm.make_subtask_status_forwarder(hub, h1, title_prefix="批量发布")
        fwd(rm.MonitorSnapshot(task_id="sub-1", kind="import", title="子建行", phase="waiting", countdown_sec=12))
        cur = hub.current_snapshot()
        self.assertIsNotNone(cur)
        assert cur is not None
        self.assertEqual(cur.task_id, h1.task_id)
        self.assertEqual(cur.phase, "waiting")
        self.assertTrue(cur.active)

        fwd(rm.MonitorSnapshot(task_id="sub-1", kind="import", title="子建行", phase="done", active=False))
        self.assertTrue(hub.is_busy())
        self.assertTrue(hub.current_snapshot().active)

        fwd(rm.MonitorSnapshot(task_id="sub-2", kind="import", title="子主图", phase="failed", reason="单条失败", active=False))
        self.assertTrue(hub.is_busy())
        self.assertEqual(hub.current_snapshot().phase, "running")
        self.assertIn("单条失败", hub.current_snapshot().reason)

        hub.finish(h1.task_id)
        self.assertFalse(hub.is_busy())
        # 已结束的任务 ID 定向停止返回 False，绝不影响后续新任务
        h2 = hub.acquire_exclusive("import", "任务2")
        assert h2 is not None
        self.assertFalse(hub.request_stop(h1.task_id))
        self.assertFalse(h2.cancel_event.is_set())
        hub.finish(h2.task_id)

        # 终态历史上限自动淘汰
        for i in range(6):
            hx = hub.acquire_exclusive("import", f"历史{i}")
            assert hx is not None
            hub.finish(hx.task_id)
        self.assertLessEqual(len(hub._snapshots), 3)

    def test_pending_writeback_store_p0_06_and_p1_08_hardening(self):
        store_path = self.tmp / "pending_writeback.json"
        store = rm.PendingWritebackStore(store_path)
        pf_t = ex.PLATFORMS["tmall"]
        pf_d = ex.PLATFORMS["douyin"]

        e1 = store.record("r_ok", "tmall", "W_OK", {pf_t["status"]: "成功", pf_t["workid"]: "W_OK"}, title="A")
        store.record("r_conflict", "tmall", "W_MINE", {pf_t["status"]: "成功", pf_t["workid"]: "W_MINE"}, title="B")
        store.record("r_unverified", "tmall", "W_UV", {pf_t["status"]: "成功", pf_t["workid"]: "W_UV"}, title="C")
        store.record("r_skipped", "tmall", "W_SK", {pf_t["status"]: "成功", pf_t["workid"]: "W_SK"}, title="D")
        store.record("r_excluded", "douyin", "W_EX", {pf_d["status"]: "成功", pf_d["workid"]: "W_EX"}, title="E")
        self.assertTrue(e1["entry_version"])

        # 版本不匹配的条件删除绝不误删
        self.assertFalse(store.remove("r_ok", "tmall", expected_version="wrong-ver"))
        self.assertEqual(store.count(), 5)

        written_rids: list[str] = []
        conflicts_seen: list[tuple[str, str]] = []
        server_db = {
            "r_ok": {"recordId": "r_ok", "cells": {}},
            "r_conflict": {"recordId": "r_conflict", "cells": {pf_t["workid"]: "W_OTHER_999"}},
            "r_unverified": {"recordId": "r_unverified", "cells": {}},
            "r_skipped": {"recordId": "r_skipped", "cells": {}},
            "r_excluded": {"recordId": "r_excluded", "cells": {}},
        }

        def _fake_read(rid):
            return dict(server_db[rid], cells=dict(server_db[rid]["cells"]))

        def _fake_write(rid, cells):
            written_rids.append(rid)
            if rid == "r_ok":
                server_db[rid]["cells"].update(cells)
                return {"dry": False, "recordId": rid, "verified": True, "skipped": []}
            if rid == "r_unverified":
                return {"ok": True}  # 缺少 verified=True，严禁删队！
            if rid == "r_skipped":
                return {"dry": False, "recordId": rid, "verified": True, "skipped": [pf_t["workid"]]}
            raise AssertionError(f"不应调用 write_fn：{rid}")

        res = store.flush_all(
            _fake_write,
            read_fn=_fake_read,
            exclude_keys={("r_excluded", "douyin")},
            on_item_conflict=lambda entry, actual_wid: conflicts_seen.append((entry["record_id"], actual_wid)),
        )
        self.assertEqual(res["succeeded"], 1)
        self.assertEqual(res["conflict_count"], 1)
        self.assertEqual(conflicts_seen, [("r_conflict", "W_OTHER_999")])
        self.assertEqual(res["failed"], 2)  # r_unverified + r_skipped
        self.assertEqual(res["skipped_excluded"], 1)
        self.assertEqual(res["remaining"], 4)
        self.assertNotIn("r_conflict", written_rids)
        self.assertNotIn("r_excluded", written_rids)
        # 冲突记录绝不被覆盖
        self.assertEqual(server_db["r_conflict"]["cells"][pf_t["workid"]], "W_OTHER_999")

        # 双实例多线程并发写同一路径无覆盖丢失
        conc_path = self.tmp / "conc_wb.json"
        s_a = rm.PendingWritebackStore(conc_path)
        s_b = rm.PendingWritebackStore(conc_path)
        errs: list[Exception] = []

        def _writer(st, prefix):
            try:
                for i in range(15):
                    st.record(f"{prefix}_{i}", "tmall", f"W_{prefix}_{i}", {pf_t["status"]: "成功", pf_t["workid"]: f"W_{prefix}_{i}"})
            except Exception as exc:  # noqa: BLE001
                errs.append(exc)

        ta = threading.Thread(target=_writer, args=(s_a, "A"))
        tb = threading.Thread(target=_writer, args=(s_b, "B"))
        ta.start()
        tb.start()
        ta.join()
        tb.join()
        self.assertEqual(errs, [])
        self.assertEqual(s_a.count(), 30)

        # JSON 损坏必须抛 WritebackStoreError、留存 .corrupt.* 备份且绝不清空覆写
        corrupt_path = self.tmp / "corrupt_wb.json"
        corrupt_path.write_text("{broken json...", encoding="utf-8")
        bad_store = rm.PendingWritebackStore(corrupt_path)
        with self.assertRaises(rm.WritebackStoreError):
            bad_store.list_all()
        with self.assertRaises(rm.WritebackStoreError):
            bad_store.record("r_new", "tmall", "W_NEW", {pf_t["status"]: "成功", pf_t["workid"]: "W_NEW"})
        self.assertEqual(corrupt_path.read_text(encoding="utf-8"), "{broken json...")
        self.assertTrue(any(self.tmp.glob("corrupt_wb.json.corrupt.*")))

    def test_wave3a_writeback_legacy_migration_concurrent_version_and_strict_validation(self):
        pf_t = ex.PLATFORMS["tmall"]

        # 1) 旧版无 entry_version 条目（带有限 created_at、缺 updated_at）加载后自动锁内迁移版本与 updated_at；
        #    补写期间被同 work_id 新条目替换版本 -> 不删新条目、不计 done、不触发 on_item_done
        legacy_path = self.tmp / "legacy_wb.json"
        legacy_path.write_text(
            json.dumps({
                "version": 1,
                "items": {
                    "r1::tmall": {
                        "record_id": "r1",
                        "platform": "tmall",
                        "work_id": "W100",
                        "cells": {pf_t["status"]: "成功", pf_t["workid"]: "W100"},
                        "title": "旧版条目",
                        "created_at": 1700000000.0,
                    }
                },
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        store = rm.PendingWritebackStore(legacy_path)
        loaded = store.list_all()
        self.assertEqual(len(loaded), 1)
        migrated_ver = loaded[0]["entry_version"]
        self.assertTrue(bool(migrated_ver))
        self.assertEqual(loaded[0]["updated_at"], 1700000000.0)
        # 验证已回写磁盘
        persisted = json.loads(legacy_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["items"]["r1::tmall"]["entry_version"], migrated_ver)
        self.assertEqual(persisted["items"]["r1::tmall"]["updated_at"], 1700000000.0)

        done_cb_called: list[dict] = []
        conflict_cb_called: list[tuple[str, str]] = []
        server_row = {"recordId": "r1", "cells": {}}

        def _write_with_concurrent_update(rid, cells):
            # 模拟补写执行期间，另一并发流程以同 work_id 覆写了带更新字段的新版本条目
            store.record(
                rid, "tmall", "W100",
                {pf_t["status"]: "成功", pf_t["workid"]: "W100", pf_t["fail"]: "补充链接"},
                title="新版本条目",
            )
            server_row["cells"].update(cells)
            return {"dry": False, "recordId": rid, "verified": True, "skipped": []}

        res_conc = store.flush_all(
            _write_with_concurrent_update,
            read_fn=lambda rid: dict(server_row, cells=dict(server_row["cells"])),
            on_item_done=done_cb_called.append,
            on_item_conflict=lambda e, w: conflict_cb_called.append((e["record_id"], w)),
        )
        self.assertEqual(res_conc["succeeded"], 0)
        self.assertEqual(res_conc["done_keys"], [])
        self.assertEqual(done_cb_called, [])
        self.assertEqual(res_conc["conflict_count"], 1)
        self.assertEqual(conflict_cb_called, [("r1", "W100")])
        # 新条目完好保留在队列中
        after_items = store.list_all()
        self.assertEqual(len(after_items), 1)
        self.assertNotEqual(after_items[0]["entry_version"], migrated_ver)
        self.assertEqual(after_items[0]["title"], "新版本条目")

        # 2) 写后读回 work_id 对上了但状态列不匹配 -> 绝不删除条目
        mismatch_path = self.tmp / "mismatch_wb.json"
        m_store = rm.PendingWritebackStore(mismatch_path)
        m_store.record("r2", "tmall", "W200", {pf_t["status"]: "成功", pf_t["workid"]: "W200"})
        res_mm = m_store.flush_all(
            lambda rid, cells: {"dry": False, "recordId": rid, "verified": True, "skipped": []},
            read_fn=lambda rid: {"recordId": rid, "cells": {pf_t["status"]: "待发布", pf_t["workid"]: "W200"}},
        )
        self.assertEqual(res_mm["succeeded"], 0)
        self.assertEqual(res_mm["failed"], 1)
        self.assertEqual(m_store.count(), 1)

        # 3) 不完整或自相矛盾条目 -> 抛 WritebackStoreError
        pf_d = ex.PLATFORMS["douyin"]
        bad_cases = [
            ("r3::unknown_pf", {"record_id": "r3", "platform": "unknown_pf", "work_id": "W3", "cells": {pf_t["status"]: "成功", pf_t["workid"]: "W3"}}),
            ("r3::tmall", {"record_id": "r3", "platform": "tmall", "work_id": "", "cells": {pf_t["status"]: "成功", pf_t["workid"]: "W3"}}),
            ("r3::tmall", {"record_id": "r3", "platform": "tmall", "work_id": "W3", "cells": {}}),
            ("r3::tmall", {"record_id": "r3", "platform": "tmall", "work_id": "W3", "cells": {pf_t["workid"]: "W_OTHER"}}),
            # Wave 4A 用例 4：缺 workid 列 / 外层键不符 / 含跨平台列 / 非法 created_at
            ("r3::tmall", {"record_id": "r3", "platform": "tmall", "work_id": "W3", "cells": {pf_t["status"]: "成功"}}),
            ("wrong_key::tmall", {"record_id": "r3", "platform": "tmall", "work_id": "W3", "cells": {pf_t["status"]: "成功", pf_t["workid"]: "W3"}}),
            ("r3::tmall", {"record_id": "r3", "platform": "tmall", "work_id": "W3", "cells": {pf_t["workid"]: "W3", pf_d["status"]: "成功"}}),
            ("r3::tmall", {"record_id": "r3", "platform": "tmall", "work_id": "W3", "cells": {pf_t["workid"]: "W3"}, "created_at": "not-a-number"}),
            ("r3::tmall", {"record_id": "r3", "platform": "tmall", "work_id": "W3", "cells": {pf_t["workid"]: "W3"}, "created_at": True}),
        ]
        for idx, (outer_k, bad_entry) in enumerate(bad_cases):
            with self.subTest(bad_idx=idx, outer_k=outer_k):
                bp = self.tmp / f"bad_entry_{idx}.json"
                bp.write_text(json.dumps({"version": 1, "items": {outer_k: bad_entry}}), encoding="utf-8")
                with self.assertRaises(rm.WritebackStoreError):
                    rm.PendingWritebackStore(bp).list_all()
                self.assertTrue(any(self.tmp.glob(f"bad_entry_{idx}.json.corrupt.*")))

    def test_wave5a_p1_1_strict_timestamp_validation_and_overflow_guard(self):
        pf_t = ex.PLATFORMS["tmall"]
        base_cells = {pf_t["status"]: "成功", pf_t["workid"]: "W501"}
        big_int = 10 ** 400  # 触发 float(val) OverflowError

        invalid_entries = [
            # 标准条目：created_at / updated_at 为 None 或缺失或超大整数
            ("std_created_none", {
                "record_id": "r5", "platform": "tmall", "work_id": "W501", "cells": base_cells,
                "entry_version": "v1", "created_at": None, "updated_at": 1700000000.0,
            }),
            ("std_updated_none", {
                "record_id": "r5", "platform": "tmall", "work_id": "W501", "cells": base_cells,
                "entry_version": "v1", "created_at": 1700000000.0, "updated_at": None,
            }),
            ("std_missing_updated", {
                "record_id": "r5", "platform": "tmall", "work_id": "W501", "cells": base_cells,
                "entry_version": "v1", "created_at": 1700000000.0,
            }),
            ("std_missing_created", {
                "record_id": "r5", "platform": "tmall", "work_id": "W501", "cells": base_cells,
                "entry_version": "v1", "updated_at": 1700000000.0,
            }),
            ("std_created_overflow", {
                "record_id": "r5", "platform": "tmall", "work_id": "W501", "cells": base_cells,
                "entry_version": "v1", "created_at": big_int, "updated_at": 1700000000.0,
            }),
            ("std_updated_overflow", {
                "record_id": "r5", "platform": "tmall", "work_id": "W501", "cells": base_cells,
                "entry_version": "v1", "created_at": 1700000000.0, "updated_at": big_int,
            }),
            # 旧版无 entry_version 条目：created_at 缺失/None/overflow、updated_at 显式 None 全部拒绝
            ("legacy_missing_created", {
                "record_id": "r5", "platform": "tmall", "work_id": "W501", "cells": base_cells,
                "updated_at": 1700000000.0,
            }),
            ("legacy_created_none", {
                "record_id": "r5", "platform": "tmall", "work_id": "W501", "cells": base_cells,
                "created_at": None,
            }),
            ("legacy_updated_none", {
                "record_id": "r5", "platform": "tmall", "work_id": "W501", "cells": base_cells,
                "created_at": 1700000000.0, "updated_at": None,
            }),
            ("legacy_created_overflow", {
                "record_id": "r5", "platform": "tmall", "work_id": "W501", "cells": base_cells,
                "created_at": big_int,
            }),
        ]
        for tag, entry in invalid_entries:
            with self.subTest(case=tag):
                p = self.tmp / f"ts_bad_{tag}.json"
                p.write_text(json.dumps({"version": 1, "items": {"r5::tmall": entry}}), encoding="utf-8")
                with self.assertRaises(rm.WritebackStoreError):
                    rm.PendingWritebackStore(p).list_all()
                self.assertTrue(any(self.tmp.glob(f"ts_bad_{tag}.json.corrupt.*")))

    def test_wave4a_case7_link_url_comparison_and_preserve_server_audit_rejected(self):
        pf_t = ex.PLATFORMS["tmall"]
        link_fid = pf_t["link"]

        # 1) 链接对象文字相同但真实 URL 不同 -> _row_matches_cells 返回 False，且写后不匹配绝不删队列
        want_cells = {
            pf_t["status"]: "成功",
            pf_t["workid"]: "W_LINK",
            link_fid: {"text": "查看", "link": "https://a"},
        }
        wrong_url_row = {
            "recordId": "r_link",
            "cells": {
                pf_t["status"]: "成功",
                pf_t["workid"]: "W_LINK",
                link_fid: {"text": "查看", "link": "https://b"},
            },
        }
        self.assertFalse(rm._row_matches_cells(wrong_url_row, want_cells))

        lp = self.tmp / "link_wb.json"
        lstore = rm.PendingWritebackStore(lp)
        lstore.record("r_link", "tmall", "W_LINK", want_cells)
        res_l = lstore.flush_all(
            lambda rid, c: {"dry": False, "recordId": rid, "verified": True, "skipped": []},
            read_fn=lambda _rid: wrong_url_row,
        )
        self.assertEqual(res_l["succeeded"], 0)
        self.assertEqual(res_l["failed"], 1)
        self.assertEqual(lstore.count(), 1)

        # 2) 同 work_id 服务端已是审核未通过，而队列为旧成功 -> write_fn 调用严格 == 0，不覆盖驳回，回传 _server_audit_rejected=True
        ap = self.tmp / "audit_wb.json"
        astore = rm.PendingWritebackStore(ap)
        old_ok_cells = {pf_t["status"]: "成功", pf_t["workid"]: "W_AUD", pf_t["fail"]: ""}
        astore.record("r_aud", "tmall", "W_AUD", old_ok_cells, title="审核驳回保护")
        server_rejected_row = {
            "recordId": "r_aud",
            "cells": {
                pf_t["status"]: "公域审核不通过",
                pf_t["workid"]: "W_AUD",
                pf_t["fail"]: "光合作品已确认；公域审核不通过。不要重发。",
            },
        }
        done_entries: list[dict] = []
        write_calls = [0]

        def _never_write(*_a, **_kw):
            write_calls[0] += 1
            return {"verified": True}

        res_a = astore.flush_all(
            _never_write,
            read_fn=lambda _rid: server_rejected_row,
            on_item_done=done_entries.append,
        )
        self.assertEqual(write_calls[0], 0)
        self.assertEqual(res_a["audit_rejected_count"], 1)
        self.assertEqual(astore.count(), 0)
        self.assertEqual(len(done_entries), 1)
        self.assertTrue(done_entries[0].get("_server_audit_rejected"))
        self.assertEqual(done_entries[0].get("_server_row"), server_rejected_row)


class ExitCode5AndLoginCheckTests(unittest.TestCase):
    def test_dws_exit_code_5_hard_stops_even_with_timeout_text(self):
        # P1-03：只要 returncode == 5，即使输出含 timeout/connection 也必须硬终止 0 重试
        cases = [
            subprocess.CompletedProcess([], 5, "", ""),
            subprocess.CompletedProcess([], 5, "", "Access is denied."),
            subprocess.CompletedProcess([], 5, "", "拒绝访问"),
            subprocess.CompletedProcess([], 5, "", "dial tcp: i/o timeout connection refused"),
        ]
        for proc in cases:
            with self.subTest(stderr=proc.stderr):
                with patch.object(dws, "dws_binary", return_value="mock-dws.exe"), \
                     patch.object(dws.time, "sleep"), \
                     patch.object(dws.subprocess, "run", return_value=proc) as m_run:
                    with self.assertRaises(dws.DwsError) as caught:
                        dws.run(["aitable", "record", "query", "--record-ids", "r1"], allow_write=False)
                exc = caught.exception
                self.assertNotIsInstance(exc, dws.DwsNetworkError)
                self.assertFalse(dws.is_retryable_dws_error(exc))
                self.assertIn("退出码 5", str(exc))
                self.assertIn("360", str(exc))
                self.assertEqual(m_run.call_count, 1)

    def test_is_retryable_dws_error_classification(self):
        self.assertTrue(dws.is_retryable_dws_error(dws.DwsNetworkError("等待钉钉服务响应超时")))
        self.assertFalse(dws.is_retryable_dws_error(dws.DwsError("普通业务错")))
        self.assertFalse(dws.is_retryable_dws_error(dws.DwsNetworkError("HTTP 401 unauthorized")))
        self.assertFalse(dws.is_retryable_dws_error(dws.DwsNetworkError("HTTP 403 forbidden")))
        self.assertFalse(dws.is_retryable_dws_error(dws.DwsNetworkError(dws.EXIT_CODE_5_HINT)))
        self.assertFalse(dws.is_retryable_dws_error(dws.DwsNetworkError("主表中该路径没有唯一行号")))
        self.assertFalse(dws.is_retryable_dws_error(RuntimeError("generic")))

    def test_login_exit_code_5_priority_over_timeout_text_and_network_classification(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        fake_mpau = tmp / "mpau.exe"
        fake_mpau.write_bytes(b"fake")

        with patch.object(pub_login, "mpau_prefix", return_value=[str(fake_mpau)]), \
             patch.object(pub_login, "mpau_dir", return_value=tmp):
            for text in ("", "拒绝访问", "Page.goto: Timeout net::ERR_CONNECTION_TIMED_OUT"):
                with self.subTest(text=text):
                    with patch.object(pub_login, "run_owned", return_value=subprocess.CompletedProcess([], 5, "", text)):
                        ok, msg = pub_login.runtime_status()
                        self.assertFalse(ok)
                        self.assertIn("退出码 5", msg)
                        res_l = pub_login.login("tmall", "main")
                        self.assertEqual(res_l["rc"], 5)
                        self.assertEqual(res_l.get("error_kind"), "blocked")
                        res_c = pub_login.check("tmall", "main")
                        self.assertEqual(res_c["status"], "blocked")
                        self.assertEqual(res_c["error_kind"], "blocked")

            with patch.object(
                pub_login,
                "run_owned",
                return_value=subprocess.CompletedProcess([], 1, "", "Page.goto: net::ERR_CONNECTION_TIMED_OUT"),
            ):
                res_net = pub_login.check("tmall", "main")
                self.assertFalse(res_net["ok"])
                self.assertEqual(res_net["status"], "network_error")
                self.assertEqual(res_net["error_kind"], "network")

            with patch.object(
                pub_login,
                "run_owned",
                return_value=subprocess.CompletedProcess([], 1, "", "cookie is missing or expired"),
            ):
                res_inv = pub_login.check("tmall", "main")
                self.assertFalse(res_inv["ok"])
                self.assertEqual(res_inv["status"], "invalid")
                self.assertEqual(res_inv["error_kind"], "login")


class DoudianHangcheClassificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.video = self.tmp / "demo.mp4"
        self.video.write_bytes(b"0000")
        self.cookie = self.tmp / "doudian.json"
        self.cookie.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")
        self.enterContext(patch.object(ddh, "STATE", self.cookie))
        self.enterContext(patch.object(ddh, "LOG", self.tmp / "ddh.log"))
        self.enterContext(patch.object(ddh, "SHOT_DIR", self.tmp / "shots"))
        self.enterContext(patch.object(ddh, "chromium_path", return_value="mock-chrome"))

    def _mock_playwright(self, page):
        class _Ctx:
            async def new_page(self):
                return page

            async def close(self):
                return None

        class _Browser:
            async def new_context(self, **_kw):
                return _Ctx()

            async def close(self):
                return None

        class _Chromium:
            async def launch(self, **_kw):
                return _Browser()

        class _PW:
            chromium = _Chromium()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

        return _PW

    def test_pre_submit_network_timeout_marks_submit_attempted_false_and_network(self):
        class _NetFailPage:
            url = ddh.SHORT_VIDEO_URL

            async def goto(self, *_a, **_kw):
                raise RuntimeError("Page.goto: Timeout 60000ms exceeded (net::ERR_CONNECTION_TIMED_OUT)")

            async def screenshot(self, **_kw):
                return None

        async def _noop_sleep(*_a, **_kw):
            return None

        with patch.object(ddh, "async_playwright", side_effect=self._mock_playwright(_NetFailPage())), \
             patch.object(ddh.asyncio, "sleep", new=_noop_sleep):
            res = ddh.publish_sync(video=str(self.video), title="测试标题", publish=True)
        self.assertFalse(res["ok"])
        self.assertFalse(res["submit_attempted"])
        self.assertEqual(res["error_kind"], "network")

    def test_login_redirect_marks_error_kind_login(self):
        class _LoginRedirectPage:
            url = "https://fxg.jinritemai.com/login/common"

            async def goto(self, *_a, **_kw):
                return None

            async def screenshot(self, **_kw):
                return None

        async def _noop_sleep(*_a, **_kw):
            return None

        with patch.object(ddh, "async_playwright", side_effect=self._mock_playwright(_LoginRedirectPage())), \
             patch.object(ddh.asyncio, "sleep", new=_noop_sleep):
            res = ddh.publish_sync(video=str(self.video), title="测试标题", publish=True)
        self.assertFalse(res["ok"])
        self.assertFalse(res["submit_attempted"])
        self.assertEqual(res["error_kind"], "login")

    def test_p0_02_final_publish_button_strict_single_click_and_not_found_nonzero(self):
        # P0-02：两个 frame 都有可见「发布」按钮，第一个 click 抛超时后严禁继续点第二个或 JS 兜底
        click_calls: list[str] = []
        js_eval_calls: list[str] = []

        class _Btn:
            def __init__(self, name: str):
                self.name = name

            async def element_handle(self):
                return self

            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def inner_text(self):
                return "发布"

            async def scroll_into_view_if_needed(self, **_kw):
                return None

            async def click(self, **_kw):
                click_calls.append(self.name)
                raise TimeoutError("Locator.click: Timeout 15000ms exceeded")

        class _Locator:
            def __init__(self, btns):
                self._btns = btns

            async def count(self):
                return len(self._btns)

            def nth(self, idx):
                return self._btns[idx]

        class _Frame:
            def __init__(self, btns):
                self._btns = btns

            def get_by_text(self, text, exact=False):
                self.assert_text = (text, exact)
                return _Locator(self._btns if text == "发布" and exact else [])

            async def evaluate(self, script, *_a):
                js_eval_calls.append(script)
                return True

        class _DummyInput:
            def __init__(self):
                self.first = self

            async def set_input_files(self, *_a, **_kw):
                return None

            async def scroll_into_view_if_needed(self, **_kw):
                return None

            async def fill(self, *_a, **_kw):
                return None

        class _Page:
            url = ddh.SHORT_VIDEO_URL

            def __init__(self, frames):
                self.frames = frames

            async def goto(self, *_a, **_kw):
                return None

            async def screenshot(self, **_kw):
                return None

        async def _noop_sleep(*_a, **_kw):
            return None

        async def _true(*_a, **_kw):
            return True

        async def _ok(*_a, **_kw):
            return "ok"

        async def _frames(*_a, **_kw):
            return ("fr", _DummyInput())

        # 1) 多候选（2 个可见精确「发布」按钮）-> AMBIGUOUS 阻断，click 调用严格 == 0，submit_attempted=False
        page_two = _Page([_Frame([_Btn("f1_b1")]), _Frame([_Btn("f2_b1")])])
        with patch.object(ddh, "async_playwright", side_effect=self._mock_playwright(page_two)), \
             patch.object(ddh.asyncio, "sleep", new=_noop_sleep), \
             patch.object(ddh, "click_text", new=_ok), \
             patch.object(ddh, "wait_for_text", new=_true), \
             patch.object(ddh, "pick_radio_by_text", new=_ok), \
             patch.object(ddh, "_frames_with", new=_frames), \
             patch.object(ddh, "wait_upload_done", new=_ok), \
             patch.object(ddh, "set_publish_time", new=_ok), \
             patch.object(ddh, "scroll_to_text", new=_true):
            res_amb = ddh.publish_sync(video=str(self.video), title="测试标题", publish=True)
        self.assertFalse(res_amb["ok"])
        self.assertEqual(res_amb["rc"], 7)
        self.assertFalse(res_amb["submit_attempted"])
        self.assertEqual(res_amb["error_kind"], "business")
        self.assertIn("歧义", res_amb["detail"])
        self.assertEqual(click_calls, [])
        self.assertEqual(js_eval_calls, [])

        # 2) 唯一按钮点击抛超时 -> 严格 1 次 click、0 次 JS eval、submit_attempted=True、error_kind=submit_unknown、rc=9
        page_one = _Page([_Frame([_Btn("only_btn")]), _Frame([])])
        with patch.object(ddh, "async_playwright", side_effect=self._mock_playwright(page_one)), \
             patch.object(ddh.asyncio, "sleep", new=_noop_sleep), \
             patch.object(ddh, "click_text", new=_ok), \
             patch.object(ddh, "wait_for_text", new=_true), \
             patch.object(ddh, "pick_radio_by_text", new=_ok), \
             patch.object(ddh, "_frames_with", new=_frames), \
             patch.object(ddh, "wait_upload_done", new=_ok), \
             patch.object(ddh, "set_publish_time", new=_ok), \
             patch.object(ddh, "scroll_to_text", new=_true):
            res = ddh.publish_sync(video=str(self.video), title="测试标题", publish=True)
        self.assertFalse(res["ok"])
        self.assertEqual(res["rc"], 9)
        self.assertTrue(res["submit_attempted"])
        self.assertEqual(res["error_kind"], "submit_unknown")
        self.assertEqual(click_calls, ["only_btn"])
        self.assertEqual(js_eval_calls, [])

        # 3) 未找到发布按钮 -> 必返非 0 且 submit_attempted=False
        page_empty = _Page([_Frame([])])
        with patch.object(ddh, "async_playwright", side_effect=self._mock_playwright(page_empty)), \
             patch.object(ddh.asyncio, "sleep", new=_noop_sleep), \
             patch.object(ddh, "click_text", new=_ok), \
             patch.object(ddh, "wait_for_text", new=_true), \
             patch.object(ddh, "pick_radio_by_text", new=_ok), \
             patch.object(ddh, "_frames_with", new=_frames), \
             patch.object(ddh, "wait_upload_done", new=_ok), \
             patch.object(ddh, "set_publish_time", new=_ok), \
             patch.object(ddh, "scroll_to_text", new=_true):
            res_nf = ddh.publish_sync(video=str(self.video), title="测试标题", publish=True)
        self.assertFalse(res_nf["ok"])
        self.assertEqual(res_nf["rc"], 6)
        self.assertFalse(res_nf["submit_attempted"])

    def test_wave4a_case5_full_scan_past_10_and_scan_error_zero_click(self):
        click_calls: list[int] = []

        class _Btn:
            def __init__(self, idx: int, visible: bool):
                self.idx = idx
                self._visible = visible

            async def element_handle(self):
                return self

            async def is_visible(self):
                return self._visible

            async def is_enabled(self):
                return True

            async def inner_text(self):
                return "发布"

            async def click(self, **_kw):
                click_calls.append(self.idx)

        class _Loc:
            def __init__(self, btns):
                self._btns = btns

            async def count(self):
                return len(self._btns)

            def nth(self, i):
                return self._btns[i]

        class _Frame:
            def __init__(self, btns, *, boom: bool = False):
                self._btns = btns
                self._boom = boom

            def get_by_text(self, text, exact=False):
                if self._boom:
                    raise RuntimeError("frame detached during scan")
                return _Loc(self._btns if text == "发布" and exact else [])

        # 1) 单 frame 共 12 个元素，仅第 1 (idx=0) 和第 11 (idx=10) 可见可用 -> 绝不截断前 10，返回 AMBIGUOUS 且 click == 0
        btns12 = [_Btn(i, visible=(i in (0, 10))) for i in range(12)]
        page12 = SimpleNamespace(frames=[_Frame(btns12)])
        state1: dict = {"submit_attempted": False}
        import asyncio
        st1, _ = asyncio.run(ddh._click_final_publish_once(page12, lambda _m: None, state1))
        self.assertEqual(st1, "AMBIGUOUS")
        self.assertFalse(state1["submit_attempted"])
        self.assertEqual(click_calls, [])

        # 2) 第 2 个 frame 扫描抛 RuntimeError -> 绝不吞异常，返回 SCAN_ERROR 且 click == 0
        page_err = SimpleNamespace(frames=[_Frame([_Btn(0, visible=True)]), _Frame([], boom=True)])
        state2: dict = {"submit_attempted": False}
        st2, _ = asyncio.run(ddh._click_final_publish_once(page_err, lambda _m: None, state2))
        self.assertEqual(st2, "SCAN_ERROR")
        self.assertFalse(state2["submit_attempted"])
        self.assertEqual(click_calls, [])

    def test_wave5a_p0_1_scroll_node_replacement_and_new_candidate_zero_click(self):
        import asyncio

        click_calls: list[str] = []
        disposed: list[str] = []

        class _Handle:
            def __init__(self, node_id: str, on_scroll=None):
                self.node_id = node_id
                self._on_scroll = on_scroll

            async def scroll_into_view_if_needed(self, **_kw):
                if self._on_scroll is not None:
                    self._on_scroll()

            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def inner_text(self):
                return "发布"

            async def click(self, **_kw):
                click_calls.append(self.node_id)

            async def dispose(self):
                disposed.append(self.node_id)

        class _LocatorElem:
            def __init__(self, get_handle):
                self._get_handle = get_handle

            async def is_visible(self):
                return True

            async def is_enabled(self):
                return True

            async def element_handle(self):
                return self._get_handle()

        class _DynamicLoc:
            def __init__(self, get_list):
                self._get_list = get_list

            async def count(self):
                return len(self._get_list())

            def nth(self, i):
                return self._get_list()[i]

        class _DynamicFrame:
            def __init__(self, get_list):
                self._get_list = get_list

            def get_by_text(self, text, exact=False):
                return _DynamicLoc(self._get_list if text == "发布" and exact else (lambda: []))

            async def evaluate(self, _expr, pair):
                return pair[0].node_id == pair[1].node_id

        # 1) 滚动后同索引节点被替换为另一个同名可见可用 DOM 节点 -> DRIFTED, click == 0, submit_attempted == False
        replaced_flag = {"done": False}
        h_orig = _Handle("node_A", on_scroll=lambda: replaced_flag.__setitem__("done", True))
        h_new = _Handle("node_B")
        loc_list_1 = [_LocatorElem(lambda: h_new if replaced_flag["done"] else h_orig)]
        page_replace = SimpleNamespace(frames=[_DynamicFrame(lambda: loc_list_1)])
        state1: dict = {"submit_attempted": False}
        st1, _ = asyncio.run(ddh._click_final_publish_once(page_replace, lambda _m: None, state1))
        self.assertEqual(st1, "DRIFTED")
        self.assertFalse(state1["submit_attempted"])
        self.assertEqual(click_calls, [])
        self.assertIn("node_A", disposed)
        self.assertIn("node_B", disposed)

        # 2) 滚动后页面冒出第 2 个可见可用「发布」按钮 -> AMBIGUOUS, click == 0, submit_attempted == False
        disposed.clear()
        added_flag = {"done": False}
        h_first = _Handle("node_1", on_scroll=lambda: added_flag.__setitem__("done", True))
        h_second = _Handle("node_2")

        def _get_list_2():
            if added_flag["done"]:
                return [_LocatorElem(lambda: _Handle("node_1")), _LocatorElem(lambda: h_second)]
            return [_LocatorElem(lambda: h_first)]

        page_ambig = SimpleNamespace(frames=[_DynamicFrame(_get_list_2)])
        state2: dict = {"submit_attempted": False}
        st2, _ = asyncio.run(ddh._click_final_publish_once(page_ambig, lambda _m: None, state2))
        self.assertEqual(st2, "AMBIGUOUS")
        self.assertFalse(state2["submit_attempted"])
        self.assertEqual(click_calls, [])

        # 3) 正向护栏：滚动后两次 element_handle 为不同代理但 frame.evaluate 确认同 DOM 节点 -> 唯一点击 1 次 CLICKED
        disposed.clear()
        h_same_orig = _Handle("node_SAME")
        scan_cnt = {"n": 0}

        def _make_same_handle():
            scan_cnt["n"] += 1
            return h_same_orig if scan_cnt["n"] == 1 else _Handle("node_SAME")

        page_ok = SimpleNamespace(frames=[_DynamicFrame(lambda: [_LocatorElem(_make_same_handle)])])
        state3: dict = {"submit_attempted": False}
        st3, _ = asyncio.run(ddh._click_final_publish_once(page_ok, lambda _m: None, state3))
        self.assertEqual(st3, "CLICKED")
        self.assertTrue(state3["submit_attempted"])
        self.assertEqual(click_calls, ["node_SAME"])
        self.assertEqual(len(disposed), 2)

    def test_wave6_p0_1_missing_element_handle_returns_scan_error_zero_click(self):
        import asyncio

        click_calls: list[str] = []
        locator_vis_called = {"n": 0}

        class _DynamicOnlyBtn:
            async def is_visible(self):
                locator_vis_called["n"] += 1
                return True

            async def is_enabled(self):
                return True

            async def click(self, **_kw):
                click_calls.append("dynamic_only")

        class _SimpleLoc:
            def __init__(self, items):
                self._items = items

            async def count(self):
                return len(self._items)

            def nth(self, i):
                return self._items[i]

        class _SimpleFrame:
            def __init__(self, items_fn):
                self._items_fn = items_fn

            def get_by_text(self, text, exact=False):
                return _SimpleLoc(self._items_fn() if text == "发布" and exact else [])

        page_no_eh = SimpleNamespace(frames=[_SimpleFrame(lambda: [_DynamicOnlyBtn()])])
        state_no_eh: dict = {"submit_attempted": False}
        st_no_eh, _ = asyncio.run(ddh._click_final_publish_once(page_no_eh, lambda _m: None, state_no_eh))
        self.assertEqual(st_no_eh, "SCAN_ERROR")
        self.assertFalse(state_no_eh["submit_attempted"])
        self.assertEqual(click_calls, [])
        self.assertEqual(locator_vis_called["n"], 0)

    def test_wave6_p0_1_pin_handle_before_checks_and_block_mid_check_swap(self):
        import asyncio

        click_calls: list[str] = []
        disposed: list[str] = []
        swapped = {"done": False}

        class _PinnedHandle:
            def __init__(self, node_id: str, *, visible: bool = True, text: str = "发布", swap_on_vis: bool = False):
                self.node_id = node_id
                self._visible = visible
                self._text = text
                self._swap_on_vis = swap_on_vis

            async def is_visible(self):
                if self._swap_on_vis:
                    swapped["done"] = True
                return self._visible

            async def is_enabled(self):
                return True

            async def inner_text(self):
                return self._text

            async def scroll_into_view_if_needed(self, **_kw):
                return None

            async def click(self, **_kw):
                click_calls.append(self.node_id)

            async def dispose(self):
                disposed.append(self.node_id)

        class _StrictLocator:
            def __init__(self, handle_fn):
                self._handle_fn = handle_fn

            async def is_visible(self):
                raise AssertionError("严禁在动态 Locator 上先调用 is_visible，必须先 element_handle()")

            async def is_enabled(self):
                raise AssertionError("严禁在动态 Locator 上先调用 is_enabled，必须先 element_handle()")

            async def element_handle(self):
                return self._handle_fn()

        class _SimpleLoc:
            def __init__(self, items):
                self._items = items

            async def count(self):
                return len(self._items)

            def nth(self, i):
                return self._items[i]

        class _SimpleFrame:
            def __init__(self, items_fn, eval_fn):
                self._items_fn = items_fn
                self._eval_fn = eval_fn

            def get_by_text(self, text, exact=False):
                return _SimpleLoc(self._items_fn() if text == "发布" and exact else [])

            async def evaluate(self, _expr, pair):
                return self._eval_fn(pair)

        h_hidden = _PinnedHandle("hidden_btn", visible=False)
        h_orig = _PinnedHandle("orig_btn", visible=True, swap_on_vis=True)
        h_imposter = _PinnedHandle("imposter_btn", visible=True)

        def _items():
            return [
                _StrictLocator(lambda: h_hidden),
                _StrictLocator(lambda: h_imposter if swapped["done"] else h_orig),
            ]

        page_swap = SimpleNamespace(
            frames=[_SimpleFrame(_items, eval_fn=lambda pair: pair[0].node_id == pair[1].node_id)]
        )
        state_swap: dict = {"submit_attempted": False}
        st_swap, _ = asyncio.run(ddh._click_final_publish_once(page_swap, lambda _m: None, state_swap))
        self.assertEqual(st_swap, "DRIFTED")
        self.assertFalse(state_swap["submit_attempted"])
        self.assertEqual(click_calls, [])
        self.assertIn("hidden_btn", disposed)
        self.assertIn("orig_btn", disposed)
        self.assertIn("imposter_btn", disposed)


class ExecutorSafetyAndOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(ex, "LOG_DIR", self.tmp))
        self.enterContext(patch.object(diag, "_desktop_folder", return_value=self.tmp / "fake_desktop"))
        self.enterContext(patch.object(ex, "map_goods_id", return_value={
            "ok": True, "id": "1234567890123456",
            "entry": {"小黄车标题": "女童连衣裙"}, "reason": "mock映射",
        }))

    def _row(self, rid: str = "r_ex") -> dict:
        return {
            "recordId": rid,
            "cells": {
                MAIN_FIELD["标题"]: "测试商品标题",
                MAIN_FIELD["视频路径"]: str(self.tmp / "missing_skip_probe.mp4"),
                MAIN_FIELD["商品货号"]: "KF99001122",
                MAIN_FIELD["抖音小黄车标题"]: "女童连衣裙",
                ex.PLATFORMS["tmall"]["status"]: "待发布",
                ex.PLATFORMS["tmall"]["fail"]: "",
                ex.PLATFORMS["tmall"]["workid"]: "",
                ex.PLATFORMS["douyin"]["status"]: "待发布",
                ex.PLATFORMS["douyin"]["fail"]: "",
                ex.PLATFORMS["douyin"]["workid"]: "",
            },
        }

    def test_p1_01_prewrite_rollback_three_state_guard(self):
        pf = ex.PLATFORMS["tmall"]

        # 1) confirmed_absent：服务端明确返回该行且无任何保护态 -> 允许回滚并安全重试
        row1 = self._row("r_pre_absent")
        clean_server_row = {"recordId": "r_pre_absent", "cells": {pf["status"]: "待发布", pf["fail"]: "", pf["workid"]: ""}}
        with patch.object(ex.dws, "write_cells", side_effect=dws.DwsNetworkError("断网")), \
             patch.object(dws, "read_records", return_value=[clean_server_row]), \
             patch.object(ex, "run_publish") as m_pub:
            out1 = ex.execute_row(row1, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]
        m_pub.assert_not_called()
        self.assertEqual(out1["prewrite_state"], "confirmed_absent")
        self.assertEqual(row1["cells"][pf["status"]], "待发布")
        self.assertEqual(row1["cells"][pf["fail"]], "")
        self.assertEqual(ex.plan_for(row1, "tmall", ignore_status=True)["action"], "run")
        self.assertEqual(ex.classify_publish_outcome("tmall", out1, row1), "retry_publish")

        # 2) unknown（read_records 抛异常）-> 严禁清空本地保护态，禁止 retry_publish
        row2 = self._row("r_pre_unknown_exc")
        with patch.object(ex.dws, "write_cells", side_effect=dws.DwsNetworkError("断网")), \
             patch.object(dws, "read_records", side_effect=dws.DwsNetworkError("读回亦断网")):
            out2 = ex.execute_row(row2, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]
        self.assertEqual(out2["prewrite_state"], "unknown")
        self.assertEqual(row2["cells"][pf["status"]], "发布中")
        self.assertTrue(row2["cells"][pf["fail"]].startswith(ex._SUBMIT_MARK))
        self.assertEqual(ex.plan_for(row2, "tmall", ignore_status=True)["action"], "skip")
        self.assertEqual(ex.classify_publish_outcome("tmall", out2, row2), "readonly_recheck")

        # 3) unknown（read_records 未返回该行）-> 同样严禁清空本地保护态
        row3 = self._row("r_pre_unknown_empty")
        with patch.object(ex.dws, "write_cells", side_effect=dws.DwsNetworkError("断网")), \
             patch.object(dws, "read_records", return_value=[]):
            out3 = ex.execute_row(row3, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]
        self.assertEqual(out3["prewrite_state"], "unknown")
        self.assertEqual(row3["cells"][pf["status"]], "发布中")
        self.assertEqual(ex.classify_publish_outcome("tmall", out3, row3), "readonly_recheck")

        # 4) persisted（服务端已落库 _SUBMIT_MARK）-> 保持保护态
        row4 = self._row("r_pre_persisted")
        server_rec = {
            "recordId": "r_pre_persisted",
            "cells": {pf["status"]: "发布中", pf["fail"]: f"{ex._SUBMIT_MARK}2026-12-30 12:00 [abcd1234abcd1234]"},
        }
        with patch.object(ex.dws, "write_cells", side_effect=dws.DwsNetworkError("回执丢失")), \
             patch.object(dws, "read_records", return_value=[server_rec]):
            out4 = ex.execute_row(row4, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]
        self.assertEqual(out4["prewrite_state"], "persisted")
        self.assertEqual(ex.plan_for(row4, "tmall", ignore_status=True)["action"], "skip")
        self.assertEqual(ex.classify_publish_outcome("tmall", out4, row4), "readonly_recheck")

    def test_probe_j_double_network_failure_returns_cleanup_cells_and_retry_cleanup_and_publish(self):
        # PROBE-J：预写「发布中」成功 -> run_publish 提交前网络失败 -> 写「失败」时又断网抛 PlatformWriteError
        row = self._row("r_probe_j")
        log_file = self.tmp / "probe_j.log"
        log_file.write_text("RuntimeError: TMALL_NETWORK_ERROR: Page.goto: net::ERR_CONNECTION_TIMED_OUT", encoding="utf-8")
        pf = ex.PLATFORMS["tmall"]
        with patch.object(ex.dws, "write_cells", side_effect=[None, dws.DwsNetworkError("写失败时断网")]), \
             patch.object(ex, "build_platform_args", return_value=["mpau"]), \
             patch.object(ex, "run_publish", return_value={
                 "ok": False, "exit": 1, "log": str(log_file), "submit_attempted": False,
             }):
            out = ex.execute_row(row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]

        self.assertEqual(out["display_status"], "预写待清理·网络失败")
        self.assertIs(out["submit_attempted"], False)
        self.assertEqual(out["pause_kind"], "network")
        self.assertIn("cleanup_cells", out)
        self.assertEqual(out["cleanup_cells"][pf["status"]], "失败")
        # 透传本次任务写入的唯一预写标记（含 #xxxxxxxx 后缀）
        self.assertTrue(out.get("cleanup_expected_mark", "").startswith(ex._SUBMIT_MARK))
        self.assertRegex(out["cleanup_expected_mark"], r" #[0-9a-f]{8}$")
        self.assertEqual(out["cleanup_expected_mark"], row["cells"][pf["fail"]])
        # 本地行仍保留原预写态直至外部清理成功，但分类器明确返回 retry_cleanup_and_publish 而非 readonly_recheck
        self.assertEqual(row["cells"][pf["status"]], "发布中")
        self.assertEqual(ex.classify_publish_outcome("tmall", out, row), "retry_cleanup_and_publish")

    def test_wave3a_douyin_prewrite_skipped_blocks_uploader_and_truncated_logs_conservative(self):
        # 1) 抖音预写返回 verified=True 但状态列或说明列在 skipped 中 -> 抛 PlatformWriteError，上传器调用严格 == 0
        pf_dy = ex.PLATFORMS["douyin"]
        for skipped_col in (pf_dy["status"], pf_dy["fail"]):
            with self.subTest(skipped_col=skipped_col):
                row = self._row("r_dy_skip")
                with patch.object(
                    ex.dws, "write_cells",
                    return_value={"dry": False, "verified": True, "skipped": [skipped_col]},
                ), patch.object(dws, "read_records", return_value=[]), \
                     patch.object(ddh, "publish_sync") as m_dy:
                    with self.assertRaises(ex.PlatformWriteError):
                        ex.execute_platform(row, "douyin", mode="publish", commit=True, confirm_public=True, ignore_status=True)
                m_dy.assert_not_called()

        # 2) 裸 UPLOAD_FAILED / 裸 Timeout / 裸 net::ERR_ 截断日志 -> 保守 submit_attempted=True
        for raw_txt in (
            "UPLOAD_FAILED: 未知错误中断",
            "Error: Timeout 30000ms exceeded",
            "Error: net::ERR_CONNECTION_RESET",
        ):
            with self.subTest(raw_txt=raw_txt):
                self.assertFalse(mpau_runner.has_pre_submit_failure_evidence(raw_txt))
                log_f = self.tmp / f"trunc_{abs(hash(raw_txt))}.log"
                log_f.write_text(raw_txt, encoding="utf-8")
                row = self._row("r_trunc_strict")
                with patch.object(ex.dws, "write_cells"), \
                     patch.object(ex, "build_platform_args", return_value=["mpau"]), \
                     patch.object(ex, "run_publish", return_value={"ok": False, "exit": 1, "log": str(log_f)}):
                    out = ex.execute_row(row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]
                self.assertTrue(out["submit_attempted"])
                self.assertEqual(out["display_status"], "待核对")

        # 3) 历史网络重试日志 + 尾部明确 跳转登录页 / UPLOAD_FAILED: cookie文件已失效 -> pause_kind == "login"
        for login_tail in (
            "WARN | 第1次重试: Page.goto: Timeout 30000ms exceeded\nWARN | net::ERR_CONNECTION_RESET\nERROR | 跳转登录页",
            "WARN | 第1次重试: TMALL_NETWORK_ERROR: Page.goto: Timeout\nUPLOAD_FAILED: cookie文件已失效",
            # Wave 4A 用例 6：历史 cookie 校验超时 + 终态明确登录失效 -> 必判 login
            "cookie 校验时出错: Timeout\nUPLOAD_FAILED: 光合登录已失效",
        ):
            with self.subTest(tail=login_tail[-24:]):
                lf = self.tmp / f"login_prio_{abs(hash(login_tail))}.log"
                lf.write_text(login_tail, encoding="utf-8")
                _, pause, kind, _ = ex._tmall_failure_detail({"log": str(lf), "exit": 1}, "店铺A")
                self.assertTrue(pause)
                self.assertEqual(kind, "login")

    def test_wave4a_case3_rowstore_allow_replay_false_never_blind_replays(self):
        from shopmap.publish import rowstore

        pf_t = ex.PLATFORMS["tmall"]
        # 首次写入抛 DwsNetworkError，随后读回显示他人标记/新作品 ID（不匹配目标值）
        other_row = {"recordId": "r_no_replay", "cells": {pf_t["status"]: "成功", pf_t["workid"]: "W_OTHER"}}
        with patch.object(rowstore, "existing_field_ids", return_value={pf_t["status"], pf_t["workid"]}), \
             patch.object(dws, "UPDATE_CONFIRM_DELAYS", (0,)), \
             patch.object(dws, "read_records", return_value=[other_row]), \
             patch.object(dws, "write_rows", side_effect=dws.DwsNetworkError("写超时")) as m_w:
            with self.assertRaises(dws.DwsNetworkError):
                rowstore.write_cells(
                    "r_no_replay",
                    {pf_t["status"]: "失败", pf_t["workid"]: "W_MINE"},
                    allow_write=True,
                    allow_replay=False,
                )
        # allow_replay=False 时严禁二次盲重放，底层 write_rows 严格 == 1
        self.assertEqual(m_w.call_count, 1)

    def test_p0_03_douyin_cross_batch_persistent_anti_dup_guard(self):
        video_file = self.tmp / "dy.mp4"
        video_file.write_bytes(b"1234")
        row = self._row("r_dy_guard")
        written_cells: list[dict] = []

        def _fake_write(_rid, cells, **_kw):
            written_cells.append(dict(cells))
            return {"dry": False, "verified": True}

        with patch.object(ex.dws, "write_cells", side_effect=_fake_write), \
             patch("shopmap.publish.platforms.ensure_douyin_copy", return_value=video_file), \
             patch.object(ddh, "publish_sync", return_value={
                 "ok": False, "rc": 9, "log": "", "submit_attempted": True,
                 "error_kind": "submit_unknown", "detail": "点发布超时",
             }):
            out = ex.execute_row(row, mode="publish", commit=True, confirm_public=True, platforms=["douyin"])["douyin"]

        pf_dy = ex.PLATFORMS["douyin"]
        self.assertEqual(out["display_status"], "待核对")
        self.assertTrue(out["submit_attempted"])
        self.assertEqual(written_cells[-1][pf_dy["status"]], "需人工处理")
        self.assertTrue(written_cells[-1][pf_dy["fail"]].startswith(ex._DOUYIN_VERIFY_HINT))

        # 模拟跨批次重新从钉钉读出该行：无论 ignore_status=True 或 False 均无条件 skip
        reloaded = {
            "recordId": "r_dy_guard",
            "cells": dict(row["cells"], **written_cells[-1]),
        }
        p_true = ex.plan_for(reloaded, "douyin", ignore_status=True)
        p_false = ex.plan_for(reloaded, "douyin", ignore_status=False)
        self.assertEqual(p_true["action"], "skip")
        self.assertEqual(p_false["action"], "skip")
        self.assertIn("核对", p_true["reason"])

    def test_p1_05_legacy_log_classification_priority_and_empty_truncated_log_conservative_guard(self):
        log_file = self.tmp / "legacy.log"
        # 1) 旧外置 cookie 校验超时 -> network
        for text in (
            "WARN | cookie 校验时出错: Timeout 30000ms exceeded\nRuntimeError: Tmall cookie is missing or expired",
            "WARN | cookie 校验时出错: 连接超时\ncookie文件已失效",
            "WARN | cookie 校验时出错: ERR_PROXY_CONNECTION_FAILED\ncookie is missing or expired",
        ):
            with self.subTest(case="cookie_net", text=text[:36]):
                log_file.write_text(text, encoding="utf-8")
                note, pause, kind, _ = ex._tmall_failure_detail({"log": str(log_file), "exit": 1}, "店铺A")
                self.assertTrue(pause)
                self.assertEqual(kind, "network")
                self.assertIn("无法连接", note)

        # 2) 明确登录失效优先于前置瞬时网络文本 -> login
        log_file.write_text(
            "WARN | Page.goto: Timeout 30000ms exceeded\nERROR | 跳转登录页，请重新登录",
            encoding="utf-8",
        )
        _, pause, kind, _ = ex._tmall_failure_detail({"log": str(log_file), "exit": 1}, "店铺A")
        self.assertTrue(pause)
        self.assertEqual(kind, "login")

        # 3) 业务文案含孤立“网络/连接”字样不误判为 network
        log_file.write_text("UPLOAD_FAILED: 视频标题含违禁词「网络连接词」", encoding="utf-8")
        _, pause, kind, _ = ex._tmall_failure_detail({"log": str(log_file), "exit": 1}, "店铺A")
        self.assertFalse(pause)
        self.assertEqual(kind, "")

        # 4) 空/截断日志异常退出 -> mpau_runner 与 executor 保守置 submit_attempted=True 转待核对
        empty_log = self.tmp / "empty.log"
        empty_log.write_text("启动浏览器...\n进程意外中断", encoding="utf-8")
        self.assertFalse(mpau_runner.has_pre_submit_failure_evidence(empty_log.read_text("utf-8")))
        row = self._row("r_trunc")
        with patch.object(ex.dws, "write_cells"), \
             patch.object(ex, "build_platform_args", return_value=["mpau"]), \
             patch.object(ex, "run_publish", return_value={"ok": False, "exit": 1, "log": str(empty_log)}):
            out = ex.execute_row(row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]
        self.assertTrue(out["submit_attempted"])
        self.assertEqual(out["display_status"], "待核对")
        self.assertEqual(ex.classify_publish_outcome("tmall", out, row), "readonly_recheck")

    def test_wave5a_p1_3_last_terminal_line_decisive_priority(self):
        log_file = self.tmp / "terminal_priority.log"
        # 1) 反向日志：历史 UPLOAD_FAILED 登录失效 + 最后一条明确 TMALL_NETWORK_ERROR -> 必判 network
        log_file.write_text(
            "ERROR | UPLOAD_FAILED: 光合登录已失效\n"
            "ERROR | TMALL_NETWORK_ERROR: Page.goto: Timeout 30000ms exceeded\n",
            encoding="utf-8",
        )
        _, pause_r, kind_r, _ = ex._tmall_failure_detail({"log": str(log_file), "exit": 1}, "店铺A")
        self.assertTrue(pause_r)
        self.assertEqual(kind_r, "network")

        # 2) 正向日志：历史 cookie 校验时出错 Timeout + 最后一条明确 UPLOAD_FAILED 光合登录已失效 -> 必判 login
        log_file.write_text(
            "WARN | cookie 校验时出错: Timeout 30000ms exceeded\n"
            "ERROR | UPLOAD_FAILED: 光合登录已失效\n",
            encoding="utf-8",
        )
        _, pause_f, kind_f, _ = ex._tmall_failure_detail({"log": str(log_file), "exit": 1}, "店铺A")
        self.assertTrue(pause_f)
        self.assertEqual(kind_f, "login")

        # 3) 旧外置兼容：cookie 校验超时紧跟通用 UPLOAD_FAILED: cookie文件已失效（无独立硬登录信号）-> 保持 network
        log_file.write_text(
            "WARN | cookie 校验时出错: Timeout 30000ms exceeded\n"
            "ERROR | UPLOAD_FAILED: cookie文件已失效\n",
            encoding="utf-8",
        )
        _, pause_l, kind_l, _ = ex._tmall_failure_detail({"log": str(log_file), "exit": 1}, "店铺A")
        self.assertTrue(pause_l)
        self.assertEqual(kind_l, "network")

    def test_wave6_p1_3_empty_network_line_never_swallows_next_login_line(self):
        log_file = self.tmp / "empty_net_then_login.log"
        log_file.write_text(
            "TMALL_NETWORK_ERROR:\n"
            "UPLOAD_FAILED: 光合登录已失效\n",
            encoding="utf-8",
        )
        _, pause_nl, kind_nl, _ = ex._tmall_failure_detail({"log": str(log_file), "exit": 1}, "店铺A")
        self.assertTrue(pause_nl)
        self.assertEqual(kind_nl, "login")

    def test_p1_07_audit_rejected_not_marked_success_and_never_retried(self):
        row = self._row("r_audit_rej")
        hit = SimpleNamespace(work_id="W_AUDIT_001", audit_status="公域审核不通过：画面模糊")
        with patch.object(ex.dws, "write_cells"), \
             patch.object(ex, "build_platform_args", return_value=["mpau"]), \
             patch.object(ex, "run_publish", return_value={"ok": True, "log": str(self.tmp / "u.log")}), \
             patch.object(ex, "lookup_by_title", return_value={"found": True, "hit": hit}):
            out = ex.execute_row(row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]
        self.assertFalse(out["ok"])
        self.assertTrue(out["audit_rejected"])
        self.assertEqual(out["work_id"], "W_AUDIT_001")
        self.assertEqual(out["display_status"], "审核未通过")
        self.assertEqual(ex.classify_publish_outcome("tmall", out, row), "audit_rejected")
        # 已有 work_id 永不重发
        self.assertEqual(ex.plan_for(row, "tmall", ignore_status=True)["action"], "skip")

    def test_p1_10_execute_row_honors_cancel_event_between_platforms(self):
        row = self._row("r_cancel_plat")
        cancel_ev = threading.Event()
        called_platforms: list[str] = []

        def _fake_exec_plat(_row, plat, **_kw):
            called_platforms.append(plat)
            if plat == "tmall":
                cancel_ev.set()
            return {"ok": True, "work_id": f"W_{plat}"}

        with patch.object(ex, "execute_platform", side_effect=_fake_exec_plat):
            outs = ex.execute_row(
                row, mode="publish", commit=True, confirm_public=True,
                platforms=["tmall", "douyin"], cancel_event=cancel_ev,
            )
        self.assertEqual(called_platforms, ["tmall"])
        self.assertIn("tmall", outs)
        self.assertNotIn("douyin", outs)

    def test_post_submit_work_id_write_failure_preserves_memory_and_exposes_writeback_cells(self):
        row = self._row("r_wb")
        hit = SimpleNamespace(work_id="W_99887766", audit_status="")
        with patch.object(ex.dws, "write_cells", side_effect=[None, dws.DwsNetworkError("断网")]), \
             patch.object(dws, "read_records", return_value=[]), \
             patch.object(ex, "build_platform_args", return_value=["mpau"]), \
             patch.object(ex, "run_publish", return_value={"ok": True, "log": str(self.tmp / "u.log")}), \
             patch.object(ex, "lookup_by_title", return_value={"found": True, "hit": hit}):
            out = ex.execute_row(row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]
        pf = ex.PLATFORMS["tmall"]
        self.assertEqual(out["display_status"], "已发布·待补录")
        self.assertEqual(out["work_id"], "W_99887766")
        self.assertEqual(out["writeback_cells"][pf["workid"]], "W_99887766")
        self.assertEqual(ex.classify_publish_outcome("tmall", out, row), "retry_writeback")


class MaterialImporterHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(mi, "work_dir", return_value=self.tmp))

    def test_import_items_with_retry_20_rows_partial_create_timeout_zero_duplicates(self):
        items = [
            mi.VideoItem(
                Path(r"\\server\Share") / f"KF99880001 ({i}).mp4",
                f"KF99880001 ({i}).mp4", "KF99880001", seq=i,
                hit=True, goods={"光合商品ID": "1001"},
            )
            for i in range(1, 21)
        ]
        f_path = MAIN_FIELD["视频路径"]
        server_rows: list[dict] = []
        seq_id = [0]
        write_batches: list[int] = []

        def _fake_write_rows(rows, _table_id, *, allow_write):
            self.assertTrue(allow_write)
            write_batches.append(len(rows))
            call_no = len(write_batches)
            if call_no == 1:
                created = []
                for r in rows:
                    seq_id[0] += 1
                    rid = f"rec_{seq_id[0]}"
                    server_rows.append({"recordId": rid, "cells": dict(r["cells"])})
                    created.append(rid)
                return {"ok": True, "written": len(rows), "created_ids": created}
            if call_no == 2:
                for r in rows[:4]:
                    seq_id[0] += 1
                    rid = f"rec_{seq_id[0]}"
                    server_rows.append({"recordId": rid, "cells": dict(r["cells"])})
                raise dws.DwsNetworkError("新建钉钉记录：等待钉钉服务响应超时。")
            created = []
            for r in rows:
                seq_id[0] += 1
                rid = f"rec_{seq_id[0]}"
                server_rows.append({"recordId": rid, "cells": dict(r["cells"])})
                created.append(rid)
            return {"ok": True, "written": len(rows), "created_ids": created}

        def _fake_read_records(ids, _fields, **_kw):
            id_set = set(ids)
            return [r for r in server_rows if r["recordId"] in id_set]

        with patch.object(mi.dws, "WRITE_CHUNK", 10), \
             patch.object(mi.dws, "read_table_rows", side_effect=lambda *_a, **_k: list(server_rows)), \
             patch.object(mi.dws, "read_records", side_effect=_fake_read_records), \
             patch.object(mi.dws, "write_rows", side_effect=_fake_write_rows):
            report = mi.import_items_with_retry(
                items, dry_run=False, create_cooldown_sec=0.02, backoff_delays=(0.01, 0.02),
            )

        self.assertEqual(write_batches, [10, 10, 6])
        self.assertEqual(report["created"], 20)
        self.assertEqual(len(server_rows), 20)
        paths = [mi.path_key(r["cells"][f_path]) for r in server_rows]
        self.assertEqual(len(paths), len(set(paths)))
        with closing(sqlite3.connect(self.tmp / "import_pending.sqlite3")) as db:
            left = db.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
        self.assertEqual(left, 0)

    def test_p0_04_hard_cooldown_blocks_retry_now_early_create_across_paths(self):
        # 路径 1：建行超时后在冷却期内连续点 retry_now -> 冷却截止前新增调用次数严格 == 0
        it1 = mi.VideoItem(Path(r"\\server\Share\KF_COOL1 (1).mp4"), "KF_COOL1 (1).mp4", "KF_COOL1", hit=True)
        retry_ev = threading.Event()
        write_times: list[float] = []
        timeout_ts = [0.0]
        server_rows: list[dict] = []
        cooldown = 0.25

        def _fake_write1(rows, _tid, *, allow_write):
            write_times.append(time.monotonic())
            if len(write_times) == 1:
                timeout_ts[0] = time.monotonic()
                raise dws.DwsNetworkError("建行超时")
            server_rows.append({"recordId": "r_c1", "cells": dict(rows[0]["cells"])})
            return {"ok": True, "written": 1, "created_ids": ["r_c1"]}

        stop_spam = threading.Event()

        def _spam_retry():
            while not stop_spam.is_set():
                retry_ev.set()
                time.sleep(0.03)

        t_spam = threading.Thread(target=_spam_retry)
        t_spam.start()
        try:
            with patch.object(mi.dws, "read_table_rows", side_effect=lambda *_a, **_k: list(server_rows)), \
                 patch.object(mi.dws, "read_records", side_effect=lambda ids, *_a, **_k: list(server_rows)), \
                 patch.object(mi.dws, "write_rows", side_effect=_fake_write1):
                rep = mi.import_items_with_retry(
                    [it1], dry_run=False, retry_now_event=retry_ev,
                    create_cooldown_sec=cooldown, backoff_delays=(0.05,),
                )
        finally:
            stop_spam.set()
            t_spam.join()
        self.assertEqual(rep["created"], 1)
        self.assertEqual(len(write_times), 2)
        self.assertGreaterEqual(write_times[1] - timeout_ts[0], cooldown - 0.02)

        # 路径 2：历史死锁 pending 恢复，在冷却期内点 retry_now 不提前补建
        it2 = mi.VideoItem(Path(r"\\server\Share\KF_COOL2 (1).mp4"), "KF_COOL2 (1).mp4", "KF_COOL2", hit=True)
        with closing(sqlite3.connect(self.tmp / "import_pending.sqlite3")) as db:
            mi._ensure_pending_schema(db)
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO pending(base, tbl, path, owner_id, pid, started_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (mi.BASE_ID, mi.MAIN_TABLE_ID, mi.path_key(it2.abs_path), "dead-owner", 999999, 1.0, 1.0),
                )
        retry_ev2 = threading.Event()
        start_t2 = time.monotonic()
        write_t2: list[float] = []
        server_rows2: list[dict] = []

        def _fake_write2(rows, _tid, *, allow_write):
            write_t2.append(time.monotonic())
            server_rows2.append({"recordId": "r_c2", "cells": dict(rows[0]["cells"])})
            return {"ok": True, "written": 1, "created_ids": ["r_c2"]}

        stop_spam2 = threading.Event()
        t_spam2 = threading.Thread(target=lambda: [retry_ev2.set() or time.sleep(0.03) for _ in iter(lambda: not stop_spam2.is_set(), False)])
        t_spam2.start()
        try:
            with patch.object(mi, "_is_pid_alive", return_value=False), \
                 patch.object(mi.dws, "read_table_rows", side_effect=lambda *_a, **_k: list(server_rows2)), \
                 patch.object(mi.dws, "read_records", side_effect=lambda ids, *_a, **_k: list(server_rows2)), \
                 patch.object(mi.dws, "write_rows", side_effect=_fake_write2):
                mi.import_items_with_retry(
                    [it2], dry_run=False, retry_now_event=retry_ev2,
                    create_cooldown_sec=0.2, backoff_delays=(0.05,),
                )
        finally:
            stop_spam2.set()
            t_spam2.join()
        self.assertEqual(len(write_t2), 1)
        self.assertGreaterEqual(write_t2[0] - start_t2, 0.18)

        # 路径 3：明确收到建行成功回执但读回始终滞后 -> 严禁重建，保留 pending 并抛错
        it3 = mi.VideoItem(Path(r"\\server\Share\KF_COOL3 (1).mp4"), "KF_COOL3 (1).mp4", "KF_COOL3", hit=True)
        with patch.object(mi.dws, "read_table_rows", return_value=[]), \
             patch.object(mi.dws, "write_rows", return_value={"ok": True, "written": 1, "created_ids": []}) as m_w3, \
             patch.object(rm.MonitorHandle, "wait_interruptible", return_value="elapsed"):
            with self.assertRaisesRegex(dws.DwsError, "acknowledged_unverified"):
                mi.import_items_with_retry([it3], dry_run=False, create_cooldown_sec=0.0, backoff_delays=(0.01,))
        self.assertEqual(m_w3.call_count, 1)
        with closing(sqlite3.connect(self.tmp / "import_pending.sqlite3")) as db:
            kept_row = db.execute(
                "SELECT state FROM pending WHERE path=?", (mi.path_key(it3.abs_path),)
            ).fetchone()
        self.assertEqual(kept_row, ("acknowledged_unverified",))

    def test_wave3a_acknowledged_unverified_persists_across_restart_until_seen_in_table(self):
        # 建行收到成功回执但读回缺失 -> 持久化 state='acknowledged_unverified'；
        # 模拟原进程已死 + 冷却期过，新开任务绝不解锁重建（累计建行 == 1）；仅当主表终于查到才认领清除！
        it = mi.VideoItem(Path(r"\\server\Share\KF_ACK_PERSIST (1).mp4"), "KF_ACK_PERSIST (1).mp4", "KF_ACK_PERSIST", hit=True)
        write_count = [0]

        def _fake_write(_rows, _tid, *, allow_write):
            write_count[0] += 1
            return {"ok": True, "written": 1, "created_ids": []}

        # 第 1 次任务：write_rows 成功回执但读回空 -> 标 acknowledged_unverified
        with patch.object(mi.dws, "read_table_rows", return_value=[]), \
             patch.object(mi.dws, "write_rows", side_effect=_fake_write), \
             patch.object(rm.MonitorHandle, "wait_interruptible", return_value="elapsed"):
            with self.assertRaisesRegex(dws.DwsError, "acknowledged_unverified"):
                mi.import_items_with_retry([it], dry_run=False, create_cooldown_sec=0.0, backoff_delays=(0.01,))
        self.assertEqual(write_count[0], 1)

        # 模拟原 PID 已死亡且历史时间戳很久以前
        with closing(sqlite3.connect(self.tmp / "import_pending.sqlite3")) as db:
            with db:
                db.execute("UPDATE pending SET pid=999999, owner_id='dead-ack', started_at=1.0, updated_at=1.0")

        # 第 2 次新开任务（原 PID 已死 + 冷却 0）：表里仍未查到 -> 绝不解锁重建，累计建行仍 == 1
        with patch.object(mi, "_is_pid_alive", return_value=False), \
             patch.object(mi.dws, "read_table_rows", return_value=[]), \
             patch.object(mi.dws, "write_rows", side_effect=_fake_write):
            with self.assertRaisesRegex(dws.DwsError, "acknowledged_unverified"):
                mi.import_items_with_retry([it], dry_run=False, create_cooldown_sec=0.0, backoff_delays=(0.01,))
        self.assertEqual(write_count[0], 1)

        # 第 3 次：主表终于查到该行 -> 认领并安全清除锁，累计建行仍 == 1
        f_path = MAIN_FIELD["视频路径"]
        server_row = {"recordId": "rec_ack_found", "cells": {f_path: it.abs_path}}
        with patch.object(mi, "_is_pid_alive", return_value=False), \
             patch.object(mi.dws, "read_table_rows", return_value=[server_row]), \
             patch.object(mi.dws, "update_main_rows"), \
             patch.object(mi.dws, "write_rows", side_effect=_fake_write):
            rep = mi.import_items_with_retry([it], dry_run=False, create_cooldown_sec=0.0, backoff_delays=(0.01,))
        self.assertEqual(write_count[0], 1)
        self.assertEqual(rep["rid_by_path"][it.abs_path], "rec_ack_found")
        with closing(sqlite3.connect(self.tmp / "import_pending.sqlite3")) as db:
            left = db.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
        self.assertEqual(left, 0)

    def test_wave4a_case1_immediate_ack_persists_on_cancel_or_readback_error_and_sync_partial_batch(self):
        # 1) 重试入口：write_rows 返回成功后，首次读回立刻触发 cancel_event -> SQLite 已是 acknowledged_unverified；
        #    重启新任务（PID 已死 + 过冷却）且持续读不到记录 -> 累计建行调用严格 == 1
        it = mi.VideoItem(Path(r"\\server\Share\KF_IMM_ACK (1).mp4"), "KF_IMM_ACK (1).mp4", "KF_IMM_ACK", hit=True)
        cancel_ev = threading.Event()
        write_count = [0]
        read_calls = [0]

        def _fake_write(_rows, _tid, *, allow_write):
            write_count[0] += 1
            return {"ok": True, "written": 1, "created_ids": []}

        def _fake_read_cancel(*_a, **_kw):
            read_calls[0] += 1
            if read_calls[0] >= 3:
                # 第 1 次初始查表、第 2 次抢锁后二查、第 3 次 write_rows 成功后首次读回 -> 立刻置位取消并抛错
                cancel_ev.set()
                raise rm.MonitorStopped()
            return []

        with patch.object(mi.dws, "read_table_rows", side_effect=_fake_read_cancel), \
             patch.object(mi.dws, "write_rows", side_effect=_fake_write):
            with self.assertRaises(rm.MonitorStopped):
                mi.import_items_with_retry(
                    [it], dry_run=False, cancel_event=cancel_ev,
                    create_cooldown_sec=0.0, backoff_delays=(0.01,),
                )
        self.assertEqual(write_count[0], 1)
        with closing(sqlite3.connect(self.tmp / "import_pending.sqlite3")) as db:
            st = db.execute("SELECT state FROM pending WHERE path=?", (mi.path_key(it.abs_path),)).fetchone()
            self.assertEqual(st, ("acknowledged_unverified",))
            with db:
                db.execute("UPDATE pending SET pid=999999, owner_id='dead-imm', started_at=1.0, updated_at=1.0")

        # 重启新任务（PID 已死 + 过冷却）：仍阻断重建，累计建行严格 == 1
        with patch.object(mi, "_is_pid_alive", return_value=False), \
             patch.object(mi.dws, "read_table_rows", return_value=[]), \
             patch.object(mi.dws, "write_rows", side_effect=_fake_write):
            with self.assertRaisesRegex(dws.DwsError, "acknowledged_unverified"):
                mi.import_items_with_retry([it], dry_run=False, create_cooldown_sec=0.0, backoff_delays=(0.01,))
        self.assertEqual(write_count[0], 1)

        # 2) 同步入口：2 批导入（WRITE_CHUNK=1），第 1 批成功、第 2 批抛错 -> 第 1 批在 SQLite 中已立即持久化 acknowledged_unverified
        sub_tmp = self.tmp / "sync_ack_sub"
        sub_tmp.mkdir()
        it_s1 = mi.VideoItem(Path(r"\\server\Share\KF_SYNC_ACK (1).mp4"), "KF_SYNC_ACK (1).mp4", "KF_SYNC_ACK", hit=True)
        it_s2 = mi.VideoItem(Path(r"\\server\Share\KF_SYNC_ACK (2).mp4"), "KF_SYNC_ACK (2).mp4", "KF_SYNC_ACK", hit=True)
        with patch.object(mi, "work_dir", return_value=sub_tmp), \
             patch.object(mi.dws, "WRITE_CHUNK", 1), \
             patch.object(mi.dws, "read_table_rows", return_value=[]), \
             patch.object(mi.dws, "write_rows", side_effect=[{"ok": True, "written": 1, "created_ids": ["r1"]}, RuntimeError("batch2 boom")]):
            with self.assertRaises(RuntimeError):
                mi.import_items([it_s1, it_s2], dry_run=False)
        with closing(sqlite3.connect(sub_tmp / "import_pending.sqlite3")) as db:
            st1 = db.execute("SELECT state FROM pending WHERE path=?", (mi.path_key(it_s1.abs_path),)).fetchone()
            st2 = db.execute("SELECT state FROM pending WHERE path=?", (mi.path_key(it_s2.abs_path),)).fetchone()
        self.assertEqual(st1, ("acknowledged_unverified",))
        self.assertEqual(st2, ("create_unknown",))

    def test_wave4a_case8_sync_import_items_checks_remote_after_lock_and_skips_create(self):
        # 用例 8：同步入口 import_items() 抢锁后、建行前远端新增同路径记录 -> 抢锁后查表命中直接跳过建行，write_rows 调用 == 0
        it = mi.VideoItem(Path(r"\\server\Share\KF_SYNC_TOCTOU (1).mp4"), "KF_SYNC_TOCTOU (1).mp4", "KF_SYNC_TOCTOU", hit=True)
        f_path = MAIN_FIELD["视频路径"]
        remote_rows: list[dict] = []
        orig_claim = mi._try_claim_pending_locks

        def _claim_then_remote_appears(db, scope, keys, owner_id, pid):
            res = orig_claim(db, scope, keys, owner_id, pid)
            # 模拟抢锁瞬间远端已有并发任务建好同路径记录
            remote_rows.append({"recordId": "rec_remote_new", "cells": {f_path: it.abs_path}})
            return res

        with patch.object(mi, "_try_claim_pending_locks", side_effect=_claim_then_remote_appears), \
             patch.object(mi.dws, "read_table_rows", side_effect=lambda *_a, **_k: list(remote_rows)), \
             patch.object(mi.dws, "update_main_rows") as m_upd, \
             patch.object(mi.dws, "write_rows") as m_create:
            rep = mi.import_items([it], dry_run=False)
        m_create.assert_not_called()
        m_upd.assert_called_once()
        self.assertEqual(rep["created"], 0)
        self.assertEqual(rep["updated"], 1)
        self.assertEqual(rep["rid_by_path"][it.abs_path], "rec_remote_new")
        with closing(sqlite3.connect(self.tmp / "import_pending.sqlite3")) as db:
            left = db.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
        self.assertEqual(left, 0)

    def test_wave3a_toctou_post_claim_recheck_and_no_cross_owner_lock_deletion(self):
        # 1) TOCTOU：任务 A、B 同时在初始读表时都读到缺失；A 先抢锁建行并释放；
        #    B 随后抢锁 -> B 抢锁后二次核查立即可见 A 建好的行，直接跳过 write_rows，累计建行严格 == 1！
        it = mi.VideoItem(Path(r"\\server\Share\KF_TOCTOU (1).mp4"), "KF_TOCTOU (1).mp4", "KF_TOCTOU", hit=True)
        server_rows: list[dict] = []
        write_calls = [0]
        read_barrier = threading.Barrier(2)
        a_done = threading.Event()
        orig_try_claim = mi._try_claim_pending_locks
        lock = threading.Lock()
        first_read_done: set[int] = set()

        def _fake_read_table(*_a, **_kw):
            tid = threading.get_ident()
            if tid not in first_read_done:
                first_read_done.add(tid)
                # 让 A、B 两个线程同时拿到「空表」初始快照，精准制造先读后抢锁 TOCTOU 窗口
                read_barrier.wait(timeout=3.0)
                return []
            with lock:
                return list(server_rows)

        def _controlled_try_claim(db, scope, keys, owner_id, pid):
            # 让线程 B 等线程 A 建完并释放锁之后再抢锁，模拟 A 释放后 B 拿旧初始快照抢锁
            if threading.current_thread().name == "worker_B":
                a_done.wait(timeout=3.0)
            return orig_try_claim(db, scope, keys, owner_id, pid)

        def _fake_write(rows, _tid, *, allow_write):
            with lock:
                write_calls[0] += 1
                rid = f"r_toctou_{write_calls[0]}"
                server_rows.append({"recordId": rid, "cells": dict(rows[0]["cells"])})
                return {"ok": True, "written": 1, "created_ids": [rid]}

        def _fake_read_records(ids, *_a, **_kw):
            with lock:
                return [r for r in server_rows if r["recordId"] in set(ids)]

        results: dict[str, dict] = {}
        errors: list[Exception] = []

        def _worker(tag: str):
            try:
                rep = mi.import_items_with_retry(
                    [it], dry_run=False, create_cooldown_sec=0.01, backoff_delays=(0.01,),
                )
                results[tag] = rep
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                if tag == "A":
                    a_done.set()

        with patch.object(mi, "_try_claim_pending_locks", side_effect=_controlled_try_claim), \
             patch.object(mi.dws, "read_table_rows", side_effect=_fake_read_table), \
             patch.object(mi.dws, "read_records", side_effect=_fake_read_records), \
             patch.object(mi.dws, "write_rows", side_effect=_fake_write):
            ta = threading.Thread(target=_worker, args=("A",), name="worker_A")
            tb = threading.Thread(target=_worker, args=("B",), name="worker_B")
            ta.start()
            tb.start()
            ta.join(timeout=10.0)
            tb.join(timeout=10.0)

        self.assertEqual(errors, [])
        self.assertEqual(write_calls[0], 1)
        self.assertEqual(len(server_rows), 1)
        self.assertEqual(results["A"]["rid_by_path"][it.abs_path], "r_toctou_1")
        self.assertEqual(results["B"]["rid_by_path"][it.abs_path], "r_toctou_1")

        # 2) 活跃任务锁绝不被另一任务按路径越权删除（即使 confirmed_in_table=True）
        k = mi.path_key(it.abs_path)
        scope = (mi.BASE_ID, mi.MAIN_TABLE_ID)
        active_peer = "imp-live-peer"
        with mi._ACTIVE_OWNERS_LOCK:
            mi._ACTIVE_IMPORT_OWNERS.add(active_peer)
        try:
            with closing(sqlite3.connect(self.tmp / "import_pending.sqlite3")) as db:
                mi._ensure_pending_schema(db)
                mi._try_claim_pending_locks(db, scope, [k], active_peer, mi.os.getpid())
                deleted = mi._release_pending_locks(
                    db, scope, [k], owner_id="imp-other", confirmed_in_table=True,
                )
                self.assertEqual(deleted, [])
                still = db.execute("SELECT owner_id FROM pending WHERE path=?", (k,)).fetchone()
                self.assertEqual(still, (active_peer,))
        finally:
            with mi._ACTIVE_OWNERS_LOCK:
                mi._ACTIVE_IMPORT_OWNERS.discard(active_peer)

    def test_p0_05_concurrent_import_threads_zero_duplicate_create(self):
        # P0-05：两个并发线程同时导入同一路径 -> write_rows 建行调用次数严格 == 1，0 重复行
        it = mi.VideoItem(Path(r"\\server\Share\KF_CONC (1).mp4"), "KF_CONC (1).mp4", "KF_CONC", hit=True)
        server_rows: list[dict] = []
        write_calls = [0]
        lock = threading.Lock()
        first_entered = threading.Event()

        def _fake_write(rows, _tid, *, allow_write):
            first_entered.set()
            # 模拟慢写期间另一线程并发进入
            time.sleep(0.15)
            with lock:
                write_calls[0] += 1
                rid = f"r_conc_{write_calls[0]}"
                server_rows.append({"recordId": rid, "cells": dict(rows[0]["cells"])})
                return {"ok": True, "written": 1, "created_ids": [rid]}

        def _fake_read_table(*_a, **_kw):
            with lock:
                return list(server_rows)

        def _fake_read_records(ids, *_a, **_kw):
            with lock:
                return [r for r in server_rows if r["recordId"] in set(ids)]

        results: list[dict] = []
        errors: list[Exception] = []

        def _run_one(wait_first: bool):
            if wait_first:
                first_entered.wait(timeout=2.0)
            try:
                rep = mi.import_items_with_retry(
                    [it], dry_run=False, create_cooldown_sec=0.05, backoff_delays=(0.03,),
                )
                results.append(rep)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        with patch.object(mi.dws, "read_table_rows", side_effect=_fake_read_table), \
             patch.object(mi.dws, "read_records", side_effect=_fake_read_records), \
             patch.object(mi.dws, "write_rows", side_effect=_fake_write):
            t1 = threading.Thread(target=_run_one, args=(False,))
            t2 = threading.Thread(target=_run_one, args=(True,))
            t1.start()
            t2.start()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(write_calls[0], 1)
        self.assertEqual(len(server_rows), 1)
        self.assertEqual(results[0]["rid_by_path"][it.abs_path], "r_conc_1")
        self.assertEqual(results[1]["rid_by_path"][it.abs_path], "r_conc_1")

    def test_p1_03_attachment_check_hard_stops_on_non_network_error_or_missing_record(self):
        pic = self.tmp / "demo.jpg"
        pic.write_bytes(b"\xff\xd8\xff" + b"\x00" * 600)
        with patch.object(mi, "_shim_binary", return_value="mock-dws.exe"), \
             patch.object(mi.dws, "cli_network_args", return_value=[]):
            # 1) 非网络 DwsError（退出码 5）直接硬终止，0 次上传、0 重试
            with patch.object(mi.dws, "read_records", side_effect=dws.DwsError(dws.EXIT_CODE_5_HINT)) as m_rd, \
                 patch.object(mi, "_media_command_detail") as m_up:
                with self.assertRaisesRegex(dws.DwsError, "退出码 5"):
                    mi.attach_pic_with_retry("rec_x", pic, backoff_delays=(0.01,))
            self.assertEqual(m_rd.call_count, 1)
            m_up.assert_not_called()

            # 2) 记录缺失（返回空列表）-> 绝不当作附件为空上传，直接硬终止
            with patch.object(mi.dws, "read_records", return_value=[]) as m_rd2, \
                 patch.object(mi, "_media_command_detail") as m_up2:
                with self.assertRaisesRegex(dws.DwsError, "不存在"):
                    mi.attach_pic_with_retry("rec_missing", pic, backoff_delays=(0.01,))
            self.assertEqual(m_rd2.call_count, 1)
            m_up2.assert_not_called()

            # 3) _media_command_detail 遇退出码 5 + 超时文本 -> 返回非网络失败 (False, None)
            with patch.object(mi.dws, "run_process_tree", return_value=subprocess.CompletedProcess([], 5, "", "i/o timeout")), \
                 patch.object(diag, "report_hint"):
                ok_m, net_err = mi._media_command_detail(
                    ["mock"], 10, "上传主图", "ctx", validator=lambda _p: (True, ""), report_error=False,
                )
            self.assertFalse(ok_m)
            self.assertIsNone(net_err)

    def test_import_items_with_retry_stops_hard_on_ambiguous_duplicate_path(self):
        it = mi.VideoItem(Path(r"\\server\Share\KF99880002 (1).mp4"), "KF99880002 (1).mp4", "KF99880002", hit=True)
        f_path = MAIN_FIELD["视频路径"]
        dup_rows = [
            {"recordId": "r_a", "cells": {f_path: it.abs_path}},
            {"recordId": "r_b", "cells": {f_path: it.abs_path}},
        ]
        # 初始读表空 + 抢锁后二次对账空 -> 建行超时 -> 冷却后全表对账命中歧义重复路径 -> 硬停
        with patch.object(mi.dws, "read_table_rows", side_effect=[[], [], dup_rows]), \
             patch.object(mi.dws, "write_rows", side_effect=dws.DwsNetworkError("超时")) as m_write:
            with self.assertRaisesRegex(dws.DwsError, "没有唯一行号"):
                mi.import_items_with_retry([it], dry_run=False, create_cooldown_sec=0.01, backoff_delays=(0.01,))
        self.assertEqual(m_write.call_count, 1)


class WritebackReconcileDiffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))

    def test_batch_write_reviewed_plan_with_retry_only_replays_unaligned_diff(self):
        ts_ms = 1896066000000
        ts_text = batch.dws._cmp_key(ts_ms)
        rows = {"r1": {}, "r2": {}, "r3": {}}
        plan = [{"recordId": rid, "ms": ts_ms, "text": ts_text} for rid in ("r1", "r2", "r3")]
        kw = [("r1", "冬季上新")]
        labels = [("r1", {"tmall": True, "douyin": False})]
        write_calls: list[list[str]] = []

        def _fake_write_rows(records, _table_id, *, allow_write):
            rids = [r["recordId"] for r in records]
            write_calls.append(rids)
            if len(write_calls) == 1:
                for r in records[:2]:
                    rows[r["recordId"]].update(r["cells"])
                raise dws.DwsNetworkError("写排期超时")
            for r in records:
                rows[r["recordId"]].update(r["cells"])
            return {"ok": True, "written": len(records), "created_ids": []}

        def _fake_read_records(ids, _fields, **_kw):
            return [{"recordId": rid, "cells": dict(rows[rid])} for rid in ids]

        with patch.object(activity, "field_id", return_value="kw_fid"), \
             patch.object(dws, "UPDATE_CONFIRM_DELAYS", (0,)), \
             patch.object(dws, "write_rows", side_effect=_fake_write_rows), \
             patch.object(dws, "read_records", side_effect=_fake_read_records):
            res = batch.write_reviewed_plan_with_retry(plan, kw, labels, backoff_delays=(0.01,))

        self.assertTrue(res["verified"])
        self.assertEqual(res["written"], 3)
        self.assertEqual(write_calls, [["r1", "r2", "r3"], ["r3"]])

    def test_content_review_save_with_retry_only_replays_unaligned_diff(self):
        ft, fb = MAIN_FIELD["标题"], MAIN_FIELD["正文"]
        rows = {"c1": {}, "c2": {}, "c3": {}}
        items = [
            {"recordId": "c1", "标题": "标题1", "正文": "正文1"},
            {"recordId": "c2", "标题": "标题2", "正文": "正文2"},
            {"recordId": "c3", "标题": "标题3", "正文": "正文3"},
        ]
        write_calls: list[list[str]] = []

        def _fake_write_rows(records, _table_id, *, allow_write):
            rids = [r["recordId"] for r in records]
            write_calls.append(rids)
            if len(write_calls) == 1:
                rows["c1"].update(records[0]["cells"])
                raise dws.DwsNetworkError("保存断网")
            for r in records:
                rows[r["recordId"]].update(r["cells"])
            return {"ok": True, "written": len(records), "created_ids": []}

        def _fake_read_records(ids, _fields, **_kw):
            return [{"recordId": rid, "cells": dict(rows[rid])} for rid in ids]

        with patch.object(dws, "UPDATE_CONFIRM_DELAYS", (0,)), \
             patch.object(dws, "write_rows", side_effect=_fake_write_rows), \
             patch.object(dws, "read_records", side_effect=_fake_read_records):
            res = content_review.save_with_retry(items, backoff_delays=(0.01,))

        self.assertTrue(res["verified"])
        self.assertEqual(res["written"], 3)
        self.assertEqual(write_calls, [["c1", "c2", "c3"], ["c2", "c3"]])
        self.assertEqual(rows["c3"][ft], "标题3")
        self.assertEqual(rows["c3"][fb], "正文3")

    def test_updater_p0_04_hard_cooldown_and_p2_duplicate_kuanhao_block(self):
        xlsx = self.tmp / "taobao.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["商品ID", "1:1主图1", "标题", "商家编码"])
        ws.append(["TB1", "https://img/1.jpg", "连衣裙1", "KF900001"])
        ws.append(["TB2", "https://img/2.jpg", "连衣裙2", "KF900002"])
        ws.append(["TB3", "https://img/3.jpg", "连衣裙3", "KF900003"])
        wb.save(xlsx)
        wb.close()

        cat_csv = self.tmp / "shop_catalog_api.csv"
        cat_csv.write_text(
            "outer_id,product_id,name,price,pic,sell_num\n"
            "KF900001,DY1,抖店裙1,99,https://p/1.jpg,10\n"
            "KF900002,DY2,抖店裙2,99,https://p/2.jpg,20\n"
            "KF900003,DY3,抖店裙3,99,https://p/3.jpg,30\n",
            encoding="utf-8-sig",
        )

        # 1) 路径 4：新增行超时后在冷却期内点 retry_now，绝不提前发起二次 write_map_rows
        map_store: list[dict] = []
        seq = [0]
        write_khs: list[list[str]] = []
        write_ts: list[float] = []
        timeout_ts = [0.0]
        retry_ev = threading.Event()
        cooldown = 0.22

        def _fake_write_map_rows(rows, *, allow_write=True):
            write_ts.append(time.monotonic())
            khs = [r["cells"][MAP_FIELD["款号"]] for r in rows]
            write_khs.append(khs)
            if len(write_khs) == 1:
                seq[0] += 1
                map_store.append({"recordId": f"m{seq[0]}", "cells": dict(rows[0]["cells"])})
                timeout_ts[0] = time.monotonic()
                raise dws.DwsNetworkError("写对照表超时")
            created_ids = []
            for r in rows:
                seq[0] += 1
                rid = f"m{seq[0]}"
                map_store.append({"recordId": rid, "cells": dict(r["cells"])})
                created_ids.append(rid)
            return {"ok": True, "written": len(rows), "created_ids": created_ids}

        stop_spam = threading.Event()
        t_spam = threading.Thread(target=lambda: [retry_ev.set() or time.sleep(0.03) for _ in iter(lambda: not stop_spam.is_set(), False)])
        t_spam.start()
        try:
            with patch.object(updater, "CATALOG_CSV", cat_csv), \
                 patch.object(updater, "PENDING_CSV", self.tmp / "pending.csv"), \
                 patch.object(updater, "UPDATE_LOG", self.tmp / "update.log"), \
                 patch.object(updater.dws, "auth_status", return_value={"authenticated": True}), \
                 patch.object(updater.dws, "read_records", return_value=[]), \
                 patch.object(updater.pmc, "read_rows_raw", side_effect=lambda: list(map_store)), \
                 patch.object(updater.pmc, "prime_cache_from_rows"), \
                 patch.object(updater.pmc, "invalidate_cache"), \
                 patch.object(updater.pmc, "invalidate_sales_cache"), \
                 patch.object(updater.pmc, "write_map_rows", side_effect=_fake_write_map_rows), \
                 patch("shopmap.catalog.scrape_catalog", return_value=[]) as m_scrape:
                rep = updater.update_with_retry(
                    xlsx,
                    retry_now_event=retry_ev,
                    create_cooldown_sec=cooldown,
                    backoff_delays=(0.05,),
                )
        finally:
            stop_spam.set()
            t_spam.join()

        self.assertTrue(rep["ok"])
        self.assertEqual(rep["after"], 3)
        self.assertEqual(m_scrape.call_count, 1)
        self.assertEqual(write_khs, [["KF900001", "KF900002", "KF900003"], ["KF900002", "KF900003"]])
        self.assertGreaterEqual(write_ts[1] - timeout_ts[0], cooldown - 0.02)

        # 2) P2：对照表存在重复款号歧义 -> 立即阻断自动写入
        dup_map = [
            {"recordId": "dup1", "cells": {MAP_FIELD["款号"]: "KF900001"}},
            {"recordId": "dup2", "cells": {MAP_FIELD["款号"]: "kf900001"}},
        ]
        with patch.object(updater, "CATALOG_CSV", cat_csv), \
             patch.object(updater, "UPDATE_LOG", self.tmp / "update_dup.log"), \
             patch.object(updater.dws, "auth_status", return_value={"authenticated": True}), \
             patch.object(updater.pmc, "read_rows_raw", return_value=dup_map), \
             patch.object(updater.pmc, "write_map_rows") as m_wdup:
            with self.assertRaisesRegex(dws.DwsError, "重复款号"):
                updater.update_with_retry(xlsx, create_cooldown_sec=0.01, backoff_delays=(0.01,))
        m_wdup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
