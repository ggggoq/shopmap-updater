# -*- coding: utf-8 -*-
"""聚焦测试：视频提取图片兜底、AI 缺图门禁、第 5 步缩略图占位与【导出当前日志】。"""
from __future__ import annotations

import io
import queue
import subprocess
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from shopmap import material_importer as mi
from shopmap import runlog
from shopmap import thumbs
from shopmap.importer_gui import ImportStep
from shopmap.lifecycle import Workers
from shopmap.settings import NO_WINDOW, ffmpeg_exe


def _make_jpeg_bytes(color=(220, 90, 40), size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _make_test_video(dest: Path) -> Path:
    ff = ffmpeg_exe()
    if not ff.is_file():
        raise unittest.SkipTest(f"未找到内置 ffmpeg：{ff}")
    cmd = [
        str(ff), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=duration=1.6:size=320x240:rate=15",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(dest),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, creationflags=NO_WINDOW)
    if proc.returncode != 0 or not dest.is_file():
        raise AssertionError(f"无法生成测试视频：{proc.stderr}")
    return dest


class MediaFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch("shopmap.material_importer.work_dir", return_value=self.tmp))
        self.enterContext(patch("shopmap.thumbs.work_dir", return_value=self.tmp))
        self.enterContext(patch("shopmap.runlog.log_dir", return_value=self.tmp / "logs"))
        self.enterContext(patch("shopmap.runlog.work_dir", return_value=self.tmp))
        thumbs._cache.clear()
        runlog.reset_for_tests()

    def test_extract_video_frame_produces_valid_jpeg_and_caches(self):
        video = _make_test_video(self.tmp / "YF95460610 (1).mp4")
        pic1 = mi.extract_video_frame(video, "YF95460610")
        self.assertIsNotNone(pic1)
        self.assertTrue(pic1.is_file())
        with Image.open(pic1) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertEqual(im.size, (320, 240))
        mtime1 = pic1.stat().st_mtime_ns
        pic2 = mi.extract_video_frame(video, "YF95460610")
        self.assertEqual(pic1, pic2)
        self.assertEqual(pic2.stat().st_mtime_ns, mtime1)

        missing = mi.extract_video_frame(self.tmp / "not_exists.mp4", "YF95460610")
        self.assertIsNone(missing)
        self.assertTrue(any("视频文件不可达" in ln for ln in runlog.current_batch_lines()))

    def test_download_rejects_html_and_resolve_pic_falls_back_to_video_frame(self):
        video = _make_test_video(self.tmp / "JF96361290 (1).mp4")
        with patch.object(mi, "_download_bytes", return_value=b"<html>403 Forbidden</html>" * 40):
            pic, source = mi.resolve_pic(
                "JF96361290",
                catalog_url="https://example.invalid/bad.jpg",
                video_path=video,
            )
        self.assertIsNotNone(pic)
        self.assertEqual(source, "视频截帧")
        self.assertTrue(mi._valid_image_file(pic))

    def test_resolve_pic_prefers_local_cache_then_catalog_then_video(self):
        cache_dir = self.tmp / "material_pics"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cached = cache_dir / "KF100001.jpg"
        cached.write_bytes(_make_jpeg_bytes())
        pic, source = mi.resolve_pic("KF100001", catalog_url="https://example.invalid/a.jpg", video_path=None)
        self.assertEqual(pic, cached)
        self.assertEqual(source, "缓存主图")

        with patch.object(mi, "_download_bytes", return_value=_make_jpeg_bytes()):
            pic2, source2 = mi.resolve_pic("KF100002", catalog_url="https://example.invalid/b.jpg", video_path=None)
        self.assertIsNotNone(pic2)
        self.assertEqual(source2, "抖店主图")

    def test_media_uses_video_frame_without_catalog_and_blocks_ai_when_no_image(self):
        video_ok = _make_test_video(self.tmp / "YF96400660.mp4")
        step = ImportStep.__new__(ImportStep)
        step.q = queue.Queue()
        step.app = type("FakeApp", (), {"workers": Workers()})()

        need = {"rec_video": "YF96400660", "rec_missing": "YF99999999", "rec_upload_fail": "YF96400660"}
        videos = {
            "rec_video": str(video_ok),
            "rec_missing": str(self.tmp / "missing_video.mp4"),
            "rec_upload_fail": str(video_ok),
        }
        ai_received = []
        uploaded = []

        def fake_attach(rid, pic_path):
            uploaded.append((rid, Path(pic_path).is_file()))
            return rid != "rec_upload_fail"

        def fake_ai(rids):
            ai_received.extend(rids)
            return True

        with patch.object(mi, "shim_status", return_value=(True, "fake-dws")), \
             patch.object(mi, "catalog_pics", return_value={}), \
             patch.object(mi, "attach_pic", side_effect=fake_attach), \
             patch.object(mi, "run_ai", side_effect=fake_ai):
            summary = step._media(
                need,
                ["rec_video", "rec_missing", "rec_upload_fail", "rec_already_had_pic"],
                with_image=True,
                with_ai=True,
                videos=videos,
            )

        self.assertEqual(summary["pic_ok"], 1)
        self.assertEqual(summary["pic_from_video"], 1)
        self.assertEqual(summary["pic_no_source"], 1)
        self.assertEqual(summary["pic_failed"], 1)
        self.assertEqual(summary["ai_skipped_no_pic"], 2)
        # 只有真正上传成功的 rec_video 和原本无需补图的 rec_already_had_pic 进入 AI
        self.assertEqual(ai_received, ["rec_video", "rec_already_had_pic"])
        self.assertEqual(len(uploaded), 2)
        self.assertTrue(all(exists for _, exists in uploaded))

    def test_thumbs_cover_falls_back_to_video_and_does_not_cache_none(self):
        video = _make_test_video(self.tmp / "JF96361290.mp4")
        with patch.object(mi, "catalog_pics", return_value={}):
            first = thumbs.cover("JF96361290", 124, 165)
            self.assertIsNone(first)
            second = thumbs.cover("JF96361290", 124, 165, video_path=video)
        self.assertIsNotNone(second)
        self.assertTrue(second.is_file())
        with Image.open(second) as im:
            self.assertEqual(im.size, (124, 165))


class RunLogAndUiExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch("shopmap.runlog.log_dir", return_value=self.tmp / "logs"))
        self.enterContext(patch("shopmap.runlog.work_dir", return_value=self.tmp))
        self.enterContext(patch("shopmap.runlog.app_dir", return_value=self.tmp))
        self.enterContext(patch("shopmap.batchlog.work_dir", return_value=self.tmp))
        runlog.reset_for_tests()

    def test_export_focuses_current_batch_and_sanitizes_secrets(self):
        runlog.record("系统", "早期启动日志_不应成为新批次重点")
        runlog.start_batch("写入素材与排期", {"计划条数": 25})
        runlog.record("素材导入", "款号 YF95460610 已通过视频截帧提取图片")
        runlog.record("网络", "cookie=abc123secret Authorization: Bearer supersecretvalue123")
        dest = self.tmp / "out" / "batch_export.txt"
        info = runlog.export_current_batch(dest)
        self.assertTrue(dest.is_file())
        self.assertGreater(info["bytes"], 50)
        text = dest.read_text(encoding="utf-8-sig")
        self.assertIn("当前批次：写入素材与排期", text)
        self.assertIn("YF95460610 已通过视频截帧提取图片", text)
        self.assertNotIn("早期启动日志_不应成为新批次重点", text)
        self.assertNotIn("abc123secret", text)
        self.assertNotIn("supersecretvalue123", text)
        self.assertIn("[已脱敏]", text)

    def test_sidebar_export_button_and_review_no_image_placeholder(self):
        try:
            from shopmap.app import App
        except tk.TclError as exc:
            self.skipTest(str(exc))

        # 避免构造 App 时连网检查环境、更新或访问局域网共享路径
        with patch("shopmap.ui_mode.is_headless", return_value=True), \
             patch("shopmap.app.EnvStep.recheck", lambda self: None), \
             patch("shopmap.gui.MapStep._load_counts", lambda self: None), \
             patch("shopmap.gui._load_state", return_value={}), \
             patch("shopmap.importer_gui._load_state", return_value={"folder": str(self.tmp)}), \
             patch("shopmap.importer_gui.DEFAULT_FOLDER", str(self.tmp)):
            app = App()
        try:
            app.withdraw()
            app.update_idletasks()
            self.assertTrue(hasattr(app, "btn_export_log"))
            self.assertEqual(app.btn_export_log._text, "导出当前日志")
            self.assertIs(app.btn_export_log.master, app.rail.footer)

            runlog.start_batch("测试导出按钮")
            runlog.record("测试", "按钮触发导出成功标记")
            out_file = self.tmp / "clicked_export.txt"
            exported = app.export_current_log(dest=out_file)
            self.assertEqual(exported, out_file)
            self.assertIn("按钮触发导出成功标记", out_file.read_text(encoding="utf-8-sig"))

            # 验证第 5 步拿不到图时，占位文案不再卡在“加载中”而是变为“暂无图片”
            rev = app.review_step
            item = {"recordId": "r1", "排序": "430", "款号": "JF00000001", "定时": "2026-12-23 07:00",
                    "标题": "t", "正文": "b", "话题": "", "视频": ""}
            rev._day_rows = [item]
            rev._add_row(item, 0)
            rec = rev._widgets[0]
            self.assertEqual(rec["img"].itemcget("ph", "text"), "加载中")
            rev._apply_images({"JF00000001": None})
            self.assertEqual(rec["img"].itemcget("ph", "text"), "暂无图片")
        finally:
            app.destroy()


if __name__ == "__main__":
    unittest.main()
