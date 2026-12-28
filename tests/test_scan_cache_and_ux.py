# -*- coding: utf-8 -*-
"""聚焦测试：商品对照表缓存失效/刷新、第 3 步扫描 runlog 落盘、状态胶囊短因与悬停提示。"""
from __future__ import annotations

import queue
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from shopmap import importer_gui as ig
from shopmap import map_client as pmc
from shopmap import material_importer as mi
from shopmap import runlog
from shopmap import updater
from shopmap.settings import MAP_FIELD


def _make_map_row(kh: str, tb: str = "100001", dy: str = "200001", note: str = "自动匹配") -> dict:
    return {
        "recordId": f"rec_{kh}_{dy}",
        "cells": {
            MAP_FIELD["款号"]: kh,
            MAP_FIELD["光合商品ID"]: tb,
            MAP_FIELD["抖音商品ID"]: dy,
            MAP_FIELD["商品标题"]: f"标题-{kh}",
            MAP_FIELD["小黄车标题"]: f"小黄车-{kh}",
            MAP_FIELD["多ID区分依据"]: note,
        },
    }


class MapClientCacheTests(unittest.TestCase):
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

    def test_memory_cache_respects_ttl_and_invalidate_clears_memory_and_disk(self):
        rows_v1 = [_make_map_row("KF100001", tb="111", dy="222")]
        rows_v2 = [
            _make_map_row("KF100001", tb="111", dy="222"),
            _make_map_row("KF100002", tb="333", dy="444"),
        ]
        now = [1000.0]
        calls = [0]

        def fake_read_rows(_table_id, page_size=100, field_ids=None):
            self.assertEqual(field_ids, pmc.MAP_READ_FIELDS)
            calls[0] += 1
            return rows_v1 if calls[0] == 1 else rows_v2

        with patch.object(pmc.dws, "read_table_rows", side_effect=fake_read_rows), \
             patch.object(pmc.time, "time", side_effect=lambda: now[0]):
            d1 = pmc.load_map()
            self.assertEqual(calls[0], 1)
            self.assertIn("KF100001", d1["entries"])
            self.assertTrue(self.cache_file.is_file())

            # TTL 内命中进程内存缓存，不重新拉表
            now[0] += pmc.CACHE_TTL_SEC - 10
            hit = pmc.lookup("KF100001")
            self.assertTrue(hit["ok"])
            self.assertEqual(calls[0], 1)

            # 超过 TTL 后内存与磁盘缓存均失效，自动拉最新表
            now[0] += 20
            hit2 = pmc.lookup("KF100002")
            self.assertTrue(hit2["ok"])
            self.assertEqual(calls[0], 2)

            # 手动 invalidate_cache() 清空内存并删除磁盘文件，立刻拉最新表
            pmc.invalidate_cache()
            self.assertIsNone(pmc._cache)
            self.assertFalse(self.cache_file.exists())
            pmc.load_map()
            self.assertEqual(calls[0], 3)

    def test_invalidate_sales_cache_reloads_catalog_csv(self):
        csv_path = self.tmp / "shop_catalog_api.csv"
        csv_path.write_text("product_id,sell_num\n9001,10\n", encoding="utf-8-sig")
        self.assertEqual(pmc.sales_index()["9001"], 10)

        csv_path.write_text("product_id,sell_num\n9001,99\n", encoding="utf-8-sig")
        self.assertEqual(pmc.sales_index()["9001"], 10)

        pmc.invalidate_sales_cache()
        self.assertEqual(pmc.sales_index()["9001"], 99)


class UpdaterCacheInvalidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(updater, "UPDATE_LOG", self.tmp / "update.log"))
        self.enterContext(patch.object(updater, "PENDING_CSV", self.tmp / "pending.csv"))

    def _run_update(self, *, dry_run: bool, write_side_effect=None):
        taobao = {"KF100001": {"tb": "TB1", "link": "", "cat": "", "pic": ""}}
        catalog = {"KF100001": [{"id": "DY1", "title": "童装", "price": "99", "pic": "", "sell": 50}]}
        with patch.object(updater.dws, "auth_status", return_value={"authenticated": True}), \
             patch.object(updater, "read_taobao_source", return_value=taobao), \
             patch.object(updater, "read_current_map", return_value={}), \
             patch("shopmap.catalog.scrape_catalog", return_value=[]), \
             patch.object(updater, "read_catalog", return_value=catalog), \
             patch.object(updater.pmc, "write_map_rows",
                          side_effect=write_side_effect or (lambda rows, allow_write=True: {"written": len(rows)})) as w_mock, \
             patch.object(updater.pmc, "invalidate_cache") as inv_mock, \
             patch.object(updater.pmc, "invalidate_sales_cache") as inv_sales_mock:
            rep = updater.update(self.tmp / "tb.xlsx", dry_run=dry_run)
            return rep, w_mock, inv_mock, inv_sales_mock

    def test_update_invalidates_map_cache_on_real_write_not_on_dry_run(self):
        rep, w_mock, inv_mock, inv_sales_mock = self._run_update(dry_run=False)
        self.assertTrue(rep["ok"])
        w_mock.assert_called_once()
        inv_mock.assert_called_once()
        inv_sales_mock.assert_called_once()

        rep_dry, w_dry, inv_dry, inv_sales_dry = self._run_update(dry_run=True)
        self.assertTrue(rep_dry["ok"])
        w_dry.assert_not_called()
        inv_dry.assert_not_called()
        inv_sales_dry.assert_called_once()

    def test_update_still_invalidates_cache_when_later_chunk_fails(self):
        taobao = {f"KF1000{i:02d}": {"tb": f"TB{i}", "link": "", "cat": "", "pic": ""} for i in range(3)}
        catalog = {
            f"KF1000{i:02d}": [{"id": f"DY{i}", "title": "童装", "price": "99", "pic": "", "sell": 10}]
            for i in range(3)
        }
        calls = [0]

        def fail_second(rows, allow_write=True):
            calls[0] += 1
            if calls[0] == 2:
                raise RuntimeError("网络抖动")
            return {"written": len(rows)}

        with patch.object(updater.dws, "WRITE_CHUNK", 1), \
             patch.object(updater.dws, "auth_status", return_value={"authenticated": True}), \
             patch.object(updater, "read_taobao_source", return_value=taobao), \
             patch.object(updater, "read_current_map", return_value={}), \
             patch("shopmap.catalog.scrape_catalog", return_value=[]), \
             patch.object(updater, "read_catalog", return_value=catalog), \
             patch.object(updater.pmc, "write_map_rows", side_effect=fail_second), \
             patch.object(updater.pmc, "invalidate_cache") as inv_mock, \
             patch.object(updater.pmc, "invalidate_sales_cache"):
            with self.assertRaises(RuntimeError):
                updater.update(self.tmp / "tb.xlsx", dry_run=False)
            inv_mock.assert_called_once()


class TaobaoSourceAndPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))

    def _write_xlsx(self, name: str, rows: list[tuple]) -> Path:
        import openpyxl

        p = self.tmp / name
        wb = openpyxl.Workbook()
        ws = wb.active
        for row in rows:
            ws.append(list(row))
        wb.save(p)
        wb.close()
        return p

    def test_read_taobao_source_supports_4col_header_arbitrary_order_legacy_5col_and_rejects_empty(self):
        # 1) 新版 4 列导出格式：[商品ID, 1:1主图1, 标题, 商家编码]
        p4 = self._write_xlsx("tb_4col.xlsx", [
            ("商品ID", "1:1主图1", "标题", "商家编码"),
            (696226574119, "https://img/a.jpg", "上衣A", " xf93100620 "),
            (1011759226707.0, None, "上衣B", "XF93100620"),  # 同编码重复取第一条
            (651885694559, "", "打底袜", "KF913283"),
            (999999999999, "", "无编码行", ""),
        ])
        out4 = updater.read_taobao_source(p4)
        self.assertEqual(set(out4.keys()), {"XF93100620", "KF913283"})
        self.assertEqual(out4["XF93100620"]["tb"], "696226574119")
        self.assertEqual(out4["XF93100620"]["pic"], "https://img/a.jpg")
        self.assertEqual(out4["KF913283"]["tb"], "651885694559")

        # 2) 任意列序 + 兼容别名（商品ID(淘宝) / 商家货号）
        p_any = self._write_xlsx("tb_any.xlsx", [
            ("商家货号", "淘宝类目", "商品ID(淘宝)", "商品链接", "主图"),
            ("NF95308880", "童装/毛衣", "965112986703", "https://item/1", "https://img/1.jpg"),
        ])
        out_any = updater.read_taobao_source(p_any)
        self.assertEqual(out_any["NF95308880"], {
            "tb": "965112986703",
            "link": "https://item/1",
            "cat": "童装/毛衣",
            "pic": "https://img/1.jpg",
            "title": "",
        })

        # 3) 旧 5 列无标准表头兼容回退（0/1/2/3/4）
        p_legacy = self._write_xlsx("tb_legacy5.xlsx", [
            ("Col0", "Col1", "Col2", "Col3", "Col4"),
            ("888001", "https://link", "女童", "https://pic", "KF888001"),
        ])
        out_legacy = updater.read_taobao_source(p_legacy)
        self.assertEqual(out_legacy["KF888001"]["tb"], "888001")
        self.assertEqual(out_legacy["KF888001"]["link"], "https://link")
        self.assertEqual(out_legacy["KF888001"]["pic"], "https://pic")

        # 4) 未知表头且 < 5 列 → 抛 ValueError 并列出实际表头
        p_bad = self._write_xlsx("tb_bad.xlsx", [
            ("列A", "列B", "列C"),
            ("1", "2", "3"),
        ])
        with self.assertRaises(ValueError) as ctx1:
            updater.read_taobao_source(p_bad)
        self.assertIn("列A", str(ctx1.exception))

        # 5) 表头有效但 0 个有效货号 → 必须抛 ValueError，严禁静默返回空字典
        p_zero = self._write_xlsx("tb_zero.xlsx", [
            ("商品ID", "1:1主图1", "标题", "商家编码"),
            (123456, "", "缺编码", ""),
        ])
        with self.assertRaises(ValueError) as ctx2:
            updater.read_taobao_source(p_zero)
        self.assertIn("商家编码", str(ctx2.exception))

    def test_build_plan_backfills_missing_taobao_id_without_touching_manual_or_existing_tb(self):
        taobao = {
            "KF_BACKFILL": {"tb": "TB_NEW_1", "link": "", "cat": "", "pic": ""},
            "KF_MANUAL": {"tb": "TB_NEW_2", "link": "", "cat": "", "pic": ""},
            "KF_EXISTING": {"tb": "TB_OTHER_3", "link": "", "cat": "", "pic": ""},
        }
        catalog = {
            "KF_BACKFILL": [{"id": "DY1", "title": "新标题1", "price": "99", "pic": "", "sell": 10}],
            "KF_MANUAL": [{"id": "DY2", "title": "新标题2", "price": "99", "pic": "", "sell": 10}],
            "KF_EXISTING": [{"id": "DY3", "title": "新标题3", "price": "99", "pic": "", "sell": 10}],
            "KF_STILL_EMPTY": [{"id": "DY4", "title": "新标题4", "price": "99", "pic": "", "sell": 10}],
        }
        current = {
            "KF_BACKFILL": {
                "recordId": "rec1", "kh": "KF_BACKFILL", "tb": "", "dy": "DY1",
                "title": "旧标题1", "xhc": "", "note": "自动匹配-抖店唯一命中（淘宝无对应商品，光合暂不可发）",
                "manual": False,
            },
            "KF_MANUAL": {
                "recordId": "rec2", "kh": "KF_MANUAL", "tb": "", "dy": "DY2",
                "title": "人工标题2", "xhc": "", "note": "人工指定-主推",
                "manual": True,
            },
            "KF_EXISTING": {
                "recordId": "rec3", "kh": "KF_EXISTING", "tb": "TB_OLD_3", "dy": "DY3",
                "title": "旧标题3", "xhc": "", "note": updater.AUTO_NOTE,
                "manual": False,
            },
            "KF_STILL_EMPTY": {
                "recordId": "rec4", "kh": "KF_STILL_EMPTY", "tb": "", "dy": "DY4",
                "title": "旧标题4", "xhc": "", "note": "自动匹配-抖店唯一命中（淘宝无对应商品，光合暂不可发）",
                "manual": False,
            },
        }
        plan = updater.build_plan(taobao, catalog, current)
        self.assertEqual(len(plan["updates"]), 1)
        self.assertEqual(plan["updates"][0], {
            "recordId": "rec1",
            "kh": "KF_BACKFILL",
            "tb": "TB_NEW_1",
            "dy": "DY1",
            "title": "新标题1",
            "note": updater.AUTO_NOTE,
        })
        self.assertEqual(set(plan["unchanged"]), {"KF_MANUAL", "KF_EXISTING", "KF_STILL_EMPTY"})
        self.assertEqual(plan["adds"], [])
        self.assertEqual(plan["manual_changed"], [])


class ResolveGoodsRefreshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(pmc, "CACHE_PATH", self.tmp / "product_map_cache.json"))
        self.enterContext(patch.object(pmc, "work_dir", return_value=self.tmp))
        self._orig_cache = pmc._cache
        self._orig_sales = pmc._sales_cache
        pmc._cache = None
        pmc._sales_cache = None

    def tearDown(self):
        pmc._cache = self._orig_cache
        pmc._sales_cache = self._orig_sales

    def test_resolve_goods_refresh_fetches_table_only_once_for_many_videos_and_kuanhaos(self):
        # 25 个视频、10 个不同款号：先预热超出 15s 新鲜窗口但仍在 300s TTL 内的旧缓存，再传 refresh=True，断言只拉 1 次表且拿到新数据
        pmc._cache = {
            "entries": {"KF100001": {"款号": "KF100001", "光合商品ID": "OLD", "抖音商品ID": "OLD"}},
            "dups": {},
            "conflicts": {},
            "count": 1,
            "fetched_at": time.time() - 30,
        }
        items = [
            mi.VideoItem(self.tmp / f"KF1000{i % 10:02d} ({i}).mp4", f"KF1000{i % 10:02d} ({i}).mp4",
                         kuanhao=f"KF1000{i % 10:02d}")
            for i in range(25)
        ]
        fresh_rows = [_make_map_row(f"KF1000{i:02d}", tb=f"TB{i}", dy=f"DY{i}") for i in range(10)]
        prog = []
        with patch.object(pmc.dws, "read_table_rows", return_value=fresh_rows) as read_mock:
            res = mi.resolve_goods(items, progress=lambda i, n, kh: prog.append((i, n, kh)), refresh=True)

        self.assertEqual(read_mock.call_count, 1)
        self.assertEqual(len(res), 10)
        self.assertEqual(len(prog), 10)
        self.assertEqual(res["KF100001"]["entry"]["光合商品ID"], "TB1")
        self.assertEqual(res["KF100009"]["entry"]["抖音商品ID"], "DY9")

        # 默认 refresh=False 兼容调用：命中刚刷新的内存缓存，0 次网络拉表
        with patch.object(pmc.dws, "read_table_rows", side_effect=AssertionError("不应重新拉表")):
            res_cached = mi.resolve_goods(items)
        self.assertEqual(res_cached["KF100001"]["entry"]["光合商品ID"], "TB1")

    def test_resolve_goods_refresh_skips_fetch_when_no_kuanhao(self):
        items = [mi.VideoItem(self.tmp / "无款号.mp4", "无款号.mp4", kuanhao="")]
        with patch.object(pmc.dws, "read_table_rows", side_effect=AssertionError("无款号不应拉表")):
            res = mi.resolve_goods(items, refresh=True)
        self.assertEqual(res, {})

    def test_refresh_catalog_invalidates_sales_cache(self):
        with patch("shopmap.catalog.scrape_catalog", return_value=[{"product_id": "1"}]), \
             patch.object(mi.pmc, "invalidate_sales_cache") as inv_sales:
            n = mi.refresh_catalog()
        self.assertEqual(n, 1)
        inv_sales.assert_called_once()


class ScanUxAndRunlogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch("shopmap.runlog.log_dir", return_value=self.tmp / "logs"))
        self.enterContext(patch("shopmap.runlog.work_dir", return_value=self.tmp))
        self.enterContext(patch("shopmap.runlog.app_dir", return_value=self.tmp))
        runlog.reset_for_tests()

    def test_status_badge_formats_all_cases_and_preserves_full_annotate_note(self):
        items = [
            mi.VideoItem(self.tmp / "a.mp4", "a.mp4", kuanhao=""),
            mi.VideoItem(self.tmp / "KF100001.mp4", "KF100001.mp4", kuanhao="KF100001"),
            mi.VideoItem(self.tmp / "KF100002.mp4", "KF100002.mp4", kuanhao="KF100002"),
            mi.VideoItem(self.tmp / "KF100003.mp4", "KF100003.mp4", kuanhao="KF100003"),
            mi.VideoItem(self.tmp / "KF100004.mp4", "KF100004.mp4", kuanhao="KF100004"),
            mi.VideoItem(self.tmp / "KF100005.mp4", "KF100005.mp4", kuanhao="KF100005"),
            mi.VideoItem(self.tmp / "KF100006.mp4", "KF100006.mp4", kuanhao="KF100006"),
            mi.VideoItem(self.tmp / "KF100007.mp4", "KF100007.mp4", kuanhao="KF100007"),
        ]
        goods = {
            "KF100001": {"ok": False, "entry": {}, "reason": "款号 KF100001 不在商品对应表里（表里现有 400 个款号），拒绝发布"},
            "KF100002": {"ok": False, "entry": {}, "reason": "商品对应表里款号 KF100002 有 2 条记录（抖音ID：1、2），表本身有歧义，拒绝发布"},
            "KF100003": {"ok": True, "entry": {"光合商品ID": "11", "抖音商品ID": "22"}},
            "KF100004": {"ok": True, "entry": {"光合商品ID": "", "抖音商品ID": "22"}},
            "KF100005": {"ok": True, "entry": {"光合商品ID": "11", "抖音商品ID": ""}},
            "KF100006": {"ok": True, "entry": {"光合商品ID": "", "抖音商品ID": ""}},
            "KF100007": {"ok": False, "entry": {}, "reason": "接口超时无法核对"},
        }
        mi.annotate(items, goods)

        # 保留原有完整 it.note（含【请更新商品对照表】）
        self.assertTrue(items[0].note.startswith(pmc.FIX_HINT))
        self.assertTrue(items[1].note.startswith(pmc.FIX_HINT))
        self.assertTrue(items[4].note.startswith(pmc.FIX_HINT))

        badges = [ig._scan_status_badge(it) for it in items]
        self.assertEqual(badges, [
            ("缺款号", "err"),
            ("不在对照表", "err"),
            ("对照表冲突", "err"),
            ("就绪", "ok"),
            ("缺光合ID", "warn"),
            ("缺抖音ID", "warn"),
            ("缺双平台ID", "warn"),
            ("接口超时无法核对", "err"),
        ])

    def test_summarize_scan_issues_deduplicates_and_caps_long_lists(self):
        items = [
            mi.VideoItem(self.tmp / "bad1.mp4", "bad1.mp4", kuanhao="", hit=False,
                         note=f"{pmc.FIX_HINT}文件名开头没有款号"),
            mi.VideoItem(self.tmp / "KF100001 (1).mp4", "KF100001 (1).mp4", kuanhao="KF100001", hit=False,
                         note=f"{pmc.FIX_HINT}款号 KF100001 不在商品对应表里"),
            mi.VideoItem(self.tmp / "KF100001 (2).mp4", "KF100001 (2).mp4", kuanhao="KF100001", hit=False,
                         note=f"{pmc.FIX_HINT}款号 KF100001 不在商品对应表里"),
            mi.VideoItem(self.tmp / "KF100002.mp4", "KF100002.mp4", kuanhao="KF100002", hit=True,
                         note=f"{pmc.FIX_HINT}款号 KF100002 在表里缺 光合商品ID，该平台暂时发不了"),
        ]
        # 追加 20 个不同不在对照表的款号验证上限截断
        for i in range(10, 30):
            kh = f"YF9000{i:02d}"
            items.append(mi.VideoItem(self.tmp / f"{kh}.mp4", f"{kh}.mp4", kuanhao=kh, hit=False,
                                      note=f"{pmc.FIX_HINT}款号 {kh} 不在商品对应表里"))

        lines = ig._summarize_scan_issues(items, max_per_group=5)
        joined = "\n".join(lines)
        self.assertIn("缺款号（1 个视频）：bad1.mp4", joined)
        self.assertIn("不在对照表（21 个款号 / 22 个视频）：KF100001(2)", joined)
        self.assertIn("等共 21 个款号", joined)
        self.assertIn("扫描提示明细 - 缺光合ID（1 个款号 / 1 个视频）：KF100002", joined)

    def _make_bare_step(self, folder: Path) -> ig.ImportStep:
        step = ig.ImportStep.__new__(ig.ImportStep)
        step.folder_var = SimpleNamespace(get=lambda: str(folder))
        step._scanning = False
        step._scanning_path = str(folder)
        step.running = False
        step.items = []
        step.checked = {}
        step.tree = ig.TreeShim()
        step.q = queue.Queue()
        step.btn_scan = MagicMock()
        step.log = MagicMock()
        step._render_rows = MagicMock()
        step._hover_tip = None
        step.app = SimpleNamespace(
            status=MagicMock(),
            status_done=MagicMock(),
            workers=SimpleNamespace(start=lambda fn, name=None: fn()),
        )
        return step

    def test_scan_triggers_refresh_true_and_apply_scan_writes_summary_details_and_errors_to_runlog(self):
        step = self._make_bare_step(self.tmp)
        it_ok = mi.VideoItem(self.tmp / "KF100001.mp4", "KF100001.mp4", kuanhao="KF100001")
        it_miss = mi.VideoItem(self.tmp / "KF100002.mp4", "KF100002.mp4", kuanhao="KF100002")
        it_partial = mi.VideoItem(self.tmp / "KF100003.mp4", "KF100003.mp4", kuanhao="KF100003")
        it_nokh = mi.VideoItem(self.tmp / "无款号.mp4", "无款号.mp4", kuanhao="")
        seen_refresh = []

        def fake_resolve(items, progress=None, refresh=False):
            seen_refresh.append(refresh)
            return {
                "KF100001": {"ok": True, "entry": {"光合商品ID": "11", "抖音商品ID": "22"}},
                "KF100002": {"ok": False, "entry": {}, "reason": "款号 KF100002 不在商品对应表里"},
                "KF100003": {"ok": True, "entry": {"光合商品ID": "", "抖音商品ID": "33"}},
            }

        with patch.object(ig.pb, "existing_index", return_value={}), \
             patch.object(step, "_scan_unpublished", return_value=[it_ok, it_miss, it_partial, it_nokh]), \
             patch.object(ig.mi, "resolve_goods", side_effect=fake_resolve):
            step._scan()

        self.assertEqual(seen_refresh, [True])
        # 取出 queued 的 scanned payload 交给 _apply_scan
        scanned_payload = None
        while not step.q.empty():
            kind, payload = step.q.get_nowait()
            if kind == "scanned":
                scanned_payload = payload
        self.assertIsNotNone(scanned_payload)
        step._apply_scan(scanned_payload)

        logs = "\n".join(runlog.current_batch_lines())
        self.assertIn(f"扫描文件夹：{self.tmp}", logs)
        self.assertIn("扫描到 4 个视频，3 个款号；其中 2 个就绪（1 个缺单平台ID），2 个缺商品主数据", logs)
        self.assertIn("不在对照表（1 个款号 / 1 个视频）：KF100002", logs)
        self.assertIn("缺款号（1 个视频）：无款号.mp4", logs)
        self.assertIn("缺光合ID（1 个款号 / 1 个视频）：KF100003", logs)

        # 测试扫描失败分支写入 ERROR 日志（隔离 diag 桌面/日志目录，绝不污染真实 Desktop）
        runlog.reset_for_tests()
        with patch.object(ig.diag, "_desktop_folder", return_value=self.tmp), \
             patch.object(ig.diag, "log_dir", return_value=self.tmp), \
             patch.object(ig.diag, "_last_report_folder", None), \
             patch.object(ig.ui, "error") as err_box:
            step._apply_scan((None, RuntimeError("钉钉连接超时")))
        err_box.assert_called_once()
        err_logs = "\n".join(runlog.current_batch_lines())
        self.assertIn("[ERROR] [素材导入] 扫描失败：RuntimeError: 钉钉连接超时", err_logs)

    def test_scan_row_redraw_and_hover_tip_lifecycle_headless_and_gui(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        try:
            root.withdraw()
            tip = ig._HoverTip(root)
            panel = SimpleNamespace(checked={"v0": False, "v1": True}, _hover_tip=tip, _toggle=MagicMock())
            it_miss = mi.VideoItem(
                self.tmp / "KF100001.mp4", "KF100001.mp4", kuanhao="KF100001",
                hit=False, note=f"{pmc.FIX_HINT}款号 KF100001 不在商品对应表里（表里现有 400 个款号）",
            )
            it_warn = mi.VideoItem(
                self.tmp / "KF100002.mp4", "KF100002.mp4", kuanhao="KF100002",
                hit=True, goods={"光合商品ID": "", "抖音商品ID": "22"},
                note=f"{pmc.FIX_HINT}款号 KF100002 在表里缺 光合商品ID，该平台暂时发不了",
            )
            row0 = ig._ScanRow(root, panel, it_miss, "v0")
            row1 = ig._ScanRow(root, panel, it_warn, "v1")
            row0.configure(width=900, height=ig.ImportStep.ROW_H)
            row1.configure(width=900, height=ig.ImportStep.ROW_H)
            row0.pack()
            row1.pack()
            root.update_idletasks()
            with patch.object(row0, "winfo_width", return_value=900), \
                 patch.object(row0, "winfo_height", return_value=ig.ImportStep.ROW_H), \
                 patch.object(row1, "winfo_width", return_value=900), \
                 patch.object(row1, "winfo_height", return_value=ig.ImportStep.ROW_H):
                row0.redraw()
                row1.redraw()

            self.assertEqual(row0.itemcget("status_text", "text"), "不在对照表")
            self.assertEqual(row1.itemcget("status_text", "text"), "缺光合ID")
            self.assertEqual(row1.itemcget("status_text", "fill"), ig.T.WARN)

            # headless 模式下安全不创建 Toplevel
            with patch.object(ig.ui, "is_headless", return_value=True):
                tip.show_now(row0, it_miss.note, 100, 100)
                self.assertIsNone(tip._win)
                tip.schedule(row0, it_miss.note, 100, 100, delay_ms=10)
                self.assertIsNone(tip._job)

            # 非 headless 模式下正常创建并随 hide / 控件销毁干净关闭
            with patch.object(ig.ui, "is_headless", return_value=False):
                tip.show_now(row0, it_miss.note, 120, 120)
                self.assertIsNotNone(tip._win)
                self.assertTrue(tip._win.winfo_exists())

                tip.hide(row1)  # 非 owner 不会误关
                self.assertIsNotNone(tip._win)

                row0.destroy()
                root.update_idletasks()
                self.assertIsNone(tip._win)

                # 销毁后再次 hide/schedule 不抛 TclError
                tip.hide(row0)
                tip.schedule(row0, it_miss.note, 120, 120, delay_ms=10)
                self.assertIsNone(tip._win)
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass


if __name__ == "__main__":
    unittest.main()
