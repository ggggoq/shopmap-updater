# -*- coding: utf-8 -*-
"""聚焦测试：抖店登录与选店完成四重判据（含 SPA 白屏防护、服务端只读探针与原子存盘）及 buyin 兼容。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from shopmap import shop_login


# 纯 (name, domain) 假值列表，绝不含任何真实凭据
_PRE_SELECT_COOKIE_SPECS = [
    ("sessionid", ".jinritemai.com"),
    ("sessionid_ss", ".jinritemai.com"),
    ("sid_guard", ".jinritemai.com"),
    ("passport_auth_status", ".jinritemai.com"),
    ("ttwid", ".jinritemai.com"),
]

# 2026-12-24 真机实验证实：未登录访问 /ffa/g/list 跳 /login/common 时服务端就已下发以下 3 个 cookie
_UNAUTH_SHOP_COOKIE_SPECS = [
    ("PHPSESSID", ".jinritemai.com"),
    ("PHPSESSID_SS", ".jinritemai.com"),
    ("csrf_session_id", "fxg.jinritemai.com"),
]


def _fake_cookies(specs: list[tuple[str, str]]) -> list[dict]:
    return [{"name": n, "domain": d, "value": f"dummy_{i}"} for i, (n, d) in enumerate(specs)]


class ShopLoginPredicateTests(unittest.TestCase):
    def setUp(self):
        self.fxg_hosts = {"fxg.jinritemai.com"}
        self.buyin_hosts = {"buyin.jinritemai.com", "buyin.jinritemai.com.cn"}
        self.auth_only_cookies = _fake_cookies(_PRE_SELECT_COOKIE_SPECS)
        self.auth_plus_unauth_php = self.auth_only_cookies + _fake_cookies(_UNAUTH_SHOP_COOKIE_SPECS)

    def test_spa_blank_screen_and_shop_select_text_always_rejected(self):
        # 哪怕已带 PHPSESSID/csrf_session_id，SPA 白屏 "\n" 或 "   " 都必须判 False
        for blank in ("", "\n", "   \n  "):
            self.assertFalse(
                shop_login.is_logged_in(
                    "https://fxg.jinritemai.com/ffa/g/list",
                    self.fxg_hosts,
                    self.auth_plus_unauth_php,
                    page_text=blank,
                ),
                repr(blank),
            )
        for text in ("抖店\n请选择店铺\n门店A\n门店B", "选择登录店铺"):
            self.assertFalse(
                shop_login.is_logged_in(
                    "https://fxg.jinritemai.com/ffa/g/list",
                    self.fxg_hosts,
                    self.auth_plus_unauth_php,
                    page_text=text,
                )
            )

    def test_login_root_and_shop_select_routes_rejected(self):
        for url in (
            "https://fxg.jinritemai.com/login/common",
            "https://fxg.jinritemai.com/",
            "https://fxg.jinritemai.com/ffa/mshop/choose",
            "https://fxg.jinritemai.com/ffa/select-shop",
        ):
            self.assertFalse(
                shop_login.is_logged_in(url, self.fxg_hosts, self.auth_plus_unauth_php, page_text="商品管理"),
                url,
            )

    def test_auth_cookies_without_phpsessid_allowed_for_url_stage_and_3arg_compat(self):
        # 缺失 PHPSESSID/csrf_session_id 不再在 URL/cookie 层被误杀（最终由服务端只读探针权威裁决）
        self.assertTrue(
            shop_login.is_logged_in(
                "https://fxg.jinritemai.com/ffa/g/list",
                self.fxg_hosts,
                self.auth_only_cookies,
            )
        )
        self.assertTrue(
            shop_login.is_logged_in(
                "https://fxg.jinritemai.com/ffa/mshop/homepage/index",
                self.fxg_hosts,
                self.auth_only_cookies,
                page_text="首页\n商品管理",
            )
        )

    def test_buyin_login_predicate_unchanged(self):
        buyin_cookies = [{"name": "sessionid", "domain": ".jinritemai.com", "value": "dummy_buyin"}]
        self.assertFalse(
            shop_login.is_logged_in("https://buyin.jinritemai.com/index/login", self.buyin_hosts, buyin_cookies)
        )
        self.assertFalse(
            shop_login.is_logged_in("https://buyin.jinritemai.com/dashboard/live/list", self.buyin_hosts, [])
        )
        self.assertTrue(
            shop_login.is_logged_in("https://buyin.jinritemai.com/dashboard/live/list", self.buyin_hosts, buyin_cookies)
        )


class _FakePage:
    def __init__(self, states: list[dict]) -> None:
        self._states = states
        self._idx = 0
        self.goto_urls: list[str] = []
        self.closed = False

    def advance(self) -> None:
        if self._idx < len(self._states) - 1:
            self._idx += 1

    @property
    def _cur(self) -> dict:
        return self._states[self._idx]

    @property
    def url(self) -> str:
        return self._cur["url"]

    def is_closed(self) -> bool:
        return self.closed

    async def goto(self, url: str, **_kw) -> None:
        self.goto_urls.append(url)

    async def bring_to_front(self) -> None:
        pass

    async def title(self) -> str:
        if self._cur.get("raise_text"):
            raise RuntimeError("Execution context was destroyed, most likely because of a navigation")
        return self._cur.get("title", "")

    async def evaluate(self, expr: str, *args):
        if "/product/tproduct/list" in expr:
            if self._cur.get("raise_probe"):
                raise RuntimeError("navigation during probe")
            return self._cur.get(
                "probe",
                {"ok": False, "status": 200, "code": "10008", "st": 10000, "has_list": False, "error": ""},
            )
        if self._cur.get("raise_text"):
            raise RuntimeError("Execution context was destroyed, most likely because of a navigation")
        return self._cur.get("body", "")


class ShopLoginAsyncFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.auth_only = _fake_cookies(_PRE_SELECT_COOKIE_SPECS)
        self.auth_with_unauth_php = self.auth_only + _fake_cookies(_UNAUTH_SHOP_COOKIE_SPECS)

    def _run_login_with_states(self, states: list[dict]) -> tuple[dict, list[str], list[str], _FakePage]:
        page = _FakePage(states)
        written_paths: list[str] = []
        logs: list[str] = []

        async def fake_cookies():
            return page._cur["cookies"]

        async def fake_storage_state(path: str):
            written_paths.append(path)
            Path(path).write_text(json.dumps({"cookies": page._cur["cookies"]}), encoding="utf-8")

        ctx = SimpleNamespace(
            pages=[page],
            new_page=AsyncMock(return_value=page),
            cookies=AsyncMock(side_effect=fake_cookies),
            storage_state=AsyncMock(side_effect=fake_storage_state),
            close=AsyncMock(),
        )
        browser = SimpleNamespace(
            new_context=AsyncMock(return_value=ctx),
            is_connected=lambda: True,
            close=AsyncMock(),
        )
        manager = AsyncMock()
        manager.__aenter__.return_value = SimpleNamespace(
            chromium=SimpleNamespace(launch=AsyncMock(return_value=browser))
        )

        async def fake_sleep(_sec: float):
            page.advance()

        with patch("patchright.async_api.async_playwright", return_value=manager), \
             patch.object(shop_login, "chromium_path", return_value="fake-chrome"), \
             patch.object(shop_login, "work_dir", return_value=self.tmp), \
             patch.object(shop_login.asyncio, "sleep", side_effect=fake_sleep):
            result = asyncio.run(shop_login.login(keep_minutes=5, log=logs.append, shop_only=True))

        ctx.close.assert_awaited_once()
        browser.close.assert_awaited_once()
        return result, written_paths, logs, page

    def test_unauth_phpsessid_spa_blank_shop_select_and_probe_10008_all_wait_then_atomic_save(self):
        states = [
            # 0) 未登录页（此时服务端已提前下发 PHPSESSID/csrf_session_id）
            {
                "url": "https://fxg.jinritemai.com/login/common",
                "cookies": _fake_cookies(_UNAUTH_SHOP_COOKIE_SPECS),
                "title": "抖店登录",
                "body": "扫码登录",
            },
            # 1) 刚扫码跳回 /ffa/g/list 的 SPA 白屏（title="" & body="" -> "\n"）：绝不能提前保存！
            {
                "url": "https://fxg.jinritemai.com/ffa/g/list",
                "cookies": self.auth_with_unauth_php,
                "title": "",
                "body": "",
                "probe": {"ok": False, "status": 200, "code": "10008", "st": 10000, "has_list": False, "error": ""},
            },
            # 2) SPA 渲染出「请选择店铺」
            {
                "url": "https://fxg.jinritemai.com/ffa/g/list",
                "cookies": self.auth_with_unauth_php,
                "title": "抖店",
                "body": "请选择店铺 店铺A 店铺B",
                "probe": {"ok": False, "status": 200, "code": "10008", "st": 10000, "has_list": False, "error": ""},
            },
            # 3) 页面文本未含「请选择店铺」但服务端只读探针仍返回 code=10008（尚未绑店）：继续等！
            {
                "url": "https://fxg.jinritemai.com/ffa/g/list",
                "cookies": self.auth_with_unauth_php,
                "title": "抖店商家后台",
                "body": "正在切换店铺…",
                "probe": {"ok": False, "status": 200, "code": "10008", "st": 10000, "has_list": False, "error": ""},
            },
            # 4) 真正选店进入后台（即使没有 PHPSESSID/csrf_session_id 且店铺 0 商品 data=[]）：探针 code=0 放行并原子保存！
            {
                "url": "https://fxg.jinritemai.com/ffa/mshop/homepage/index",
                "cookies": self.auth_only,
                "title": "首页",
                "body": "商品管理 订单管理",
                "probe": {"ok": True, "status": 200, "code": 0, "st": 0, "has_list": True, "error": ""},
            },
        ]

        res, written_paths, logs, page = self._run_login_with_states(states)
        self.assertEqual(page.goto_urls, ["https://fxg.jinritemai.com/ffa/g/list"])
        self.assertEqual(res["saved"], ["douyin_shop"])
        self.assertFalse(res["timeout"])
        self.assertEqual(res["waited_sec"], 4 * shop_login.POLL_INTERVAL_SEC)
        # 验证原子写：storage_state 先写 .tmp，最终落盘目标文件存在且无残留 .tmp
        self.assertEqual(len(written_paths), 1)
        self.assertTrue(written_paths[0].endswith(".tmp"))
        final_file = self.tmp / "shop_cookies" / "douyin_shop.json"
        self.assertTrue(final_file.is_file())
        self.assertEqual(list((self.tmp / "shop_cookies").glob("*.tmp")), [])
        self.assertTrue(any("已确认绑定具体店铺" in m for m in logs))
        wait_hints = [m for m in logs if "正在等待你点选目标店铺" in m]
        self.assertEqual(len(wait_hints), 1)

    def test_atomic_save_cleans_tmp_on_error_and_preserves_existing_file(self):
        target = self.tmp / "shop_cookies" / "douyin_shop.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('{"old": true}', encoding="utf-8")

        async def broken_save(path: str):
            Path(path).write_text("{broken", encoding="utf-8")
            raise RuntimeError("disk interrupted")

        ctx = SimpleNamespace(storage_state=AsyncMock(side_effect=broken_save))
        with self.assertRaises(RuntimeError):
            asyncio.run(shop_login._save_storage_state_atomic(ctx, target))
        self.assertEqual(target.read_text(encoding="utf-8"), '{"old": true}')
        self.assertEqual(list(target.parent.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
