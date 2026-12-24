# -*- coding: utf-8 -*-
"""聚焦测试：免 GitHub API 60/h 限额的更新清单通道、ETag 回退、镜像限流切换与中文报错。"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import time
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

from shopmap import software_update as update
from shopmap.update_notice import UpdateNotice

TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
import release_github  # noqa: E402


def _http_error(url: str, code: int, msg: str, headers: dict[str, str] | None = None) -> HTTPError:
    hdrs = Message()
    for k, v in (headers or {}).items():
        hdrs[k] = v
    return HTTPError(url, code, msg, hdrs, io.BytesIO(b""))


class _RespStream(io.BytesIO):
    def __init__(self, data: bytes, headers: dict[str, str] | None = None, status: int = 200):
        super().__init__(data)
        self.status = status
        self.headers = headers or {}


class UpdateRateLimitAndManifestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(tempfile, "tempdir", str(self.tmp)))
        self.enterContext(patch.object(update.time, "sleep"))
        self.enterContext(patch.object(update, "UPDATE_MIRROR", ""))
        self.payload = b"NEW-EXE-CONTENT-FOR-UPDATE-TEST"
        self.sha = hashlib.sha256(self.payload).hexdigest()
        self.manifest = release_github.build_release_manifest(
            tag="v9.1.0",
            title="v9.1.0 · 修复限流",
            body="修复 GitHub API 403 限流问题",
            asset_name=update._LIGHT,
            size=len(self.payload),
            sha256=self.sha,
        )
        self.manifest_bytes = json.dumps(self.manifest, ensure_ascii=False).encode("utf-8")

    def test_manifest_channel_succeeds_even_when_github_api_is_rate_limited(self):
        called_urls: list[str] = []

        def fake_open(url, offset=0, extra_headers=None):
            called_urls.append(url)
            if url == update._LATEST_MANIFEST:
                return _RespStream(self.manifest_bytes)
            if url == update._LATEST:
                raise _http_error(url, 403, "rate limit exceeded", {"X-RateLimit-Remaining": "0"})
            if url == f"{update._DOWNLOAD}/v9.1.0/{update._LIGHT}":
                return _RespStream(self.payload)
            raise AssertionError(f"unexpected url: {url}")

        with patch.object(update, "_open", side_effect=fake_open):
            rel = update.check_update()
            self.assertIsNotNone(rel)
            self.assertEqual(rel.version, "9.1.0")
            self.assertEqual(rel.sha256, self.sha)
            self.assertEqual(called_urls, [update._LATEST_MANIFEST])

            path = update.download_update(rel, lambda _: None)
            self.assertEqual(path.read_bytes(), self.payload)
            update.discard_download(path)

    def test_missing_manifest_404_falls_back_to_api_and_uses_etag_304_cache(self):
        api_calls: list[dict | None] = []

        def fake_open(url, offset=0, extra_headers=None):
            if url == update._LATEST_MANIFEST:
                raise _http_error(url, 404, "Not Found")
            if url == update._LATEST:
                api_calls.append(extra_headers)
                if extra_headers and extra_headers.get("If-None-Match") == '"etag-v910"':
                    raise _http_error(url, 304, "Not Modified")
                return _RespStream(self.manifest_bytes, headers={"ETag": '"etag-v910"'})
            raise AssertionError(f"unexpected url: {url}")

        with patch.object(update, "_open", side_effect=fake_open):
            rel1 = update.check_update()
            rel2 = update.check_update()

        self.assertEqual(rel1.version, "9.1.0")
        self.assertEqual(rel2, rel1)
        self.assertEqual(api_calls, [None, {"If-None-Match": '"etag-v910"'}])

    def test_all_sources_rate_limited_reports_clear_chinese_message(self):
        reset_ts = str(int(time.time()) + 620)

        def fake_open(url, offset=0, extra_headers=None):
            if url == update._LATEST_MANIFEST:
                raise _http_error(url, 404, "Not Found")
            if url == update._LATEST:
                raise _http_error(
                    url,
                    403,
                    "rate limit exceeded",
                    {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset_ts},
                )
            raise AssertionError(f"unexpected url: {url}")

        with patch.object(update, "_open", side_effect=fake_open) as op:
            with self.assertRaises(ValueError) as ctx:
                update.check_update()

        msg = str(ctx.exception)
        self.assertIn("访问限流", msg)
        self.assertIn("分钟", msg)
        self.assertIn("一键分发工具.exe", msg)
        self.assertNotIn("HTTP Error 403: rate limit exceeded", msg)
        # 403 限流不应原地重复重试 3 次（仅 1 次 manifest 404 + 1 次 API 403）
        self.assertEqual(op.call_count, 2)

    def test_download_switches_mirror_on_403_429_and_verifies_sha256(self):
        rel = update.Release(
            "9.1.0", "", update._LIGHT,
            f"{update._DOWNLOAD}/v9.1.0/{update._LIGHT}",
            len(self.payload), self.sha,
        )
        m1 = "https://mirror1.example.com/shopmap"
        m2 = "https://mirror2.example.com/shopmap"
        seen: list[str] = []

        def fake_open(url, offset=0, extra_headers=None):
            seen.append(url)
            if url.startswith(m1):
                raise _http_error(url, 403, "rate limit exceeded", {"X-RateLimit-Remaining": "0"})
            if url.startswith(m2):
                raise _http_error(url, 429, "Too Many Requests", {"Retry-After": "120"})
            if url == rel.url:
                return _RespStream(self.payload)
            raise AssertionError(f"unexpected url: {url}")

        with patch.object(update, "UPDATE_MIRROR", f"{m1}, {m2}"), \
             patch.object(update, "_open", side_effect=fake_open):
            path = update.download_update(rel, lambda _: None)
            self.assertEqual(path.read_bytes(), self.payload)
            update.discard_download(path)

        self.assertEqual(
            seen,
            [
                f"{m1}/v9.1.0/{update._LIGHT}",
                f"{m2}/v9.1.0/{update._LIGHT}",
                rel.url,
            ],
        )

    def test_download_all_sources_rate_limited_gives_chinese_error_and_cleans_dir(self):
        rel = update.Release(
            "9.1.0", "", update._LIGHT,
            f"{update._DOWNLOAD}/v9.1.0/{update._LIGHT}",
            len(self.payload), self.sha,
        )
        with patch.object(
            update,
            "_open",
            side_effect=lambda url, *a, **kw: (_ for _ in ()).throw(
                _http_error(url, 429, "Too Many Requests", {"Retry-After": "180"})
            ),
        ):
            with self.assertRaises(ValueError) as ctx:
                update.download_update(rel, lambda _: None)

        msg = str(ctx.exception)
        self.assertIn("访问限流", msg)
        self.assertNotIn("HTTP Error 429", msg)
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_redirects_allow_official_manifest_hop_and_block_untrusted_hosts(self):
        handler = update._Redirects()
        req = Request(update._LATEST_MANIFEST)
        good_hop = f"https://github.com/{update._REPO}/releases/download/v9.1.0/{update._MANIFEST_NAME}"
        redirected = handler.redirect_request(req, None, 302, "Found", {}, good_hop)
        self.assertEqual(redirected.full_url, good_hop)

        req_tag = Request(good_hop)
        cdn_url = "https://release-assets.githubusercontent.com/assets/latest.json?sig=ok"
        redirected2 = handler.redirect_request(req_tag, None, 302, "Found", {}, cdn_url)
        self.assertEqual(redirected2.full_url, cdn_url)

        for evil in (
            "https://evil.example.com/latest.json",
            "https://github.com/other/repo/releases/download/v9.1.0/latest.json",
            "http://release-assets.githubusercontent.com/assets/latest.json",
        ):
            with self.assertRaisesRegex(ValueError, "拒绝非官方更新重定向"):
                handler.redirect_request(req, None, 302, "Found", {}, evil)

    def test_release_github_manifest_matches_real_sha256_and_passes_validate(self):
        asset = self.manifest["assets"][0]
        self.assertEqual(self.manifest["tag_name"], "v9.1.0")
        self.assertEqual(self.manifest["version"], "9.1.0")
        self.assertFalse(self.manifest["draft"])
        self.assertFalse(self.manifest["prerelease"])
        self.assertEqual(asset["name"], update._LIGHT)
        self.assertEqual(asset["state"], "uploaded")
        self.assertEqual(asset["size"], len(self.payload))
        self.assertEqual(asset["digest"], f"sha256:{self.sha}")
        self.assertEqual(asset["browser_download_url"], f"{update._DOWNLOAD}/v9.1.0/{update._LIGHT}")

    def test_update_notice_prevents_reentrant_checks_and_calms_background_error_label(self):
        notice = UpdateNotice.__new__(UpdateNotice)
        notice.state = "idle"
        notice.visible = False
        notice.background_check = False
        notice.release = None
        notice.package = None
        notice.error = ""
        notice.progress = 0
        status_texts: list[str] = []
        notice.status = SimpleNamespace(configure=lambda **kw: status_texts.append(kw["text"]))
        notice.title = SimpleNamespace(configure=lambda **kw: None)
        notice.info = SimpleNamespace(configure=lambda **kw: None)
        notice.actions = SimpleNamespace(pack=lambda **kw: None, pack_forget=lambda: None)
        notice.meter = SimpleNamespace(configure=lambda **kw: None, pack=lambda **kw: None, pack_forget=lambda: None)
        notice.primary = SimpleNamespace(set_text=lambda _t: None)
        notice.later = SimpleNamespace(pack=lambda **kw: None, pack_forget=lambda: None)
        notice.position = lambda: None
        run_calls: list[object] = []
        notice.run = lambda op, cb, **kw: run_calls.append(op)

        notice.check(background=True)
        self.assertEqual(notice.state, "checking")
        self.assertEqual(len(run_calls), 1)

        # 检查进行中再次点击不应重复发起网络请求
        notice.check(background=False)
        notice.activate()
        self.assertEqual(len(run_calls), 1)
        self.assertTrue(notice.visible)

        # 后台静默检查失败且弹窗不可见时，左下角保持「检查更新」而非误导性的「重试更新 ›」
        notice.visible = False
        notice.background_check = True
        notice.failed("访问限流")
        self.assertEqual(notice.state, "error")
        self.assertEqual(status_texts[-1], "检查更新")


if __name__ == "__main__":
    unittest.main()
