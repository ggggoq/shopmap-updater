# -*- coding: utf-8 -*-
"""聚焦静默单测：视频只读体检、扫码预警、光合发布前置拦截、光合页面错误抓取透传与写前退避拉宽。

红线：
- 全程静默无弹窗（creationflags=NO_WINDOW、root.withdraw()）；
- 临时视频与测试目录限定于 tempfile.TemporaryDirectory(dir="E:/Temp/opencode")，绝不碰真实桌面或 NAS。
"""
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import queue
import shutil
import subprocess
import sys
import tempfile
import time
import tkinter as tk
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from shopmap import diag
from shopmap import dws_client
from shopmap import importer_gui as ig
from shopmap import lifecycle
from shopmap import material_importer as mi
from shopmap import media_probe
from shopmap import publish_gui
from shopmap import runlog
from shopmap.publish import batch
from shopmap.publish import executor as ex
from shopmap.settings import NO_WINDOW, ffmpeg_exe


def _make_video(dest: Path, *, duration: float, width: int, height: int) -> Path:
    """用随包 ffmpeg 合成极小纯色 H.264 测试视频（无弹窗、编码极快）。"""
    ff = ffmpeg_exe()
    if not ff.is_file():
        raise unittest.SkipTest(f"未找到随包 ffmpeg：{ff}")
    cmd = [
        str(ff), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=black:s={width}x{height}:r=5:d={duration}",
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
        "-pix_fmt", "yuv420p", str(dest),
    ]
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=NO_WINDOW,
    )
    if proc.returncode != 0 or not dest.is_file():
        raise AssertionError(f"合成测试视频失败：{proc.stderr}")
    return dest


def _load_tmall_uploader_module():
    """直接按路径加载 multi-platform-auto-upload/uploader/tmall_uploader/main.py（带轻量 stub 避免依赖外部包路径）。"""
    repo_root = Path(__file__).resolve().parents[2]
    mpau_root = repo_root / "multi-platform-auto-upload"
    target = mpau_root / "uploader" / "tmall_uploader" / "main.py"
    if not target.is_file():
        raise unittest.SkipTest(f"未找到 tmall_uploader/main.py：{target}")

    stub_names = (
        "utils", "utils.config", "utils.base_social_media", "utils.log",
        "uploader", "uploader.base_video",
    )
    saved = {name: sys.modules.get(name) for name in stub_names}
    try:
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
        u_bsm.set_init_script = lambda ctx: ctx
        sys.modules["utils.base_social_media"] = u_bsm

        u_log = types.ModuleType("utils.log")
        u_log.tmall_logger = SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
            success=lambda *a, **k: None,
        )
        sys.modules["utils.log"] = u_log

        u_base = types.ModuleType("uploader.base_video")
        u_base.BaseVideoUploader = object
        sys.modules["uploader.base_video"] = u_base

        spec = importlib.util.spec_from_file_location("_test_tmall_uploader_main", target)
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        return mod
    finally:
        for name, prev in saved.items():
            if prev is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prev


class _FakeNode:
    def __init__(self, text: str, *, visible: bool = True, delay: float = 0.0, raise_err: bool = False):
        self._text = text
        self._visible = visible
        self._delay = delay
        self._raise_err = raise_err

    async def is_visible(self):
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._raise_err:
            raise RuntimeError("detached")
        return self._visible

    async def inner_text(self, timeout=1000):
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._raise_err:
            raise RuntimeError("detached")
        return self._text


class _FakeLocator:
    def __init__(self, nodes: list[_FakeNode]):
        self._nodes = nodes

    async def count(self):
        return len(self._nodes)

    def nth(self, idx: int):
        return self._nodes[idx]

    async def inner_text(self, timeout=3000):
        return self._nodes[0]._text if self._nodes else ""


class _FakeScope:
    def __init__(self, mapping: dict[str, list[_FakeNode]], page=None):
        self._mapping = mapping
        self.page = page

    def locator(self, selector: str):
        return _FakeLocator(self._mapping.get(selector, []))


class MediaProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        media_probe.clear_cache()

    def tearDown(self):
        media_probe.clear_cache()

    def test_real_ffmpeg_probe_tmall_rules_and_duplicate_detection(self):
        short_v = _make_video(self.tmp / "YF96400660 (2).mp4", duration=3.0, width=1080, height=1920)
        ok_v = _make_video(self.tmp / "YF96400660 (1).mp4", duration=6.0, width=1080, height=1920)
        low_v = _make_video(self.tmp / "YF96400660 (3).mp4", duration=6.0, width=360, height=640)
        dup_v = self.tmp / "YF96400660 (4).mp4"
        shutil.copy2(ok_v, dup_v)

        # 1) 3.0s 1080p 超短片
        info_short = media_probe.probe_video(short_v)
        self.assertIsNotNone(info_short)
        assert info_short is not None
        self.assertTrue(info_short.has_video)
        self.assertFalse(info_short.corrupted)
        self.assertEqual((info_short.width, info_short.height), (1080, 1920))
        self.assertIsNotNone(info_short.duration_s)
        self.assertAlmostEqual(info_short.duration_s, 3.0, delta=0.4)
        short_issues = media_probe.check_tmall_video(short_v)
        self.assertEqual(len(short_issues), 1)
        self.assertIn("低于淘宝光合最低 5 秒要求", short_issues[0])

        # 2) 6.0s 1080p 正常片放行 + 命中内存缓存不重复调用 ffmpeg
        info_ok = media_probe.probe_video(ok_v)
        self.assertIsNotNone(info_ok)
        self.assertEqual(media_probe.check_tmall_video(ok_v), [])
        with patch.object(media_probe.subprocess, "run", side_effect=AssertionError("应命中缓存")):
            cached = media_probe.probe_video(ok_v)
        self.assertEqual(cached, info_ok)

        # 3) 6.0s 360p 低清片
        low_issues = media_probe.check_tmall_video(low_v)
        self.assertEqual(len(low_issues), 1)
        self.assertIn("360×640", low_issues[0])
        self.assertIn("低于淘宝光合最低 720p 要求", low_issues[0])

        # 4) 字节级重复拷贝检测
        dups = media_probe.find_duplicate_videos([short_v, ok_v, low_v, dup_v])
        self.assertEqual(len(dups), 1)
        self.assertEqual({p.name for p in dups[0]}, {ok_v.name, dup_v.name})

    def test_edge_cases_corrupt_long_oversize_and_safe_degradation(self):
        # 损坏文件：ffmpeg 明确报 Invalid data found
        bad_file = self.tmp / "corrupt.mp4"
        bad_file.write_bytes(b"not a valid mp4 header at all" * 20)
        issues = media_probe.check_tmall_video(bad_file)
        self.assertEqual(issues, ["视频文件损坏或缺少视频画面轨"])

        # 超长（>15 分钟）与超大体积（>1.5 GB）纯解析核验
        synthetic = media_probe.VideoInfo(
            path=self.tmp / "huge.mp4",
            size_bytes=int(1.8 * 1024 * 1024 * 1024),
            duration_s=960.0,
            width=2160,
            height=3840,
            has_video=True,
            corrupted=False,
        )
        big_issues = media_probe.check_tmall_video(synthetic.path, info=synthetic)
        self.assertEqual(len(big_issues), 2)
        self.assertTrue(any("超过淘宝光合最长 15 分钟限制" in x for x in big_issues))
        self.assertTrue(any("超过淘宝光合 1.5 GB 上限" in x for x in big_issues))

        # 4K + [SAR 1:1 DAR 9:16] 正则解析兼容
        sample_stderr = (
            "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from '4k.mov':\n"
            "  Duration: 00:00:12.45, start: 0.000000, bitrate: 15000 kb/s\n"
            "  Stream #0:0[0x1](und): Video: hevc (Main) (hvc1 / 0x31637668), "
            "yuv420p(tv, bt709), 2160x3840 [SAR 1:1 DAR 9:16], 14800 kb/s, 30 fps\n"
        )
        parsed = media_probe._parse_ffmpeg_output(self.tmp / "4k.mov", 1024, sample_stderr)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual((parsed.width, parsed.height), (2160, 3840))
        self.assertAlmostEqual(parsed.duration_s, 12.45, places=2)
        self.assertEqual(media_probe.check_tmall_video(parsed.path, info=parsed), [])

        # 安全降级：无效路径 / ffmpeg 缺失 / 超时 绝不抛异常也不误拦
        self.assertIsNone(media_probe.probe_video(self.tmp / "does_not_exist.mp4"))
        self.assertEqual(media_probe.check_tmall_video(self.tmp / "does_not_exist.mp4"), [])

        media_probe.clear_cache()
        with patch.object(media_probe.settings, "ffmpeg_exe", return_value=self.tmp / "no_ffmpeg.exe"):
            self.assertIsNone(media_probe.probe_video(bad_file))
            self.assertEqual(media_probe.check_tmall_video(bad_file), [])

        media_probe.clear_cache()
        with patch.object(
            media_probe.subprocess, "run",
            side_effect=subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=1.0),
        ):
            self.assertIsNone(media_probe.probe_video(bad_file, timeout=1.0))
            self.assertEqual(media_probe.check_tmall_video(bad_file, timeout=1.0), [])


class ExecutorPrecheckAndScanAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(ex, "LOG_DIR", self.tmp))
        self.enterContext(patch("shopmap.runlog.log_dir", return_value=self.tmp / "logs"))
        self.enterContext(patch("shopmap.runlog.work_dir", return_value=self.tmp))
        self.enterContext(patch("shopmap.runlog.app_dir", return_value=self.tmp))
        runlog.reset_for_tests()
        media_probe.clear_cache()

    def tearDown(self):
        media_probe.clear_cache()

    def test_executor_blocks_short_tmall_video_before_mpau_and_writes_reason(self):
        short_v = _make_video(self.tmp / "YF96405110 (1).mp4", duration=3.0, width=1080, height=1920)
        row = {"recordId": "rec_short_1", "cells": {}}
        plan = {
            "recordId": "rec_short_1",
            "平台": "淘宝光合",
            "状态": "待发布",
            "标题": "女童连衣裙测试",
            "视频": str(short_v),
            "声明": "AI生成",
            "action": "run",
            "reason": "",
            "商品ID": "1234567890",
        }
        with patch.object(ex, "plan_for", return_value=plan), \
             patch.object(ex, "run_publish") as mock_run_publish, \
             patch.object(ex, "write_platform") as mock_write:
            outs = ex.execute_row(
                row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"],
            )

        res = outs["tmall"]
        # 严格断言 0 次启动 mpau 浏览器
        mock_run_publish.assert_not_called()
        self.assertFalse(res["ok"])
        self.assertEqual(res["display_status"], "失败")
        self.assertFalse(res["pause_account"])
        self.assertIn("3.0 秒", res["error"])
        self.assertIn("低于淘宝光合最低 5 秒要求", res["error"])
        self.assertIn("未启动上传", res["error"])

        # commit=True 正常写回「失败」与具体「光合失败原因」
        mock_write.assert_called_once()
        args, kwargs = mock_write.call_args
        self.assertEqual(args[1], "tmall")
        self.assertEqual(args[2], "失败")
        self.assertIn("低于淘宝光合最低 5 秒要求", kwargs["note"])

        # 写入运行日志
        logs = "\n".join(runlog.current_batch_lines())
        self.assertIn("发布前拦截", logs)
        self.assertIn("低于淘宝光合最低 5 秒要求", logs)

    def test_scan_workflow_emits_structured_media_and_duplicate_warnings(self):
        short_v = _make_video(self.tmp / "YF96400660 (2).mp4", duration=3.0, width=1080, height=1920)
        ok_v = _make_video(self.tmp / "YF96458850 (2).mp4", duration=6.0, width=1080, height=1920)
        dup_v = self.tmp / "YF96458850 (4).mp4"
        shutil.copy2(ok_v, dup_v)

        items = mi.scan_folder(self.tmp)
        self.assertEqual(len(items), 3)
        goods = {
            "YF96400660": {"ok": True, "entry": {"光合商品ID": "11", "抖音商品ID": "22"}},
            "YF96458850": {"ok": True, "entry": {"光合商品ID": "33", "抖音商品ID": "44"}},
        }
        mi.annotate(items, goods)
        report = mi.audit_scan_items(items)

        self.assertEqual(len(report["media_warnings"]), 1)
        self.assertEqual(report["media_warnings"][0]["name"], short_v.name)
        self.assertIn("低于淘宝光合最低 5 秒要求", report["media_warnings"][0]["issues"][0])
        self.assertEqual(len(report["duplicate_groups"]), 1)
        self.assertEqual({p.name for p in report["duplicate_groups"][0]}, {ok_v.name, dup_v.name})

        # 验证 ImportStep._apply_scan 汇总结构化告警、写入日志并标红状态胶囊
        step = ig.ImportStep.__new__(ig.ImportStep)
        step.folder_var = SimpleNamespace(get=lambda: str(self.tmp))
        step._scanning = True
        step._scanning_path = str(self.tmp)
        step.running = True
        step.items = []
        step.checked = {}
        step.tree = ig.TreeShim()
        step.q = queue.Queue()
        step.btn_scan = MagicMock()
        step.log = MagicMock()
        step._render_rows = MagicMock()
        step._hover_tip = None
        step.app = SimpleNamespace(status=MagicMock(), status_done=MagicMock())

        step._apply_scan((items, None))
        self.assertEqual(len(step.media_warnings), 1)
        self.assertEqual(len(step.duplicate_groups), 1)
        logs = "\n".join(runlog.current_batch_lines())
        self.assertIn("视频体检预警 - 光合规格不合规", logs)
        self.assertIn(short_v.name, logs)
        self.assertIn("视频体检预警 - 重复视频", logs)
        self.assertIn(ok_v.name, logs)
        self.assertIn(dup_v.name, logs)

        short_item = next(x for x in items if x.name == short_v.name)
        badge_text, badge_kind = ig._scan_status_badge(short_item)
        self.assertEqual(badge_kind, "err")
        self.assertIn("3.0s", badge_text)

        # 静默验证 _ScanRow 渲染标红不弹窗
        try:
            root = tk.Tk()
        except tk.TclError:
            return
        try:
            root.withdraw()
            panel = SimpleNamespace(checked={"v0": True}, _hover_tip=None, _toggle=MagicMock())
            row_w = ig._ScanRow(root, panel, short_item, "v0")
            row_w.configure(width=900, height=ig.ImportStep.ROW_H)
            row_w.pack()
            root.update_idletasks()
            with patch.object(row_w, "winfo_width", return_value=900), \
                 patch.object(row_w, "winfo_height", return_value=ig.ImportStep.ROW_H):
                row_w.redraw()
            self.assertEqual(row_w.itemcget("status_text", "fill"), ig.T.RED)
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass


class TmallUploadErrorExtractionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))

    def test_extract_upload_error_detail_and_executor_passthrough(self):
        mod = _load_tmall_uploader_module()

        # 1) DOM .next-message 与 body 命中具体规格红字
        page = _FakeScope({
            ".next-message": [_FakeNode("视频时长不能小于5秒", visible=True)],
        })
        frame = _FakeScope({
            "body": [_FakeNode("视频上传\n上传失败\n重新上传", visible=True)],
            ".ant-alert": [_FakeNode("隐藏节点不应采集", visible=False)],
        }, page=page)
        uploader = mod.TmallVideo.__new__(mod.TmallVideo)

        with self.assertRaises(RuntimeError) as caught:
            asyncio.run(uploader._wait_for_upload_ready(frame, timeout_seconds=4))
        err_msg = str(caught.exception)
        self.assertEqual(err_msg, "视频上传失败：视频时长不能小于5秒")

        # 2) 验证 executor._tmall_failure 完整保留带中文冒号的具体提示（不被截断，也不被后续无关异常盖掉）
        log_file = self.tmp / "tmall_fail.log"
        log_file.write_text(
            "2026-12-28 18:00:01 | ERROR | ❌ UPLOAD_FAILED: " + err_msg + "\n"
            "Traceback (most recent call last):\n"
            "RuntimeError: " + err_msg + "\n"
            "TargetClosedError: browser closed during cleanup\n",
            encoding="utf-8",
        )
        note, pause = ex._tmall_failure({"log": str(log_file), "exit": 1}, "主账号")
        self.assertFalse(pause)
        self.assertIn("视频上传失败：视频时长不能小于5秒", note)
        self.assertNotIn("TargetClosedError", note)

        # 3) DOM 无节点时从 body 筛选具体提示行
        frame_body_only = _FakeScope({
            "body": [_FakeNode("发布视频\n上传失败\n当前视频清晰度低于720p，请重新上传\n重试")],
        })
        detail_body = asyncio.run(mod._extract_upload_error_detail(frame_body_only, "发布视频\n上传失败\n当前视频清晰度低于720p，请重新上传\n重试"))
        self.assertIn("当前视频清晰度低于720p", detail_body)

        # 4) DOM 与 body 均无具体原因时回退默认文案
        frame_empty = _FakeScope({
            "body": [_FakeNode("上传失败\n重试")],
        })
        with self.assertRaises(RuntimeError) as caught_fb:
            asyncio.run(uploader._wait_for_upload_ready(frame_empty, timeout_seconds=4))
        self.assertEqual(str(caught_fb.exception), "视频上传失败，请检查页面提示")


class PreExecRetryDelayTests(unittest.TestCase):
    def test_pre_exec_retry_delays_widened_to_12s_and_strictly_gated(self):
        self.assertEqual(dws_client.PRE_EXEC_RETRY_DELAYS, (1.5, 3.5, 7.0))
        self.assertEqual(sum(dws_client.PRE_EXEC_RETRY_DELAYS), 12.0)

        # 严格验证：execution_started=False & stage="request" 才按 (1.5, 3.5, 7.0) 退避补试
        pre_exec_err = json.dumps({
            "error": {
                "cause": 'Post "https://mcp-gw.dingtalk.com": dial tcp 203.119.213.249:443: i/o timeout',
                "execution_started": False,
                "reason": "request_timeout",
                "stage": "request",
            }
        })
        ok_resp = json.dumps({"data": {"newRecordIds": ["rec_ok"]}})
        sleeps: list[float] = []
        with patch.object(dws_client, "dws_binary", return_value="mock"), \
             patch.object(dws_client.time, "sleep", side_effect=sleeps.append), \
             patch.object(dws_client.subprocess, "run", side_effect=[
                 subprocess.CompletedProcess([], 1, "", pre_exec_err),
                 subprocess.CompletedProcess([], 1, "", pre_exec_err),
                 subprocess.CompletedProcess([], 1, "", pre_exec_err),
                 subprocess.CompletedProcess([], 0, ok_resp, ""),
             ]) as mock_run:
            out = dws_client.run(["aitable", "record", "create"], allow_write=True)
        self.assertEqual(out["data"]["newRecordIds"], ["rec_ok"])
        self.assertEqual(mock_run.call_count, 4)
        self.assertEqual(sleeps, [1.5, 3.5, 7.0])

        # execution_started=True 时绝不重试
        started_err = json.dumps({
            "error": {
                "cause": 'Post "https://mcp-gw.dingtalk.com": dial tcp 203.119.213.249:443: i/o timeout',
                "execution_started": True,
                "reason": "request_timeout",
                "stage": "request",
            }
        })
        sleeps.clear()
        with patch.object(dws_client, "dws_binary", return_value="mock"), \
             patch.object(dws_client.time, "sleep", side_effect=sleeps.append), \
             patch.object(dws_client.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", started_err)) as mock_run2:
            with self.assertRaises(dws_client.DwsNetworkError):
                dws_client.run(["aitable", "record", "create"], allow_write=True)
        self.assertEqual(mock_run2.call_count, 1)
        self.assertEqual(sleeps, [])


class Phase1RegressionTests(unittest.TestCase):
    """覆盖 v1.3.21 Phase 1 全部 P1-1~3 与 P2-1~4 的静默回归单测。"""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(ex, "LOG_DIR", self.tmp))
        self.enterContext(patch("shopmap.runlog.log_dir", return_value=self.tmp / "logs"))
        self.enterContext(patch("shopmap.runlog.work_dir", return_value=self.tmp))
        self.enterContext(patch("shopmap.runlog.app_dir", return_value=self.tmp))
        runlog.reset_for_tests()
        media_probe.clear_cache()

    def tearDown(self):
        media_probe.clear_cache()

    # ---------- P1-1 ----------
    def test_p1_1_tmall_uploader_no_false_positive_no_static_pollution_and_bounded_timeout(self):
        mod = _load_tmall_uploader_module()
        uploader = mod.TmallVideo.__new__(mod.TmallVideo)

        # 1) 正常上传：文件名含“失败” + 页面静态 FAQ/规则文案 + 进度态 -> 不误杀并成功完成
        body_sequence = [
            "上传中 45%\n失败合集_女童穿搭.mp4\n支持 mp4、mov 格式，视频时长 5秒-15分钟\n常见问题：视频上传失败怎么办？",
            "视频封面\n重新上传\n失败合集_女童穿搭.mp4\n支持 mp4、mov 格式，视频时长 5秒-15分钟\n常见问题：视频上传失败怎么办？",
        ]
        seq_idx = [0]

        class _SeqBodyLocator:
            async def inner_text(self, timeout=3000):
                i = min(seq_idx[0], len(body_sequence) - 1)
                seq_idx[0] += 1
                return body_sequence[i]

        class _SeqScope:
            def __init__(self):
                self.page = None

            def locator(self, sel):
                if sel == "body":
                    return _SeqBodyLocator()
                return _FakeLocator([])

        async def _fast_sleep(*_a, **_k):
            return None

        with patch.object(mod.asyncio, "sleep", new=_fast_sleep):
            asyncio.run(uploader._wait_for_upload_ready(_SeqScope(), timeout_seconds=10))
        self.assertGreaterEqual(seq_idx[0], 2)

        # 2) Toast 命中具体原因时绝不混入整页静态规则说明
        page = _FakeScope({
            ".next-message": [_FakeNode("视频时长不能小于5秒", visible=True)],
        })
        noisy_body = (
            "视频上传\n上传失败\n重新上传\n"
            "支持 mp4、mov 格式，视频时长 5秒-15分钟\n"
            "常见问题：视频上传失败怎么办？\n请检查网络"
        )
        frame = _FakeScope({"body": [_FakeNode(noisy_body)]}, page=page)
        detail = asyncio.run(mod._extract_upload_error_detail(frame, noisy_body))
        self.assertEqual(detail, "视频时长不能小于5秒")
        self.assertNotIn("mp4", detail)
        self.assertNotIn("常见问题", detail)
        self.assertNotIn("请检查", detail)

        # 3) DOM 为空回退 body 时也绝不把静态说明/FAQ 当成错误原因
        frame_static_only = _FakeScope({"body": [_FakeNode(noisy_body)]})
        detail_static = asyncio.run(mod._extract_upload_error_detail(frame_static_only, noisy_body))
        self.assertEqual(detail_static, "")

        # 4) 128 挂起节点（frame + page 各 8 选择器 × 8 节点，每个延迟 5s）必须在 <= 4.0s 内强制返回
        hanging_nodes = [_FakeNode("挂起节点", visible=True, delay=5.0) for _ in range(8)]
        all_sels = mod._UPLOAD_ERROR_PRIMARY_SELECTORS + mod._UPLOAD_ERROR_SECONDARY_SELECTORS
        hang_map = {sel: hanging_nodes for sel in all_sels}
        hang_page = _FakeScope(hang_map)
        hang_frame = _FakeScope({**hang_map, "body": [_FakeNode("上传失败\n视频时长不能小于5秒")]}, page=hang_page)

        t0 = time.monotonic()
        detail_hang = asyncio.run(mod._extract_upload_error_detail(hang_frame, "上传失败\n视频时长不能小于5秒"))
        elapsed = time.monotonic() - t0
        self.assertLessEqual(elapsed, 4.0)
        self.assertIn("视频时长不能小于5秒", detail_hang)

    # ---------- P1-2 ----------
    def test_p1_2_noncompliant_videos_unchecked_by_default_and_skipped_in_scheduling(self):
        short_v = _make_video(self.tmp / "YF96401111 (1).mp4", duration=3.0, width=1080, height=1920)
        corrupt_v = self.tmp / "YF96401112 (1).mp4"
        corrupt_v.write_bytes(b"broken mp4 header" * 20)
        ok_v1 = _make_video(self.tmp / "YF96401113 (1).mp4", duration=6.0, width=1080, height=1920)
        ok_v2 = _make_video(self.tmp / "YF96401114 (1).mp4", duration=6.0, width=1080, height=1920)

        items = mi.scan_folder(self.tmp)
        goods = {
            kh: {"ok": True, "entry": {"光合商品ID": f"TB_{kh}", "抖音商品ID": f"DY_{kh}", "小黄车标题": "女童装"}}
            for kh in ("YF96401111", "YF96401112", "YF96401113", "YF96401114")
        }
        mi.annotate(items, goods)
        mi.audit_scan_items(items)

        # 第 3 步：超短片与损坏片默认 checked=False，合规片默认 checked=True；全选不勾损坏片
        step = ig.ImportStep.__new__(ig.ImportStep)
        step.folder_var = SimpleNamespace(get=lambda: str(self.tmp))
        step._scanning = True
        step._scan_token = 1
        step._scanning_path = str(self.tmp)
        step.running = True
        step.items = []
        step.checked = {}
        step._row_widgets = {}
        step.tree = ig.TreeShim()
        step.q = queue.Queue()
        step.btn_scan = MagicMock()
        step.log = MagicMock()
        step._render_rows = MagicMock()
        step._refresh_hint = MagicMock()
        step._hover_tip = None
        step.app = SimpleNamespace(status=MagicMock(), status_done=MagicMock(), toast=MagicMock())

        step._apply_scan((items, None, 1, str(self.tmp)))
        by_name = {it.name: it for it in items}
        self.assertFalse(step.checked[by_name[short_v.name]._iid])
        self.assertFalse(step.checked[by_name[corrupt_v.name]._iid])
        self.assertTrue(step.checked[by_name[ok_v1.name]._iid])
        self.assertTrue(step.checked[by_name[ok_v2.name]._iid])

        step._set_all(True)
        self.assertFalse(step.checked[by_name[corrupt_v.name]._iid])
        self.assertTrue(step.checked[by_name[ok_v1.name]._iid])

        # 第 4 步 build_from_scan：超短片与损坏片归入 skipped 不占坑，合规视频顺位填满 2 坑
        ordered = [by_name[short_v.name], by_name[corrupt_v.name], by_name[ok_v1.name], by_name[ok_v2.name]]
        res_scan = batch.build_from_scan(ordered, 2, "2030-05-01", existing={})
        self.assertEqual([p["视频"] for p in res_scan["plan"]], [str(ok_v1.absolute()), str(ok_v2.absolute())])
        self.assertEqual(len(res_scan["skipped"]), 2)
        skip_reasons = "；".join(why for _, why in res_scan["skipped"])
        self.assertIn("低于淘宝光合最低 5 秒要求", skip_reasons)
        self.assertIn("损坏或缺少视频画面轨", skip_reasons)

        # 第 4 步 build()：本地真实不合规视频同样归入 skipped 不占坑
        rows = [
            {"recordId": "r1", "cells": {batch.MAIN_FIELD["排序"]: "1", batch.MAIN_FIELD["视频路径"]: str(short_v),
                                         batch.MAIN_FIELD["商品货号"]: "YF96401111", batch.MAIN_FIELD["标题"]: "短片"}},
            {"recordId": "r2", "cells": {batch.MAIN_FIELD["排序"]: "2", batch.MAIN_FIELD["视频路径"]: str(ok_v1),
                                         batch.MAIN_FIELD["商品货号"]: "YF96401113", batch.MAIN_FIELD["标题"]: "合规1"}},
            {"recordId": "r3", "cells": {batch.MAIN_FIELD["排序"]: "3", batch.MAIN_FIELD["视频路径"]: str(ok_v2),
                                         batch.MAIN_FIELD["商品货号"]: "YF96401114", batch.MAIN_FIELD["标题"]: "合规2"}},
        ]
        def fake_plan_for(r, plat, ignore_status=True):
            return {"action": "run", "视频": batch.dws.row_value(r, "视频路径"), "标题": batch.dws.row_value(r, "标题")}

        with patch.object(ex, "plan_for", side_effect=fake_plan_for):
            res_build = batch.build(self.tmp, 2, "2030-05-01", rows=rows)
        self.assertEqual([p["视频"] for p in res_build["plan"]], [str(ok_v1), str(ok_v2)])
        self.assertEqual(len(res_build["skipped"]), 1)
        self.assertIn("低于淘宝光合最低 5 秒要求", res_build["skipped"][0][1])

    # ---------- P1-3 ----------
    def test_p1_3_precheck_no_desktop_txt_and_smb_is_file_oserror_safe(self):
        short_v = _make_video(self.tmp / "YF96402222 (1).mp4", duration=3.0, width=1080, height=1920)
        fake_desktop = self.tmp / "fake_desktop"
        fake_desktop.mkdir()
        row = {"recordId": "rec_p13", "cells": {}}
        plan = {
            "recordId": "rec_p13", "平台": "淘宝光合", "状态": "待发布",
            "标题": "测试", "视频": str(short_v), "声明": "AI生成",
            "action": "run", "reason": "", "商品ID": "123",
        }

        # 1) 前置拦截返回 precheck_blocked=True，且 PublishPanel 0 次写桌面 txt
        panel = SimpleNamespace(by_rid={"rec_p13": row}, q=queue.Queue())
        with patch.object(ex, "plan_for", return_value=plan), \
             patch.object(ex, "write_platform"), \
             patch.object(ex, "run_publish") as mock_run, \
             patch.object(diag, "_desktop_folder", return_value=fake_desktop), \
             patch.object(publish_gui.diag, "report_hint", wraps=diag.report_hint) as mock_hint:
            outs = ex.execute_row(row, mode="publish", commit=True, confirm_public=True, platforms=["tmall"])
            self.assertTrue(outs["tmall"].get("precheck_blocked"))
            publish_gui.PublishPanel._run_rows(panel, [("rec_p13", ["tmall"])], False, True, io.StringIO())
        mock_run.assert_not_called()
        mock_hint.assert_not_called()
        self.assertEqual(list(fake_desktop.glob("*.txt")), [])

        # 2) SMB 闪断（WinError 64 / 121 / 5 / 1326）在 is_file() 抛 OSError 时安全降级不崩溃
        for winerr in (64, 121, 5, 1326):
            smb_err = OSError(winerr, f"SMB error {winerr}")
            smb_err.winerror = winerr
            with patch.object(ex, "plan_for", return_value=plan), \
                 patch.object(ex, "write_platform"), \
                 patch.object(ex, "build_platform_args", return_value=["demo"]), \
                 patch.object(ex, "run_publish", return_value={"ok": False, "exit": 1, "log": ""}), \
                 patch.object(Path, "is_file", side_effect=smb_err):
                res = ex.execute_platform(row, "tmall", mode="publish", commit=False, confirm_public=True)
            self.assertNotIn("precheck_blocked", res)

    # ---------- P2-1 ----------
    def test_p2_1_boundary_duration_and_size_never_round_contradictorily(self):
        for dur, must_have in ((4.96, "4.96 秒"), (4.999, "4.99 秒")):
            info = media_probe.VideoInfo(self.tmp / "s.mp4", 1024, duration_s=dur, width=1080, height=1920)
            issues = media_probe.check_tmall_video(info.path, info=info)
            self.assertEqual(len(issues), 1)
            self.assertIn(must_have, issues[0])
            self.assertNotIn("5.0 秒", issues[0])
            self.assertNotIn("5.00 秒", issues[0])
            it = mi.VideoItem(info.path, "s.mp4", kuanhao="YF1", hit=True, duration_s=dur, media_issues=issues)
            badge, kind = ig._scan_status_badge(it)
            self.assertEqual(kind, "err")
            self.assertNotIn("5.0s", badge)

        for dur, must_have in ((901.0, "15.02 分钟"), (900.1, "15.01 分钟")):
            info = media_probe.VideoInfo(self.tmp / "l.mp4", 1024, duration_s=dur, width=1080, height=1920)
            issues = media_probe.check_tmall_video(info.path, info=info)
            self.assertEqual(len(issues), 1)
            self.assertIn(must_have, issues[0])
            self.assertNotIn("15.0 分钟", issues[0])

        for sz, must_have in (
            (int(1.502 * 1024 ** 3), "1.502 GB"),
            (media_probe.TMALL_MAX_SIZE_BYTES + 1, "1.501 GB"),
        ):
            info = media_probe.VideoInfo(self.tmp / "b.mp4", sz, duration_s=10.0, width=1080, height=1920)
            issues = media_probe.check_tmall_video(info.path, info=info)
            self.assertEqual(len(issues), 1)
            self.assertIn(must_have, issues[0])
            self.assertNotIn("1.50 GB", issues[0])

    # ---------- P2-2 ----------
    def test_p2_2_case_normalized_cache_stopping_cancellation_and_scan_token(self):
        # 1) 路径大小写不同命中同一缓存，仅调 1 次 ffmpeg
        ok_v = _make_video(self.tmp / "YF96403333 (1).mp4", duration=6.0, width=1080, height=1920)
        real_run = media_probe.subprocess.run
        calls = [0]

        def counting_run(*a, **kw):
            calls[0] += 1
            return real_run(*a, **kw)

        with patch.object(media_probe.subprocess, "run", side_effect=counting_run):
            i1 = media_probe.probe_video(str(ok_v).upper())
            i2 = media_probe.probe_video(str(ok_v).lower())
        self.assertIsNotNone(i1)
        self.assertEqual(i1, i2)
        self.assertEqual(calls[0], 1)

        # 2) stopping() 置位立刻提前中止 audit_videos / find_duplicate_videos / _full_sha256
        dup_copy = self.tmp / "YF96403333 (2).mp4"
        shutil.copy2(ok_v, dup_copy)
        media_probe.clear_cache()
        with patch.object(lifecycle, "stopping", return_value=True), \
             patch.object(media_probe.subprocess, "run", side_effect=AssertionError("stopping时不应再调ffmpeg")):
            rep = media_probe.audit_videos([ok_v, dup_copy])
        self.assertEqual(rep["infos"], {})
        self.assertEqual(rep["duplicate_groups"], [])
        with patch.object(lifecycle, "stopping", return_value=True):
            self.assertIsNone(media_probe._full_sha256(ok_v))

        # 3) ImportStep 切换目录不锁扫描按钮，旧 token 回执被丢弃且旧线程跳过剩余 audit
        d1 = self.tmp / "dir1"
        d2 = self.tmp / "dir2"
        d1.mkdir()
        d2.mkdir()
        cur_dir = [str(d1)]
        step = ig.ImportStep.__new__(ig.ImportStep)
        step.folder_var = SimpleNamespace(get=lambda: cur_dir[0])
        step._scanning = False
        step._scan_token = 0
        step._scanning_path = ""
        step.scan_folder = None
        step.day = 0
        step.day_paths = [str(d1)]
        step.scans = {}
        step.running = False
        step.items = []
        step.checked = {}
        step.tree = ig.TreeShim()
        step.q = queue.Queue()
        step.btn_scan = MagicMock()
        step.log = MagicMock()
        step._render_rows = MagicMock()
        step._refresh_hint = MagicMock()
        step.app = SimpleNamespace(
            status=MagicMock(), status_done=MagicMock(),
            workers=SimpleNamespace(start=lambda fn, name=None: captured_workers.append(fn)),
        )
        captured_workers: list = []

        step._scan()
        tok1 = step._scan_token
        self.assertEqual(tok1, 1)
        self.assertTrue(step._scanning)

        # 切换目录：_path_changed 递增 token、解除扫描锁
        cur_dir[0] = str(d2)
        step._path_changed()
        self.assertFalse(step._scanning)
        self.assertGreater(step._scan_token, tok1)

        # 立刻对新目录开扫
        step._scan()
        tok2 = step._scan_token
        self.assertGreater(tok2, tok1)

        # 旧 token 回执到来必须被丢弃，不覆盖当前扫描态
        old_item = mi.VideoItem(d1 / "YF1.mp4", "YF1.mp4", kuanhao="YF1", hit=True, goods={"光合商品ID": "1"})
        step._apply_scan(([old_item], None, tok1, str(d1)))
        self.assertEqual(step.items, [])
        self.assertTrue(step._scanning)

        # 旧 worker 运行时发现 token 已过时，不调 audit_scan_items 且不入队
        with patch.object(ig.pb, "existing_index", return_value={}), \
             patch.object(ig.mi, "audit_scan_items", side_effect=AssertionError("旧token不应继续audit")):
            captured_workers[0]()
        self.assertTrue(step.q.empty())

        # 新 token 回执正常生效
        new_item = mi.VideoItem(d2 / "YF2.mp4", "YF2.mp4", kuanhao="YF2", hit=True, goods={"光合商品ID": "2"})
        step._apply_scan(([new_item], None, tok2, str(d2)))
        self.assertEqual([x.name for x in step.items], ["YF2.mp4"])
        self.assertFalse(step._scanning)

    # ---------- P2-3 ----------
    def test_p2_3_badge_priority_meta_prefix_full_copy_and_cross_subdir_dups(self):
        # 1) 缺抖音ID + 3.0s -> 优先展示红胶囊而非橙色缺抖音ID
        it_both = mi.VideoItem(
            self.tmp / "YF96404444.mp4", "YF96404444.mp4",
            kuanhao="YF96404444", size=2 * 1048576, hit=True,
            goods={"光合商品ID": "11", "抖音商品ID": ""},
            note="【请更新商品对照表】款号 YF96404444 在表里缺 抖音商品ID，该平台暂时发不了",
            duration_s=3.0,
            media_issues=["视频时长仅 3.0 秒，低于淘宝光合最低 5 秒要求"],
            duplicate_with=["other.mp4"],
        )
        badge, kind = ig._scan_status_badge(it_both)
        self.assertEqual((badge, kind), ("时长3.0s(<5s)", "err"))

        # 2) meta 前置 ⚠ 且 status_full_text() 含体检告警与重复视频详情
        try:
            root = tk.Tk()
        except tk.TclError:
            root = None
        if root is not None:
            try:
                root.withdraw()
                panel = SimpleNamespace(checked={"v0": False}, _hover_tip=None, _toggle=MagicMock())
                row_w = ig._ScanRow(root, panel, it_both, "v0")
                row_w.configure(width=900, height=ig.ImportStep.ROW_H)
                row_w.pack()
                root.update_idletasks()
                with patch.object(row_w, "winfo_width", return_value=900), \
                     patch.object(row_w, "winfo_height", return_value=ig.ImportStep.ROW_H):
                    row_w.redraw()
                meta_tid = row_w._field_by_key["meta"]
                meta_display = row_w.itemcget(meta_tid, "text")
                self.assertTrue(meta_display.startswith("⚠ "))
                full_txt = row_w.status_full_text()
                self.assertIn("缺 抖音商品ID", full_txt)
                self.assertIn("【光合视频体检预警】", full_txt)
                self.assertIn("低于淘宝光合最低 5 秒要求", full_txt)
                self.assertIn("【重复视频预警】", full_txt)
                self.assertIn("other.mp4", full_txt)
            finally:
                try:
                    root.destroy()
                except tk.TclError:
                    pass

        # 3) 跨子目录同名重复文件 sub1/A.mp4 与 sub2/A.mp4 完整入组不丢组
        sub1 = self.tmp / "sub1"
        sub2 = self.tmp / "sub2"
        sub1.mkdir()
        sub2.mkdir()
        v1 = _make_video(sub1 / "YF96405555.mp4", duration=6.0, width=1080, height=1920)
        v2 = sub2 / "YF96405555.mp4"
        shutil.copy2(v1, v2)

        sub_items = [
            mi.VideoItem(v1, v1.name, kuanhao="YF96405555", hit=True, goods={"光合商品ID": "1"}),
            mi.VideoItem(v2, v2.name, kuanhao="YF96405555", hit=True, goods={"光合商品ID": "1"}),
        ]
        mi.audit_scan_items(sub_items)
        self.assertTrue(sub_items[0].duplicate_with)
        self.assertTrue(sub_items[1].duplicate_with)
        _warns, dup_groups = ig._extract_media_audit(sub_items)
        self.assertEqual(len(dup_groups), 1)
        self.assertEqual({str(p) for p in dup_groups[0]}, {str(v1), str(v2)})
        summary_lines = ig._summarize_media_warnings(sub_items)
        self.assertTrue(any("sub1/YF96405555.mp4" in ln and "sub2/YF96405555.mp4" in ln for ln in summary_lines))

    # ---------- P2-4 ----------
    def test_p2_4_tmall_failure_full_ansi_strip_and_upload_failed_not_masked_by_earlier_goto_timeout(self):
        log_file = self.tmp / "tmall_ansi_goto.log"
        log_file.write_text(
            "\x1b[2K2026-12-28 18:10:01 | WARN | Page.goto: Timeout 30000ms exceeded (retrying...)\n"
            "\x1b[2K\x1b[31m2026-12-28 18:10:25 | ERROR | ❌ UPLOAD_FAILED: 视频上传失败：视频时长不能小于5秒\x1b[0m\n",
            encoding="utf-8",
        )
        note, pause = ex._tmall_failure({"log": str(log_file), "exit": 1}, "主账号")
        self.assertFalse(pause)
        self.assertIn("视频上传失败：视频时长不能小于5秒", note)
        self.assertNotIn("\x1b", note)
        self.assertNotIn("无法连接光合页面", note)

        # 若 UPLOAD_FAILED 本身就是 Page.goto: Timeout，仍正确判网络异常并 pause=True
        log_net = self.tmp / "tmall_net_fail.log"
        log_net.write_text(
            "\x1b[2K2026-12-28 18:11:00 | ERROR | ❌ UPLOAD_FAILED: Page.goto: Timeout 30000ms exceeded\n",
            encoding="utf-8",
        )
        note_net, pause_net = ex._tmall_failure({"log": str(log_net), "exit": 1}, "主账号")
        self.assertTrue(pause_net)
        self.assertIn("无法连接光合页面", note_net)


class RedTeamNoGoFixTests(unittest.TestCase):
    """覆盖技术顾问红队复验抓出的 4 项 NO-GO 阻断缺陷修复测试。"""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch("shopmap.runlog.log_dir", return_value=self.tmp / "logs"))
        self.enterContext(patch("shopmap.runlog.work_dir", return_value=self.tmp))
        self.enterContext(patch("shopmap.runlog.app_dir", return_value=self.tmp))
        runlog.reset_for_tests()
        media_probe.clear_cache()

    def tearDown(self):
        media_probe.clear_cache()

    def test_blocker1_16_body_only_real_failures_100pct_detected_zero_false_success(self):
        mod = _load_tmall_uploader_module()
        uploader = mod.TmallVideo.__new__(mod.TmallVideo)

        failure_bodies = [
            "上传失败\n重试",
            "视频上传失败",
            "转码失败",
            "解析失败",
            "校验失败",
            "处理失败",
            "文件损坏",
            "视频损坏",
            "上传失败 重新上传",
            "视频上传失败 点击重试",
            "45%\n上传失败",
            "100%\n视频上传失败",
            "视频时长不能小于5秒",
            "转码失败\n重新上传\n视频封面",
            "45%\n上传失败\n重新上传\n视频封面",
            "上传中 45%\n转码失败\n重新上传\n视频封面",
        ]

        async def _fail_if_slept(*_a, **_k):
            raise AssertionError("明确失败应在首轮立刻抛出，不得进入等待或超时")

        for body in failure_bodies:
            with self.subTest(body=body):
                frame = _FakeScope({"body": [_FakeNode(body)]})
                with patch.object(mod.asyncio, "sleep", new=_fail_if_slept):
                    with self.assertRaises(RuntimeError) as caught:
                        asyncio.run(uploader._wait_for_upload_ready(frame, timeout_seconds=10))
                self.assertTrue(
                    str(caught.exception).startswith("视频上传失败"),
                    f"未识别失败：{body!r} -> {caught.exception!r}",
                )

    def test_blocker2_wait_for_upload_ready_128_hanging_nodes_under_3_8s(self):
        mod = _load_tmall_uploader_module()
        uploader = mod.TmallVideo.__new__(mod.TmallVideo)
        hanging_nodes = [_FakeNode("挂起节点", visible=True, delay=5.0) for _ in range(8)]
        all_sels = mod._UPLOAD_ERROR_PRIMARY_SELECTORS + mod._UPLOAD_ERROR_SECONDARY_SELECTORS
        hang_map = {sel: hanging_nodes for sel in all_sels}
        hang_page = _FakeScope(hang_map)
        hang_frame = _FakeScope(
            {**hang_map, "body": [_FakeNode("上传失败\n视频时长不能小于5秒")]},
            page=hang_page,
        )

        t0 = time.monotonic()
        with self.assertRaises(RuntimeError) as caught:
            asyncio.run(uploader._wait_for_upload_ready(hang_frame, timeout_seconds=10))
        elapsed = time.monotonic() - t0
        self.assertLessEqual(elapsed, 3.8, f"128+ 挂起节点耗时超门禁：{elapsed:.3f}s")
        self.assertIn("视频时长不能小于5秒", str(caught.exception))

    def test_blocker3_fusion_resident_banner_zero_false_positive_and_static_rules_zero_pollution(self):
        mod = _load_tmall_uploader_module()
        uploader = mod.TmallVideo.__new__(mod.TmallVideo)
        banner_txt = "严禁搬运违规视频，视频时长需在5秒-15分钟之间"
        spec_txt = "视频大小不超过 1.5GB，分辨率不低于 720P，时长不少于 5 秒"

        # 1) 常驻 .next-message 横幅 + 静态规格说明在 45% 正常上传与完成态 0 误杀
        bodies = [
            f"上传中 45%\n{spec_txt}\n{banner_txt}",
            f"视频封面\n重新上传\n{spec_txt}\n{banner_txt}",
        ]
        idx = [0]

        class _SeqBodyLoc:
            async def inner_text(self, timeout=3000):
                i = min(idx[0], len(bodies) - 1)
                idx[0] += 1
                return bodies[i]

        class _BannerScope:
            def __init__(self, page):
                self.page = page

            def locator(self, sel):
                if sel == "body":
                    return _SeqBodyLoc()
                if sel == ".next-message":
                    return _FakeLocator([_FakeNode(spec_txt, visible=True)])
                return _FakeLocator([])

        page = _FakeScope({".next-message": [_FakeNode(banner_txt, visible=True)]})

        async def _fast_sleep(*_a, **_k):
            return None

        with patch.object(mod.asyncio, "sleep", new=_fast_sleep):
            asyncio.run(uploader._wait_for_upload_ready(_BannerScope(page), timeout_seconds=10))
        self.assertGreaterEqual(idx[0], 2)

        # 2) 真失败时“不超过 1.5GB / 不低于 720P / 不少于 5 秒”绝不污染报错详情
        fail_body = f"上传失败\n视频时长不能小于5秒\n{spec_txt}\n{banner_txt}"
        frame_fail = _FakeScope({
            "body": [_FakeNode(fail_body)],
            ".next-message": [_FakeNode(banner_txt, visible=True)],
        })
        detail = asyncio.run(mod._extract_upload_error_detail(frame_fail, fail_body))
        self.assertEqual(detail, "视频时长不能小于5秒")
        for forbidden in ("1.5GB", "720P", "不少于", "不超过", "不低于", "严禁搬运"):
            self.assertNotIn(forbidden, detail)

        # 3) 精确 .next-message-error 命中时不混入宽泛 [class*="error"] 容器噪声
        frame_tier = _FakeScope({
            ".next-message-error": [_FakeNode("视频时长不能小于5秒", visible=True)],
            '[class*="error"]': [_FakeNode("解析失败（容器噪声）", visible=True)],
            "body": [_FakeNode(fail_body)],
        })
        detail_tier = asyncio.run(mod._extract_upload_error_detail(frame_tier, fail_body))
        self.assertEqual(detail_tier, "视频时长不能小于5秒")

    def test_blocker4_douyin_only_manual_short_videos_preview_lock_and_batch_error_no_desktop_txt(self):
        short_files = [
            _make_video(self.tmp / f"YF9640600{i} (1).mp4", duration=3.0, width=1080, height=1920)
            for i in range(1, 5)
        ]
        corrupt_v = self.tmp / "YF96406009 (1).mp4"
        corrupt_v.write_bytes(b"corrupt header bytes" * 20)
        ok_v = _make_video(self.tmp / "YF96406010 (1).mp4", duration=6.0, width=1080, height=1920)

        def _make_item(p: Path, kh: str, *, tb: str = "TB1", dy: str = "DY1", xhc: str = "女童装"):
            return mi.VideoItem(
                p, p.name, kuanhao=kh, hit=True,
                goods={"光合商品ID": tb, "抖音商品ID": dy, "小黄车标题": xhc},
            )

        # 1) 只发抖音模式（require_tmall=False）：无光合ID + <5s 短片正常排期且标 光合可发=False；损坏片仍强跳过
        dy_items = [
            _make_item(short_files[0], "YF96406001", tb="", dy="DY1", xhc=""),
            _make_item(short_files[1], "YF96406002", tb="", dy="DY2", xhc=""),
            _make_item(corrupt_v, "YF96406009", tb="TB9", dy="DY9", xhc="女童装"),
        ]
        mi.audit_scan_items(dy_items)
        res_dy = batch.build_from_scan(dy_items, 2, "2030-06-01", existing={}, require_tmall=False)
        self.assertEqual(len(res_dy["plan"]), 2)
        self.assertTrue(all(p["光合可发"] is False for p in res_dy["plan"]))
        self.assertTrue(all(p["抖音可发"] is True for p in res_dy["plan"]))
        self.assertTrue(all(p["平台"] == "抖音" for p in res_dy["plan"]))
        self.assertEqual(len(res_dy["skipped"]), 1)
        self.assertIn("损坏或缺少视频画面轨", res_dy["skipped"][0][1])

        # 2) 双平台模式手动勾选 4 条 <5s 短片（manual_folders）：走通 SchedStep._worker 且全部 光合可发=False
        manual_items = [_make_item(p, f"YF9640600{i}") for i, p in enumerate(short_files, 1)]
        mi.audit_scan_items(manual_items)
        res_manual = batch.build_days(
            [(str(self.tmp), manual_items)], 4, "2030-06-01", existing={},
            require_tmall=True, manual_folders={str(self.tmp)},
        )
        self.assertEqual(len(res_manual["plan"]), 4)
        self.assertTrue(all(p["光合可发"] is False for p in res_manual["plan"]))
        self.assertTrue(all(p["抖音可发"] is True for p in res_manual["plan"]))

        # 混合手动勾选：优先排入合规片，再以非损坏短片补齐，损坏片强制跳过
        mixed = [
            _make_item(short_files[0], "YF96406001"),
            _make_item(corrupt_v, "YF96406009"),
            _make_item(ok_v, "YF96406010"),
        ]
        mi.audit_scan_items(mixed)
        res_mix = batch.build_days(
            [(str(self.tmp), mixed)], 2, "2030-06-01", existing={},
            require_tmall=True, manual_folders={str(self.tmp)},
        )
        self.assertEqual([p["款号"] for p in res_mix["plan"]], ["YF96406010", "YF96406001"])
        self.assertEqual([p["光合可发"] for p in res_mix["plan"]], [True, False])
        self.assertEqual(len(res_mix["skipped"]), 1)

        # 3) 验证 SchedStep._worker 在只发抖音模式（app.plat["tmall"]=False）下透传 require_tmall=False
        sched_q: queue.Queue = queue.Queue()
        sched_step = ig.SchedStep.__new__(ig.SchedStep)
        sched_step.import_step = SimpleNamespace(q=sched_q)
        sched_step.app = SimpleNamespace(plat={"tmall": False, "douyin": True})
        sched_step._manual_folders = set()
        worker_items = [
            _make_item(short_files[0], "YF96406001", tb="", dy="DY1", xhc=""),
            _make_item(short_files[1], "YF96406002", tb="", dy="DY2", xhc=""),
        ]
        goods_map = {
            "YF96406001": {"ok": True, "entry": {"光合商品ID": "", "抖音商品ID": "DY1", "小黄车标题": ""}},
            "YF96406002": {"ok": True, "entry": {"光合商品ID": "", "抖音商品ID": "DY2", "小黄车标题": ""}},
        }
        with patch.object(ig.mi, "resolve_goods", return_value=goods_map), \
             patch.object(ig.thumbs, "prepare_cover", return_value={}), \
             patch.object(ig.activity, "names", return_value=[]):
            sched_step._worker([(str(self.tmp), worker_items)], 2, "2030-06-01", {}, set())
        preview_payload = None
        while not sched_q.empty():
            kind, payload = sched_q.get_nowait()
            if kind == "preview":
                preview_payload = payload
        self.assertIsNotNone(preview_payload)
        assert preview_payload is not None
        self.assertEqual(len(preview_payload[0]["plan"]), 2)
        self.assertTrue(all(p["光合可发"] is False for p in preview_payload[0]["plan"]))

        # 4) SchedPreview 对 光合可发=False 行默认不勾光合且禁止勾选/全选光合（全程不调 show() 无可见窗）
        try:
            root = tk.Tk()
        except tk.TclError:
            root = None
        if root is not None:
            try:
                root.withdraw()
                root.plat = {"tmall": True, "douyin": True}  # type: ignore[attr-defined]
                root.toast = MagicMock()  # type: ignore[attr-defined]
                step_stub = SimpleNamespace(app=root, _busy=False, inputs_changed=lambda: False)
                with patch.object(ig.platpref, "load", return_value={}):
                    pv = ig.SchedPreview(step_stub, res_mix, {}, [])
                pv.withdraw()
                root.update_idletasks()
                p_ok, p_short = pv.plan[0], pv.plan[1]
                self.assertTrue(p_ok["_tm_ok"])
                self.assertTrue(p_ok["_tmall"])
                self.assertFalse(p_short["_tm_ok"])
                self.assertFalse(p_short["_tmall"])
                self.assertFalse(p_short["_ai_t"])

                # 尝试单击切换、批量全选光合、只发光合、全部标注 AI -> 均不得把 p_short 勾上光合
                pv._toggle_plat(p_short, "tmall")
                pv._set_plats("tmall", True)
                pv._only_tmall()
                pv._set_ai(True)
                self.assertFalse(p_short["_tmall"])
                self.assertFalse(p_short["_ai_t"])
                self.assertTrue(p_ok["_tmall"])
                pv.destroy()
            finally:
                try:
                    root.destroy()
                except tk.TclError:
                    pass

        # 5) BatchError 经 diag.body() / ImportStep._poll 绝不往桌面写任何 .txt
        fake_desktop = self.tmp / "sandbox_desktop"
        fake_desktop.mkdir()
        err = batch.BatchError("第 1 天 · 视频不足，还缺 2 条")
        with patch.object(diag, "_desktop_folder", return_value=fake_desktop), \
             patch.object(diag, "log_dir", return_value=self.tmp / "err_logs"), \
             patch.object(diag, "_last_report_folder", None), \
             patch.object(diag, "report_hint", wraps=diag.report_hint) as mock_hint:
            body_text = diag.body(err, "生成排期失败")
            # 同时验证 ImportStep._poll 处理 schedule_error 分支也不写桌面 txt
            imp = ig.ImportStep.__new__(ig.ImportStep)
            imp.q = queue.Queue()
            imp.q.put(("schedule_error", ("生成排期失败", err)))
            imp.app = SimpleNamespace(
                sched_step=SimpleNamespace(
                    writing=False, _set_busy=MagicMock(), summary=MagicMock(),
                ),
                status=MagicMock(),
                status_done=MagicMock(),
                after=lambda *_a, **_k: None,
            )
            with patch.object(ig.ui, "error") as mock_ui_err:
                imp._poll()
        self.assertIn("视频不足", body_text)
        mock_hint.assert_not_called()
        mock_ui_err.assert_called_once()
        self.assertEqual(list(fake_desktop.glob("*.txt")), [])


if __name__ == "__main__":
    unittest.main()
