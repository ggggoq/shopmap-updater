import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from shopmap import material_importer as mi
from shopmap.publish import batch


class ImportRecoveryTest(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(mi, "work_dir", return_value=root))
        self.enterContext(patch.object(mi.time, "sleep"))
        self.read = self.enterContext(patch.object(mi.dws, "read_table_rows"))
        self.write = self.enterContext(patch.object(mi.dws, "write_rows"))
        self.items = [mi.VideoItem(Path(r"\\server\Share") / f"JF96361290 ({i}).mp4",
                                   f"clip{i}", "JF96361290", hit=True, goods={"光合商品ID": "1"})
                      for i in (1, 2)]
        field = mi.MAIN_FIELD["视频路径"]
        self.rows = [{"recordId": f"r{i}", "cells": {field: it.abs_path.upper().replace("\\", "/")}}
                     for i, it in enumerate(self.items)]

    def test_delayed_unordered_readback(self):
        self.read.side_effect = [[], self.rows[1:], self.rows[::-1]]
        result = mi.import_items(self.items, dry_run=False)
        self.assertEqual(result["new_aligned"], ["r0", "r1"])
        self.assertEqual(result["rid_by_path"][self.items[1].abs_path], "r1")
        self.write.assert_called_once()

    def test_restart_with_partial_visibility_never_replays_create(self):
        self.read.side_effect = [[], *([self.rows[:1]] * 4)]
        with self.assertRaisesRegex(mi.dws.DwsError, "1 个视频"):
            mi.import_items(self.items, dry_run=False)
        self.read.side_effect = None
        self.read.return_value = self.rows[:1]
        with self.assertRaisesRegex(mi.dws.DwsError, "未重复提交"):
            mi.import_items(self.items, dry_run=False)
        self.write.assert_called_once()
        self.read.return_value = self.rows[::-1]
        result = mi.import_items(self.items, dry_run=False)
        self.assertEqual(result["created"], 0)
        self.assertEqual([r["recordId"] for r in self.write.call_args.args[0]], ["r0", "r1"])

    def test_lost_create_response(self):
        self.read.return_value = []
        self.write.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            mi.import_items(self.items, dry_run=False)
        with self.assertRaisesRegex(mi.dws.DwsError, "未重复提交"):
            mi.import_items(self.items, dry_run=False)
        self.write.assert_called_once()

    def test_ambiguous_path_blocked_in_preview_and_import(self):
        self.read.return_value = [self.rows[0], dict(self.rows[0], recordId="other")]
        with self.assertRaisesRegex(batch.BatchError, "唯一行号"):
            batch.build_from_scan(self.items, 1)
        with self.assertRaisesRegex(mi.dws.DwsError, "唯一行号"):
            mi.import_items(self.items, dry_run=False)
        self.write.assert_not_called()

    def test_recovered_rows_keep_existing_media_and_copy(self):
        self.rows[1]["cells"].update({mi.MAIN_FIELD["图片"]: [{"fileToken": "pic"}],
                                      mi.MAIN_FIELD["正文"]: "已审过"})
        self.read.return_value = self.rows
        first, second = batch.build_from_scan(self.items, 2, "2030-01-01")["plan"]
        self.assertTrue(first["待补主图"] and first["待补文案"])
        self.assertFalse(second["待补主图"] or second["待补文案"])

    def test_scheduled_row_missing_pic_or_invalid_ai_copy_still_repairs_media_and_ai(self):
        self.rows[0]["cells"].update({
            mi.MAIN_FIELD["定时发布"]: "2030-01-01T07:00:00+08:00",
            mi.MAIN_FIELD["标题"]: "请你提供有效的图片，以便我为您进行图片理解。",
            mi.MAIN_FIELD["正文"]: "请你提供有效的图片，以便我为您进行图片理解。",
            mi.MAIN_FIELD["话题"]: "请你提供有效的图片，以便我为您进行图片理解。",
        })
        self.rows[1]["cells"].update({
            mi.MAIN_FIELD["定时发布"]: "2030-01-01T07:30:00+08:00",
            mi.MAIN_FIELD["图片"]: [{"fileToken": "pic"}],
            mi.MAIN_FIELD["标题"]: "正常标题",
        })
        self.read.return_value = self.rows
        first, second = batch.build_from_scan(self.items, 2, "2030-01-02")["plan"]
        self.assertTrue(first["待补主图"])
        self.assertTrue(first["待补文案"])
        self.assertFalse(second["待补主图"])
        self.assertFalse(second["待补文案"])

    def test_tmall_in_flight_rows_skipped_from_reschedule_and_invalid_ai_blocked_in_publish(self):
        from shopmap.publish import executor as ex
        from shopmap.settings import PLATFORM_FIELD

        pf = PLATFORM_FIELD["tmall"]
        self.rows[0]["cells"].update({
            pf["status"]: "需人工处理",
            pf["fail"]: "光合提交结果待核对：光合提交起点 2026-12-18 13:37 [231cc3255706e657]",
        })
        self.read.return_value = self.rows
        res = batch.build_from_scan(self.items, 1, "2030-01-02")
        self.assertEqual([p["recordId"] for p in res["plan"]], ["r1"])
        self.assertTrue(any("待核对" in reason for _, reason in res["skipped"]))

        bad_row = {
            "recordId": "r_bad",
            "cells": {
                mi.MAIN_FIELD["视频路径"]: r"C:\demo.mp4",
                mi.MAIN_FIELD["标题"]: "请你提供有效的图片，以便我为您进行图片理解。",
            },
        }
        plan = ex.plan_for(bad_row, "tmall", ignore_status=True)
        self.assertEqual(plan["action"], "skip")
        self.assertIn("AI 缺图报错", plan["reason"])


class PathQueryTest(TestCase):
    def test_empty_intermediate_page_and_invalid_response(self):
        with patch.object(mi.dws, "run", side_effect=[{"data": {"records": [], "nextCursor": "next"}},
                                                      {"data": {"records": [{"recordId": "r"}]}}]):
            self.assertEqual(mi.dws.read_table_rows("table"), [{"recordId": "r"}])
        with patch.object(mi.dws, "run", return_value=None), self.assertRaises(mi.dws.DwsError):
            mi.dws.read_table_rows("table")
