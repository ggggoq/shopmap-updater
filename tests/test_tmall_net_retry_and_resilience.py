# -*- coding: utf-8 -*-
"""聚焦静默单测：光合网络抗抖重试、executor 暂停分类与首因摘要、dws 限流安全退避、后台复查让路与终止态止刷。"""
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import py_compile
import queue
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from shopmap import diag
from shopmap import dws_client as dws
from shopmap.lifecycle import Workers
from shopmap.owned_process import ProcessCleanupError
from shopmap.process_state import ProcessState
from shopmap.publish import executor as ex, recheck
from shopmap.publish.platforms import PlatformError
from shopmap.publish_gui import PublishPanel
from shopmap.settings import MAIN_FIELD


def _load_tmall_uploader_module():
    """直接按路径加载 multi-platform-auto-upload/uploader/tmall_uploader/main.py（带轻量 stub，无外部进程/弹窗）。"""
    repo_root = Path(__file__).resolve().parents[2]
    target = repo_root / "multi-platform-auto-upload" / "uploader" / "tmall_uploader" / "main.py"
    if not target.is_file():
        raise unittest.SkipTest(f"未找到 tmall_uploader/main.py：{target}")

    stub_names = (
        "patchright",
        "patchright.async_api",
        "utils",
        "utils.config",
        "utils.base_social_media",
        "utils.log",
        "uploader",
        "uploader.base_video",
    )
    saved = {name: sys.modules.get(name) for name in stub_names}
    logs: list[tuple[str, str]] = []
    try:
        pr = types.ModuleType("patchright")
        pr.__path__ = []
        pr_async = types.ModuleType("patchright.async_api")
        pr_async.Page = object
        pr_async.Playwright = object
        pr_async.async_playwright = None
        sys.modules["patchright"] = pr
        sys.modules["patchright.async_api"] = pr_async

        for name in ("utils", "uploader"):
            pkg = types.ModuleType(name)
            pkg.__path__ = []
            sys.modules[name] = pkg

        u_cfg = types.ModuleType("utils.config")
        u_cfg.DEBUG_MODE = False
        u_cfg.LOCAL_CHROME_HEADLESS = True
        u_cfg.LOCAL_CHROME_PATH = ""
        sys.modules["utils.config"] = u_cfg

        u_bsm = types.ModuleType("utils.base_social_media")

        async def _fake_set_init_script(ctx):
            return ctx

        u_bsm.set_init_script = _fake_set_init_script
        sys.modules["utils.base_social_media"] = u_bsm

        u_log = types.ModuleType("utils.log")
        u_log.tmall_logger = SimpleNamespace(
            info=lambda msg, *a, **k: logs.append(("INFO", str(msg))),
            warning=lambda msg, *a, **k: logs.append(("WARN", str(msg))),
            error=lambda msg, *a, **k: logs.append(("ERROR", str(msg))),
            success=lambda msg, *a, **k: logs.append(("SUCCESS", str(msg))),
        )
        sys.modules["utils.log"] = u_log

        u_base = types.ModuleType("uploader.base_video")

        class _FakeBaseVideoUploader:
            def validate_video_file(self, path):
                return path

        u_base.BaseVideoUploader = _FakeBaseVideoUploader
        sys.modules["uploader.base_video"] = u_base

        spec = importlib.util.spec_from_file_location("_test_tmall_net_retry_main", target)
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        mod._captured_logs = logs
        return mod, target
    finally:
        for name, prev in saved.items():
            if prev is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prev


class _FakePage:
    def __init__(self, goto_effects, final_url="https://creator.guanghe.taobao.com/page/"):
        self._effects = list(goto_effects)
        self.url = ""
        self.final_url = final_url
        self.goto_calls: list[dict] = []
        self.screenshot_calls = 0

    async def goto(self, url, *, wait_until="domcontentloaded", timeout=None):
        self.goto_calls.append({"url": url, "wait_until": wait_until, "timeout": timeout})
        effect = self._effects.pop(0) if self._effects else None
        if isinstance(effect, BaseException):
            raise effect
        self.url = effect if isinstance(effect, str) else self.final_url
        return None

    async def screenshot(self, **_kwargs):
        self.screenshot_calls += 1


class _FakeContext:
    def __init__(self, page: _FakePage):
        self._page = page
        self.closed = False
        self.saved_state = None

    async def new_page(self):
        return self._page

    async def storage_state(self, path=None):
        self.saved_state = path

    async def close(self):
        self.closed = True


class _FakeBrowser:
    def __init__(self, page: _FakePage):
        self._context = _FakeContext(page)
        self.closed = False

    async def new_context(self, **_kwargs):
        return self._context

    async def close(self):
        self.closed = True


class _FakeAsyncPlaywrightCM:
    def __init__(self, browser: _FakeBrowser):
        self._browser = browser

    async def __aenter__(self):
        return SimpleNamespace(_browser=self._browser)

    async def __aexit__(self, exc_type, exc, tb):
        return False


class TmallNetRetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.mod, self.main_path = _load_tmall_uploader_module()
        self.cookie_file = self.tmp / "tmall_account.json"
        self.cookie_file.write_text("{}", encoding="utf-8")

    def test_py_compile_tmall_main_succeeds(self):
        py_compile.compile(str(self.main_path), doraise=True)

    def test_transient_nav_error_classifier(self):
        for msg in (
            "Page.goto: net::ERR_CONNECTION_TIMED_OUT at https://creator.guanghe.taobao.com/page/",
            "Page.goto: net::ERR_CONNECTION_RESET",
            "Page.goto: net::ERR_TIMED_OUT",
            "Page.goto: net::ERR_NAME_NOT_RESOLVED",
            "Page.goto: net::ERR_NETWORK_CHANGED",
            "Page.goto: net::ERR_SOCKET_NOT_CONNECTED",
            "Page.goto: Timeout 45000ms exceeded.",
        ):
            self.assertTrue(self.mod._is_transient_nav_error(RuntimeError(msg)), msg)
        for msg in (
            "cookie文件已失效",
            "ValueError: invalid storage_state json",
            "Locator.click: Timeout 5000ms exceeded",
        ):
            self.assertFalse(self.mod._is_transient_nav_error(RuntimeError(msg)), msg)

    def test_cookie_auth_retries_transient_timeout_and_succeeds(self):
        page = _FakePage([
            RuntimeError("Page.goto: net::ERR_CONNECTION_TIMED_OUT"),
            RuntimeError("Page.goto: Timeout 45000ms exceeded"),
            "https://creator.guanghe.taobao.com/page/",
        ])
        browser = _FakeBrowser(page)
        sleeps: list[float] = []

        async def _fake_sleep(sec):
            sleeps.append(float(sec))

        async def _fake_launch(_pw, headless=True):
            return browser

        with patch.object(self.mod, "async_playwright", return_value=_FakeAsyncPlaywrightCM(browser)), \
             patch.object(self.mod, "_launch_browser", side_effect=_fake_launch), \
             patch.object(self.mod.asyncio, "sleep", side_effect=_fake_sleep):
            ok = asyncio.run(self.mod.cookie_auth(str(self.cookie_file)))

        self.assertTrue(ok)
        self.assertEqual(len(page.goto_calls), 3)
        self.assertTrue(all(call["timeout"] == 45000 for call in page.goto_calls))
        # 前两次网络重试退避 2.0s、4.0s，成功后 cookie_auth 等待页面稳定 5.0s
        self.assertEqual(sleeps[:2], [2.0, 4.0])
        self.assertTrue(browser.closed)

    def test_cookie_auth_all_3_timeouts_raises_network_error_not_cookie_expired(self):
        page = _FakePage([
            RuntimeError("Page.goto: net::ERR_CONNECTION_TIMED_OUT"),
            RuntimeError("Page.goto: net::ERR_CONNECTION_TIMED_OUT"),
            RuntimeError("Page.goto: net::ERR_CONNECTION_TIMED_OUT"),
        ])
        browser = _FakeBrowser(page)
        sleeps: list[float] = []

        async def _fake_sleep(sec):
            sleeps.append(float(sec))

        async def _fake_launch(_pw, headless=True):
            return browser

        with patch.object(self.mod, "async_playwright", return_value=_FakeAsyncPlaywrightCM(browser)), \
             patch.object(self.mod, "_launch_browser", side_effect=_fake_launch), \
             patch.object(self.mod.asyncio, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(self.mod.tmall_setup(str(self.cookie_file), handle=False))

        self.assertIn("TMALL_NETWORK_ERROR:", str(ctx.exception))
        self.assertIn("net::ERR_CONNECTION_TIMED_OUT", str(ctx.exception))
        self.assertNotIn("cookie is missing or expired", str(ctx.exception).lower())
        self.assertEqual(len(page.goto_calls), 3)
        self.assertEqual(sleeps, [2.0, 4.0])
        self.assertTrue(any("TMALL_NETWORK_ERROR:" in msg for lvl, msg in self.mod._captured_logs if lvl == "ERROR"))
        self.assertTrue(browser.closed)

    def test_cookie_auth_login_redirect_returns_false_immediately_without_retry(self):
        page = _FakePage(["https://login.taobao.com/member/login.jhtml"])
        browser = _FakeBrowser(page)
        sleeps: list[float] = []

        async def _fake_sleep(sec):
            sleeps.append(float(sec))

        async def _fake_launch(_pw, headless=True):
            return browser

        with patch.object(self.mod, "async_playwright", return_value=_FakeAsyncPlaywrightCM(browser)), \
             patch.object(self.mod, "_launch_browser", side_effect=_fake_launch), \
             patch.object(self.mod.asyncio, "sleep", side_effect=_fake_sleep):
            ok = asyncio.run(self.mod.tmall_setup(str(self.cookie_file), handle=False))

        self.assertFalse(ok)
        self.assertEqual(len(page.goto_calls), 1)
        self.assertEqual(sleeps, [5.0])

    def test_tmall_video_publish_page_goto_retries_and_never_retries_non_transient(self):
        video_file = self.tmp / "demo.mp4"
        video_file.write_bytes(b"00")
        page = _FakePage([
            RuntimeError("Page.goto: net::ERR_CONNECTION_TIMED_OUT"),
            "https://creator.guanghe.taobao.com/page/pubNew/video",
        ])
        browser = _FakeBrowser(page)
        sleeps: list[float] = []

        async def _fake_sleep(sec):
            sleeps.append(float(sec))

        async def _fake_launch(_pw, headless=True):
            return browser

        uploader = self.mod.TmallVideo(
            file_path=str(video_file),
            title="测试标题",
            desc="测试正文",
            account_file=str(self.cookie_file),
            dry_run=True,
        )

        # 0) 前置 validate_upload_args 遇 TmallNetworkError 应记录 UPLOAD_FAILED: TMALL_NETWORK_ERROR 并上抛
        self.mod._captured_logs.clear()

        async def _raise_pre_net():
            raise self.mod.TmallNetworkError("TMALL_NETWORK_ERROR: Page.goto: net::ERR_CONNECTION_TIMED_OUT")

        async def _noop_validate():
            return None

        with patch.object(uploader, "validate_upload_args", new=_raise_pre_net):
            with self.assertRaises(RuntimeError) as pre_ctx:
                asyncio.run(uploader.upload(SimpleNamespace()))
        self.assertIn("TMALL_NETWORK_ERROR:", str(pre_ctx.exception))
        self.assertTrue(
            any("UPLOAD_FAILED: TMALL_NETWORK_ERROR:" in msg for lvl, msg in self.mod._captured_logs if lvl == "ERROR")
        )

        # 1) 打开发布页遇到 1 次瞬时超时后自动重试成功进入后续步骤
        sentinel = RuntimeError("STOP_AT_FIND_FRAME")

        async def _raise_sentinel(_page):
            raise sentinel

        with patch.object(uploader, "validate_upload_args", new=_noop_validate), \
             patch.object(self.mod, "_launch_browser", side_effect=_fake_launch), \
             patch.object(uploader, "_find_publish_frame", new=_raise_sentinel), \
             patch.object(self.mod.asyncio, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(uploader.upload(SimpleNamespace()))

        self.assertIs(ctx.exception, sentinel)
        self.assertEqual(len(page.goto_calls), 2)
        self.assertEqual(page.goto_calls[0]["timeout"], 45000)
        self.assertEqual(sleeps[:1], [2.0])

        # 2) 打开发布页 3 次全超时抛出 TMALL_NETWORK_ERROR 且日志记录 UPLOAD_FAILED: TMALL_NETWORK_ERROR
        self.mod._captured_logs.clear()
        page_fail = _FakePage([
            RuntimeError("Page.goto: net::ERR_CONNECTION_TIMED_OUT"),
            RuntimeError("Page.goto: net::ERR_CONNECTION_TIMED_OUT"),
            RuntimeError("Page.goto: net::ERR_CONNECTION_TIMED_OUT"),
        ])
        browser_fail = _FakeBrowser(page_fail)
        sleeps.clear()

        async def _fake_launch_fail(_pw, headless=True):
            return browser_fail

        with patch.object(uploader, "validate_upload_args", new=_noop_validate), \
             patch.object(self.mod, "_launch_browser", side_effect=_fake_launch_fail), \
             patch.object(self.mod.asyncio, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(RuntimeError) as ctx2:
                asyncio.run(uploader.upload(SimpleNamespace()))

        self.assertIn("TMALL_NETWORK_ERROR:", str(ctx2.exception))
        self.assertEqual(len(page_fail.goto_calls), 3)
        self.assertEqual(sleeps, [2.0, 4.0])
        self.assertTrue(
            any("UPLOAD_FAILED: TMALL_NETWORK_ERROR:" in msg for lvl, msg in self.mod._captured_logs if lvl == "ERROR")
        )

        # 3) 非瞬时错误立即抛出，不盲目重试
        page_non_net = _FakePage([ValueError("unexpected protocol error")])
        browser_non_net = _FakeBrowser(page_non_net)
        sleeps.clear()

        async def _fake_launch_non_net(_pw, headless=True):
            return browser_non_net

        with patch.object(uploader, "validate_upload_args", new=_noop_validate), \
             patch.object(self.mod, "_launch_browser", side_effect=_fake_launch_non_net), \
             patch.object(self.mod.asyncio, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(ValueError):
                asyncio.run(uploader.upload(SimpleNamespace()))

        self.assertEqual(len(page_non_net.goto_calls), 1)
        self.assertEqual(sleeps, [])


class ExecutorPauseKindTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(ex, "LOG_DIR", self.tmp))
        self.log = self.tmp / "upload.log"
        self.row = {"recordId": "rec_1", "cells": {}}
        self.enterContext(patch.object(ex, "plan_for", return_value={
            "action": "run", "标题": "测试标题", "视频": "demo.mp4", "声明": "测试"
        }))
        self.enterContext(patch.object(ex, "build_platform_args", return_value=["demo"]))
        self.enterContext(patch.object(ex.dws, "write_cells"))
        self.enterContext(patch.object(dws, "read_records", return_value=[]))

    def test_tmall_failure_keeps_2_tuple_and_detail_classifies_network_vs_login_vs_business(self):
        cases = [
            (
                "ERROR | ❌ UPLOAD_FAILED: TMALL_NETWORK_ERROR: 访问光合首页校验登录时连续连接失败: Page.goto: net::ERR_CONNECTION_TIMED_OUT",
                True, "network", "无法连接光合页面",
            ),
            (
                "WARN | 打开光合页面遇到瞬时网络错误（第 1/3 次），2 秒后重试: Page.goto: net::ERR_CONNECTION_TIMED_OUT\n"
                "RuntimeError: Tmall cookie is missing or expired: acc.json",
                True, "login", "登录校验未通过",
            ),
            (
                "ERROR | cookie文件已失效，请先完成淘宝光合平台登录",
                True, "login", "登录校验未通过",
            ),
            (
                "ERROR | ❌ UPLOAD_FAILED: 视频上传失败：视频时长不能小于5秒",
                False, "", "",
            ),
        ]
        for text, expect_pause, expect_kind, expect_reason_part in cases:
            with self.subTest(kind=expect_kind, text=text[:30]):
                self.log.write_text(text, encoding="utf-8")
                res = {"log": str(self.log), "exit": 1}
                note2, pause2 = ex._tmall_failure(res, "店铺A")
                note4, pause4, kind4, short4 = ex._tmall_failure_detail(res, "店铺A")
                self.assertEqual((note2, pause2), (note4, pause4))
                self.assertEqual(pause4, expect_pause)
                self.assertEqual(kind4, expect_kind)
                if expect_pause:
                    self.assertLessEqual(len(short4), 80)
                    self.assertNotIn("｜日志：", short4)
                    self.assertNotIn("｜截图：", short4)
                    self.assertIn(expect_reason_part, short4)
                else:
                    self.assertEqual(short4, "")

    def test_execute_row_exposes_pause_kind_and_pause_reason_across_paths(self):
        # 1) 上传前网络错误 -> pause_kind="network"
        self.log.write_text("RuntimeError: TMALL_NETWORK_ERROR: Page.goto: net::ERR_CONNECTION_TIMED_OUT", encoding="utf-8")
        with patch.object(ex, "run_publish", return_value={"ok": False, "exit": 1, "log": str(self.log)}):
            out = ex.execute_row(self.row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]
        self.assertTrue(out["pause_account"])
        self.assertEqual(out["pause_kind"], "network")
        self.assertTrue(0 < len(out["pause_reason"]) <= 80)
        self.assertNotIn("｜日志：", out["pause_reason"])

        # 2) 上传前登录失效 -> pause_kind="login"
        self.log.write_text("Tmall cookie is missing or expired", encoding="utf-8")
        with patch.object(ex, "run_publish", return_value={"ok": False, "exit": 1, "log": str(self.log)}):
            out2 = ex.execute_row(self.row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]
        self.assertTrue(out2["pause_account"])
        self.assertEqual(out2["pause_kind"], "login")
        self.assertTrue(0 < len(out2["pause_reason"]) <= 80)

        # 3) 反查网络两次连接失败 -> pause_kind="network"
        with patch.object(ex, "run_publish", return_value={"ok": True, "log": str(self.log)}), \
             patch.object(ex, "lookup_by_title", return_value={
                 "found": False, "pause_account": True, "reason": "两次连接光合作品管理页均未成功，请检查新电脑的网络"
             }):
            out3 = ex.execute_row(self.row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]
        self.assertTrue(out3["pause_account"])
        self.assertEqual(out3["pause_kind"], "network")
        self.assertIn("两次连接光合", out3["pause_reason"])

        # 4) 反查登录失效 -> pause_kind="login"
        with patch.object(ex, "run_publish", return_value={"ok": True, "log": str(self.log)}), \
             patch.object(ex, "lookup_by_title", return_value={
                 "found": False, "pause_account": True, "reason": "光合登录已失效，请扫码登录"
             }):
            out4 = ex.execute_row(self.row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]
        self.assertTrue(out4["pause_account"])
        self.assertEqual(out4["pause_kind"], "login")
        self.assertIn("光合登录已失效", out4["pause_reason"])

        # 5) PlatformWriteError 由 DwsNetworkError 引起 -> pause_kind="network"
        with patch.object(ex.dws, "write_cells", side_effect=dws.DwsNetworkError("钉钉连接超时")):
            out5 = ex.execute_row(self.row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]
        self.assertTrue(out5["pause_account"])
        self.assertEqual(out5["pause_kind"], "network")
        self.assertTrue(0 < len(out5["pause_reason"]) <= 80)

        # 6) 退出后 is_publishing 归零
        self.assertFalse(ex.is_publishing())


class DwsRateLimitAndSafeRetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.fake_exe = self.tmp / "dws.exe"
        self.fake_exe.write_bytes(b"fake-dws")
        dws._probe_cli_flags.cache_clear()
        dws._probe_query_flags.cache_clear()
        dws._probe_cli_version.cache_clear()

    def tearDown(self):
        dws._probe_cli_flags.cache_clear()
        dws._probe_query_flags.cache_clear()
        dws._probe_cli_version.cache_clear()

    def test_readonly_retries_threadpool_busy_and_business_success_false(self):
        cases = [
            ("threadpool_busy", json.dumps({
                "error": {
                    "category": "api",
                    "code": 1,
                    "message": "[MCP_TOOL_ERROR] THREADPOOL_BUSY: HSF-Provider thread pool exhausted",
                }
            })),
            ("business_success_false", json.dumps({
                "error": {
                    "category": "api",
                    "code": 1,
                    "message": "business error: success=false",
                }
            })),
            ("zh_busy", json.dumps({
                "error": {"category": "api", "code": 1, "message": "系统繁忙，请稍后重试"}
            })),
            ("zh_service_busy", json.dumps({
                "error": {"category": "api", "code": 1, "message": "服务繁忙"}
            })),
        ]
        ok_resp = json.dumps({"data": {"records": [{"recordId": "r1", "cells": {}}]}})
        for name, err_body in cases:
            with self.subTest(case=name):
                sleeps: list[float] = []
                with patch.object(dws, "dws_binary", return_value="mock-dws.exe"), \
                     patch.object(dws.time, "sleep", side_effect=sleeps.append), \
                     patch.object(
                         dws.subprocess,
                         "run",
                         side_effect=[
                             subprocess.CompletedProcess([], 1, "", err_body),
                             subprocess.CompletedProcess([], 1, "", err_body),
                             subprocess.CompletedProcess([], 0, ok_resp, ""),
                         ],
                     ) as m_run:
                    payload = dws.run(["aitable", "record", "query", "--record-ids", "r1"])
                self.assertEqual(m_run.call_count, 3)
                self.assertEqual(sleeps, [1.5, 3.5])
                self.assertEqual(payload["data"]["records"][0]["recordId"], "r1")

    def test_all_query_resumes_cursor_on_business_success_false_mid_pagination(self):
        help_bytes = b"Flags:\n  --all\n  --limit int\n  --page-limit int\nGlobal Flags:\n  --proxy string\n  --timeout int\n"
        partial_err = json.dumps({
            "error": {
                "category": "api",
                "code": 1,
                "message": "business error: success=false",
                "details": {
                    "incomplete_result": {
                        "complete": False,
                        "hasMore": True,
                        "cursor": "cur_400",
                        "records": [{"recordId": "r1", "cells": {}}, {"recordId": "r2", "cells": {}}],
                    }
                },
            }
        })
        final_ok = json.dumps({
            "data": {
                "complete": True,
                "hasMore": False,
                "fetchedCount": 2,
                "records": [{"recordId": "r3", "cells": {}}],
            }
        })
        responses = iter([
            subprocess.CompletedProcess([], 1, "", partial_err),
            subprocess.CompletedProcess([], 0, final_ok, ""),
        ])

        def fake_subproc(cmd, *_a, **_k):
            if "--help" in cmd:
                return subprocess.CompletedProcess(cmd, 0, help_bytes, b"")
            if "--version" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "dws version v1.0.71\n", "")
            return next(responses)

        sleeps: list[float] = []
        with patch.object(dws, "dws_binary", return_value=str(self.fake_exe)), \
             patch.object(dws.subprocess, "run", side_effect=fake_subproc), \
             patch.object(dws.time, "sleep", side_effect=sleeps.append):
            rows = dws.read_table_rows("tbl_main")
        self.assertEqual([r["recordId"] for r in rows], ["r1", "r2", "r3"])
        self.assertEqual(sleeps, [1.5])

    def test_update_main_rows_readback_then_bounded_retry_only_missing_rows(self):
        rows = [
            {"recordId": "r1", "cells": {"f1": "v1"}},
            {"recordId": "r2", "cells": {"f1": "v2"}},
        ]
        busy_err = dws.DwsError(
            "dws 退出码 1：[MCP_TOOL_ERROR] THREADPOOL_BUSY HSF-Provider thread pool",
            {"error": {"category": "api", "code": 1, "message": "[MCP_TOOL_ERROR] THREADPOOL_BUSY"}},
        )
        submitted: list[list[str]] = []

        def fake_write(group, table_id, *, allow_write):
            submitted.append([r["recordId"] for r in group])
            if len(submitted) == 1:
                raise busy_err
            return {"ok": True, "written": len(group), "created_ids": []}

        # 读回发现 r1 已落盘，只有 r2 未生效 -> 补试仅重发 r2，不覆盖 r1
        readback_rows = [
            {"recordId": "r1", "cells": {"f1": "v1"}},
            {"recordId": "r2", "cells": {"f1": "old"}},
        ]
        sleeps: list[float] = []
        with patch.object(dws, "write_rows", side_effect=fake_write), \
             patch.object(dws, "read_records", return_value=readback_rows) as m_read, \
             patch.object(dws.time, "sleep", side_effect=sleeps.append):
            dws.update_main_rows(rows)

        self.assertEqual(submitted, [["r1", "r2"], ["r2"]])
        self.assertEqual(m_read.call_count, len(dws.UPDATE_CONFIRM_DELAYS))
        self.assertIn(dws.UPDATE_BUSY_RETRY_DELAYS[0], sleeps)

    def test_update_main_rows_already_landed_on_busy_error_never_resends(self):
        rows = [{"recordId": "r1", "cells": {"f1": "v1"}}]
        busy_err = dws.DwsError("dws 退出码 1：business error: success=false")
        with patch.object(dws, "write_rows", side_effect=busy_err) as m_write, \
             patch.object(dws, "read_records", return_value=[{"recordId": "r1", "cells": {"f1": "v1"}}]), \
             patch.object(dws.time, "sleep"):
            dws.update_main_rows(rows)
        m_write.assert_called_once()

    def test_update_main_rows_stops_after_max_busy_retries(self):
        rows = [{"recordId": "r1", "cells": {"f1": "v1"}}]
        busy_err = dws.DwsError("dws 退出码 1：business error: success=false")
        with patch.object(dws, "write_rows", side_effect=busy_err) as m_write, \
             patch.object(dws, "read_records", return_value=[{"recordId": "r1", "cells": {"f1": "old"}}]), \
             patch.object(dws.time, "sleep"):
            with self.assertRaisesRegex(dws.DwsError, "有限重试 2 次后"):
                dws.update_main_rows(rows)
        # 1 次首次提交 + 最多 2 次补试 = 3 次
        self.assertEqual(m_write.call_count, 1 + len(dws.UPDATE_BUSY_RETRY_DELAYS))

    def test_create_records_never_blindly_retries_on_threadpool_busy_or_success_false(self):
        for err_msg in (
            "[MCP_TOOL_ERROR] THREADPOOL_BUSY: HSF-Provider thread pool",
            "business error: success=false",
        ):
            with self.subTest(err_msg=err_msg):
                err_json = json.dumps({"error": {"category": "api", "code": 1, "message": err_msg}})
                with patch.object(dws, "dws_binary", return_value="mock-dws.exe"), \
                     patch("shopmap.settings.work_dir", return_value=self.tmp), \
                     patch.object(dws.time, "sleep") as m_sleep, \
                     patch.object(
                         dws.subprocess,
                         "run",
                         return_value=subprocess.CompletedProcess([], 1, "", err_json),
                     ) as m_run:
                    with self.assertRaises(dws.DwsError):
                        dws.write_rows([{"cells": {"f1": "new_row"}}], "tbl_main", allow_write=True)
                m_run.assert_called_once()
                m_sleep.assert_not_called()


class RecheckYieldAndStopChurnTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.state = ProcessState(self.tmp)
        self.enterContext(patch.object(recheck, "log_dir", return_value=self.tmp))

    def test_scheduler_and_run_once_yield_when_foreground_publishing(self):
        now = [100.0]
        busy = [True]
        ran = []
        scheduler = recheck.RecheckScheduler(
            state=self.state,
            runner=lambda st: (ran.append(now[0]), 0)[1],
            interval_sec=1800.0,
            startup_delay_sec=10.0,
            is_busy=lambda: busy[0],
            clock=lambda: now[0],
        )
        now[0] += 10.0
        # 连续两次忙碌到期：均让路且仅记 1 行日志不刷屏
        self.assertFalse(scheduler.poll())
        now[0] += 30.0
        self.assertFalse(scheduler.poll())
        self.assertEqual(ran, [])
        log_text = (self.tmp / "光合自动复查.log").read_text("utf-8")
        self.assertEqual(log_text.count("前台正在执行发布，本轮光合自动复查自动让路"), 1)

        # 前台空闲后自动恢复执行
        busy[0] = False
        now[0] += 30.0
        self.assertTrue(scheduler.poll())
        self.assertEqual(len(ran), 1)

        # run_once 直接调用时：若处于 executor 发布上下文中，也自动让路不读表
        with patch.object(recheck.ex.dws, "read_rows", side_effect=AssertionError("忙碌时不应读表")), \
             ex._publishing_scope():
            self.assertEqual(recheck.run_once(self.state), 0)

    def test_run_once_breaks_mid_loop_when_foreground_publish_starts(self):
        rows = [
            {"recordId": "r1", "cells": {recheck.PF["workid"]: "", recheck.PF["status"]: "需人工处理", recheck.PF["fail"]: ex._VERIFY_HINT + "暂未找到"}},
            {"recordId": "r2", "cells": {recheck.PF["workid"]: "", recheck.PF["status"]: "需人工处理", recheck.PF["fail"]: ex._VERIFY_HINT + "暂未找到"}},
        ]
        busy = [False]
        checked: list[str] = []

        def fake_check(row, _all_rows):
            checked.append(row["recordId"])
            # 核对完第 1 条后前台开始发布，第 2 条必须立刻让路不启动
            busy[0] = True
            return "待复查：暂未找到"

        with patch.object(recheck.ex.dws, "read_rows", return_value=rows), \
             patch.object(recheck, "recheck_row", side_effect=fake_check):
            rc = recheck.run_once(self.state, is_busy=lambda: busy[0])

        self.assertEqual(rc, 0)
        self.assertEqual(checked, ["r1"])
        log_text = (self.tmp / "光合自动复查.log").read_text("utf-8")
        self.assertIn("前台正在执行发布，本轮光合自动复查自动让路", log_text)

    def test_scheduler_with_workers_does_not_false_yield_on_own_thread(self):
        jobs = Workers()
        now = [500.0]
        rows = [
            {"recordId": "r1", "cells": {recheck.PF["workid"]: "", recheck.PF["status"]: "需人工处理", recheck.PF["fail"]: ex._VERIFY_HINT + "暂未找到"}},
        ]
        checked: list[str] = []

        def fake_check(row, _all_rows):
            checked.append(row["recordId"])
            return "待复查：暂未找到"

        scheduler = recheck.RecheckScheduler(
            state=self.state,
            workers=jobs,
            interval_sec=1800.0,
            startup_delay_sec=5.0,
            is_busy=lambda: bool(jobs.active()),
            clock=lambda: now[0],
        )
        now[0] += 5.0
        with patch.object(recheck.ex.dws, "read_rows", return_value=rows), \
             patch.object(recheck, "recheck_row", side_effect=fake_check):
            self.assertTrue(scheduler.poll())
            for t in tuple(jobs._threads):
                t.join(3)
        self.assertEqual(checked, ["r1"])

    def test_fingerprint_drift_writes_once_then_stops_churning_forever(self):
        now = datetime.now(ex.TZ8)
        old_fp = "0123456789abcdef"
        row = {
            "recordId": "r_drift",
            "cells": {
                recheck.PF["workid"]: "",
                recheck.PF["status"]: "需人工处理",
                recheck.PF["fail"]: f"{ex._VERIFY_HINT}{ex._SUBMIT_MARK}2026-12-28 10:00 [{old_fp}]；最近核对 10:05：暂未找到",
                MAIN_FIELD["标题"]: "已修改的新标题",
                MAIN_FIELD["定时发布"]: "2026-12-30 18:00",
            },
        }
        # 第 1 轮：尚未写回终止态提示，正常判定并写回「提交后账号、素材、标题或排期已更改，请核对原记录」
        self.assertTrue(recheck.pending(row, now))
        with patch.object(recheck.dws_client, "read_records", return_value=[deepcopy(row)]), \
             patch.object(ex, "lookup_by_title", side_effect=AssertionError("指纹漂移不应打开浏览器查作品")), \
             patch.object(ex.dws, "write_cells") as m_write:
            detail = recheck.recheck_row(row, [row])

        self.assertIn("提交后账号、素材、标题或排期已更改，请核对原记录", detail)
        m_write.assert_called_once()
        written_note = row["cells"][recheck.PF["fail"]]
        self.assertTrue(written_note.startswith(ex._VERIFY_HINT))
        self.assertIn("提交后账号、素材、标题或排期已更改，请核对原记录", written_note)
        self.assertNotIn("每半小时", written_note)
        self.assertIn("不再自动复查", written_note)

        # 防重发守卫仍然生效：plan_for 拒绝重复提交该行，且不对终止态误承诺「每半小时」复查
        plan = ex.plan_for(row, "tmall", ignore_status=True)
        self.assertEqual(plan["action"], "skip")
        self.assertIn("核对", plan["reason"])
        self.assertNotIn("每半小时", plan["reason"])

        # 第 2 轮：pending 直接判 False；run_once 零单行读取、零写回、零刷屏
        self.assertFalse(recheck.pending(row, now))
        narrow_drift = {
            "recordId": "r_drift",
            "cells": {
                recheck.PF["workid"]: "",
                recheck.PF["status"]: "需人工处理",
                recheck.PF["fail"]: written_note,
            },
        }
        with patch.object(recheck.ex.dws, "read_rows", return_value=[narrow_drift]), \
             patch.object(recheck.dws_client, "read_records", side_effect=AssertionError("终止态行不应再补拉单行")), \
             patch.object(ex, "lookup_by_title", side_effect=AssertionError("终止态行不应打开浏览器")), \
             patch.object(ex.dws, "write_cells", side_effect=AssertionError("终止态行不应反复写回")):
            rc = recheck.run_once(self.state)
        self.assertEqual(rc, 0)
        log_text = (self.tmp / "光合自动复查.log").read_text("utf-8")
        self.assertIn("待核对 0 条（已跳过 1 条人工核对终止态记录）", log_text)
        self.assertNotIn("r_drift 待复查", log_text)

        # 直接调用 recheck_row 也不再消耗任何 dws 读取/写入
        with patch.object(recheck.dws_client, "read_records", side_effect=AssertionError("不应读单行")), \
             patch.object(ex.dws, "write_cells", side_effect=AssertionError("不应写回")):
            self.assertEqual(recheck.recheck_row(narrow_drift, [narrow_drift]), "已标记人工核对终止态，本轮跳过")

    def test_terminal_recheck_plan_for_never_promises_half_hour_recheck(self):
        """终止态待核对行调 plan_for(ignore_status=True) 必须拦截重发，且跳过文案不包含「每半小时」。"""
        for idx, reason in enumerate(recheck.TERMINAL_RECHECK_REASONS):
            row = {
                "recordId": f"r_term_{idx}",
                "cells": {
                    recheck.PF["workid"]: "",
                    recheck.PF["status"]: "需人工处理",
                    recheck.PF["fail"]: f"{ex._VERIFY_HINT}{reason}；不再自动复查，请人工核对原记录，不重发。",
                    MAIN_FIELD["标题"]: f"终止态测试标题_{idx}",
                },
            }
            plan = ex.plan_for(row, "tmall", ignore_status=True)
            self.assertEqual(plan["action"], "skip")
            self.assertIn("核对", plan["reason"])
            self.assertNotIn("每半小时", plan["reason"])

    def test_scheduler_workers_start_exception_resets_running_flag(self):
        now = [100.0]
        ran = []

        class _FlakyWorkers:
            stop = threading.Event()

            def __init__(self):
                self.calls = 0

            def active(self):
                return []

            def start(self, target, name=None):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("thread spawn failed")
                target()
                return SimpleNamespace(name=name)

        workers = _FlakyWorkers()
        scheduler = recheck.RecheckScheduler(
            state=self.state,
            workers=workers,
            runner=lambda _st: (ran.append(1), 0)[1],
            interval_sec=1800.0,
            startup_delay_sec=10.0,
            clock=lambda: now[0],
        )
        now[0] += 10.0
        self.assertFalse(scheduler.poll())
        self.assertFalse(scheduler.running, "workers.start 抛异常后必须复位 _running")
        self.assertEqual(ran, [])
        # 下一周期可正常恢复调度
        now[0] += 1800.0
        self.assertTrue(scheduler.poll())
        self.assertFalse(scheduler.running)
        self.assertEqual(ran, [1])

    def test_mid_run_busy_with_workers_detects_pure_ui_is_busy(self):
        jobs = Workers()
        now = [500.0]
        ui_busy = [False]
        rows = [
            {"recordId": "r1", "cells": {recheck.PF["workid"]: "", recheck.PF["status"]: "需人工处理", recheck.PF["fail"]: ex._VERIFY_HINT + "暂未找到"}},
            {"recordId": "r2", "cells": {recheck.PF["workid"]: "", recheck.PF["status"]: "需人工处理", recheck.PF["fail"]: ex._VERIFY_HINT + "暂未找到"}},
        ]
        checked: list[str] = []

        def fake_check(row, _all_rows):
            checked.append(row["recordId"])
            # 核对第 1 条期间前台进入纯 UI 忙碌态（无其他后台线程），第 2 条必须让路不启动
            ui_busy[0] = True
            return "待复查：暂未找到"

        scheduler = recheck.RecheckScheduler(
            state=self.state,
            workers=jobs,
            interval_sec=1800.0,
            startup_delay_sec=5.0,
            is_busy=lambda: ui_busy[0] or bool(jobs.active()),
            clock=lambda: now[0],
        )
        now[0] += 5.0
        with patch.object(recheck.ex.dws, "read_rows", return_value=rows), \
             patch.object(recheck, "recheck_row", side_effect=fake_check):
            self.assertTrue(scheduler.poll())
            for t in tuple(jobs._threads):
                t.join(3)
        self.assertEqual(checked, ["r1"])
        log_text = (self.tmp / "光合自动复查.log").read_text("utf-8")
        self.assertIn("前台正在执行发布，本轮光合自动复查自动让路", log_text)


class PublishGuiPausePolicyTests(unittest.TestCase):
    """验收 publish_gui._run_rows 连续 2 次网络异常再熔断、首因透出与整批前台避让。"""

    @staticmethod
    def _make_panel(rids: list[str]):
        by_rid = {
            rid: {"recordId": rid, "cells": {MAIN_FIELD["款号"]: f"KH_{rid}"}}
            for rid in rids
        }
        return SimpleNamespace(by_rid=by_rid, q=queue.Queue())

    @staticmethod
    def _drain(q: queue.Queue):
        results = []
        logs = []
        while not q.empty():
            kind, payload = q.get_nowait()
            if kind == "result":
                results.append(payload)
            elif kind == "log":
                logs.append(str(payload))
        return results, logs

    def test_single_network_error_does_not_pause_and_success_resets_streak(self):
        rids = ["r1", "r2", "r3", "r4"]
        panel = self._make_panel(rids)
        outcomes = iter([
            {"tmall": {
                "ok": False, "error": "无法连接光合页面", "log": "l1.log",
                "pause_account": True, "pause_kind": "network", "pause_reason": "无法连接光合页面",
            }},
            {"tmall": {"ok": True, "work_id": "W2"}},
            {"tmall": {
                "ok": False, "error": "第二次偶发超时", "log": "l3.log",
                "pause_account": True, "pause_kind": "network", "pause_reason": "第二次偶发超时",
            }},
            {"tmall": {"ok": True, "work_id": "W4"}},
        ])
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=lambda *a, **k: next(outcomes)) as m_exec:
            PublishPanel._run_rows(panel, [(rid, ["tmall"]) for rid in rids], False, True, io.StringIO())

        self.assertEqual(m_exec.call_count, 4)
        results, logs = self._drain(panel.q)
        self.assertEqual([r[2] for r in results], ["失败", "成功", "失败", "成功"])
        self.assertTrue(any("偶发 1 次网络异常" in ln and "主号" in ln for ln in logs))

    def test_two_consecutive_network_errors_pause_account_with_reason(self):
        rids = ["r1", "r2", "r3", "r4"]
        panel = self._make_panel(rids)
        outcomes = iter([
            {"tmall": {
                "ok": False, "error": "第一次断网", "log": "l1.log",
                "pause_account": True, "pause_kind": "network", "pause_reason": "无法连接光合页面",
            }},
            {"tmall": {
                "ok": False, "error": "第二次断网", "log": "l2.log",
                "pause_account": True, "pause_kind": "network", "pause_reason": "两次连接光合作品管理页均未成功",
            }},
        ])
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=lambda *a, **k: next(outcomes)) as m_exec:
            PublishPanel._run_rows(panel, [(rid, ["tmall"]) for rid in rids], False, True, io.StringIO())

        self.assertEqual(m_exec.call_count, 2)
        results, logs = self._drain(panel.q)
        self.assertEqual([r[2] for r in results], ["失败", "失败", "未提交", "未提交"])
        for skipped in results[2:]:
            self.assertIn("本批该账号因网络或登录异常暂停", skipped[3])
            self.assertIn("无法连接光合页面", skipped[3])
            self.assertIn("两次连接光合作品管理页均未成功", skipped[3])
            self.assertIn("无法连接光合页面；随后：两次连接光合作品管理页均未成功", skipped[3])
        self.assertTrue(any("偶发 1 次网络异常" in ln for ln in logs))
        self.assertTrue(any("连续 2 次网络异常" in ln and "无法连接光合页面；随后：两次连接光合作品管理页均未成功" in ln for ln in logs))

    def test_business_failure_between_network_errors_resets_streak(self):
        rids = ["r1", "r2", "r3", "r4"]
        panel = self._make_panel(rids)
        outcomes = iter([
            {"tmall": {
                "ok": False, "error": "网络抖动1", "log": "l1.log",
                "pause_account": True, "pause_kind": "network", "pause_reason": "网络抖动1",
            }},
            {"tmall": {
                "ok": False, "error": "视频编码不兼容", "log": "l2.log",
                "pause_account": False, "pause_kind": "", "pause_reason": "",
            }},
            {"tmall": {
                "ok": False, "error": "网络抖动2", "log": "l3.log",
                "pause_account": True, "pause_kind": "network", "pause_reason": "网络抖动2",
            }},
            {"tmall": {"ok": True, "work_id": "W4"}},
        ])
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=lambda *a, **k: next(outcomes)) as m_exec:
            PublishPanel._run_rows(panel, [(rid, ["tmall"]) for rid in rids], False, True, io.StringIO())

        self.assertEqual(m_exec.call_count, 4)
        results, _logs = self._drain(panel.q)
        self.assertEqual([r[2] for r in results], ["失败", "失败", "失败", "成功"])

    def test_skip_row_does_not_reset_network_streak(self):
        rids = ["r1", "r2", "r3", "r4"]
        panel = self._make_panel(rids)
        outcomes = iter([
            {"tmall": {
                "ok": False, "error": "断网1", "log": "l1.log",
                "pause_account": True, "pause_kind": "network", "pause_reason": "无法连接光合页面",
            }},
            {"tmall": {"action": "skip", "reason": "已发布，跳过"}},
            {"tmall": {
                "ok": False, "error": "断网2", "log": "l3.log",
                "pause_account": True, "pause_kind": "network", "pause_reason": "连接超时",
            }},
        ])
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=lambda *a, **k: next(outcomes)) as m_exec:
            PublishPanel._run_rows(panel, [(rid, ["tmall"]) for rid in rids], False, True, io.StringIO())

        self.assertEqual(m_exec.call_count, 3)
        results, _logs = self._drain(panel.q)
        self.assertEqual([r[2] for r in results], ["失败", "跳过", "失败", "未提交"])
        self.assertIn("无法连接光合页面", results[3][3])
        self.assertIn("连接超时", results[3][3])

    def test_login_failure_pauses_immediately_with_reason(self):
        rids = ["r1", "r2", "r3"]
        panel = self._make_panel(rids)
        outcomes = iter([
            {"tmall": {
                "ok": False, "error": "登录失效", "log": "l1.log",
                "pause_account": True, "pause_kind": "login",
                "pause_reason": "光合账号「主号」的登录校验未通过",
            }},
        ])
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=lambda *a, **k: next(outcomes)) as m_exec:
            PublishPanel._run_rows(panel, [(rid, ["tmall"]) for rid in rids], False, True, io.StringIO())

        self.assertEqual(m_exec.call_count, 1)
        results, logs = self._drain(panel.q)
        self.assertEqual(logs, [])
        self.assertEqual([r[2] for r in results], ["失败", "未提交", "未提交"])
        self.assertIn("本批该账号因网络或登录异常暂停", results[1][3])
        self.assertIn("光合账号「主号」的登录校验未通过", results[1][3])

    def test_legacy_pause_account_without_pause_kind_pauses_immediately(self):
        rids = ["r1", "r2"]
        panel = self._make_panel(rids)
        outcomes = iter([
            {"tmall": {"ok": False, "pause_account": True, "error": "旧版失败", "log": "old.log"}},
        ])
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=lambda *a, **k: next(outcomes)) as m_exec:
            PublishPanel._run_rows(panel, [(rid, ["tmall"]) for rid in rids], False, True, io.StringIO())

        self.assertEqual(m_exec.call_count, 1)
        results, _logs = self._drain(panel.q)
        self.assertEqual([r[2] for r in results], ["失败", "未提交"])
        self.assertEqual(results[1][3], "本批该账号因网络或登录异常暂停，恢复后可重新选择这条。")

    def test_run_rows_keeps_is_publishing_true_across_row_gaps(self):
        rids = ["r1", "r2"]
        panel = self._make_panel(rids)
        gap_states: list[bool] = []

        def fake_account_for(_row, _plat):
            gap_states.append(ex.is_publishing())
            return "主号"

        self.assertFalse(ex.is_publishing())
        with patch.object(ex, "account_for", side_effect=fake_account_for), \
             patch.object(ex, "execute_row", return_value={"tmall": {"ok": True, "work_id": "W"}}):
            PublishPanel._run_rows(panel, [(rid, ["tmall"]) for rid in rids], False, True, io.StringIO())
        self.assertEqual(gap_states, [True, True])
        self.assertFalse(ex.is_publishing())

    def test_first_network_reason_preserved_and_capped_at_90_chars(self):
        rids = ["r1", "r2", "r3"]
        panel = self._make_panel(rids)
        first_reason = "首次网络错误_" + "甲" * 60
        second_reason = "二次网络错误_" + "乙" * 60
        outcomes = iter([
            {"tmall": {
                "ok": False, "error": first_reason, "log": "l1.log",
                "pause_account": True, "pause_kind": "network", "pause_reason": first_reason,
            }},
            {"tmall": {
                "ok": False, "error": second_reason, "log": "l2.log",
                "pause_account": True, "pause_kind": "network", "pause_reason": second_reason,
            }},
        ])
        with patch.object(ex, "account_for", return_value="主号"), \
             patch.object(ex, "execute_row", side_effect=lambda *a, **k: next(outcomes)):
            PublishPanel._run_rows(panel, [(rid, ["tmall"]) for rid in rids], False, True, io.StringIO())
        results, logs = self._drain(panel.q)
        self.assertEqual([r[2] for r in results], ["失败", "失败", "未提交"])
        # 从实际输出中提取合并后的原因，直接断言限长 <= 90 字且完整保留首因
        prefix = "本批该账号因网络或登录异常暂停（"
        suffix = "），恢复后可重新选择这条。"
        note_text = results[2][3]
        self.assertTrue(note_text.startswith(prefix), note_text)
        self.assertTrue(note_text.endswith(suffix), note_text)
        actual_combined = note_text[len(prefix):-len(suffix)]
        self.assertLessEqual(len(actual_combined), 90)
        self.assertIn(first_reason, actual_combined)
        self.assertEqual(actual_combined, f"{first_reason}；随后：{second_reason}"[:90])
        self.assertTrue(any(f"（{actual_combined}）" in ln for ln in logs))

    def test_multi_account_interleaved_network_streaks_isolated(self):
        rids = ["m1", "s1", "m2", "m3", "s2"]
        panel = self._make_panel(rids)
        accounts = {"m1": "main", "s1": "sub", "m2": "main", "m3": "main", "s2": "sub"}
        outcomes = iter([
            {"tmall": {"ok": False, "error": "main断网1", "log": "1.log",
                       "pause_account": True, "pause_kind": "network", "pause_reason": "main断网1"}},
            {"tmall": {"ok": False, "error": "sub断网1", "log": "2.log",
                       "pause_account": True, "pause_kind": "network", "pause_reason": "sub断网1"}},
            {"tmall": {"ok": False, "error": "main断网2", "log": "3.log",
                       "pause_account": True, "pause_kind": "network", "pause_reason": "main断网2"}},
            # m3 被 main 熔断跳过；s2 属于 sub 仅失败过 1 次，必须继续执行并成功
            {"tmall": {"ok": True, "work_id": "W_SUB_2"}},
        ])
        with patch.object(ex, "account_for", side_effect=lambda row, _p: accounts[row["recordId"]]), \
             patch.object(ex, "execute_row", side_effect=lambda *a, **k: next(outcomes)) as m_exec:
            PublishPanel._run_rows(panel, [(rid, ["tmall"]) for rid in rids], False, True, io.StringIO())
        self.assertEqual(m_exec.call_count, 4)
        results, _logs = self._drain(panel.q)
        self.assertEqual([r[2] for r in results], ["失败", "失败", "失败", "未提交", "成功"])
        self.assertIn("main断网1；随后：main断网2", results[3][3])
        self.assertIn("W_SUB_2", results[4][3])

    def test_publishing_scope_resets_counter_on_exception(self):
        self.assertFalse(ex.is_publishing())
        with self.assertRaisesRegex(RuntimeError, "scope boom"):
            with ex._publishing_scope():
                self.assertTrue(ex.is_publishing())
                raise RuntimeError("scope boom")
        self.assertFalse(ex.is_publishing())


class ExecutorSubmitGuardTests(unittest.TestCase):
    """P1-3 封口：真实提交进入上传器后任意异常/回写失败均严禁覆盖成普通「失败」，同一行再 plan_for 必拦截重发。"""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(ex, "LOG_DIR", self.tmp))
        self.enterContext(patch.object(diag, "_desktop_folder", return_value=self.tmp / "fake_desktop"))
        self.enterContext(patch.object(ex, "map_goods_id", return_value={
            "ok": True, "id": "9988776655", "entry": {}, "reason": "mock商品映射"
        }))
        self.enterContext(patch.object(ex, "build_platform_args", return_value=["mpau", "tmall"]))
        self.enterContext(patch.object(dws, "read_records", return_value=[]))

    def _make_row(self, rid: str = "rec_guard") -> dict:
        return {
            "recordId": rid,
            "cells": {
                MAIN_FIELD["标题"]: "光合防重测试标题",
                MAIN_FIELD["视频路径"]: str(self.tmp / "nonexistent_for_skip_probe.mp4"),
                MAIN_FIELD["商品货号"]: "YF12345678",
                ex.PLATFORMS["tmall"]["status"]: "待发布",
                ex.PLATFORMS["tmall"]["fail"]: "",
                ex.PLATFORMS["tmall"]["workid"]: "",
            },
        }

    def test_run_publish_process_cleanup_error_preserves_pending_guard_and_blocks_resubmit(self):
        row = self._make_row("rec_cleanup")
        written: list[dict] = []
        with patch.object(ex.dws, "write_cells", side_effect=lambda _rid, cells, **_k: written.append(dict(cells))), \
             patch.object(ex, "run_publish", side_effect=ProcessCleanupError("进程树清理未确认")):
            out = ex.execute_row(row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]

        self.assertEqual(out["display_status"], "待核对")
        self.assertFalse(out["ok"])
        pf = ex.PLATFORMS["tmall"]
        self.assertEqual(len(written), 2)
        self.assertEqual(written[0][pf["status"]], "发布中")
        self.assertTrue(written[0][pf["fail"]].startswith(ex._SUBMIT_MARK))
        self.assertEqual(written[1][pf["status"]], "需人工处理")
        self.assertTrue(written[1][pf["fail"]].startswith(ex._VERIFY_HINT))
        self.assertIn(ex._SUBMIT_MARK, written[1][pf["fail"]])
        # 紧接着对同一行调 plan_for(ignore_status=True) 必须拦截重发
        plan = ex.plan_for(row, "tmall", ignore_status=True)
        self.assertEqual(plan["action"], "skip")
        self.assertIn("核对", plan["reason"])

    def test_run_publish_oserror_log_read_failure_preserves_pending_guard_and_blocks_resubmit(self):
        row = self._make_row("rec_oserr")
        written: list[dict] = []
        with patch.object(ex.dws, "write_cells", side_effect=lambda _rid, cells, **_k: written.append(dict(cells))), \
             patch.object(ex, "run_publish", side_effect=OSError("日志读取权限拒绝")):
            out = ex.execute_row(row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]

        self.assertEqual(out["display_status"], "待核对")
        pf = ex.PLATFORMS["tmall"]
        self.assertEqual(written[-1][pf["status"]], "需人工处理")
        self.assertTrue(written[-1][pf["fail"]].startswith(ex._VERIFY_HINT))
        plan = ex.plan_for(row, "tmall", ignore_status=True)
        self.assertEqual(plan["action"], "skip")
        self.assertIn("核对", plan["reason"])

    def test_post_submit_processing_error_preserves_pending_guard_and_blocks_resubmit(self):
        row = self._make_row("rec_post")
        written: list[dict] = []
        with patch.object(ex.dws, "write_cells", side_effect=lambda _rid, cells, **_k: written.append(dict(cells))), \
             patch.object(ex, "run_publish", return_value={"ok": False, "exit": 1, "log": "x.log"}), \
             patch.object(ex, "_tmall_failure_detail", side_effect=RuntimeError("解析日志崩溃")):
            out = ex.execute_row(row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]

        self.assertEqual(out["display_status"], "待核对")
        pf = ex.PLATFORMS["tmall"]
        self.assertEqual(written[-1][pf["status"]], "需人工处理")
        self.assertTrue(written[-1][pf["fail"]].startswith(ex._VERIFY_HINT))
        plan = ex.plan_for(row, "tmall", ignore_status=True)
        self.assertEqual(plan["action"], "skip")

    def test_pending_writeback_platform_write_error_still_syncs_memory_and_blocks_resubmit(self):
        row = self._make_row("rec_write_fail")
        # 第 1 次写「发布中」成功，run_publish 抛异常后写「待核对」时钉钉断网 -> PlatformWriteError
        with patch.object(ex.dws, "write_cells", side_effect=[None, dws.DwsNetworkError("钉钉写回超时")]), \
             patch.object(ex, "run_publish", side_effect=ProcessCleanupError("kill timeout")):
            out = ex.execute_row(row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]

        self.assertEqual(out["display_status"], "回写未确认")
        self.assertTrue(out["pause_account"])
        self.assertEqual(out["pause_kind"], "network")
        # 即使钉钉写回抛 PlatformWriteError，本地内存 row 已同步待核对标记，再调 plan_for 必拦截重发
        pf = ex.PLATFORMS["tmall"]
        self.assertEqual(row["cells"][pf["status"]], "需人工处理")
        self.assertTrue(row["cells"][pf["fail"]].startswith(ex._VERIFY_HINT))
        plan = ex.plan_for(row, "tmall", ignore_status=True)
        self.assertEqual(plan["action"], "skip")
        self.assertIn("核对", plan["reason"])

    def test_execute_row_outer_exception_never_downgrades_existing_pending_marker_to_failed(self):
        row = self._make_row("rec_outer")
        pf = ex.PLATFORMS["tmall"]
        written: list[dict] = []

        def fake_exec_platform(r, plat, **_kw):
            marker = f"{ex._SUBMIT_MARK}2026-12-30 12:00 [{ex.verification_identity(r)}]"
            ex._sync_row_cells(r, plat, "发布中", note=marker)
            raise RuntimeError("unexpected outer crash")

        with patch.object(ex, "execute_platform", side_effect=fake_exec_platform), \
             patch.object(ex.dws, "write_cells", side_effect=lambda _rid, cells, **_k: written.append(dict(cells))):
            out = ex.execute_row(row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]

        self.assertEqual(out["display_status"], "待核对")
        self.assertEqual(len(written), 1)
        self.assertEqual(written[0][pf["status"]], "需人工处理")
        self.assertTrue(written[0][pf["fail"]].startswith(ex._VERIFY_HINT))
        plan = ex.plan_for(row, "tmall", ignore_status=True)
        self.assertEqual(plan["action"], "skip")

    def test_execute_row_outer_exception_never_downgrades_existing_work_id_to_failed(self):
        row = self._make_row("rec_outer_wid")
        pf = ex.PLATFORMS["tmall"]

        def fake_exec_platform(r, plat, **_kw):
            ex._sync_row_cells(r, plat, "成功", work_id="W_EXIST_998877", note="")
            raise RuntimeError("post-success unexpected crash")

        with patch.object(ex, "execute_platform", side_effect=fake_exec_platform), \
             patch.object(ex.dws, "write_cells") as m_write:
            out = ex.execute_row(row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])["tmall"]

        m_write.assert_not_called()
        self.assertTrue(out["ok"])
        self.assertEqual(out["work_id"], "W_EXIST_998877")
        self.assertIn("post-success unexpected crash", out["error"])
        self.assertEqual(row["cells"][pf["status"]], "成功")
        self.assertEqual(row["cells"][pf["workid"]], "W_EXIST_998877")
        plan = ex.plan_for(row, "tmall", ignore_status=True)
        self.assertEqual(plan["action"], "skip")
        self.assertIn("W_EXIST_998877", plan["reason"])

    def test_pre_submit_error_and_dry_run_still_write_normal_failure(self):
        # 1) build_platform_args 校验失败（尚未进入 run_publish）-> 正常写「失败」
        row1 = self._make_row("rec_pre")
        written1: list[dict] = []
        with patch.object(ex.dws, "write_cells", side_effect=lambda _rid, cells, **_k: written1.append(dict(cells))), \
             patch.object(ex, "build_platform_args", side_effect=PlatformError("排期格式错误")), \
             patch.object(ex, "run_publish") as m_pub:
            ex.execute_row(row1, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])
        m_pub.assert_not_called()
        pf = ex.PLATFORMS["tmall"]
        self.assertEqual(written1[-1][pf["status"]], "失败")
        self.assertEqual(ex.plan_for(row1, "tmall", ignore_status=True)["action"], "run")

        # 2) dry_run 模式 run_publish 抛异常 -> 正常写「失败」
        row2 = self._make_row("rec_dry")
        written2: list[dict] = []
        with patch.object(ex.dws, "write_cells", side_effect=lambda _rid, cells, **_k: written2.append(dict(cells))), \
             patch.object(ex, "run_publish", side_effect=OSError("dry-run io error")):
            ex.execute_row(row2, mode="dry-run", commit=True, confirm_public=False, platforms=["tmall"])
        self.assertEqual(written2[-1][pf["status"]], "失败")
        self.assertEqual(ex.plan_for(row2, "tmall", ignore_status=True)["action"], "run")


if __name__ == "__main__":
    unittest.main()
