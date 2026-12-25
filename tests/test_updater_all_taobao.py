# -*- coding: utf-8 -*-
"""聚焦测试：商品对照表全量纳入淘宝商品（抖店暂无时抖音列留空待补充）及后续增量回填。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import openpyxl

from shopmap import gui
from shopmap import importer_gui as ig
from shopmap import material_importer as mi
from shopmap import updater
from shopmap.settings import MANUAL_PREFIX


class UpdaterAllTaobaoPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))

    def _write_xlsx(self, name: str, rows: list[tuple]) -> Path:
        p = self.tmp / name
        wb = openpyxl.Workbook()
        ws = wb.active
        for row in rows:
            ws.append(list(row))
        wb.save(p)
        wb.close()
        return p

    def test_read_taobao_source_reads_optional_title_and_defaults_empty(self):
        p_with_title = self._write_xlsx("tb_title.xlsx", [
            ("商品ID", "1:1主图1", "标题", "商家编码"),
            (100001, "https://img/1.jpg", "女童连衣裙夏款", "kf900001"),
        ])
        out1 = updater.read_taobao_source(p_with_title)
        self.assertEqual(out1["KF900001"]["tb"], "100001")
        self.assertEqual(out1["KF900001"]["title"], "女童连衣裙夏款")

        p_product_title = self._write_xlsx("tb_prod_title.xlsx", [
            ("宝贝标题", "商品ID", "商家编码"),
            ("女童防晒衣", 100002, "KF900002"),
        ])
        out2 = updater.read_taobao_source(p_product_title)
        self.assertEqual(out2["KF900002"]["title"], "女童防晒衣")

        p_no_title = self._write_xlsx("tb_no_title.xlsx", [
            ("商品ID", "商品链接", "淘宝类目", "1:1主图", "商家编码"),
            (100003, "https://item/3", "童装", "https://img/3.jpg", "KF900003"),
        ])
        out3 = updater.read_taobao_source(p_no_title)
        self.assertEqual(out3["KF900003"]["title"], "")

    def test_read_taobao_source_skips_sku_detail_rows_when_spu_rows_exist(self):
        p_sku = self._write_xlsx("tb_with_sku.xlsx", [
            ("商品ID", "SKU ID", "一口价/SKU名称", "商家编码"),
            (1104051082633, "", "一口价", "AF97104230"),
            (1104051082633, 6164977953086, "灰色，120cm", "AF97104230120"),
            (1104051082633, 6164977953087, "灰色，130cm", "AF97104230130"),
            (1104051082699, None, "一口价", "KF96409260"),
            (1104051082699, 6164977953099, "黑色，140cm", "KF96409260140"),
        ])
        out = updater.read_taobao_source(p_sku)
        self.assertEqual(set(out.keys()), {"AF97104230", "KF96409260"})
        self.assertEqual(out["AF97104230"]["tb"], "1104051082633")
        self.assertEqual(out["KF96409260"]["tb"], "1104051082699")

    def test_taobao_only_item_added_with_blank_dy_and_auto_backfilled_when_douyin_launches(self):
        # 第一轮：淘宝有新品，抖店尚未上架
        taobao = {
            "KF_TB_ONLY": {"tb": "TB_1001", "link": "", "cat": "", "pic": "", "title": "淘宝新款连衣裙"},
        }
        plan1 = updater.build_plan(taobao, catalog={}, current={})
        self.assertEqual(len(plan1["adds"]), 1)
        added = plan1["adds"][0]
        self.assertEqual(added["kh"], "KF_TB_ONLY")
        self.assertEqual(added["tb"], "TB_1001")
        self.assertEqual(added["dy"], "")
        self.assertEqual(added["title"], "淘宝新款连衣裙")
        self.assertFalse(added["note"].startswith(MANUAL_PREFIX))
        self.assertIn("仅淘宝有", added["note"])
        self.assertEqual(plan1["updates"], [])
        self.assertEqual(plan1["pending_manual"], [])

        # 第二轮：该行已入对照表，且抖店后来上架并唯一命中
        current_after_add = {
            "KF_TB_ONLY": {
                "recordId": "rec_tb_only",
                "kh": "KF_TB_ONLY",
                "tb": added["tb"],
                "dy": added["dy"],
                "title": added["title"],
                "xhc": "",
                "note": added["note"],
                "manual": added["note"].startswith(MANUAL_PREFIX),
            }
        }
        catalog_later = {
            "KF_TB_ONLY": [{"id": "DY_9001", "title": "抖店同款连衣裙", "price": "129", "pic": "", "sell": 5}],
        }
        plan2 = updater.build_plan(taobao, catalog_later, current_after_add)
        self.assertEqual(plan2["adds"], [])
        self.assertEqual(len(plan2["updates"]), 1)
        self.assertEqual(plan2["updates"][0], {
            "recordId": "rec_tb_only",
            "kh": "KF_TB_ONLY",
            "tb": "TB_1001",
            "dy": "DY_9001",
            "title": "抖店同款连衣裙",
            "note": updater.AUTO_NOTE,
        })
        self.assertEqual(plan2["manual_changed"], [])

    def test_existing_dy_is_never_cleared_when_missing_from_catalog(self):
        taobao = {
            "KF_KEEP_BOTH": {"tb": "TB_2001", "title": "淘宝标题A"},
            "KF_BACKFILL_TB": {"tb": "TB_2002", "title": "淘宝标题B"},
        }
        current = {
            "KF_KEEP_BOTH": {
                "recordId": "rec1", "kh": "KF_KEEP_BOTH", "tb": "TB_2001", "dy": "DY_EXIST_1",
                "title": "原双平台标题", "xhc": "", "note": updater.AUTO_NOTE, "manual": False,
            },
            "KF_BACKFILL_TB": {
                "recordId": "rec2", "kh": "KF_BACKFILL_TB", "tb": "", "dy": "DY_EXIST_2",
                "title": "原抖店标题", "xhc": "",
                "note": updater.AUTO_NOTE + "-抖店唯一命中（淘宝无对应商品，光合暂不可发）",
                "manual": False,
            },
        }
        plan = updater.build_plan(taobao, catalog={}, current=current)
        self.assertEqual(plan["adds"], [])
        self.assertEqual(plan["unchanged"], ["KF_KEEP_BOTH"])
        self.assertEqual(len(plan["updates"]), 1)
        self.assertEqual(plan["updates"][0], {
            "recordId": "rec2",
            "kh": "KF_BACKFILL_TB",
            "tb": "TB_2002",
            "dy": "DY_EXIST_2",
            "title": "原抖店标题",
            "note": updater.AUTO_NOTE + "-抖店唯一命中（淘宝无对应商品，光合暂不可发）",
        })

    def test_taobao_with_douyin_multi_id_collision_lifecycle(self):
        taobao = {
            "KF_COLLIDE": {"tb": "TB_3001", "title": "撞车款淘宝标题"},
        }
        catalog = {
            "KF_COLLIDE": [
                {"id": "DY_A", "title": "撞车A", "price": "99", "pic": "", "sell": 100},
                {"id": "DY_B", "title": "撞车B", "price": "109", "pic": "", "sell": 50},
            ]
        }

        # 首次：同时 adds（写入光合ID、抖音列留空）+ pending_manual
        p1 = updater.build_plan(taobao, catalog, current={})
        self.assertEqual(len(p1["adds"]), 1)
        self.assertEqual(p1["adds"][0]["kh"], "KF_COLLIDE")
        self.assertEqual(p1["adds"][0]["tb"], "TB_3001")
        self.assertEqual(p1["adds"][0]["dy"], "")
        self.assertEqual(p1["adds"][0]["title"], "撞车款淘宝标题")
        self.assertFalse(p1["adds"][0]["note"].startswith(MANUAL_PREFIX))
        self.assertEqual(len(p1["pending_manual"]), 1)
        self.assertEqual(p1["pending_manual"][0]["kh"], "KF_COLLIDE")
        self.assertEqual(p1["pending_manual"][0]["tb"], "TB_3001")
        self.assertEqual([c["id"] for c in p1["pending_manual"][0]["cands"]], ["DY_A", "DY_B"])

        # 二次运行（行已存在但 dy 仍空）：不重复 adds，仍保留 pending_manual 提醒
        cur_empty_dy = {
            "KF_COLLIDE": {
                "recordId": "rec_col", "kh": "KF_COLLIDE", "tb": "TB_3001", "dy": "",
                "title": "撞车款淘宝标题", "xhc": "", "note": p1["adds"][0]["note"], "manual": False,
            }
        }
        p2 = updater.build_plan(taobao, catalog, current=cur_empty_dy)
        self.assertEqual(p2["adds"], [])
        self.assertEqual(p2["updates"], [])
        self.assertEqual(len(p2["pending_manual"]), 1)
        self.assertEqual(p2["kept_manual"], [])

        # 人工指定 dy 后：归入 kept_manual，不再进入 pending_manual
        cur_specified = {
            "KF_COLLIDE": {
                "recordId": "rec_col", "kh": "KF_COLLIDE", "tb": "TB_3001", "dy": "DY_B",
                "title": "撞车B", "xhc": "", "note": "人工指定-主推", "manual": True,
            }
        }
        p3 = updater.build_plan(taobao, catalog, current=cur_specified)
        self.assertEqual(p3["adds"], [])
        self.assertEqual(p3["pending_manual"], [])
        self.assertEqual(len(p3["kept_manual"]), 1)
        self.assertEqual(p3["kept_manual"][0]["dy"], "DY_B")

    def test_douyin_only_and_manual_protection_regression(self):
        taobao = {
            "KF_MANUAL_CHG": {"tb": "TB_4001", "title": "人工款"},
        }
        catalog = {
            "KF_DY_ONLY": [{"id": "DY_ONLY_1", "title": "仅抖店款", "price": "88", "pic": "", "sell": 20}],
            "KF_DY_MULTI": [
                {"id": "DY_M1", "title": "多1", "price": "88", "pic": "", "sell": 20},
                {"id": "DY_M2", "title": "多2", "price": "89", "pic": "", "sell": 10},
            ],
            "KF_MANUAL_CHG": [{"id": "DY_NEW", "title": "抖店新ID", "price": "99", "pic": "", "sell": 30}],
        }
        current = {
            "KF_MANUAL_CHG": {
                "recordId": "rec_m", "kh": "KF_MANUAL_CHG", "tb": "TB_4001", "dy": "DY_OLD_MANUAL",
                "title": "人工款", "xhc": "", "note": "人工指定-锁死", "manual": True,
            },
            "KF_GONE": {
                "recordId": "rec_g", "kh": "KF_GONE", "tb": "TB_GONE", "dy": "DY_GONE",
                "title": "已下架", "xhc": "", "note": updater.AUTO_NOTE, "manual": False,
            },
        }
        plan = updater.build_plan(taobao, catalog, current)
        # 仅抖店唯一命中仍入 adds（tb="", note 标光合暂不可发）
        self.assertEqual(len(plan["adds"]), 1)
        self.assertEqual(plan["adds"][0]["kh"], "KF_DY_ONLY")
        self.assertEqual(plan["adds"][0]["tb"], "")
        self.assertEqual(plan["adds"][0]["dy"], "DY_ONLY_1")
        self.assertIn("淘宝无对应商品", plan["adds"][0]["note"])
        # 仅抖店多ID撞车不入 adds，只进 pending_manual
        self.assertEqual([pm["kh"] for pm in plan["pending_manual"]], ["KF_DY_MULTI"])
        # 人工指定行受保护，进 manual_changed 而不进 updates
        self.assertEqual(plan["updates"], [])
        self.assertEqual(len(plan["manual_changed"]), 1)
        self.assertEqual(plan["manual_changed"][0]["old"], "DY_OLD_MANUAL")
        self.assertEqual(plan["manual_changed"][0]["new"], "DY_NEW")
        # 消失款进入 missing
        self.assertEqual(plan["missing"], ["KF_GONE"])

    def test_downstream_annotate_and_badge_treat_taobao_only_row_as_missing_douyin_id(self):
        item = mi.VideoItem(
            path=self.tmp / "KF_TB_ONLY (1).mp4",
            name="KF_TB_ONLY (1).mp4",
            kuanhao="KF_TB_ONLY",
        )
        goods = {
            "KF_TB_ONLY": {
                "ok": True,
                "entry": {
                    "款号": "KF_TB_ONLY",
                    "光合商品ID": "TB_1001",
                    "抖音商品ID": "",
                    "商品标题": "淘宝新款连衣裙",
                    "小黄车标题": "",
                    "多ID区分依据": updater.AUTO_NOTE + "-仅淘宝有（抖店暂无，抖音ID待补充）",
                },
                "reason": "商品对应表命中",
            }
        }
        mi.annotate([item], goods)
        self.assertTrue(item.hit)
        self.assertIn("抖音商品ID", item.note)
        self.assertNotIn("不在商品对应表", item.note)
        self.assertEqual(ig._scan_status_badge(item), ("缺抖音ID", "warn"))

    def test_update_log_reports_tb_only_pending_douyin_count(self):
        taobao = {
            "KF_BOTH": {"tb": "TB1", "title": "双平台"},
            "KF_TB_ONLY": {"tb": "TB2", "title": "仅淘宝"},
        }
        catalog = {
            "KF_BOTH": [{"id": "DY1", "title": "双平台", "price": "99", "pic": "", "sell": 10}],
        }
        with patch.object(updater, "UPDATE_LOG", self.tmp / "u.log"), \
             patch.object(updater, "PENDING_CSV", self.tmp / "p.csv"), \
             patch.object(updater.dws, "auth_status", return_value={"authenticated": True}), \
             patch.object(updater, "read_taobao_source", return_value=taobao), \
             patch.object(updater, "read_current_map", return_value={}), \
             patch("shopmap.catalog.scrape_catalog", return_value=[]), \
             patch.object(updater, "read_catalog", return_value=catalog), \
             patch.object(updater.pmc, "invalidate_sales_cache"):
            rep = updater.update(self.tmp / "tb.xlsx", dry_run=True)
        self.assertTrue(rep["ok"])
        self.assertEqual(len(rep["adds"]), 2)
        plan_line = next(l for l in rep["lines"] if l.startswith("计划："))
        self.assertIn("其中仅淘宝待补抖音ID 1 个", plan_line)

    def test_gui_step2_hint_keeps_required_headers_and_explains_all_taobao_rule(self):
        hint = gui.TAOBAO_SOURCE_HINT
        self.assertIn("商品ID", hint)
        self.assertIn("商家编码", hint)
        self.assertIn("表头", hint)
        self.assertIn("全部商品", hint)
        self.assertIn("留空待补充", hint)


if __name__ == "__main__":
    unittest.main()
