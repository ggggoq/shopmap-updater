# -*- coding: utf-8 -*-
"""聚焦静默单测：视频只读体检、扫码预警、光合发布前置拦截、光合页面错误抓取透传与写前退避拉宽。

红线：
- 全程静默无弹窗（creationflags=NO_WINDOW、root.withdraw()）；
- 临时视频与测试目录限定于 tempfile.TemporaryDirectory(dir="E:/Temp/opencode")，绝不碰真实桌面或 NAS。
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import queue
import shutil
import subprocess
import sys
import tempfile
import tkinter as tk
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from shopmap import dws_client
from shopmap import importer_gui as ig
from shopmap import material_importer as mi
from shopmap import media_probe
from shopmap import runlog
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


if __name__ == "__main__":
    unittest.main()
