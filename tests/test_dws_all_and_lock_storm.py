# -*- coding: utf-8 -*-
"""全面静默单测：dws 单进程 --all 治理、4 次退避重试、DwsNetworkError 脱敏诊断、
map_client 6 列窄查与新鲜窗缓存、updater O(1) 分批回读与预热、gui done 去抢锁、recheck 180s+3 列初筛。"""
from __future__ import annotations

import json
import queue
import subprocess
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from shopmap import diag, dws_client as dws, gui, map_client as pmc, material_importer as mi, theme, updater
from shopmap.publish import recheck
from shopmap.settings import MAIN_FIELD, MAP_FIELD, MAP_TABLE_ID


_ALL_HELP_BYTES = (
    b"Flags:\n"
    b"      --all                 auto page all\n"
    b"      --limit int           page size\n"
    b"      --page-limit int      max pages\n"
    b"Global Flags:\n"
    b"      --proxy string        proxy mode\n"
    b"      --timeout int         http timeout\n"
)

_LEGACY_HELP_BYTES = (
    b"Flags:\n"
    b"      --page-size int       page size\n"
    b"Global Flags:\n"
    b"      --timeout int         http timeout\n"
)


def _make_map_row(kh: str, tb: str = "TB1", dy: str = "DY1", note: str = "自动匹配", rid: str | None = None) -> dict:
    return {
        "recordId": rid or f"rec_{kh}_{dy}",
        "cells": {
            MAP_FIELD["款号"]: kh,
            MAP_FIELD["光合商品ID"]: tb,
            MAP_FIELD["抖音商品ID"]: dy,
            MAP_FIELD["商品标题"]: f"标题-{kh}",
            MAP_FIELD["小黄车标题"]: f"小黄车-{kh}",
            MAP_FIELD["多ID区分依据"]: note,
        },
    }


class DwsAllAndRetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.fake_exe = self.tmp / "dws.exe"
        self.fake_exe.write_bytes(b"fake-dws-binary")
        dws._probe_cli_flags.cache_clear()
        dws._probe_query_flags.cache_clear()
        dws._probe_cli_version.cache_clear()

    def tearDown(self):
        dws._probe_cli_flags.cache_clear()
        dws._probe_query_flags.cache_clear()
        dws._probe_cli_version.cache_clear()

    def _mock_cli_subprocess(self, query_responses, *, help_bytes=_ALL_HELP_BYTES, version_text="dws version v1.0.71\n"):
        seen_cmds: list[list[str]] = []
        resp_iter = iter(query_responses)

        def fake_subproc(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            if "--help" in cmd:
                return subprocess.CompletedProcess(cmd, 0, help_bytes, b"")
            if "--version" in cmd:
                return subprocess.CompletedProcess(cmd, 0, version_text, "")
            item = next(resp_iter)
            if isinstance(item, BaseException):
                raise item
            return item

        return seen_cmds, fake_subproc

    def test_read_table_rows_uses_single_process_all_and_relaxes_http_timeout_to_90(self):
        ok_payload = json.dumps({
            "data": {
                "complete": True,
                "hasMore": False,
                "fetchedCount": 2,
                "pages": 1,
                "records": [{"recordId": "r1", "cells": {}}, {"recordId": "r2", "cells": {}}],
            }
        })
        seen_cmds, fake_subproc = self._mock_cli_subprocess([
            subprocess.CompletedProcess([], 0, ok_payload, ""),
        ])
        with patch.object(dws, "dws_binary", return_value=str(self.fake_exe)), \
             patch.object(dws.subprocess, "run", side_effect=fake_subproc):
            rows = dws.read_table_rows("tbl_map", page_size=100, field_ids=["f1", "f2"], timeout=180)

        self.assertEqual([r["recordId"] for r in rows], ["r1", "r2"])
        query_cmds = [c for c in seen_cmds if "--help" not in c and "--version" not in c]
        self.assertEqual(len(query_cmds), 1)
        cmd = query_cmds[0]
        self.assertIn("--all", cmd)
        self.assertEqual(cmd[cmd.index("--page-limit") + 1], "0")
        self.assertEqual(cmd[cmd.index("--limit") + 1], "100")
        self.assertEqual(cmd[cmd.index("--field-ids") + 1], "f1,f2")
        self.assertEqual(cmd[cmd.index("--timeout") + 1], "90")
        self.assertEqual(cmd[cmd.index("--proxy") + 1], "direct")

    def test_read_table_rows_all_normalizes_empty_table_null_records_and_blocks_incomplete(self):
        # 1) 空表合法 null 归一为 []
        empty_ok = json.dumps({
            "data": {"complete": True, "hasMore": False, "fetchedCount": 0, "pages": 1, "records": None}
        })
        # 2) complete=False 严禁当全表返回
        incomplete_complete_false = json.dumps({
            "data": {"complete": False, "hasMore": False, "fetchedCount": 1, "records": [{"recordId": "r1"}]}
        })
        # 3) hasMore=True 严禁当全表返回
        incomplete_has_more = json.dumps({
            "data": {"complete": True, "hasMore": True, "fetchedCount": 1, "records": [{"recordId": "r1"}]}
        })
        # 4) records=None 但 fetchedCount != 0 必须报错
        bad_null = json.dumps({
            "data": {"complete": True, "hasMore": False, "fetchedCount": 3, "records": None}
        })
        _, fake_subproc = self._mock_cli_subprocess([
            subprocess.CompletedProcess([], 0, empty_ok, ""),
            subprocess.CompletedProcess([], 0, incomplete_complete_false, ""),
            subprocess.CompletedProcess([], 0, incomplete_has_more, ""),
            subprocess.CompletedProcess([], 0, bad_null, ""),
        ])
        with patch.object(dws, "dws_binary", return_value=str(self.fake_exe)), \
             patch.object(dws.subprocess, "run", side_effect=fake_subproc):
            self.assertEqual(dws.read_table_rows("tbl_empty"), [])
            with self.assertRaises(dws.DwsError):
                dws.read_table_rows("tbl_inc1")
            with self.assertRaises(dws.DwsError):
                dws.read_table_rows("tbl_inc2")
            with self.assertRaises(dws.DwsError):
                dws.read_table_rows("tbl_bad_null")

    def test_read_table_rows_all_resumes_from_partial_cursor_and_deduplicates(self):
        partial_err = json.dumps({
            "error": {
                "category": "internal",
                "code": 1,
                "message": "[MCP_TOOL_ERROR] Hsf error",
                "details": {
                    "incomplete_result": {
                        "complete": False,
                        "hasMore": True,
                        "cursor": "cur_page_2",
                        "fetchedCount": 2,
                        "records": [{"recordId": "r1", "cells": {}}, {"recordId": "r2", "cells": {}}],
                    }
                },
            }
        })
        resume_ok = json.dumps({
            "data": {
                "complete": True,
                "hasMore": False,
                "fetchedCount": 2,
                "records": [{"recordId": "r2", "cells": {}}, {"recordId": "r3", "cells": {}}],
            }
        })
        sleeps: list[float] = []
        seen_cmds, fake_subproc = self._mock_cli_subprocess([
            subprocess.CompletedProcess([], 1, "", partial_err),
            subprocess.CompletedProcess([], 0, resume_ok, ""),
        ])
        with patch.object(dws, "dws_binary", return_value=str(self.fake_exe)), \
             patch.object(dws.subprocess, "run", side_effect=fake_subproc), \
             patch.object(dws.time, "sleep", side_effect=sleeps.append):
            rows = dws.read_table_rows("tbl_resume")

        self.assertEqual([r["recordId"] for r in rows], ["r1", "r2", "r3"])
        query_cmds = [c for c in seen_cmds if "--help" not in c and "--version" not in c]
        self.assertEqual(len(query_cmds), 2)
        self.assertNotIn("--cursor", query_cmds[0])
        self.assertEqual(query_cmds[1][query_cmds[1].index("--cursor") + 1], "cur_page_2")
        self.assertEqual(sleeps, [1.5])

    def test_read_table_rows_all_resets_from_page1_on_invalid_cursor_or_snapshot_changed(self):
        for err_code in ("INVALID_CURSOR", "CURSOR_SNAPSHOT_CHANGED"):
            with self.subTest(err_code=err_code):
                dws._probe_cli_flags.cache_clear()
                dws._probe_query_flags.cache_clear()
                partial_err = json.dumps({
                    "error": {
                        "category": "internal",
                        "code": 1,
                        "message": "temporary failure",
                        "details": {
                            "incomplete_result": {
                                "complete": False,
                                "hasMore": True,
                                "cursor": "stale_cur",
                                "records": [{"recordId": "stale_r1"}],
                            }
                        },
                    }
                })
                cursor_err = json.dumps({
                    "error": {
                        "category": "api",
                        "code": 1,
                        "message": f"cursor expired (code: {err_code})",
                    }
                })
                fresh_ok = json.dumps({
                    "data": {
                        "complete": True,
                        "hasMore": False,
                        "fetchedCount": 2,
                        "records": [{"recordId": "fresh_1"}, {"recordId": "fresh_2"}],
                    }
                })
                seen_cmds, fake_subproc = self._mock_cli_subprocess([
                    subprocess.CompletedProcess([], 1, "", partial_err),
                    subprocess.CompletedProcess([], 1, "", cursor_err),
                    subprocess.CompletedProcess([], 0, fresh_ok, ""),
                ])
                sleeps: list[float] = []
                with patch.object(dws, "dws_binary", return_value=str(self.fake_exe)), \
                     patch.object(dws.subprocess, "run", side_effect=fake_subproc), \
                     patch.object(dws.time, "sleep", side_effect=sleeps.append):
                    rows = dws.read_table_rows("tbl_reset")

                # stale_r1 已被彻底清空，只返回从第 1 页重查后的最新全表
                self.assertEqual([r["recordId"] for r in rows], ["fresh_1", "fresh_2"])
                query_cmds = [c for c in seen_cmds if "--help" not in c and "--version" not in c]
                self.assertEqual(len(query_cmds), 3)
                self.assertNotIn("--cursor", query_cmds[0])
                self.assertEqual(query_cmds[1][query_cmds[1].index("--cursor") + 1], "stale_cur")
                self.assertNotIn("--cursor", query_cmds[2])
                self.assertEqual(sleeps, [1.5, 3.5])

    def test_max_pages_disables_all_and_keeps_30s_http_timeout(self):
        page1 = json.dumps({"data": {"records": [{"recordId": "p1"}], "nextCursor": "c2"}})
        seen_cmds, fake_subproc = self._mock_cli_subprocess([
            subprocess.CompletedProcess([], 0, page1, ""),
        ])
        with patch.object(dws, "dws_binary", return_value=str(self.fake_exe)), \
             patch.object(dws.subprocess, "run", side_effect=fake_subproc):
            rows = dws.read_table_rows("tbl_probe", page_size=1, max_pages=1, timeout=180)
        self.assertEqual(rows, [{"recordId": "p1"}])
        query_cmds = [c for c in seen_cmds if "--help" not in c and "--version" not in c]
        self.assertEqual(len(query_cmds), 1)
        self.assertNotIn("--all", query_cmds[0])
        self.assertEqual(query_cmds[0][query_cmds[0].index("--page-size") + 1], "1")
        self.assertEqual(query_cmds[0][query_cmds[0].index("--timeout") + 1], "30")

    def test_legacy_cli_and_missing_mock_path_fall_back_to_cursor_paging(self):
        p1 = json.dumps({"data": {"records": [{"recordId": "a"}], "nextCursor": "c2"}})
        p2 = json.dumps({"data": {"records": [{"recordId": "b"}]}})
        # 1) 旧版真实 CLI（无 --all）
        seen_cmds, fake_subproc = self._mock_cli_subprocess(
            [subprocess.CompletedProcess([], 0, p1, ""), subprocess.CompletedProcess([], 0, p2, "")],
            help_bytes=_LEGACY_HELP_BYTES,
        )
        with patch.object(dws, "dws_binary", return_value=str(self.fake_exe)), \
             patch.object(dws.subprocess, "run", side_effect=fake_subproc):
            rows = dws.read_table_rows("tbl_legacy")
        self.assertEqual([r["recordId"] for r in rows], ["a", "b"])
        query_cmds = [c for c in seen_cmds if "--help" not in c and "--version" not in c]
        self.assertEqual(len(query_cmds), 2)
        self.assertTrue(all("--all" not in c and "--page-size" in c for c in query_cmds))

        # 2) mock 路径（磁盘不存在）
        with patch.object(dws, "dws_binary", return_value="mock-dws.exe"), \
             patch.object(dws.subprocess, "run", side_effect=[
                 subprocess.CompletedProcess([], 0, p1, ""),
                 subprocess.CompletedProcess([], 0, p2, ""),
             ]) as mock_run:
            rows2 = dws.read_table_rows("tbl_mock")
        self.assertEqual([r["recordId"] for r in rows2], ["a", "b"])
        self.assertEqual(mock_run.call_count, 2)
        self.assertNotIn("--all", mock_run.call_args_list[0].args[0])

    def test_connection_and_transient_read_retries_use_4_attempts_1_5_3_5_7_0_and_write_never_retries(self):
        # 1) 只读连接超时：4 次尝试 + 退避 [1.5, 3.5, 7.0]，且真实文件附 CLI 版本诊断
        seen_cmds, fake_subproc = self._mock_cli_subprocess(
            [subprocess.CompletedProcess([], 1, "", "dial tcp: i/o timeout")] * 4,
            version_text="dws version v1.0.71 (abc, 2026-12-03)\n",
        )
        sleeps: list[float] = []
        with patch.object(dws, "dws_binary", return_value=str(self.fake_exe)), \
             patch.object(dws.subprocess, "run", side_effect=fake_subproc), \
             patch.object(dws.time, "sleep", side_effect=sleeps.append):
            with self.assertRaises(dws.DwsNetworkError) as ctx:
                dws.run(["aitable", "record", "query"])
        self.assertEqual(sleeps, [1.5, 3.5, 7.0])
        self.assertIn("尝试 4/4", ctx.exception.request_diagnostic)
        self.assertIn("CLI dws.exe(v1.0.71)", ctx.exception.request_diagnostic)
        self.assertTrue(ctx.exception.request_diagnostic.startswith("dws：aitable record query；只读；"))

        # 2) 写操作保持 attempts=1，http_timeout=60，绝不盲重
        dws._probe_cli_flags.cache_clear()
        seen_w, fake_w = self._mock_cli_subprocess([
            subprocess.CompletedProcess([], 1, "", json.dumps({
                "error": {"category": "internal", "code": 1, "message": "Hsf error"}
            })),
        ])
        w_sleeps: list[float] = []
        with patch.object(dws, "dws_binary", return_value=str(self.fake_exe)), \
             patch.object(dws.subprocess, "run", side_effect=fake_w), \
             patch.object(dws.time, "sleep", side_effect=w_sleeps.append):
            with self.assertRaises(dws.DwsError) as w_ctx:
                dws.run(["aitable", "record", "create"], allow_write=True)
        write_cmds = [c for c in seen_w if "--help" not in c and "--version" not in c]
        self.assertEqual(len(write_cmds), 1)
        self.assertEqual(write_cmds[0][write_cmds[0].index("--timeout") + 1], "60")
        self.assertEqual(w_sleeps, [])
        self.assertIn("尝试 1/1", w_ctx.exception.request_diagnostic)


class DiagNetworkPayloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(diag, "log_dir", return_value=self.tmp))
        self.enterContext(patch.object(diag, "_desktop_folder", return_value=self.tmp))
        self.enterContext(patch.object(diag, "_last_report_folder", None))

    def test_dws_network_error_with_payload_appends_sanitized_summary_without_leaking_secrets(self):
        payload = {
            "error": {
                "code": "GATEWAY_TIMEOUT",
                "category": "network",
                "reason": "request_timeout",
                "stage": "request",
                "http_status": 504,
                "cause": (
                    "Post https://mcp-secret.example.com/server/tok_abc123?token=MY_SECRET "
                    "店铺机密名 SKU88888 (code: UPSTREAM_GATEWAY_BUSY) context deadline exceeded"
                ),
            }
        }
        exc = dws.DwsNetworkError("查询钉钉表格：等待钉钉服务响应超时。这一次调用是只读查询。", payload)
        msg = diag._report_message(exc)
        for must_have in (
            "查询钉钉表格：等待钉钉服务响应超时",
            "错误码 GATEWAY_TIMEOUT",
            "阶段 request",
            "HTTP 504",
            "子码 UPSTREAM_GATEWAY_BUSY",
            "原始回执未收录",
        ):
            self.assertIn(must_have, msg)
        for secret in ("mcp-secret.example.com", "tok_abc123", "MY_SECRET", "店铺机密名", "SKU88888"):
            self.assertNotIn(secret, msg)

        hint = diag.report_hint("扫描对照表失败", exc)
        report_file = Path(hint.split("错误日志：", 1)[1])
        body = report_file.read_text(encoding="utf-8-sig")
        self.assertIn("阶段 request", body)
        self.assertIn("HTTP 504", body)
        for secret in ("mcp-secret.example.com", "tok_abc123", "MY_SECRET", "店铺机密名", "SKU88888"):
            self.assertNotIn(secret, body)


class MapClientNarrowAndFreshWindowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.cache_file = self.tmp / "product_map_cache.json"
        self.enterContext(patch.object(pmc, "CACHE_PATH", self.cache_file))
        self.enterContext(patch.object(pmc, "work_dir", return_value=self.tmp))
        self._orig_cache = pmc._cache
        self._orig_sales = pmc._sales_cache
        pmc._cache = None
        pmc._sales_cache = None

    def tearDown(self):
        pmc._cache = self._orig_cache
        pmc._sales_cache = self._orig_sales

    def test_six_field_narrow_query_and_prime_cache_from_rows(self):
        self.assertEqual(
            pmc.MAP_READ_FIELDS,
            [MAP_FIELD[k] for k in ("款号", "光合商品ID", "抖音商品ID", "商品标题", "小黄车标题", "多ID区分依据")],
        )
        self.assertEqual(len(pmc.MAP_READ_FIELDS), 6)
        self.assertNotIn(MAP_FIELD["标题"], pmc.MAP_READ_FIELDS)

        rows = [_make_map_row(" kf95452332 ", tb="TB1", dy="DY1")]
        with patch.object(pmc.dws, "read_table_rows", return_value=rows) as read_mock:
            raw = pmc.read_rows_raw()
            self.assertEqual(raw, rows)
            data = pmc.load_map(refresh=True)
            self.assertIn("KF95452332", data["entries"])
        for call in read_mock.call_args_list:
            self.assertEqual(call.kwargs.get("field_ids"), pmc.MAP_READ_FIELDS)

        # prime_cache_from_rows 同时预热内存与磁盘缓存
        pmc.invalidate_cache()
        self.assertIsNone(pmc._cache)
        self.assertFalse(self.cache_file.exists())
        primed = pmc.prime_cache_from_rows([_make_map_row("KF888888", tb="TB8", dy="DY8")])
        self.assertIn("KF888888", primed["entries"])
        self.assertIs(pmc._cache, primed)
        self.assertTrue(self.cache_file.is_file())
        disk = json.loads(self.cache_file.read_text(encoding="utf-8"))
        self.assertIn("KF888888", disk["entries"])

    def test_load_map_min_age_window_and_refresh_failure_never_falls_back_to_stale_cache(self):
        now = [2000.0]
        rows_v1 = [_make_map_row("KF100001", tb="TB1", dy="DY1")]
        rows_v2 = [_make_map_row("KF100001", tb="TB2", dy="DY2")]
        calls = [0]

        def fake_read(*_a, **_kw):
            calls[0] += 1
            return rows_v1 if calls[0] == 1 else rows_v2

        with patch.object(pmc.dws, "read_table_rows", side_effect=fake_read), \
             patch.object(pmc.time, "time", side_effect=lambda: now[0]):
            pmc.prime_cache_from_rows(rows_v1)
            # 10s 内（<= 15s）直接复用内存新鲜快照，0 次拉表
            now[0] += 10.0
            d_hit = pmc.load_map(refresh=True, min_age_sec=15.0)
            self.assertEqual(calls[0], 0)
            self.assertEqual(d_hit["entries"]["KF100001"]["光合商品ID"], "TB1")

            # 清空内存但磁盘仍在 15s 内：复用磁盘新鲜快照，0 次拉表
            pmc._cache = None
            d_disk = pmc.load_map(refresh=True, min_age_sec=15.0)
            self.assertEqual(calls[0], 0)
            self.assertEqual(d_disk["entries"]["KF100001"]["光合商品ID"], "TB1")

            # 默认 load_map(refresh=True)（min_age_sec=0）必须立刻强刷
            d_force = pmc.load_map(refresh=True)
            self.assertEqual(calls[0], 1)
            self.assertEqual(d_force["entries"]["KF100001"]["光合商品ID"], "TB1")

            # 超过 15s 窗口后，refresh=True + min_age_sec=15 必须执行强刷拿到 v2
            now[0] += 16.0
            d_v2 = pmc.load_map(refresh=True, min_age_sec=15.0)
            self.assertEqual(calls[0], 2)
            self.assertEqual(d_v2["entries"]["KF100001"]["光合商品ID"], "TB2")

        # 强刷失败时必须直接抛异常，绝不静默返回旧缓存
        now[0] += 20.0
        with patch.object(pmc.dws, "read_table_rows", side_effect=dws.DwsNetworkError("钉钉超时")), \
             patch.object(pmc.time, "time", side_effect=lambda: now[0]):
            with self.assertRaises(dws.DwsNetworkError):
                pmc.load_map(refresh=True, min_age_sec=15.0)
            with self.assertRaises(dws.DwsNetworkError):
                pmc.load_map(refresh=True)

    def test_resolve_goods_reuses_fresh_15s_cache_and_refreshes_after_window(self):
        now = [5000.0]
        items = [mi.VideoItem(self.tmp / "KF100001.mp4", "KF100001.mp4", kuanhao="KF100001")]
        rows_v1 = [_make_map_row("KF100001", tb="TB1", dy="DY1")]
        rows_v2 = [_make_map_row("KF100001", tb="TB_NEW", dy="DY_NEW")]
        with patch.object(pmc.time, "time", side_effect=lambda: now[0]):
            pmc.prime_cache_from_rows(rows_v1)
            now[0] += 5.0
            with patch.object(pmc.dws, "read_table_rows", side_effect=AssertionError("15s 内不应重拉")):
                res1 = mi.resolve_goods(items, refresh=True)
            self.assertEqual(res1["KF100001"]["entry"]["光合商品ID"], "TB1")

            now[0] += 20.0
            with patch.object(pmc.dws, "read_table_rows", return_value=rows_v2) as read_mock:
                res2 = mi.resolve_goods(items, refresh=True)
            read_mock.assert_called_once()
            self.assertEqual(res2["KF100001"]["entry"]["光合商品ID"], "TB_NEW")


class UpdaterGuiAndRecheckLockStormTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(updater, "UPDATE_LOG", self.tmp / "update.log"))
        self.enterContext(patch.object(updater, "PENDING_CSV", self.tmp / "pending.csv"))
        self.enterContext(patch.object(pmc, "CACHE_PATH", self.tmp / "product_map_cache.json"))
        self.enterContext(patch.object(pmc, "work_dir", return_value=self.tmp))
        self._orig_cache = pmc._cache
        pmc._cache = None

    def tearDown(self):
        pmc._cache = self._orig_cache

    def test_updater_batches_use_read_records_instead_of_full_scan_and_primes_cache_at_end(self):
        # 2 条新增 + 1 条更新，WRITE_CHUNK=1 → 共 3 批写入
        taobao = {
            "KF100001": {"tb": "TB1", "title": "新1"},
            "KF100002": {"tb": "TB2", "title": "新2"},
            "KF100003": {"tb": "TB3", "title": "改3"},
        }
        catalog = {
            "KF100001": [{"id": "DY1", "title": "新1", "price": "99", "pic": "", "sell": 10}],
            "KF100002": [{"id": "DY2", "title": "新2", "price": "99", "pic": "", "sell": 10}],
            "KF100003": [{"id": "DY3_NEW", "title": "改3", "price": "99", "pic": "", "sell": 10}],
        }
        before_rows = [_make_map_row("KF100003", tb="TB3", dy="DY3_OLD", rid="rec_exist_3")]
        after_rows = [
            _make_map_row("KF100001", tb="TB1", dy="DY1", rid="rec_new_1"),
            _make_map_row("KF100002", tb="TB2", dy="DY2", rid="rec_new_2"),
            _make_map_row("KF100003", tb="TB3", dy="DY3_NEW", rid="rec_exist_3"),
        ]
        created_seq = iter(["rec_new_1", "rec_new_2"])

        def fake_write(batch_rows, allow_write=True):
            cids = [next(created_seq) for r in batch_rows if not r.get("recordId")]
            return {"ok": True, "written": len(batch_rows), "created_ids": cids}

        with patch.object(updater.dws, "WRITE_CHUNK", 1), \
             patch.object(updater.dws, "auth_status", return_value={"authenticated": True}), \
             patch.object(updater, "read_taobao_source", return_value=taobao), \
             patch("shopmap.catalog.scrape_catalog", return_value=[]), \
             patch.object(updater, "read_catalog", return_value=catalog), \
             patch.object(updater.pmc, "read_rows_raw", side_effect=[before_rows, after_rows]) as raw_mock, \
             patch.object(updater.pmc, "write_map_rows", side_effect=fake_write) as write_mock, \
             patch.object(updater.dws, "read_records", return_value=[]) as read_rec_mock:
            rep = updater.update(self.tmp / "tb.xlsx", dry_run=False)

        self.assertTrue(rep["ok"])
        self.assertEqual(rep["before"], 1)
        self.assertEqual(rep["after"], 3)
        self.assertEqual(rep["src_count"], 3)
        self.assertEqual(write_mock.call_count, 3)
        # 全表拉取仅 2 次（更新前 1 次 + 末尾核对 1 次），写表循环内 0 次扫全表
        self.assertEqual(raw_mock.call_count, 2)
        # 每批写后仅做精准 read_records 窄读回（3 批共 3 次）
        self.assertEqual(read_rec_mock.call_count, 3)
        queried_ids = [c.args[0] for c in read_rec_mock.call_args_list]
        self.assertEqual(queried_ids, [["rec_new_1"], ["rec_new_2"], ["rec_exist_3"]])
        for c in read_rec_mock.call_args_list:
            self.assertEqual(c.kwargs.get("field_ids"), pmc.MAP_READ_FIELDS)
            self.assertEqual(c.kwargs.get("table_id"), MAP_TABLE_ID)

        # 末尾核对已同时预热内存与磁盘缓存，后续 15s 内刷新 0 次再拉表
        self.assertIsNotNone(pmc._cache)
        self.assertIn("KF100001", pmc._cache["entries"])
        self.assertTrue((self.tmp / "product_map_cache.json").is_file())
        with patch.object(pmc.dws, "read_table_rows", side_effect=AssertionError("末尾已预热不应重拉")):
            loaded = pmc.load_map(refresh=True, min_age_sec=15.0)
        self.assertEqual(len(loaded["entries"]), 3)

    def test_gui_done_refreshes_counts_directly_without_spawning_load_counts(self):
        step = gui.MapStep.__new__(gui.MapStep)
        step.q = queue.Queue()
        step.running = True
        step.btn_run = MagicMock()
        step.app = MagicMock()
        step.app.after = MagicMock()
        step._cells = [(MagicMock(), MagicMock()) for _ in range(4)]
        step._load_counts = MagicMock(side_effect=AssertionError("done 后严禁再调 _load_counts 抢锁"))
        step.q.put(("done", {"after": 2555, "src_count": 1200}))

        with patch.object(mi, "catalog_pics", return_value={"K1": "u1", "K2": "u2"}):
            step._poll()

        self.assertFalse(step.running)
        step._load_counts.assert_not_called()
        step._cells[0][0].configure.assert_called_with(text="淘宝源表 1200 行")
        step._cells[1][0].configure.assert_called_with(text="现有对应表 2555 行")
        step._cells[2][0].configure.assert_called_with(text="抖店商品 2 个")

    def test_recheck_startup_delay_is_180s_and_initial_scan_uses_3_fields_then_hydrates_hit(self):
        self.assertEqual(recheck.RECHECK_STARTUP_DELAY_SEC, 180.0)
        self.assertEqual(recheck.RECHECK_POST_PUBLISH_DELAY_SEC, 10.0)

        from shopmap.process_state import ProcessState

        narrow_rows = [
            {
                "recordId": "r_skip",
                "cells": {recheck.PF["workid"]: "w_done", recheck.PF["status"]: "成功", recheck.PF["fail"]: ""},
            },
            {
                "recordId": "r_todo",
                "cells": {
                    recheck.PF["workid"]: "",
                    recheck.PF["status"]: "需人工处理",
                    recheck.PF["fail"]: recheck.ex._VERIFY_HINT + "暂未找到",
                },
            },
        ]
        full_todo = {
            "recordId": "r_todo",
            "cells": {
                recheck.PF["workid"]: "",
                recheck.PF["status"]: "需人工处理",
                recheck.PF["fail"]: recheck.ex._VERIFY_HINT + "暂未找到",
                MAIN_FIELD["标题"]: "测试标题",
                MAIN_FIELD["定时发布"]: "2026-12-28 11:00",
            },
        }
        state = ProcessState(self.tmp)
        with patch.object(recheck, "log_dir", return_value=self.tmp), \
             patch.object(recheck.ex.dws, "read_rows", return_value=narrow_rows) as read_rows_mock, \
             patch.object(recheck.dws_client, "read_records", return_value=[full_todo]) as read_rec_mock, \
             patch.object(recheck.ex, "lookup_by_title", return_value={"found": False, "reason": "仍未出现"}) as lookup_mock, \
             patch.object(recheck.ex.dws, "write_cells") as write_mock:
            rc = recheck.run_once(state)

        self.assertEqual(rc, 0)
        read_rows_mock.assert_called_once_with(
            field_ids=[recheck.PF["workid"], recheck.PF["status"], recheck.PF["fail"]]
        )
        # 命中待复查窄行后先补拉全列，lookup_by_title 拿到真实标题和排期
        self.assertGreaterEqual(read_rec_mock.call_count, 2)
        self.assertEqual(read_rec_mock.call_args_list[0].args[0], ["r_todo"])
        self.assertEqual(lookup_mock.call_args.args[0], "测试标题")
        self.assertEqual(lookup_mock.call_args.kwargs.get("scheduled"), "2026-12-28 11:00")
        write_mock.assert_called_once()


class ThemeDestroyRaceTests(unittest.TestCase):
    def test_card_configure_and_set_fill_after_canvas_destroy_silent_no_tcl_error(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"无可用 Tk 环境：{exc}")
        root.withdraw()
        cb_errors: list[tuple] = []
        root.report_callback_exception = lambda exc_type, exc, tb: cb_errors.append((exc_type, exc))
        try:
            card = theme.Card(root, pad=8, width=260, height=120)
            card.pack(fill="both", expand=True)
            tk.Label(card.body, text="probe").pack()
            btn = theme.Btn(card.body, "测试按钮")
            btn.pack()
            chip = theme.Chip(card.body, "状态")
            chip.pack()
            head = theme.ListHead(card.body, [("列A", 80), ("列B", 0)])
            head.pack(fill="x")
            root.update_idletasks()

            # 模拟销毁途中内部 Canvas 先于 Card 消失，再收到 <Configure> / set_fill 回调
            card._cv.destroy()
            card._on_cfg()
            card.set_fill(theme.GREEN_SOFT, theme.GREEN)
            card._sync_req()
            card.event_generate("<Configure>")

            # 同步验证 Btn / Chip / ListHead 销毁后重绘均静默无异常
            btn.destroy()
            btn._draw()
            chip.destroy()
            chip._draw()
            head.destroy()
            head._draw()
            root.update_idletasks()
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass
        self.assertEqual(cb_errors, [], f"销毁期回调触发了未捕获异常: {cb_errors!r}")


if __name__ == "__main__":
    unittest.main()
