import json
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from shopmap import content_review, diag, dws_client as dws, material_importer as mi
from shopmap.publish import executor as ex, rowstore
from shopmap.settings import MAIN_FIELD


class DingTalkReliabilityTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(diag, "log_dir", return_value=self.root))
        self.enterContext(patch.object(diag, "_desktop_folder", return_value=self.root))
        self.enterContext(patch.object(dws.time, "sleep"))
        self.enterContext(patch.object(mi.time, "sleep"))
        self.enterContext(patch.object(rowstore.time, "sleep"))

    def test_run_closes_stdin_and_detects_status_error(self):
        err_json = json.dumps({"status": "error", "summary": "Failed to update records"})
        proc = subprocess.CompletedProcess([], 0, err_json, "")
        with patch.object(dws, "dws_binary", return_value="mock"), \
             patch.object(dws.subprocess, "run", return_value=proc) as mock_run:
            with self.assertRaisesRegex(dws.DwsError, "Failed to update records"):
                dws.run(["aitable", "record", "update"], allow_write=True)
        self.assertIs(mock_run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_proven_pre_execution_dial_timeout_retries_once_on_write(self):
        pre_exec_err = json.dumps({
            "error": {
                "cause": 'Post "https://mcp-gw.dingtalk.com": dial tcp 203.119.213.249:443: i/o timeout',
                "execution_started": False,
                "reason": "request_timeout",
                "stage": "request",
            }
        })
        ok_resp = json.dumps({"data": {"newRecordIds": ["rec_1"]}})
        with patch.object(dws, "dws_binary", return_value="mock"), \
             patch.object(dws.subprocess, "run", side_effect=[
                 subprocess.CompletedProcess([], 1, "", pre_exec_err),
                 subprocess.CompletedProcess([], 0, ok_resp, ""),
             ]) as mock_run:
            out = dws.run(["aitable", "record", "create"], allow_write=True)
        self.assertEqual(out["data"]["newRecordIds"], ["rec_1"])
        self.assertEqual(mock_run.call_count, 2)

    def test_unproven_timeout_never_retries_on_write(self):
        unproven = json.dumps({
            "error": {
                "cause": 'Post "https://mcp-gw.dingtalk.com": context deadline exceeded',
                "execution_started": True,
                "reason": "request_timeout",
                "stage": "request",
            }
        })
        with patch.object(dws, "dws_binary", return_value="mock"), \
             patch.object(dws.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", unproven)) as mock_run:
            with self.assertRaises(dws.DwsNetworkError):
                dws.run(["aitable", "record", "create"], allow_write=True)
        mock_run.assert_called_once()

    def test_write_rows_chunks_at_20_and_returns_created_ids(self):
        rows = [{"cells": {"f1": str(i)}} for i in range(45)]
        chunk_sizes = []

        def fake_run(args, *, timeout=180, allow_write=False):
            self.assertTrue(allow_write)
            idx = args.index("--records-file")
            data = json.loads(Path(args[idx + 1]).read_text("utf-8"))
            chunk_sizes.append(len(data))
            return {"data": {"newRecordIds": [f"r_{len(chunk_sizes)}_{i}" for i in range(len(data))]}}

        with patch.object(dws, "run", side_effect=fake_run), \
             patch("shopmap.settings.work_dir", return_value=self.root):
            res = dws.write_rows(rows, "tbl", allow_write=True)
        self.assertEqual(chunk_sizes, [20, 20, 5])
        self.assertEqual(len(res["created_ids"]), 45)

    def test_cli_network_args_appends_timeout_and_proxy_direct(self):
        fake_exe = self.root / "dws.exe"
        fake_exe.write_bytes(b"exe")
        help_out = b"Global Flags:\n      --proxy string\n      --timeout int\n"
        dws._probe_cli_flags.cache_clear()
        with patch.object(dws.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, help_out, b"")):
            extra = dws.cli_network_args(str(fake_exe), ["aitable", "record", "create"], http_timeout=60)
        self.assertEqual(extra, ["--timeout", "60", "--proxy", "direct"])

    def test_shim_binary_prefers_bundled_exe_over_dws_cmd(self):
        bundled = self.root / "dws.exe"
        bundled.write_bytes(b"exe")
        cmd_shim = self.root / "dws.cmd"
        cmd_shim.write_text("@echo off\n", encoding="utf-8")
        mi._supports_shortcuts.cache_clear()
        with patch.object(mi, "dws_binary", return_value=None), \
             patch.object(mi, "bundled_dws_paths", return_value=(bundled,)), \
             patch.object(mi.shutil, "which", return_value=str(cmd_shim)), \
             patch.object(mi, "_supports_shortcuts", return_value=True):
            chosen = mi._shim_binary()
        self.assertEqual(chosen, str(bundled))

    def test_media_command_uses_clean_env_process_tree_and_retries_pre_exec(self):
        pre_exec_err = json.dumps({
            "error": {
                "cause": "dial tcp 203.119.213.249:443: i/o timeout",
                "execution_started": False,
                "stage": "request",
            }
        })
        seen_envs = []

        def fake_tree(cmd, *, timeout, env=None):
            seen_envs.append(env)
            if len(seen_envs) == 1:
                return subprocess.CompletedProcess(cmd, 1, "", pre_exec_err)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "status": "success", "verification": {"status": "verified"},
                "resolved": {"recordId": "r1", "fieldId": MAIN_FIELD["图片"]}}), "")

        with patch.dict("os.environ", {"HTTP_PROXY": "http://127.0.0.1:7897", "HTTPS_PROXY": "http://127.0.0.1:7897"}), \
             patch.object(dws, "run_process_tree", side_effect=fake_tree):
            ok = mi._media_command(["dws.exe", "aitable", "+attachment-put"], 120, "上传主图", "记录：r1",
                                   validator=lambda p: mi._attachment_receipt_ok(
                                       p, record_id="r1", field_id=MAIN_FIELD["图片"]))
        self.assertTrue(ok)
        self.assertEqual(len(seen_envs), 2)
        self.assertNotIn("HTTP_PROXY", seen_envs[0])
        self.assertEqual(seen_envs[0].get("NO_PROXY"), "*")

    def test_import_items_uses_created_ids_and_recovers_after_create_timeout(self):
        items = [mi.VideoItem(Path(r"\\server\Share") / f"JF96361290 ({i}).mp4",
                              f"clip{i}", "JF96361290", hit=True, goods={"光合商品ID": "1"})
                 for i in (1, 2)]
        field = MAIN_FIELD["视频路径"]
        rows = [{"recordId": f"rec{i}", "cells": {field: it.abs_path}} for i, it in enumerate(items)]

        # 场景 A：create 返回 created_ids 时直接按 record_ids 精准读回，不翻全表
        with patch.object(mi, "work_dir", return_value=self.root), \
             patch.object(mi.dws, "read_table_rows", return_value=[]) as full_read, \
             patch.object(mi.dws, "write_rows", return_value={"ok": True, "written": 2, "created_ids": ["rec0", "rec1"]}), \
             patch.object(mi.dws, "read_records", return_value=rows[::-1]) as by_id:
            res = mi.import_items(items, dry_run=False)
        self.assertEqual(res["new_aligned"], ["rec0", "rec1"])
        self.assertEqual(full_read.call_count, 1)  # 仅写前查重 1 次，写后不再翻全表
        by_id.assert_called_once()

        # 场景 B：create 报 DwsNetworkError（超时），但服务端实际已建行 → 自动核对恢复，不锁死 pending
        root2 = self.root / "case_b"
        root2.mkdir()
        with patch.object(mi, "work_dir", return_value=root2), \
             patch.object(mi.dws, "read_table_rows", side_effect=[[], [], rows, rows]), \
             patch.object(mi.dws, "write_rows", side_effect=dws.DwsNetworkError("超时")) as write_mock:
            res2 = mi.import_items(items, dry_run=False)
        self.assertEqual(res2["new_aligned"], ["rec0", "rec1"])
        write_mock.assert_called_once()

    def test_rowstore_caches_fields_and_recovers_delayed_or_lost_ack_write(self):
        rowstore._field_cache = None
        field_calls = 0

        def fake_run(args):
            nonlocal field_calls
            if args[:3] == ["aitable", "field", "get"]:
                field_calls += 1
                return {"data": {"fields": [{"fieldId": "status"}]}}
            return {"data": {"records": [{"recordId": "r1", "cells": {"status": "成功"}}]}}

        # 1) 写回断线但服务端已落盘 → 读回确认成功，且两次写回只发 1 次 field get
        with patch.object(rowstore._dws, "run", side_effect=fake_run), \
             patch.object(rowstore._dws, "write_rows", side_effect=[dws.DwsNetworkError("断线"), {"ok": True}]):
            res1 = rowstore.write_cells("r1", {"status": "成功"}, allow_write=True)
            res2 = rowstore.write_cells("r1", {"status": "成功"}, allow_write=True)
        self.assertTrue(res1["verified"] and res2["verified"])
        self.assertEqual(field_calls, 1)

        # 2) 写回成功但第 1 次读回是旧值（主从延迟），第 2 次读回命中新值
        with patch.object(rowstore, "existing_field_ids", return_value={"status"}), \
             patch.object(rowstore._dws, "write_rows", return_value={"ok": True}), \
             patch.object(rowstore._dws, "read_records", side_effect=[
                 [{"recordId": "r1", "cells": {"status": "发布中"}}],
                 [{"recordId": "r1", "cells": {"status": "成功"}}],
             ]) as read_mock:
            res3 = rowstore.write_cells("r1", {"status": "成功"}, allow_write=True)
        self.assertTrue(res3["verified"])
        self.assertEqual(read_mock.call_count, 2)

    def test_content_review_save_recovers_from_lost_ack_and_delayed_readback(self):
        fid_t, fid_b = MAIN_FIELD["标题"], MAIN_FIELD["正文"]
        items = [{"recordId": "r1", "标题": "新标题", "正文": "新正文"}]
        row_ok = [{"recordId": "r1", "cells": {fid_t: "新标题", fid_b: "新正文"}}]
        row_stale = [{"recordId": "r1", "cells": {fid_t: "旧标题", fid_b: "旧正文"}}]
        with patch.object(dws, "write_rows", side_effect=dws.DwsNetworkError("连接断开")) as write_mock, \
             patch.object(dws, "read_records", side_effect=[row_ok, row_stale, row_ok]):
            res = content_review.save(items)
        self.assertTrue(res["verified"])
        write_mock.assert_called_once()

    def test_douyin_confirmed_work_survives_writeback_failure_without_overwrite(self):
        from shopmap.publish import doudian_hangche, platforms

        row = {"recordId": "dy1", "cells": {}}
        with patch.object(ex, "LOG_DIR", self.root), \
             patch.object(ex, "plan_for", return_value={
                 "action": "run", "标题": "测试抖音", "视频": "demo.mp4", "声明": "测试",
                 "商品ID": "1234567890123456", "商品": {"小黄车标题": "短标题"}}), \
             patch.object(platforms, "ensure_douyin_copy", return_value=Path("demo.mp4")), \
             patch.object(doudian_hangche, "publish_sync", return_value={"ok": True, "log": "dy.log"}), \
             patch.object(ex, "platform_lookup", return_value={"found": True, "work_id": "7711600874832874787"}), \
             patch.object(ex.dws, "write_cells", side_effect=[None, dws.DwsNetworkError("断线")]) as write_mock, \
             patch.object(dws, "read_records", return_value=[]):
            out = ex.execute_row(row, mode="publish", commit=True, confirm_public=True, platforms=["douyin"])["douyin"]
        self.assertEqual(out["display_status"], "已发布·待补录")
        self.assertEqual(out["work_id"], "7711600874832874787")
        # 仅 2 次写回（发布中 + 成功），绝不再触发第 3 次把状态覆写成「失败」
        self.assertEqual(write_mock.call_count, 2)
        receipt = (self.root / "douyin_待补录.txt").read_text("utf-8")
        self.assertIn("7711600874832874787", receipt)

    def test_media_command_rejects_invalid_empty_or_unconfirmed_receipts_without_replay(self):
        bad_outputs = [
            "",
            "not-json",
            "{}",
            json.dumps({"executed": False, "status": "planned"}),
            json.dumps({"status": "unknown"}),
            json.dumps({"status": "partial", "failedCount": 1}),
            json.dumps({"ok": True, "attachmentVerification": "unconfirmed"}),
        ]
        for raw in bad_outputs:
            with self.subTest(raw=raw):
                with patch.object(dws, "run_process_tree",
                                  return_value=subprocess.CompletedProcess(["dws"], 0, raw, "")) as run_mock:
                    ok = mi._media_command(
                        ["dws.exe", "aitable", "+attachment-put"], 120, "上传主图", "记录：r1",
                        validator=lambda p: mi._attachment_receipt_ok(p, record_id="r1", field_id=MAIN_FIELD["图片"]),
                    )
                self.assertFalse(ok)
                # 退出码 0 但回执无效/未确认：绝不自动重放
                run_mock.assert_called_once()

    def test_attach_pic_receipt_protocol(self):
        pic = self.root / "p.jpg"
        pic.write_bytes(b"img")
        fid = MAIN_FIELD["图片"]
        good = json.dumps({
            "contractVersion": "aitable.composite.v1",
            "status": "verified",
            "executed": True,
            "attachmentVerification": "verified",
            "resolved": {"recordId": "r1", "fieldId": fid},
        })
        mismatch_rec = json.dumps({
            "status": "verified",
            "resolved": {"recordId": "other", "fieldId": fid},
        })
        pending_readback = json.dumps({
            "status": "success",
            "verification": {"readback": "pending"},
        })
        with patch.object(mi, "_shim_binary", return_value="dws.exe"):
            with patch.object(dws, "run_process_tree",
                              return_value=subprocess.CompletedProcess(["dws"], 0, good, "")):
                self.assertTrue(mi.attach_pic("r1", pic))
            for bad in (mismatch_rec, pending_readback):
                with self.subTest(bad=bad), patch.object(
                    dws, "run_process_tree",
                    return_value=subprocess.CompletedProcess(["dws"], 0, bad, ""),
                ) as run_mock:
                    self.assertFalse(mi.attach_pic("r1", pic))
                    run_mock.assert_called_once()

    def test_run_ai_receipt_protocol_requires_all_fields_submitted_with_task_id(self):
        fids = [MAIN_FIELD["标题"], MAIN_FIELD["正文"], MAIN_FIELD["话题"]]
        all_submitted = json.dumps({
            "results": [{"fieldId": f, "status": "submitted", "taskId": f"task_{i}"} for i, f in enumerate(fids)]
        })
        missing_task_id = json.dumps({
            "results": [{"fieldId": f, "status": "submitted", "taskId": ""} for f in fids]
        })
        partial_conflict = json.dumps({
            "results": [
                {"fieldId": fids[0], "status": "submitted", "taskId": "t1"},
                {"fieldId": fids[1], "status": "conflict"},
                {"fieldId": fids[2], "status": "submitted", "taskId": "t3"},
            ]
        })
        missing_one_field = json.dumps({
            "results": [{"fieldId": f, "status": "submitted", "taskId": "t1"} for f in fids[:2]]
        })
        unknown_top = json.dumps({"status": "unknown"})

        with patch.object(mi, "_shim_binary", return_value="dws.exe"):
            with patch.object(dws, "run_process_tree",
                              return_value=subprocess.CompletedProcess(["dws"], 0, all_submitted, "")):
                self.assertTrue(mi.run_ai(["r1", "r2"]))
            for bad in (missing_task_id, partial_conflict, missing_one_field, unknown_top, "not-json"):
                with self.subTest(bad=bad), patch.object(
                    dws, "run_process_tree",
                    return_value=subprocess.CompletedProcess(["dws"], 0, bad, ""),
                ) as run_mock:
                    self.assertFalse(mi.run_ai(["r1", "r2"]))
                    run_mock.assert_called_once()

    def test_dws_binary_precedence_manual_then_capable_bundled_then_system(self):
        from shopmap import settings

        manual = self.root / "manual_dws.exe"
        bundled = self.root / "bundled_dws.exe"
        local_root = self.root / "localappdata"
        system = local_root / "dws" / "bin" / "dws.exe"
        system.parent.mkdir(parents=True)
        for p in (manual, bundled, system):
            p.write_bytes(b"exe")

        settings._bundled_dws_capable.cache_clear()
        # 1) 人工指定 DWS_EXE 最高优先
        with patch.dict("os.environ", {"DWS_EXE": str(manual), "LOCALAPPDATA": str(local_root)}), \
             patch.object(settings, "bundled_dws_paths", return_value=(bundled,)), \
             patch.object(settings, "_bundled_dws_capable", return_value=True):
            self.assertEqual(settings.dws_binary(), str(manual))

        # 2) 无人工指定时，具备能力的随包原生 bin\dws.exe 优先于系统版本
        with patch.dict("os.environ", {"DWS_EXE": "", "LOCALAPPDATA": str(local_root)}), \
             patch.object(settings, "bundled_dws_paths", return_value=(bundled,)), \
             patch.object(settings, "_bundled_dws_capable", return_value=True):
            self.assertEqual(settings.dws_binary(), str(bundled))

        # 3) 随包 bin\dws.exe 不满足能力时，自动回退到系统安装版本
        with patch.dict("os.environ", {"DWS_EXE": "", "LOCALAPPDATA": str(local_root)}), \
             patch.object(settings, "bundled_dws_paths", return_value=(bundled,)), \
             patch.object(settings, "_bundled_dws_capable", return_value=False):
            self.assertEqual(settings.dws_binary(), str(system))

    def test_media_commands_check_business_evidence_inside_envelope(self):
        fields = [MAIN_FIELD[k] for k in ("标题", "正文", "话题")]
        tasks = [{"fieldId": f, "status": "submitted", "taskId": f"task-{i}"} for i, f in enumerate(fields)]
        attachment = {"operation": "attachment_put", "executed": True, "status": "recovered",
                      "resolved": {"recordId": "r1", "fieldId": MAIN_FIELD["图片"]},
                      "verification": {"status": "verified", "attachmentCount": 1}}
        ai = {"status": "submitted", "completed": False, "fieldIds": fields, "receipt": {"tasks": tasks}}
        pic = lambda: mi.attach_pic("r1", self.root / "p.jpg")
        submit = lambda: mi.run_ai(["r1"])
        cases = [
            (pic, {"success": True}, False), (submit, {"success": True}, False),
            (submit, {"results": [{"status": "submitted", "taskId": "t"}]}, False),
            (submit, {"status": "partial", "results": tasks}, False),
            (pic, {"status": "success", "data": {"attachmentVerification": "unknown",
                                                  "resolved": {"recordId": "other"}}}, False),
            (pic, {"success": True, "data": attachment}, True),
            (submit, {"success": True, "data": ai}, True),
            (submit, dict(ai, receipt={"data": {"tasks": tasks}}), True),
            (submit, dict(ai, receipt={"status": "unknown", "tasks": tasks}), False),
            (submit, dict(ai, receipt={"tasks": tasks[:2] + tasks[:1]}), False),
            (pic, dict(attachment, verification={"status": "pending"}), False),
        ]
        with patch.object(mi, "_shim_binary", return_value="fixture"), patch.object(dws, "cli_network_args", return_value=[]):
            for call, payload, expected in cases:
                with self.subTest(payload=payload), patch.object(dws, "run_process_tree", return_value=
                        subprocess.CompletedProcess([], 0, json.dumps(payload), "")) as run:
                    self.assertEqual(call(), expected)
                    run.assert_called_once()

    def test_attach_pic_survives_three_pre_exec_timeouts_and_recovers_after_stale_readback(self):
        pic = self.root / "real.jpg"
        pic.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 1024)
        fid = MAIN_FIELD["图片"]
        pre_exec = json.dumps({
            "error": {
                "cause": 'Post "https://mcp-gw.dingtalk.com": dial tcp 203.119.213.249:443: i/o timeout',
                "execution_started": False,
                "stage": "request",
            }
        })
        mid_timeout = json.dumps({
            "error": {
                "cause": 'Post "https://mcp-gw.dingtalk.com": context deadline exceeded',
                "execution_started": True,
                "stage": "request",
            }
        })
        good = json.dumps({
            "status": "verified",
            "executed": True,
            "attachmentVerification": "verified",
            "resolved": {"recordId": "r1", "fieldId": fid},
        })

        # 1) 连续 2 次确认未执行的建连超时（原逻辑第 2 次就放弃），第 3 次成功
        with patch.object(mi, "_shim_binary", return_value="dws.exe"), \
             patch.object(dws, "cli_network_args", return_value=[]), \
             patch.object(dws, "run_process_tree", side_effect=[
                 subprocess.CompletedProcess([], 1, "", pre_exec),
                 subprocess.CompletedProcess([], 1, "", pre_exec),
                 subprocess.CompletedProcess([], 0, good, ""),
             ]) as run_mock:
            self.assertTrue(mi.attach_pic("r1", pic))
        self.assertEqual(run_mock.call_count, 3)

        # 2) 上传发包后超时，但只读核查发现图片列其实已有值 → 直接判成功，不重复上传
        with patch.object(mi, "_shim_binary", return_value="dws.exe"), \
             patch.object(dws, "cli_network_args", return_value=[]), \
             patch.object(dws, "run_process_tree",
                          return_value=subprocess.CompletedProcess([], 1, "", mid_timeout)) as run_mock, \
             patch.object(dws, "read_records",
                          return_value=[{"recordId": "r1", "cells": {fid: [{"name": "real.jpg"}]}}]):
            self.assertTrue(mi.attach_pic("r1", pic))
        run_mock.assert_called_once()

        # 3) 上传发包后超时，只读核查确认仍为空 → 执行 1 次幂等补传成功
        with patch.object(mi, "_shim_binary", return_value="dws.exe"), \
             patch.object(dws, "cli_network_args", return_value=[]), \
             patch.object(dws, "run_process_tree", side_effect=[
                 subprocess.CompletedProcess([], 1, "", mid_timeout),
                 subprocess.CompletedProcess([], 0, good, ""),
             ]) as run_mock, \
             patch.object(dws, "read_records",
                          return_value=[{"recordId": "r1", "cells": {}}]):
            self.assertTrue(mi.attach_pic("r1", pic))
        self.assertEqual(run_mock.call_count, 2)

    def test_rowstore_keeps_retrying_readback_and_rewrites_only_when_confirmed_stale(self):
        # 1) 写回超时后，第 1 次读回也遇到网络抖动不提前 break，第 2 次读回命中新值
        with patch.object(rowstore, "existing_field_ids", return_value={"status"}), \
             patch.object(rowstore._dws, "write_rows", side_effect=dws.DwsNetworkError("超时")) as wmock, \
             patch.object(rowstore._dws, "read_records", side_effect=[
                 dws.DwsNetworkError("瞬时断线"),
                 [{"recordId": "r1", "cells": {"status": "需人工处理"}}],
             ]) as rmock:
            res = rowstore.write_cells("r1", {"status": "需人工处理"}, allow_write=True)
        self.assertTrue(res["verified"])
        wmock.assert_called_once()
        self.assertEqual(rmock.call_count, 2)

        # 2) 写回超时且读回明确显示仍是旧值「发布中」→ 安全补写 1 次并验证成功
        with patch.object(rowstore, "existing_field_ids", return_value={"status"}), \
             patch.object(rowstore._dws, "write_rows", side_effect=[dws.DwsNetworkError("超时"), {"ok": True}]) as wmock, \
             patch.object(rowstore._dws, "read_records", side_effect=[
                 [{"recordId": "r1", "cells": {"status": "发布中"}}],
                 [{"recordId": "r1", "cells": {"status": "发布中"}}],
                 [{"recordId": "r1", "cells": {"status": "发布中"}}],
                 [{"recordId": "r1", "cells": {"status": "发布中"}}],
                 [{"recordId": "r1", "cells": {"status": "需人工处理"}}],
             ]):
            res = rowstore.write_cells("r1", {"status": "需人工处理"}, allow_write=True)
        self.assertTrue(res["verified"])
        self.assertEqual(wmock.call_count, 2)

        # 3) 读回一直网络失败（无法确认服务端状态）→ 绝不盲目补写，直接抛错
        with patch.object(rowstore, "existing_field_ids", return_value={"status"}), \
             patch.object(rowstore._dws, "write_rows", side_effect=dws.DwsNetworkError("超时")) as wmock, \
             patch.object(rowstore._dws, "read_records", side_effect=dws.DwsNetworkError("一直断网")):
            with self.assertRaises(dws.DwsNetworkError):
                rowstore.write_cells("r1", {"status": "需人工处理"}, allow_write=True)
        wmock.assert_called_once()

    def test_dws_lease_blocks_until_other_holder_releases(self):
        from shopmap.process_state import ProcessState
        import threading

        state = ProcessState(self.root)
        first = state.dws_lease()
        self.assertTrue(first.acquire())
        second = state.dws_lease()
        self.assertFalse(second.acquire_wait(timeout=0.05, poll=0.01))

        def release_later():
            import time as _t
            _t.sleep(0.08)
            first.release()

        t = threading.Thread(target=release_later)
        t.start()
        try:
            self.assertTrue(second.acquire_wait(timeout=2.0, poll=0.02))
        finally:
            second.release()
            t.join(2)
