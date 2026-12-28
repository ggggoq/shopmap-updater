# -*- coding: utf-8 -*-
"""聚焦测试：dws 只读瞬态重试、写操作防重放、确定性错误不盲重、脱敏诊断摘要与防抢锁治理。"""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from shopmap import diag, dws_client as dws, launcher
from shopmap.publish import batch, rowstore
from shopmap.settings import MAIN_FIELD, PLATFORM_FIELD


class DwsReadRetryAndDiagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(dws, "dws_binary", return_value="dws.exe"))
        self.enterContext(patch.object(diag, "log_dir", return_value=self.tmp))
        self.enterContext(patch.object(diag, "_desktop_folder", return_value=self.tmp))
        self.enterContext(patch.object(diag, "_last_report_folder", None))

    def test_readonly_transient_hsf_error_retries_with_backoff_and_succeeds(self):
        hsf_err = json.dumps({
            "error": {
                "category": "internal",
                "code": 1,
                "message": "[MCP_TOOL_ERROR] Hsf error; do not automatically retry or replay",
            }
        })
        ok_resp = json.dumps({"data": {"records": [{"recordId": "r1", "cells": {}}]}})
        sleeps: list[float] = []
        with patch.object(
            dws.subprocess,
            "run",
            side_effect=[
                subprocess.CompletedProcess([], 1, "", hsf_err),
                subprocess.CompletedProcess([], 1, "", hsf_err),
                subprocess.CompletedProcess([], 1, "", hsf_err),
                subprocess.CompletedProcess([], 0, ok_resp, ""),
            ],
        ) as mock_run, patch.object(dws.time, "sleep", side_effect=sleeps.append):
            payload = dws.run(["aitable", "record", "query", "--base-id", "b", "--table-id", "t"])
        self.assertEqual(mock_run.call_count, 4)
        self.assertEqual(sleeps, list(dws.READ_TRANSIENT_RETRY_DELAYS))
        self.assertEqual(payload["data"]["records"][0]["recordId"], "r1")

    def test_readonly_retries_base_resolution_unavailable_503_429_and_empty_exit1(self):
        cases = [
            ("BASE_RESOLUTION_UNAVAILABLE", json.dumps({
                "error": {
                    "category": "internal",
                    "code": 1,
                    "message": "[MCP_TOOL_ERROR] upstream failed (code: BASE_RESOLUTION_UNAVAILABLE)",
                }
            }), 1),
            ("http_503", json.dumps({
                "error": {"code": 1, "http_status": 503, "message": "Service Unavailable"}
            }), 1),
            ("rate_limit_429", json.dumps({
                "error": {"category": "rate_limit", "code": 429, "message": "too many requests"}
            }), 1),
            ("empty_exit_1", "", 1),
            ("win_abnormal_exit", "", 3221225794),
        ]
        ok_resp = json.dumps({"data": {"records": []}})
        for name, stderr_text, rc in cases:
            with self.subTest(case=name):
                with patch.object(
                    dws.subprocess,
                    "run",
                    side_effect=[
                        subprocess.CompletedProcess([], rc, "", stderr_text),
                        subprocess.CompletedProcess([], 0, ok_resp, ""),
                    ],
                ) as mock_run, patch.object(dws.time, "sleep"):
                    out = dws.run(["aitable", "record", "query"])
                self.assertEqual(mock_run.call_count, 2)
                self.assertEqual(out["data"]["records"], [])

    def test_readonly_exhausted_retries_writes_sanitized_diagnostic_report(self):
        err_json = json.dumps({
            "error": {
                "category": "internal",
                "code": 1,
                "reason": "upstream_unavailable",
                "stage": "response",
                "http_status": 503,
                "message": (
                    "[MCP_TOOL_ERROR] 店铺秘密名 SKU999999 token=secret_abc "
                    "https://secret.example.com/path (code: BASE_RESOLUTION_UNAVAILABLE)"
                ),
            }
        })
        with patch.object(
            dws.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1, "partial non-json", err_json),
        ) as mock_run, patch.object(dws.time, "sleep"):
            with self.assertRaises(dws.DwsError) as ctx:
                dws.run(["aitable", "record", "query"])
        self.assertEqual(mock_run.call_count, 4)
        exc = ctx.exception
        self.assertIn("尝试 4/4", exc.request_diagnostic)
        self.assertIn("只读", exc.request_diagnostic)

        hint = diag.report_hint("扫描失败", exc)
        report_path = Path(hint.split("错误日志：", 1)[1])
        report_text = report_path.read_text(encoding="utf-8-sig")
        for expected in (
            "错误码 1",
            "类别 internal",
            "原因 upstream_unavailable",
            "阶段 response",
            "HTTP 503",
            "子码 BASE_RESOLUTION_UNAVAILABLE",
            "分类 基础服务暂不可用",
            "尝试 4/4",
        ):
            self.assertIn(expected, report_text)
        for secret in ("店铺秘密名", "SKU999999", "secret_abc", "secret.example.com", "partial non-json"):
            self.assertNotIn(secret, report_text)

    def test_write_operation_never_retries_on_transient_dws_errors(self):
        cases = [
            json.dumps({
                "error": {
                    "category": "internal",
                    "code": 1,
                    "message": "[MCP_TOOL_ERROR] Hsf error; do not automatically retry or replay",
                }
            }),
            json.dumps({
                "error": {"category": "internal", "code": 1, "http_status": 503, "message": "Service Unavailable"}
            }),
            "",
        ]
        for stderr_text in cases:
            with self.subTest(stderr=stderr_text[:40]):
                with patch.object(
                    dws.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 1, "", stderr_text),
                ) as mock_run, patch.object(dws.time, "sleep") as sleep_mock:
                    with self.assertRaises(dws.DwsError) as ctx:
                        dws.run(["aitable", "record", "create"], allow_write=True)
                mock_run.assert_called_once()
                sleep_mock.assert_not_called()
                self.assertIn("尝试 1/1", ctx.exception.request_diagnostic)

    def test_non_retryable_deterministic_errors_fail_immediately_even_on_read(self):
        cases = [
            ("invalid_table_under_internal_category", json.dumps({
                "error": {
                    "category": "internal",
                    "code": 1,
                    "message": "[MCP_TOOL_ERROR] tableId must contain only letters and digits (code: INVALID_TABLE_ID)",
                }
            })),
            ("forbidden_403", json.dumps({
                "error": {"category": "permission", "code": "Forbidden", "http_status": 403, "message": "access denied"}
            })),
            ("unauthorized_401", json.dumps({
                "error": {"category": "auth", "code": 401, "message": "token expired, please login"}
            })),
            ("unknown_flag", "Error: unknown flag: --bad-flag"),
        ]
        for name, stderr_text in cases:
            with self.subTest(case=name):
                with patch.object(
                    dws.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 1, "", stderr_text),
                ) as mock_run, patch.object(dws.time, "sleep") as sleep_mock:
                    with self.assertRaises(dws.DwsError) as ctx:
                        dws.run(["aitable", "record", "query"])
                mock_run.assert_called_once()
                sleep_mock.assert_not_called()
                self.assertIn("尝试 1/4", ctx.exception.request_diagnostic)

    def test_parse_json_payload_handles_noise_braces_before_error_json(self):
        raw = '[aitable retry 1/3] debug {not-json}\n{"error": {"category": "internal", "code": 1, "message": "[MCP_TOOL_ERROR] Hsf error"}}'
        parsed = dws.parse_json_payload(raw)
        self.assertIsInstance(parsed, dict)
        self.assertEqual(parsed["error"]["code"], 1)
        self.assertEqual(parsed["error"]["category"], "internal")

    def test_safe_error_summary_filters_credential_like_uppercase_subcodes(self):
        exc = dws.DwsError(
            "dws 退出码 1：bad",
            {
                "error": {
                    "code": 1,
                    "message": "failed (code: ACCESS_TOKEN_LEAKED_DEMO) 内部敏感正文",
                }
            },
        )
        summary = dws.safe_error_summary(exc)
        self.assertIn("错误码 1", summary)
        self.assertNotIn("ACCESS_TOKEN_LEAKED_DEMO", summary)
        self.assertNotIn("内部敏感正文", summary)

        empty_exc = dws.DwsError("dws 退出码 1：", None)
        self.assertIn("空回执或非 JSON 响应", dws.safe_error_summary(empty_exc))


class RecheckBusyAndNarrowIndexTests(unittest.TestCase):
    def test_is_app_busy_for_recheck_blocks_during_foreground_steps_and_workers(self):
        idle_app = SimpleNamespace(
            workers=SimpleNamespace(active=lambda: []),
            env_step=SimpleNamespace(_busy=False),
            tab_map=SimpleNamespace(running=False),
            tab_import=SimpleNamespace(running=False, _scanning=False),
            sched_step=SimpleNamespace(_busy=False),
            review_step=SimpleNamespace(_loading=False, saving=False),
            tab_publish=SimpleNamespace(running=False, _loading=False),
        )
        self.assertFalse(launcher._is_app_busy_for_recheck(idle_app))

        idle_app.tab_import._scanning = True
        self.assertTrue(launcher._is_app_busy_for_recheck(idle_app))
        idle_app.tab_import._scanning = False

        idle_app.tab_map.running = True
        self.assertTrue(launcher._is_app_busy_for_recheck(idle_app))
        idle_app.tab_map.running = False

        idle_app.workers = SimpleNamespace(active=lambda: [object()])
        self.assertTrue(launcher._is_app_busy_for_recheck(idle_app))

    def test_existing_index_published_only_passes_three_fields_and_default_keeps_compat(self):
        sample_rows = [
            {
                "recordId": "rec_1",
                "cells": {
                    MAIN_FIELD["视频路径"]: r"\\server\share\a.mp4",
                    PLATFORM_FIELD["tmall"]["workid"]: "w123",
                },
            }
        ]
        with patch.object(rowstore._dws, "read_table_rows", return_value=sample_rows) as read_mock:
            idx_narrow = batch.existing_index(published_only=True)
            idx_full = batch.existing_index()

        self.assertEqual(len(idx_narrow), 1)
        self.assertEqual(next(iter(idx_narrow.values()))["workid"], "w123")
        self.assertEqual(len(idx_full), 1)
        first_call = read_mock.call_args_list[0]
        second_call = read_mock.call_args_list[1]
        self.assertEqual(
            first_call.kwargs.get("field_ids"),
            [
                MAIN_FIELD["视频路径"],
                PLATFORM_FIELD["tmall"]["workid"],
                PLATFORM_FIELD["douyin"]["workid"],
            ],
        )
        self.assertNotIn("field_ids", second_call.kwargs)


if __name__ == "__main__":
    unittest.main()
