import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from shopmap.update_notice import UpdateNotice


class UpdateNoticeLayoutTests(unittest.TestCase):
    def test_controls_stay_inside_popup_after_content_changes(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.addCleanup(root.destroy)
        root.geometry("1024x600")
        footer = tk.Frame(root)
        footer.pack(side="bottom", anchor="w")
        with patch("shopmap.update_notice.ui_mode.is_headless", return_value=True):
            notice = UpdateNotice(root, footer)
        root.update()
        notice.visible = True
        notice.release = SimpleNamespace(version="1.2.2", notes="本次更新修复了光合发布状态核对。" * 9)
        for scale in (1, 1.25, 1.5, 2):
            root.tk.call("tk", "scaling", 96 * scale / 72)
            for state in ("checking", "available", "download", "ready", "available"):
                with self.subTest(scale=scale, state=state):
                    notice.state = state
                    notice.render()
                    root.update()
                    card = notice.card
                    bottom = card.winfo_rooty() + card.winfo_height()
                    self.assertGreaterEqual(card.winfo_rooty(), root.winfo_rooty())
                    self.assertLessEqual(bottom, footer.winfo_rooty())
                    controls = [notice.info]
                    if state == "download":
                        controls.append(notice.meter)
                    elif state != "checking":
                        controls.extend([notice.primary, notice.later])
                    for widget in controls:
                        self.assertTrue(widget.winfo_ismapped())
                        self.assertGreater(widget.winfo_height(), 1)
                        self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(), bottom)
