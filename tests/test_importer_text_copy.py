# -*- coding: utf-8 -*-
"""聚焦静默测试：第 3 步「导入素材」全屏文字可划选、单击复制与右键菜单复制。

红线：全程 root.withdraw()，不弹任何可见窗口、原生菜单或文件框，不写真实桌面。
"""
from __future__ import annotations

import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from shopmap import importer_gui as ig
from shopmap import map_client as pmc
from shopmap import material_importer as mi


def _evt(x: int = 0, y: int = 0, x_root: int = 100, y_root: int = 100):
    return SimpleNamespace(x=x, y=y, x_root=x_root, y_root=y_root)


def _menu_entries(menu: tk.Menu) -> list[tuple[int, str, str]]:
    """返回菜单所有命令项 [(index, label, state), ...]，全程不弹窗。"""
    end = menu.index("end")
    if end is None:
        return []
    out: list[tuple[int, str, str]] = []
    for i in range(end + 1):
        if menu.type(i) == "command":
            out.append((i, menu.entrycget(i, "label"), str(menu.entrycget(i, "state"))))
    return out


def _invoke_by_prefix(menu: tk.Menu, prefix: str) -> str:
    for idx, label, state in _menu_entries(menu):
        if label.startswith(prefix):
            if state == "disabled":
                raise AssertionError(f"菜单项被禁用：{label}")
            menu.invoke(idx)
            return label
    labels = [lbl for _, lbl, _ in _menu_entries(menu)]
    raise AssertionError(f"未找到前缀为 {prefix!r} 的菜单项，实际项：{labels}")


class ImportStepTextCopyTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        # 硬红线：第一时间隐藏主窗口，绝不弹窗抢焦点
        self.root.withdraw()
        self.root.geometry("980x640")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="E:/Temp/opencode")))
        self.enterContext(patch.object(ig, "STATE", self.tmp / "importer_state.json"))
        self.toasts: list[str] = []
        self.stage = tk.Frame(self.root, width=980, height=640)
        self.stage.pack(fill="both", expand=True)
        self.app = SimpleNamespace(
            stage=self.stage,
            toast=self.toasts.append,
            status=MagicMock(),
            status_done=MagicMock(),
            after=lambda ms, fn: None,  # 避免测试中持续 _poll 调度
            after_step=MagicMock(),
            workers=SimpleNamespace(start=MagicMock(), stop=SimpleNamespace(is_set=lambda: False)),
        )
        self.step = ig.ImportStep(self.app)
        self.step.card.place(x=0, y=0, relwidth=1, relheight=1)
        self.root.update_idletasks()

    def tearDown(self):
        try:
            self.root.update_idletasks()
            self.root.destroy()
        except tk.TclError:
            pass

    def _clip(self) -> str:
        try:
            return self.root.clipboard_get()
        except tk.TclError:
            return ""

    def _populate_sample_rows(self) -> list[ig._ScanRow]:
        long_name = "KF96409260_女童春秋新款学院风百褶裙超长实拍混剪展示视频_终版_01.mp4"
        items = [
            mi.VideoItem(
                self.tmp / long_name, long_name,
                kuanhao="KF96409260", size=int(1.5 * 1048576),
                hit=False, goods={},
                note=f"{pmc.FIX_HINT}款号 KF96409260 不在商品对应表里（表里现有 400 个款号）",
            ),
            mi.VideoItem(
                self.tmp / "KF96409260 (2).mp4", "KF96409260 (2).mp4",
                kuanhao="KF96409260", size=int(1.2 * 1048576),
                hit=False, goods={},
                note=f"{pmc.FIX_HINT}款号 KF96409260 不在商品对应表里",
            ),
            mi.VideoItem(
                self.tmp / "YF96400888 (1).mp4", "YF96400888 (1).mp4",
                kuanhao="YF96400888", size=int(2.0 * 1048576),
                hit=True, goods={"光合商品ID": "696226574119", "抖音商品ID": "371190028812"},
                note="",
            ),
            mi.VideoItem(
                self.tmp / "NF95307777.mp4", "NF95307777.mp4",
                kuanhao="NF95307777", size=int(1.8 * 1048576),
                hit=False, goods={},
                note=f"{pmc.FIX_HINT}款号 NF95307777 不在商品对应表里",
            ),
            mi.VideoItem(
                self.tmp / "无款号视频.mp4", "无款号视频.mp4",
                kuanhao="", size=int(0.8 * 1048576),
                hit=False, goods={},
                note=f"{pmc.FIX_HINT}文件名开头没有款号",
            ),
            mi.VideoItem(
                self.tmp / "ZF96001122.mp4", "ZF96001122.mp4",
                kuanhao="ZF96001122", size=int(2.4 * 1048576),
                hit=True, goods={"光合商品ID": "696226574999", "抖音商品ID": ""},
                note=f"{pmc.FIX_HINT}款号 ZF96001122 在表里缺 抖音商品ID，该平台暂时发不了",
            ),
        ]
        self.step.scan_folder = str(self.tmp)
        self.step.items = items
        self.step.checked = {}
        self.step.tree.clear()
        for idx, it in enumerate(items):
            iid = f"v{idx}"
            it._iid = iid  # type: ignore[attr-defined]
            self.step.checked[iid] = bool(it.hit)
            self.step.tree.add(iid, ("[x]" if it.hit else "[ ]", it.name, it.kuanhao or "-", "", "", ""))
        self.step._render_rows()
        rows: list[ig._ScanRow] = []
        for idx in range(len(items)):
            row = self.step._row_widgets[f"v{idx}"]
            row.configure(width=920, height=ig.ImportStep.ROW_H)
            with patch.object(row, "winfo_width", return_value=920), \
                 patch.object(row, "winfo_height", return_value=ig.ImportStep.ROW_H):
                row.redraw()
            rows.append(row)
        self.root.update_idletasks()
        return rows

    def _center_of_field(self, row: ig._ScanRow, key: str) -> tuple[int, int]:
        tid = row.field_item(key)
        self.assertIsNotNone(tid, f"缺少字段 {key}")
        x1, y1, x2, y2 = row._text_fields[tid]["box"]
        return int((x1 + x2) / 2), int((y1 + y2) / 2)

    def test_scan_row_all_six_fields_click_copy_without_toggling_checkbox(self):
        rows = self._populate_sample_rows()
        row0 = rows[0]  # 未命中、长文件名（被截断）、ID 为 "—"
        row2 = rows[2]  # 命中就绪、具体光合/抖音 ID
        row5 = rows[5]  # 缺抖音ID

        # 确认长文件名界面上确实带省略号截断，但单击复制到的是完整未截断文件名
        name_tid = row0.field_item("name")
        self.assertTrue(row0.itemcget(name_tid, "text").endswith("…"))
        self.assertEqual(row0._text_fields[name_tid]["copy_value"], row0.it.name)

        orig_checked_0 = self.step.checked["v0"]
        orig_checked_2 = self.step.checked["v2"]

        expected_row0 = [
            ("name", row0.it.name, "视频文件名"),
            ("meta", "未上传主图    1.5 MB", "主图与大小"),
            ("kuanhao", "KF96409260", "款号"),
            ("tb_id", "—", "光合商品ID"),
            ("dy_id", "—", "抖音商品ID"),
            ("status", "不在对照表", "状态"),
        ]
        for key, want_val, want_lbl in expected_row0:
            cx, cy = self._center_of_field(row0, key)
            # 悬停文字区光标切为 xterm
            row0._on_motion(_evt(cx, cy))
            self.assertEqual(row0.cget("cursor"), "xterm", f"字段 {key} 光标应为 xterm")
            # 单击并松开（未拖拽）
            self.toasts.clear()
            row0._on_press(_evt(cx, cy))
            row0._on_release(_evt(cx, cy))
            self.assertEqual(self._clip(), want_val, f"字段 {key} 复制值不符")
            self.assertTrue(any(f"已复制{want_lbl}：" in t for t in self.toasts),
                            f"字段 {key} 未触发 toast：{self.toasts}")
            # 关键：绝对不误改勾选状态！
            self.assertEqual(self.step.checked["v0"], orig_checked_0)

        # 验证命中行的具体光合ID / 抖音ID / 主图已上传副行 / 就绪状态
        for key, want_val in (
            ("meta", "主图已上传    2.0 MB"),
            ("tb_id", "696226574119"),
            ("dy_id", "371190028812"),
            ("status", "就绪"),
        ):
            cx, cy = self._center_of_field(row2, key)
            row2._on_press(_evt(cx, cy))
            row2._on_release(_evt(cx, cy))
            self.assertEqual(self._clip(), want_val)
            self.assertEqual(self.step.checked["v2"], orig_checked_2)

        # 验证缺抖音ID 胶囊复制
        cx, cy = self._center_of_field(row5, "status")
        row5._on_press(_evt(cx, cy))
        row5._on_release(_evt(cx, cy))
        self.assertEqual(self._clip(), "缺抖音ID")

    def test_drag_select_substring_ctrl_c_and_single_row_selection(self):
        rows = self._populate_sample_rows()
        row0, row2 = rows[0], rows[2]

        # 1) 在含中英文/数字混合的文件名上拖拽划选精确子串 + 行级 Ctrl+C
        name_tid = row0.field_item("name")
        x1, y1, x2, y2 = row0.bbox(name_tid)
        cy = int((y1 + y2) / 2)
        orig_checked = self.step.checked["v0"]
        self.toasts.clear()
        self.root.clipboard_clear()
        self.root.clipboard_append("SENTINEL")

        start_x = int(x1 + 2)
        end_x = int(x1 + (x2 - x1) * 0.82)
        row0._on_press(_evt(start_x, cy))
        row0._on_drag(_evt(end_x, cy))
        row0._on_release(_evt(end_x, cy))

        # 拖选结束不触发单击一键复制，也不改变勾选状态
        self.assertEqual(self._clip(), "SENTINEL")
        self.assertEqual(self.step.checked["v0"], orig_checked)
        sel_text = row0.get_selected_text()
        self.assertTrue(len(sel_text) >= 12, f"应选中中英数混合子串，实际：{sel_text!r}")
        self.assertIn("KF96409260", sel_text)
        self.assertIn("女童", sel_text)
        self.assertNotEqual(sel_text, row0.itemcget(name_tid, "text"))

        # 行级 Ctrl+C 精确复制选定子串
        res = row0._on_copy_shortcut()
        self.assertEqual(res, "break")
        self.assertEqual(self._clip(), sel_text)
        self.assertTrue(any(sel_text[:8] in t for t in self.toasts))

        # 窗口级 Ctrl+C（焦点不在输入框时）同样复制该行选区
        self.root.clipboard_clear()
        self.root.clipboard_append("OTHER")
        with patch.object(self.step.card, "focus_get", return_value=self.step.card):
            res_win = self.step._on_window_copy()
        self.assertEqual(res_win, "break")
        self.assertEqual(self._clip(), sel_text)

        # 2) 切换到另一行拖选款号片段：第一行选区必须自动清除（单行选区不残留蓝底）
        kh_tid = row2.field_item("kuanhao")
        kx1, ky1, kx2, ky2 = row2.bbox(kh_tid)
        kcy = int((ky1 + ky2) / 2)
        row2._on_press(_evt(int(kx1 + 2), kcy))
        row2._on_drag(_evt(int((kx1 + kx2) / 2), kcy))
        row2._on_release(_evt(int((kx1 + kx2) / 2), kcy))

        self.assertEqual(row0.get_selected_text(), "")
        sel_kh = row2.get_selected_text()
        self.assertTrue(sel_kh and sel_kh in "YF96400888")
        row2._on_copy_shortcut()
        self.assertEqual(self._clip(), sel_kh)

        # 3) 点击空白区域清理所有行选区
        self.step._clear_row_selections()
        self.assertEqual(row2.get_selected_text(), "")
        self.assertIsNone(self.step._selected_row)

    def test_check_zone_and_legacy_no_arg_click_toggle_checkbox(self):
        rows = self._populate_sample_rows()
        row0 = rows[0]
        self.assertFalse(self.step.checked["v0"])

        # 悬停第 0 列勾选区光标为 hand2
        row0._on_motion(_evt(22, 25))
        self.assertEqual(row0.cget("cursor"), "hand2")

        # 点击第 0 列勾选区切换勾选
        row0._on_press(_evt(22, 25))
        row0._on_release(_evt(22, 25))
        self.assertTrue(self.step.checked["v0"])

        # 无参 _click() 向后兼容正常切换勾选
        row0._click()
        self.assertFalse(self.step.checked["v0"])
        row0._click()
        self.assertTrue(self.step.checked["v0"])

    def test_context_menu_all_commands_and_deduped_missed_kuanhaos(self):
        rows = self._populate_sample_rows()
        row0, row2 = rows[0], rows[2]

        # 先在 row0 款号上划选部分字符，验证右键第一项出现“复制选中文字”
        kh_tid = row0.field_item("kuanhao")
        row0.select_from(kh_tid, 0)
        row0.select_to(kh_tid, 3)  # "KF96"
        menu = row0.build_context_menu(hit_item=kh_tid)
        entries = _menu_entries(menu)
        self.assertTrue(entries[0][1].startswith("复制选中文字（KF96"))
        self.assertEqual(entries[1][1], "复制当前项（款号）")

        _invoke_by_prefix(menu, "复制选中文字")
        self.assertEqual(self._clip(), "KF96")

        _invoke_by_prefix(menu, "复制当前项（款号）")
        self.assertEqual(self._clip(), "KF96409260")

        _invoke_by_prefix(menu, "复制视频文件名")
        self.assertEqual(self._clip(), row0.it.name)

        _invoke_by_prefix(menu, "复制完整视频路径")
        self.assertEqual(self._clip(), row0.it.abs_path)

        _invoke_by_prefix(menu, "复制光合商品ID")
        self.assertEqual(self._clip(), "—")

        _invoke_by_prefix(menu, "复制抖音商品ID")
        self.assertEqual(self._clip(), "—")

        _invoke_by_prefix(menu, "复制状态与完整说明")
        copied_status = self._clip()
        self.assertIn("不在对照表", copied_status)
        self.assertIn(row0.it.note, copied_status)

        _invoke_by_prefix(menu, "复制整行摘要")
        parts = self._clip().split("\t")
        self.assertEqual(len(parts), 5)
        self.assertEqual(parts[0], row0.it.name)
        self.assertEqual(parts[1], "KF96409260")
        self.assertEqual(parts[2], "—")
        self.assertEqual(parts[3], "—")
        self.assertIn(row0.it.note, parts[4])

        # 复制全部未命中款号（去重且保持出现顺序：KF96409260 出现两次只保留一次，跳过命中和无款号）
        _invoke_by_prefix(menu, "复制全部未命中款号")
        self.assertEqual(self._clip(), "KF96409260\nNF95307777")

        # 勾选此行
        self.assertFalse(self.step.checked["v0"])
        _invoke_by_prefix(menu, "勾选此行")
        self.assertTrue(self.step.checked["v0"])

        # 验证命中行具体 ID 右键菜单
        menu2 = row2.build_context_menu(hit_item=row2.field_item("tb_id"))
        _invoke_by_prefix(menu2, "复制光合商品ID")
        self.assertEqual(self._clip(), "696226574119")
        _invoke_by_prefix(menu2, "复制抖音商品ID")
        self.assertEqual(self._clip(), "371190028812")
        _invoke_by_prefix(menu2, "取消勾选此行")
        self.assertFalse(self.step.checked["v2"])

    def test_chrome_widgets_head_hint_day_list_entry_checks_and_empty_labels_copy(self):
        self._populate_sample_rows()

        # 1) 表头 ListHead：点击列头、拖选子串 Ctrl+C、右键复制全部表头
        head = self.step.head
        head.configure(width=920, height=32)
        self.root.update_idletasks()
        with patch.object(head, "winfo_width", return_value=920), \
             patch.object(head, "winfo_height", return_value=32):
            head._draw()
        tids = list(head._text_items.keys())
        self.assertEqual(len(tids), 6)
        # 点击第 4 列“光合商品ID”
        tb_head_tid = [t for t, v in head._text_items.items() if v[0] == "光合商品ID"][0]
        hx1, hy1, hx2, hy2 = head.bbox(tb_head_tid)
        hcx, hcy = int((hx1 + hx2) / 2), int((hy1 + hy2) / 2)
        head._on_press(_evt(hcx, hcy))
        head._on_release(_evt(hcx, hcy))
        self.assertEqual(self._clip(), "光合商品ID")

        # 拖选表头“光合商品ID”部分文字 + Ctrl+C（点击后如发生重绘重新取当前 tid）
        if tb_head_tid not in head._text_items:
            with patch.object(head, "winfo_width", return_value=920), \
                 patch.object(head, "winfo_height", return_value=32):
                head._draw()
            tb_head_tid = [t for t, v in head._text_items.items() if v[0] == "光合商品ID"][0]
        head.select_from(tb_head_tid, 0)
        head.select_to(tb_head_tid, 1)
        head._on_copy_shortcut()
        self.assertEqual(self._clip(), "光合")

        # 表头右键“复制全部表头”
        hmenu = head.build_copy_menu(hit_item=tb_head_tid)
        _invoke_by_prefix(hmenu, "复制全部表头")
        self.assertEqual(self._clip(), "选\t视频文件\t款号\t光合商品ID\t抖音商品ID\t状态")

        # 2) 右侧统计胶囊 Chip（self.hint）
        hint = self.step.hint
        self.assertEqual(hint.text(), "6 个视频 · 已勾选 2")
        hint._copy_press(_evt(10, 15))
        hint._copy_release(_evt(10, 15))
        self.assertEqual(self._clip(), "6 个视频 · 已勾选 2")
        hint.select_from(hint._text_id, 0)
        hint.select_to(hint._text_id, 4)
        hint._copy_shortcut()
        self.assertEqual(self._clip(), "6 个视频")
        cmenu = hint.build_copy_menu()
        _invoke_by_prefix(cmenu, "复制统计文字")
        self.assertEqual(self._clip(), "6 个视频 · 已勾选 2")

        # 3) 任务日表 day_list：Ctrl+C 复制路径、右键复制当前行与全部任务日
        self.step.folder_var.set(str(self.tmp))
        self.step._refresh_hint()
        self.step.day_list.selection_set("0")
        self.step.day_list.event_generate("<Control-c>")
        # 直接走绑定或调用菜单验证（headless 下 event_generate 可能不给无焦点控件派发按键）
        dmenu = self.step.day_list._build_copy_menu("0")
        _invoke_by_prefix(dmenu, "复制任务日文件夹路径")
        self.assertEqual(self._clip(), str(self.tmp))
        _invoke_by_prefix(dmenu, "复制当前行")
        self.assertIn("第 1 天", self._clip())
        self.assertIn(str(self.tmp), self._clip())

        # 4) 顶部文件夹路径输入框 self.entry 右键菜单
        self.step.entry.select_range(0, 3)
        emenu = self.step.entry._build_copy_menu()
        _invoke_by_prefix(emenu, "复制选中文字")
        self.assertEqual(self._clip(), str(self.tmp)[:3])
        _invoke_by_prefix(emenu, "复制完整路径")
        self.assertEqual(self._clip(), str(self.tmp))

        # 5) 复选框右键复制文案，左键保留勾选切换
        orig_img = self.step.chk_img.get()
        chk_menu = self.step.chk_img._build_copy_menu()
        _invoke_by_prefix(chk_menu, "复制文案")
        self.assertEqual(self._clip(), "上传主图")
        self.assertEqual(self.step.chk_img.get(), orig_img)
        self.step.chk_img._click()
        self.assertEqual(self.step.chk_img.get(), not orig_img)

        ai_menu = self.step.chk_ai._build_copy_menu()
        _invoke_by_prefix(ai_menu, "复制文案")
        self.assertEqual(self._clip(), "跑 AI 生成标题/正文/话题")

        # 5.5) 顶部说明文字右键可复制
        dm = self.step.lbl_days_desc._build_copy_menu()
        _invoke_by_prefix(dm, "复制文字")
        self.assertIn("每天选一个独立文件夹", self._clip())

        # 6) 空状态提示文字可复制
        self.step.items = []
        self.step.scan_folder = None
        self.step._render_rows()
        empty_labels = [w for w in self.step.rows.inner.winfo_children() if isinstance(w, tk.Label)]
        self.assertGreaterEqual(len(empty_labels), 2)
        em = empty_labels[0]._build_copy_menu()
        _invoke_by_prefix(em, "复制文字")
        self.assertEqual(self._clip(), "还没有扫描")

    def test_redraw_wheel_empty_switch_and_clipboard_error_no_tclerror(self):
        rows = self._populate_sample_rows()
        row0 = rows[0]

        # 模拟悬停提示与滚轮/重绘/销毁不抛 TclError
        with patch.object(ig.ui, "is_headless", return_value=True):
            row0._on_motion(_evt(120, 20))
            row0._hide_tip(_evt(120, 20))

        # 反复重绘与切换空列表不报错
        with patch.object(row0, "winfo_width", return_value=920), \
             patch.object(row0, "winfo_height", return_value=ig.ImportStep.ROW_H):
            row0.redraw()
            row0.redraw()
        self.step.items = []
        self.step._render_rows()
        self.assertEqual(self.step._row_widgets, {})
        self.assertIsNone(self.step._selected_row)

        # 剪贴板异常时安全降级不崩溃
        with patch.object(self.step.card, "clipboard_append", side_effect=tk.TclError("no display")):
            ok = ig._copy_to_clipboard(self.step.card, "hello")
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
