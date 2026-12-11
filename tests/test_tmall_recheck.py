import unittest
from copy import deepcopy
from datetime import datetime, timedelta
from unittest.mock import patch

from shopmap.settings import MAIN_FIELD
from shopmap.publish import executor as ex, recheck
from shopmap.publish.guanghe_lookup import _parse_row, match_work


class RecheckTests(unittest.TestCase):
    def setUp(self):
        self.title = "香芋紫配针织领，软糯小公主🌷"
        self.slot = "2026-12-16 11:00"
        self.hit = _parse_row(f"00:15\n{self.title}\nID:1932134381866504\n定时发布 {self.slot}修改\n公域审核不通过去申诉")
        self.row = {"recordId": "r", "cells": {recheck.PF["status"]: "需人工处理",
                    recheck.PF["fail"]: ex._VERIFY_HINT + "未找到", MAIN_FIELD["标题"]: self.title,
                    MAIN_FIELD["定时发布"]: self.slot}}
        self.now = datetime.now(ex.TZ8)

    def test_matching_uses_full_title_time_and_unique_id(self):
        other = deepcopy(self.hit)
        other.work_id = "2529405491533151"
        other.title = "香芋紫配针织领，软乎乎好可爱🍬"
        self.assertFalse(match_work([other], self.title, self.slot, None)["found"])
        other.title = self.title
        self.assertFalse(match_work([other], self.title, self.slot[:-5]+"15:00", None)["found"])
        self.assertFalse(match_work([other, self.hit], self.title, self.slot, None)["found"])
        self.assertIs(match_work([self.hit], self.title, self.slot, None)["hit"], self.hit)

    def test_unconfirmed_retries_and_confirmed_stops(self):
        with patch.object(ex, "lookup_by_title", side_effect=[{"found": False, "reason": "暂未找到"},
                          {"found": True, "hit": self.hit}]), \
             patch.object(recheck.dws_client, "read_records", return_value=[self.row]), \
             patch.object(ex.dws, "write_cells"):
            recheck.recheck_row(self.row, [self.row])
            self.assertTrue(recheck.pending(self.row, self.now))
            self.assertIn("每半小时", self.row["cells"][recheck.PF["fail"]])
            recheck.recheck_row(self.row, [self.row])
        self.assertFalse(recheck.pending(self.row, self.now))
        self.assertEqual(self.row["cells"][recheck.PF["workid"]], self.hit.work_id)
        self.assertEqual(self.row["cells"][recheck.PF["status"]], "公域审核不通过")
        self.assertIn("公域审核不通过", self.row["cells"][recheck.PF["fail"]])

    def test_only_public_review_rejection_gets_dedicated_status(self):
        with patch.object(ex, "write_platform") as write:
            for audit, status in (("公域审核未通过", "公域审核不通过"), ("公域审核通过", "成功"),
                                  ("商品审核不通过", "需人工处理")):
                with self.subTest(audit=audit):
                    self.hit.audit_status = audit
                    ex.confirmed_tmall(self.row, self.hit, True)
                    self.assertEqual(write.call_args.args[2], status)

    def test_never_overwrite_manual_or_other_row_id(self):
        manual = deepcopy(self.row)
        manual["cells"][recheck.PF["workid"]] = "manual"
        with patch.object(ex, "lookup_by_title", return_value={"found": True, "hit": self.hit}), \
             patch.object(recheck.dws_client, "read_records", side_effect=[[manual], [self.row]]), \
             patch.object(ex.dws, "write_cells") as write:
            recheck.recheck_row(self.row, [self.row])
            write.assert_not_called()
            recheck.recheck_row(self.row, [{"recordId":"other","cells":{recheck.PF["workid"]: self.hit.work_id}}])
            self.assertNotIn(recheck.PF["workid"], write.call_args.args[1])

    def test_interrupted_real_submission_but_not_dry_run_or_new_job(self):
        cells = self.row["cells"]
        cells[recheck.PF["status"]] = "发布中"
        start = self.now - timedelta(hours=3)
        cells[recheck.PF["fail"]] = f"{ex._SUBMIT_MARK}{start:%Y-%m-%d %H:%M} [{ex.verification_identity(self.row)}]"
        self.assertFalse(recheck.pending(self.row, start))
        self.assertTrue(recheck.pending(self.row, self.now))
        cells[recheck.PF["fail"]] = "执行中"
        self.assertFalse(recheck.pending(self.row, self.now))
