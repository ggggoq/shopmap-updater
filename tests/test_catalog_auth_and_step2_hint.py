# -*- coding: utf-8 -*-
"""聚焦测试：抖店抓目录去前置误杀、响应/翻页 code 校验、脱敏诊断写日志、env_check 校验与第 2 步提示文案。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import openpyxl

from shopmap import catalog, diag, env_check, gui, updater


def _cookies(*names: str) -> list[dict]:
    return [{"name": n, "domain": ".jinritemai.com", "value": f"secret_cookie_val_{i}"} for i, n in enumerate(names)]


class CatalogAuthAndDiagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(diag, "log_dir", return_value=self.tmp))
        self.enterContext(patch.object(diag, "_desktop_folder", return_value=self.tmp))
        self.enterContext(patch.object(diag, "_last_report_folder", None))

    def test_missing_cookie_file_raises_missing_auth_error_with_diagnostic(self):
        missing = self.tmp / "nonexistent_douyin_shop.json"
        with patch.object(catalog, "SHOP_STATE", missing):
            with self.assertRaises(catalog.DouyinShopAuthError) as ctx:
                asyncio.run(catalog._scrape())
        self.assertEqual(ctx.exception.reason_code, "missing")
        self.assertIn("阶段=file_missing", ctx.exception.auth_diagnostic)

    def test_validate_storage_cookies_does_not_reject_missing_phpsessid_or_auth_names(self):
        # 缺失 PHPSESSID/csrf_session_id 甚至仅含非典型 cookie 名称，都不再前置误杀，交由真实浏览器校验
        catalog._validate_storage_cookies({"cookies": _cookies("sessionid", "sid_guard")})
        catalog._validate_storage_cookies({"cookies": _cookies("ttwid", "custom_session")})

        # 仅在结构空/非列表时前置拦截
        for bad in ({}, {"cookies": []}, {"cookies": None}, "bad"):
            with self.assertRaises(catalog.DouyinShopAuthError) as ctx:
                catalog._validate_storage_cookies(bad)
            self.assertEqual(ctx.exception.reason_code, "expired")
            self.assertIn("阶段=storage_empty", ctx.exception.auth_diagnostic)

    def test_diagnose_no_list_api_covers_all_five_branches_without_phpsessid_false_positive(self):
        auth_only = _cookies("sessionid", "sid_guard")

        # 1) 登录过期跳转 /login/common
        err_login = catalog._diagnose_no_list_api(
            "https://fxg.jinritemai.com/login/common?token=secret123",
            "抖店登录",
            "扫码登录",
            [],
            probe={"ok": False, "status": 200, "code": "10008", "st": 10000, "has_list": False},
        )
        self.assertIsInstance(err_login, catalog.DouyinShopAuthError)
        self.assertEqual(err_login.reason_code, "expired")
        self.assertIn("探针code=10008", err_login.auth_diagnostic)
        self.assertNotIn("secret123", str(err_login))
        self.assertNotIn("secret123", err_login.auth_diagnostic)

        # 2) 多店铺未选店「请选择店铺」
        err_select = catalog._diagnose_no_list_api(
            "https://fxg.jinritemai.com/ffa/g/list",
            "抖店",
            "请选择店铺 门店A 门店B",
            auth_only,
        )
        self.assertIsInstance(err_select, catalog.DouyinShopAuthError)
        self.assertEqual(err_select.reason_code, "unselected_shop")
        self.assertIn("归因规则=shop_select_page", err_select.auth_diagnostic)

        # 3) 安全验证 / 滑块页
        err_captcha = catalog._diagnose_no_list_api(
            "https://fxg.jinritemai.com/verify/captcha?fp=secret456",
            "安全验证",
            "请完成验证 拖动滑块",
            auth_only,
        )
        self.assertIsInstance(err_captcha, catalog.DouyinShopAuthError)
        self.assertEqual(err_captcha.reason_code, "captcha")
        self.assertNotIn("secret456", err_captcha.auth_diagnostic)

        # 4) 具备 auth_only 但不含 PHPSESSID/csrf_session_id、且正常落在 /ffa/g/list 后台页：
        #    绝不再误判为 unselected_shop！
        err_backend = catalog._diagnose_no_list_api(
            "https://fxg.jinritemai.com/ffa/g/list?secret_param=xyz",
            "商品管理",
            "出售中 仓库中",
            auth_only,
            probe={"ok": False, "status": 502, "code": None, "st": None, "has_list": False},
        )
        self.assertNotIsInstance(err_backend, catalog.DouyinShopAuthError)
        self.assertIsInstance(err_backend, RuntimeError)
        self.assertIn("/ffa/g/list", str(err_backend))
        self.assertNotIn("secret_param", str(err_backend))
        self.assertNotIn("页面结构可能变了", str(err_backend))
        self.assertIn("归因规则=backend_no_list_api", err_backend.auth_diagnostic)

        # 5) 探针返回 code=10008 时即使 URL 还在 /ffa/g/list 也应精准归因 expired
        err_probe_exp = catalog._diagnose_no_list_api(
            "https://fxg.jinritemai.com/ffa/g/list",
            "商品管理",
            "加载中",
            auth_only,
            probe={"ok": False, "status": 200, "code": "10008", "st": 10000, "has_list": False},
        )
        self.assertIsInstance(err_probe_exp, catalog.DouyinShopAuthError)
        self.assertEqual(err_probe_exp.reason_code, "expired")
        self.assertIn("归因规则=probe_auth_expired", err_probe_exp.auth_diagnostic)

    def test_scrape_ignores_code_10008_response_and_aborts_on_pagination_expiry_without_writing_empty_csv(self):
        ck_file = self.tmp / "douyin_shop.json"
        ck_file.write_text(json.dumps({"cookies": _cookies("sessionid")}), encoding="utf-8")
        csv_file = self.tmp / "shop_catalog_api.csv"
        jsonl_file = self.tmp / "shop_catalog_api.jsonl"
        csv_file.write_text("product_id,outer_id\nOLD_KEEP,KF000001\n", encoding="utf-8-sig")

        handlers = {}

        class FakeResp:
            def __init__(self, url: str, status: int, body: dict):
                self.url = url
                self.status = status
                self._body = body

            async def json(self):
                return self._body

        class FakePage:
            url = "https://fxg.jinritemai.com/ffa/g/list"

            def on(self, ev, fn):
                handlers[ev] = fn

            async def goto(self, _u, **_kw):
                # 先收到一条失效态 10008 响应（必须被拒收），再收到一条有效 code=0 响应
                await handlers["response"](
                    FakeResp(
                        "https://fxg.jinritemai.com/product/tproduct/list?page=0&pageSize=20&bad=1",
                        200,
                        {"code": "10008", "st": 10000, "msg": "登录信息已失效"},
                    )
                )
                await handlers["response"](
                    FakeResp(
                        "https://fxg.jinritemai.com/product/tproduct/list?page=0&pageSize=20&good=1",
                        200,
                        {"code": 0, "st": 0, "data": [], "total": 40},
                    )
                )

            async def title(self):
                return "商品管理"

            async def evaluate(self, _expr, *args):
                # 第 0 页正常返回，第 1 页中途登录失效返回 code=10008
                url_arg = args[0] if args else ""
                if isinstance(url_arg, str) and "page=0" in url_arg:
                    self.assert_good_url = "good=1" in url_arg
                    return {"code": 0, "st": 0, "total": 40, "data": [{"product_id": "1", "name": "KF123456"}]}
                if isinstance(url_arg, str) and "page=1" in url_arg:
                    return {"code": "10008", "st": 10000, "msg": "登录信息已失效"}
                return ""

        page = FakePage()
        ctx = SimpleNamespace(new_page=AsyncMock(return_value=page), cookies=AsyncMock(return_value=_cookies("sessionid")), close=AsyncMock())
        browser = SimpleNamespace(new_context=AsyncMock(return_value=ctx), close=AsyncMock())
        manager = AsyncMock()
        manager.__aenter__.return_value = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)))

        with patch("patchright.async_api.async_playwright", return_value=manager), \
             patch.object(catalog, "SHOP_STATE", ck_file), \
             patch.object(catalog, "CATALOG_CSV", csv_file), \
             patch.object(catalog, "CATALOG_JSONL", jsonl_file), \
             patch.object(catalog, "chromium_path", return_value="fake-chrome"), \
             patch.object(catalog.asyncio, "sleep", new=AsyncMock()):
            with self.assertRaises(catalog.DouyinShopAuthError) as raised:
                catalog.scrape_catalog()

        self.assertTrue(getattr(page, "assert_good_url", False))
        self.assertEqual(raised.exception.reason_code, "expired")
        self.assertIn("阶段=pagination", raised.exception.auth_diagnostic)
        self.assertIn("探针code=10008", raised.exception.auth_diagnostic)
        # 绝不能被覆盖成空 CSV，原内容完整保留
        self.assertIn("OLD_KEEP", csv_file.read_text(encoding="utf-8-sig"))

    def test_diag_report_hint_writes_sanitized_auth_diagnostic_without_leaking_cookie_values(self):
        exc = catalog.DouyinShopAuthError(
            "抖店登录态尚未绑定具体店铺（停在『请选择店铺』），请先去第 ① 步重新点『登录抖店（扫码）』",
            reason_code="unselected_shop",
            diagnostic={
                "stage": "list_api_probe",
                "cookie_mtime": "2026-12-24T13:05:00+08:00",
                "cookie_count": 46,
                "has_auth_cookie": True,
                "final_host": "fxg.jinritemai.com",
                "final_path": "/ffa/g/list",
                "probe_status": 200,
                "probe_code": "10008",
                "probe_st": 10000,
                "matched_rule": "shop_select_page",
            },
        )
        desc = diag.describe(exc)
        self.assertIn("登录抖店（扫码）", desc)
        self.assertNotIn("dws auth login", desc)
        self.assertNotIn("页面结构可能变了", desc)

        hint = diag.report_hint("更新失败", exc)
        report_path = Path(hint.split("错误日志：", 1)[1])
        report_text = report_path.read_text(encoding="utf-8-sig")
        for expected in (
            "抖店诊断：",
            "阶段=list_api_probe",
            "登录文件时间=2026-12-24T13:05:00+08:00",
            "cookie数=46",
            "含账号cookie=true",
            "落点路径=/ffa/g/list",
            "探针code=10008",
            "归因规则=shop_select_page",
        ):
            self.assertIn(expected, report_text)
        self.assertNotIn("secret_cookie_val", report_text)

    def test_env_check_flags_missing_corrupt_empty_or_unauthenticated_douyin_shop_cookie(self):
        # 1) 缺失
        ok, detail = env_check._check_douyin_shop_cookie(self.tmp / "missing.json")
        self.assertFalse(ok)
        self.assertIn("登录抖店（扫码）", detail)
        self.assertIn("外部浏览器登录不生效", detail)

        # 2) JSON 损坏
        bad_json = self.tmp / "bad.json"
        bad_json.write_text("{not-json", encoding="utf-8")
        ok2, detail2 = env_check._check_douyin_shop_cookie(bad_json)
        self.assertFalse(ok2)
        self.assertIn("损坏", detail2)

        # 3) 空 cookies
        empty_ck = self.tmp / "empty.json"
        empty_ck.write_text('{"cookies": []}', encoding="utf-8")
        ok3, _ = env_check._check_douyin_shop_cookie(empty_ck)
        self.assertFalse(ok3)

        # 4) 无 AUTH_COOKIE_RE
        no_auth = self.tmp / "no_auth.json"
        no_auth.write_text(json.dumps({"cookies": _cookies("ttwid", "PHPSESSID")}), encoding="utf-8")
        ok4, detail4 = env_check._check_douyin_shop_cookie(no_auth)
        self.assertFalse(ok4)
        self.assertIn("无效", detail4)

        # 5) 含有效 AUTH_COOKIE_RE（即便没有 PHPSESSID 也通过第 1 步轻量检查）
        good_ck = self.tmp / "good.json"
        good_ck.write_text(json.dumps({"cookies": _cookies("sessionid")}), encoding="utf-8")
        ok5, detail5 = env_check._check_douyin_shop_cookie(good_ck)
        self.assertTrue(ok5)
        self.assertIn("天前", detail5)


class Step2HintAndTaobaoHeaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))

    def _write_xlsx(self, name: str, rows: list[tuple]) -> Path:
        p = self.tmp / name
        wb = openpyxl.Workbook()
        ws = wb.active
        for row in rows:
            ws.append(list(row))
        wb.save(p)
        wb.close()
        return p

    def test_step2_taobao_source_hint_lists_both_required_headers(self):
        hint = gui.TAOBAO_SOURCE_HINT
        self.assertIn("商品ID", hint)
        self.assertIn("商家编码", hint)
        self.assertIn("表头", hint)
        gui_src = (Path(__file__).resolve().parents[1] / "shopmap" / "gui.py").read_text(encoding="utf-8")
        self.assertIn("text=TAOBAO_SOURCE_HINT", gui_src)

    def test_read_taobao_source_5col_4col_and_precise_missing_header_errors(self):
        p5 = self._write_xlsx("tb_5col.xlsx", [
            ("商品ID", "商品链接", "淘宝类目", "1:1主图1", "商家编码"),
            (100001, "https://item.taobao.com/item.htm?id=100001", "连衣裙", "https://img/1.jpg", "kf100001"),
        ])
        self.assertEqual(updater.read_taobao_source(p5)["KF100001"]["tb"], "100001")

        p4 = self._write_xlsx("tb_4col.xlsx", [
            ("商品ID", "1:1主图1", "标题", "商家编码"),
            (100002, "https://img/2.jpg", "女童外套", "kf100002"),
        ])
        self.assertEqual(updater.read_taobao_source(p4)["KF100002"]["tb"], "100002")

        p_no_tb = self._write_xlsx("tb_missing_id.xlsx", [
            ("商品链接", "淘宝类目", "1:1主图1", "标题", "商家编码"),
            ("https://item.taobao.com/item.htm?id=1", "连衣裙", "https://img/1.jpg", "标题", "KF100003"),
        ])
        with self.assertRaises(ValueError) as ctx_tb:
            updater.read_taobao_source(p_no_tb)
        self.assertIn("缺少必需表头「商品ID」列", str(ctx_tb.exception))

        p_no_code = self._write_xlsx("tb_missing_code.xlsx", [
            ("商品ID", "商品链接", "淘宝类目", "1:1主图1", "标题"),
            (100004, "https://item.taobao.com/item.htm?id=100004", "连衣裙", "https://img/4.jpg", "纯标题"),
        ])
        with self.assertRaises(ValueError) as ctx_code:
            updater.read_taobao_source(p_no_code)
        self.assertIn("缺少必需表头「商家编码」列", str(ctx_code.exception))


if __name__ == "__main__":
    unittest.main()
