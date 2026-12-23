# -*- coding: utf-8 -*-
"""聚焦测试：抖店多店铺选店完成判据、buyin 兼容性与 login() 异步轮询状态机。"""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from shopmap import shop_login


# 从真实选店前样本提取的纯 (name, domain) 列表（仅使用假值，绝不含任何真实凭据）
_PRE_SELECT_COOKIE_SPECS = [
    ("HMACCOUNT", ".fxg.jinritemai.com"),
    ("HMACCOUNT_BFESS", ".hm.baidu.com"),
    ("Hm_lpvt_b6520b076191ab4b36812da4c90f7a5e", ".fxg.jinritemai.com"),
    ("Hm_lvt_b6520b076191ab4b36812da4c90f7a5e", ".fxg.jinritemai.com"),
    ("bd_sso_hi3jfd", ".bytednsdoc.com"),
    ("d_ticket_doudian", ".doudian-sso.jinritemai.com"),
    ("fg_uid", "api.feelgood.cn"),
    ("gfkadpd", "fxg.jinritemai.com"),
    ("has_biz_token", ".jinritemai.com"),
    ("is_staff_user", ".jinritemai.com"),
    ("n_mh_doudian", ".doudian-sso.jinritemai.com"),
    ("odin_tt", ".jinritemai.com"),
    ("passport_auth_status", ".jinritemai.com"),
    ("passport_auth_status_doudian", ".doudian-sso.jinritemai.com"),
    ("passport_auth_status_ss", ".jinritemai.com"),
    ("passport_auth_status_ss_doudian", ".doudian-sso.jinritemai.com"),
    ("passport_csrf_token", ".jinritemai.com"),
    ("passport_csrf_token_default", ".jinritemai.com"),
    ("passport_mfa_token", ".jinritemai.com"),
    ("s_v_web_id", "fxg.jinritemai.com"),
    ("session_tlb_tag", ".jinritemai.com"),
    ("sessionid", ".jinritemai.com"),
    ("sessionid_ss", ".jinritemai.com"),
    ("sid_guard", ".jinritemai.com"),
    ("sid_tt", ".jinritemai.com"),
    ("sid_ucp_sso_v1_doudian", ".doudian-sso.jinritemai.com"),
    ("sid_ucp_v1", ".jinritemai.com"),
    ("source", "fxg.jinritemai.com"),
    ("ssid_ucp_sso_v1_doudian", ".doudian-sso.jinritemai.com"),
    ("ssid_ucp_v1", ".jinritemai.com"),
    ("sso_auth_status_doudian", ".doudian-sso.jinritemai.com"),
    ("sso_auth_status_ss_doudian", ".doudian-sso.jinritemai.com"),
    ("sso_uid_tt_doudian", ".doudian-sso.jinritemai.com"),
    ("sso_uid_tt_ss_doudian", ".doudian-sso.jinritemai.com"),
    ("toutiao_sso_user_doudian", ".doudian-sso.jinritemai.com"),
    ("toutiao_sso_user_ss_doudian", ".doudian-sso.jinritemai.com"),
    ("tt_scid", "fxg.jinritemai.com"),
    ("tt_scid", "mssdk.bytedance.com"),
    ("ttcid", "fxg.jinritemai.com"),
    ("ttcid", "mssdk.bytedance.com"),
    ("ttwid", ".bytedance.com"),
    ("ttwid", ".jinritemai.com"),
    ("uid_tt", ".jinritemai.com"),
    ("uid_tt_ss", ".jinritemai.com"),
    ("x-web-secsdk-uid", "fxg.jinritemai.com"),
    ("zsgw_business_data", "fxg.jinritemai.com"),
]

_SHOP_COOKIE_SPECS = [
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
        self.pre_select_cookies = _fake_cookies(_PRE_SELECT_COOKIE_SPECS)
        self.full_shop_cookies = self.pre_select_cookies + _fake_cookies(_SHOP_COOKIE_SPECS)

    def test_pre_select_account_cookies_only_must_be_false(self):
        # 43 个选店前账号级 cookie（不含店铺级会话 cookie）无论停在 / 还是 /ffa/g/list 都必须判 False
        self.assertEqual(len({c["name"] for c in self.pre_select_cookies}), 43)
        for url in (
            "https://fxg.jinritemai.com/",
            "https://fxg.jinritemai.com/ffa/g/list",
            "https://fxg.jinritemai.com/ffa/mshop/homepage/index",
        ):
            self.assertFalse(shop_login.is_logged_in(url, self.fxg_hosts, self.pre_select_cookies), url)
            self.assertTrue(shop_login._is_waiting_shop_select(url, self.fxg_hosts, self.pre_select_cookies), url)

    def test_shop_cookies_on_login_root_or_shop_select_page_must_be_false(self):
        for url in (
            "https://fxg.jinritemai.com/login/common",
            "https://fxg.jinritemai.com/",
            "https://fxg.jinritemai.com/ffa/mshop/choose",
            "https://fxg.jinritemai.com/ffa/select-shop",
        ):
            self.assertFalse(shop_login.is_logged_in(url, self.fxg_hosts, self.full_shop_cookies), url)

        for text in ("抖店\n请选择店铺\n门店A\n门店B", "选择登录店铺"):
            self.assertFalse(
                shop_login.is_logged_in(
                    "https://fxg.jinritemai.com/ffa/g/list",
                    self.fxg_hosts,
                    self.full_shop_cookies,
                    page_text=text,
                )
            )

    def test_shop_cookies_on_ffa_backend_returns_true_and_keeps_3arg_compat(self):
        # 3 参数向下兼容调用
        self.assertTrue(
            shop_login.is_logged_in(
                "https://fxg.jinritemai.com/ffa/g/list",
                self.fxg_hosts,
                self.full_shop_cookies,
            )
        )
        # 显式传入正常后台文本
        self.assertTrue(
            shop_login.is_logged_in(
                "https://fxg.jinritemai.com/ffa/mshop/homepage/index",
                self.fxg_hosts,
                self.full_shop_cookies,
                page_text="抖店商家后台\n商品管理 订单管理",
            )
        )
        # 任一店铺级会话 cookie 存在且具备账号级 cookie 即可通过
        for spec in _SHOP_COOKIE_SPECS:
            cookies = self.pre_select_cookies + _fake_cookies([spec])
            self.assertTrue(
                shop_login.is_logged_in(
                    "https://fxg.jinritemai.com/ffa/g/list",
                    self.fxg_hosts,
                    cookies,
                ),
                spec,
            )

    def test_buyin_login_predicate_unchanged(self):
        buyin_cookies = [{"name": "sessionid", "domain": ".jinritemai.com", "value": "dummy_buyin"}]
        self.assertFalse(
            shop_login.is_logged_in(
                "https://buyin.jinritemai.com/index/login", self.buyin_hosts, buyin_cookies
            )
        )
        self.assertFalse(
            shop_login.is_logged_in(
                "https://buyin.jinritemai.com/dashboard/live/list", self.buyin_hosts, []
            )
        )
        self.assertTrue(
            shop_login.is_logged_in(
                "https://buyin.jinritemai.com/dashboard/live/list", self.buyin_hosts, buyin_cookies
            )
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

    async def evaluate(self, _expr: str) -> str:
        if self._cur.get("raise_text"):
            raise RuntimeError("Execution context was destroyed, most likely because of a navigation")
        return self._cur.get("body", "")


class ShopLoginAsyncFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.pre_cookies = _fake_cookies(_PRE_SELECT_COOKIE_SPECS)
        self.full_cookies = self.pre_cookies + _fake_cookies(_SHOP_COOKIE_SPECS)

    def _run_login_with_states(self, states: list[dict]) -> tuple[dict, list[str], list[str], _FakePage]:
        page = _FakePage(states)
        saved_paths: list[str] = []
        logs: list[str] = []

        async def fake_cookies():
            return page._cur["cookies"]

        async def fake_storage_state(path: str):
            saved_paths.append(path)
            Path(path).write_text("{}", encoding="utf-8")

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
        return result, saved_paths, logs, page

    def test_multi_shop_waits_through_shop_select_and_navigation_then_saves_once(self):
        states = [
            # 0) 扫码前登录页
            {"url": "https://fxg.jinritemai.com/login/common", "cookies": [], "title": "抖店登录", "body": "扫码登录"},
            # 1) 扫码刚完成：仅账号级 cookie，停在根路径选店页
            {"url": "https://fxg.jinritemai.com/", "cookies": self.pre_cookies, "title": "请选择店铺", "body": "请选择店铺 店铺A 店铺B"},
            # 2) 仍在选店页（第二轮等待：不应重复刷屏日志）
            {"url": "https://fxg.jinritemai.com/ffa/g/list", "cookies": self.pre_cookies, "title": "请选择店铺", "body": "请选择店铺"},
            # 3) 刚点选店铺，页面跳转过渡态 evaluate 抛错（必须保守继续等，不能提前保存）
            {"url": "https://fxg.jinritemai.com/ffa/g/list", "cookies": self.full_cookies, "raise_text": True},
            # 4) 即使带店铺级 cookie，若文案仍是「请选择店铺」也绝不提前保存
            {"url": "https://fxg.jinritemai.com/ffa/g/list", "cookies": self.full_cookies, "title": "抖店", "body": "请选择店铺"},
            # 5) 真正进入目标店铺商品页
            {"url": "https://fxg.jinritemai.com/ffa/g/list", "cookies": self.full_cookies, "title": "商品管理", "body": "出售中 已下架"},
        ]

        res, saved_paths, logs, page = self._run_login_with_states(states)
        self.assertEqual(page.goto_urls, ["https://fxg.jinritemai.com/ffa/g/list"])
        self.assertEqual(res["saved"], ["douyin_shop"])
        self.assertFalse(res["timeout"])
        self.assertEqual(res["waited_sec"], 25)  # 经过 5 次 sleep，在第 6 态（idx=5）才保存
        self.assertEqual(len(saved_paths), 1)
        self.assertTrue(Path(saved_paths[0]).is_file())

        # 打开窗口时有清晰的多店铺引导，等待选店提示仅打印 1 次不刷屏
        self.assertTrue(any("多个店铺" in m and "点选目标店铺" in m for m in logs))
        wait_hints = [m for m in logs if "正在等待你点选目标店铺" in m]
        self.assertEqual(len(wait_hints), 1)

    def test_single_shop_account_saves_immediately_once_in_backend(self):
        states = [
            {"url": "https://fxg.jinritemai.com/login/common", "cookies": [], "title": "抖店登录", "body": "扫码登录"},
            {"url": "https://fxg.jinritemai.com/ffa/g/list", "cookies": self.full_cookies, "title": "商品管理", "body": "全部商品"},
        ]
        res, saved_paths, logs, _page = self._run_login_with_states(states)
        self.assertEqual(res["saved"], ["douyin_shop"])
        self.assertFalse(res["timeout"])
        self.assertEqual(res["waited_sec"], 5)
        self.assertEqual(len(saved_paths), 1)
        self.assertEqual([m for m in logs if "正在等待你点选目标店铺" in m], [])


if __name__ == "__main__":
    unittest.main()
