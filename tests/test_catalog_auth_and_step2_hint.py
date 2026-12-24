# -*- coding: utf-8 -*-
"""聚焦测试：抖店抓目录登录态/未选店/安全验证精准归因、diag 引导、第 2 步提示文案与源表缺列报错。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import openpyxl

from shopmap import catalog, diag, gui, updater


def _cookies(*names: str) -> list[dict]:
    return [{"name": n, "domain": ".jinritemai.com", "value": f"dummy_{i}"} for i, n in enumerate(names)]


class CatalogAuthAndDiagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(diag, "log_dir", return_value=self.tmp))
        self.enterContext(patch.object(diag, "_desktop_folder", return_value=self.tmp))
        self.enterContext(patch.object(diag, "_last_report_folder", None))

    def test_missing_cookie_file_raises_missing_auth_error(self):
        missing = self.tmp / "nonexistent_douyin_shop.json"
        with patch.object(catalog, "SHOP_STATE", missing):
            with self.assertRaises(catalog.DouyinShopAuthError) as ctx:
                asyncio.run(catalog._scrape())
        self.assertEqual(ctx.exception.reason_code, "missing")
        self.assertIn("登录抖店（扫码）", str(ctx.exception))

    def test_validate_storage_cookies_catches_unselected_shop_and_expired_before_browser(self):
        # 仅有账号级 cookie、缺店铺级 cookie（旧版半成品）
        with self.assertRaises(catalog.DouyinShopAuthError) as ctx_unsel:
            catalog._validate_storage_cookies({"cookies": _cookies("sessionid", "sid_guard")})
        self.assertEqual(ctx_unsel.exception.reason_code, "unselected_shop")
        self.assertIn("请选择店铺", str(ctx_unsel.exception))

        # 账号级 cookie 也缺失
        with self.assertRaises(catalog.DouyinShopAuthError) as ctx_exp:
            catalog._validate_storage_cookies({"cookies": _cookies("ttwid", "passport_csrf_token")})
        self.assertEqual(ctx_exp.exception.reason_code, "expired")
        self.assertIn("已过期", str(ctx_exp.exception))

        # 同时具备账号级 + 店铺级 cookie 通过预检
        catalog._validate_storage_cookies({"cookies": _cookies("sessionid", "PHPSESSID")})

    def test_diagnose_no_list_api_covers_all_five_branches_without_leaking_query(self):
        full_cookies = _cookies("sessionid", "PHPSESSID")
        pre_cookies = _cookies("sessionid", "sid_guard")

        # 1) 登录过期跳转 /login/common
        err_login = catalog._diagnose_no_list_api(
            "https://fxg.jinritemai.com/login/common?token=secret123",
            "抖店登录",
            "扫码登录",
            [],
        )
        self.assertIsInstance(err_login, catalog.DouyinShopAuthError)
        self.assertEqual(err_login.reason_code, "expired")
        self.assertIn("已过期", str(err_login))
        self.assertNotIn("secret123", str(err_login))

        # 2) 多店铺未选店「请选择店铺」
        err_select = catalog._diagnose_no_list_api(
            "https://fxg.jinritemai.com/ffa/g/list",
            "抖店",
            "请选择店铺 门店A 门店B",
            pre_cookies,
        )
        self.assertIsInstance(err_select, catalog.DouyinShopAuthError)
        self.assertEqual(err_select.reason_code, "unselected_shop")
        self.assertIn("请选择店铺", str(err_select))

        # 3) 安全验证 / 滑块页
        err_captcha = catalog._diagnose_no_list_api(
            "https://fxg.jinritemai.com/verify/captcha?fp=secret456",
            "安全验证",
            "请完成验证 拖动滑块",
            full_cookies,
        )
        self.assertIsInstance(err_captcha, catalog.DouyinShopAuthError)
        self.assertEqual(err_captcha.reason_code, "captcha")
        self.assertIn("安全验证", str(err_captcha))
        self.assertNotIn("secret456", str(err_captcha))

        # 4) 真正在已登录 /ffa/g/list 后台页仍未捕到接口：仅带非敏感 path、绝不误报页面结构变更
        err_backend = catalog._diagnose_no_list_api(
            "https://fxg.jinritemai.com/ffa/g/list?secret_param=xyz",
            "商品管理",
            "出售中 仓库中",
            full_cookies,
        )
        self.assertNotIsInstance(err_backend, catalog.DouyinShopAuthError)
        self.assertIsInstance(err_backend, RuntimeError)
        self.assertIn("/ffa/g/list", str(err_backend))
        self.assertNotIn("secret_param", str(err_backend))
        self.assertNotIn("页面结构可能变了", str(err_backend))

    def test_diag_describe_and_body_guide_user_to_step1_not_dws_or_page_changed(self):
        for code, msg in (
            ("missing", "还没有抖店登录态，请先去第 ① 步点『登录抖店（扫码）』扫码并选店进入后台"),
            ("unselected_shop", "抖店登录态尚未绑定具体店铺（停在『请选择店铺』），请先去第 ① 步重新点『登录抖店（扫码）』"),
            ("expired", "抖店登录态已过期，请先去第 ① 步重新点『登录抖店（扫码）』登录并进入店铺后台"),
            ("captcha", "抖店弹出安全验证，请先去第 ① 步打开抖店重新登录并手动完成验证后再更新"),
        ):
            with self.subTest(reason_code=code):
                exc = catalog.DouyinShopAuthError(msg, reason_code=code)
                desc = diag.describe(exc)
                body = diag.body(exc, "更新失败")
                self.assertIn("登录抖店（扫码）", desc)
                self.assertIn("① 确认环境", desc)
                self.assertNotIn("dws auth login", desc)
                self.assertNotIn("页面结构可能变了", desc)
                self.assertIn("错误日志：", body)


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
        # 1) 真实 5 列格式
        p5 = self._write_xlsx("tb_5col.xlsx", [
            ("商品ID", "商品链接", "淘宝类目", "1:1主图1", "商家编码"),
            (100001, "https://item.taobao.com/item.htm?id=100001", "连衣裙", "https://img/1.jpg", "kf100001"),
        ])
        out5 = updater.read_taobao_source(p5)
        self.assertEqual(out5["KF100001"]["tb"], "100001")

        # 2) 真实 4 列格式
        p4 = self._write_xlsx("tb_4col.xlsx", [
            ("商品ID", "1:1主图1", "标题", "商家编码"),
            (100002, "https://img/2.jpg", "女童外套", "kf100002"),
        ])
        out4 = updater.read_taobao_source(p4)
        self.assertEqual(out4["KF100002"]["tb"], "100002")

        # 3) 即使 >= 5 列，若表头明显缺少「商品ID」也不得静默错读第 0 列，应精准报错
        p_no_tb = self._write_xlsx("tb_missing_id.xlsx", [
            ("商品链接", "淘宝类目", "1:1主图1", "标题", "商家编码"),
            ("https://item.taobao.com/item.htm?id=1", "连衣裙", "https://img/1.jpg", "标题", "KF100003"),
        ])
        with self.assertRaises(ValueError) as ctx_tb:
            updater.read_taobao_source(p_no_tb)
        self.assertIn("缺少必需表头「商品ID」列", str(ctx_tb.exception))

        # 4) 即使 >= 5 列，若缺少「商家编码」也应精准报错
        p_no_code = self._write_xlsx("tb_missing_code.xlsx", [
            ("商品ID", "商品链接", "淘宝类目", "1:1主图1", "标题"),
            (100004, "https://item.taobao.com/item.htm?id=100004", "连衣裙", "https://img/4.jpg", "纯标题"),
        ])
        with self.assertRaises(ValueError) as ctx_code:
            updater.read_taobao_source(p_no_code)
        self.assertIn("缺少必需表头「商家编码」列", str(ctx_code.exception))


if __name__ == "__main__":
    unittest.main()
