import io
import json
import queue
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from shopmap import dws_client
from shopmap.publish import executor as ex
from shopmap.publish_gui import PublishPanel


class TmallFailureTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(ex, "LOG_DIR", self.folder))
        self.log = self.folder / "upload.log"
        self.row = {"recordId": "fixture", "cells": {}}
        self.real_plan = ex.plan_for
        stack.enter_context(patch.object(ex, "plan_for", return_value={
            "action": "run", "标题": "测试", "视频": "demo.mp4", "声明": "测试"}))
        stack.enter_context(patch.object(ex, "build_platform_args", return_value=["demo"]))
        self.submit = stack.enter_context(patch.object(ex, "run_publish", return_value={
            "ok": True, "log": str(self.log)}))
        hit = SimpleNamespace(work_id="1234567890123456")
        self.lookup = stack.enter_context(patch.object(ex, "lookup_by_title", return_value={"found": True, "hit": hit}))
        self.write = stack.enter_context(patch.object(ex.dws, "write_cells"))
        self.back = stack.enter_context(patch.object(dws_client, "read_records", return_value=[]))

    def run_row(self):
        return ex.execute_row(self.row, mode="publish", commit=True, confirm_public=True,
                              platforms=["tmall"])["tmall"]

    def test_write_before_submit_does_not_send_or_write_failure(self):
        self.write.side_effect = dws_client.DwsNetworkError("断网")
        result = self.run_row()
        self.assertTrue(result["pause_account"])
        self.assertIn("未向光合提交", result["error"])
        self.submit.assert_not_called()
        self.assertEqual(self.write.call_count, 1)

    def test_lookup_timeout_never_resubmits(self):
        self.lookup.side_effect = RuntimeError("net::ERR_CONNECTION_TIMED_OUT")
        result = self.run_row()
        self.assertEqual(result["display_status"], "待核对")
        self.assertEqual(self.submit.call_count, 1)
        self.assertTrue(self.write.call_args.args[1][ex.PLATFORMS["tmall"]["fail"]].startswith(ex._VERIFY_HINT))
        with patch.object(ex, "map_goods_id", side_effect=AssertionError("不应重新发")):
            self.assertIn("核对", self.real_plan(self.row, "tmall", ignore_status=True)["reason"])

    def test_confirmed_work_survives_failed_writeback(self):
        self.write.side_effect = [None, dws_client.DwsNetworkError("断网")]
        result = self.run_row()
        self.assertEqual(result["display_status"], "已发布·待补录")
        self.assertIn(result["work_id"], (self.folder / "tmall_待补录.txt").read_text("utf-8"))
        self.assertEqual(self.write.call_count, 2)
        self.assertEqual(self.submit.call_count, 1)

    def test_lost_ack_resolved_by_readback_without_second_write(self):
        self.write.side_effect = [None, dws_client.DwsNetworkError("断网")]
        self.back.side_effect = lambda *_: [self.row.copy()]
        self.assertTrue(self.run_row()["ok"])
        self.back.assert_called_once()
        self.assertFalse((self.folder / "tmall_待补录.txt").exists())
        self.assertEqual(self.write.call_count, 2)

    def test_cookie_network_and_goods_not_conflated(self):
        for text, phrase, pause in [
                ("商品ID 123\ncookie is missing or expired", "登录校验未通过", True),
                ("cookie 校验时出错 net::ERR_CONNECTION_TIMED_OUT\ncookie is missing or expired", "无法连接", True),
                ("商品ID 123\nUPLOAD_FAILED: 视频编码错误", "视频编码错误", False),
                ("UPLOAD_FAILED: 商品ID 123 在本店商品库中搜索不到。", ex.MAP_FIX_HINT, False)]:
            self.log.write_text(text, encoding="utf-8")
            note, should_pause = ex._tmall_failure({"log": str(self.log), "exit": 1}, "店铺A")
            self.assertIn(phrase, note)
            self.assertEqual(should_pause, pause)
            self.assertEqual(ex.MAP_FIX_HINT in note, phrase == ex.MAP_FIX_HINT)

    def test_batch_does_not_repeat_login_failure_on_same_account(self):
        self.log.write_text("cookie is missing or expired", encoding="utf-8")
        self.submit.return_value = {"ok": False, "exit": 1, "log": str(self.log)}
        panel = SimpleNamespace(by_rid={"a": self.row, "b": {"recordId":"b","cells":{}}}, q=queue.Queue())
        PublishPanel._run_rows(panel, [("a", ["tmall"]), ("b", ["tmall"])], False, True, io.StringIO())
        self.assertEqual(self.submit.call_count, 1)
        self.assertEqual(panel.q.get()[1][2], "失败")
        self.assertEqual(panel.q.get()[1][2], "未提交")

    def test_dws_network_diagnostic_reads_retry_writes_do_not(self):
        err = {"error":{"actions":["一般网络提示"], "cause":"Post https://fixture/server/private-route: dial tcp timeout"}}
        proc = SimpleNamespace(returncode=1, stdout=json.dumps(err), stderr="")
        with patch.object(dws_client, "dws_binary", return_value="mock"), \
             patch.object(dws_client.time, "sleep"), patch.object(dws_client.subprocess, "run", return_value=proc) as run:
            for writing, attempts in [(True, 1), (False, dws_client.READ_ATTEMPTS)]:
                run.reset_mock()
                with self.assertRaises(dws_client.DwsNetworkError) as caught:
                    dws_client.run(["fixture"], allow_write=writing)
                self.assertNotIn("private-route", str(caught.exception))
                self.assertEqual(run.call_count, attempts)
