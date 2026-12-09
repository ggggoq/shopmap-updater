import subprocess
from unittest import TestCase
from unittest.mock import patch

from shopmap import diag, dws_client as dws, env_check


class ConnectionDiagnosticsTest(TestCase):
    def setUp(self):
        self.enterContext(patch.object(dws, "dws_binary", return_value="dws.exe"))
        self.proc = self.enterContext(patch.object(dws.subprocess, "run"))
        self.enterContext(patch.object(dws.time, "sleep"))

    def test_dns_failure_during_create_is_not_replayed_or_blamed_on_proxy(self):
        self.proc.return_value = subprocess.CompletedProcess([], 1, "", "dial tcp: lookup host: no such host")
        with self.assertRaises(dws.DwsNetworkError) as raised:
            dws.run(["aitable", "record", "create"], allow_write=True)
        text = diag.describe(raised.exception)
        for phrase in ("新建钉钉记录", "域名解析失败", "可能已经写入", "不要重复提交"):
            self.assertIn(phrase, text)
        self.assertNotIn("代理", text)
        self.proc.assert_called_once()

    def test_test_button_uses_only_a_small_read(self):
        self.proc.side_effect = [subprocess.CompletedProcess([], 1, "", "i/o timeout"),
                                 subprocess.CompletedProcess([], 0, '{"data":{"records":[]}}', "")]
        self.assertIn("当前可读", env_check.test_table_connection())
        for call in self.proc.call_args_list:
            args = call.args[0]
            self.assertEqual(args[1:4], ["aitable", "record", "query"])
            self.assertEqual(args[args.index("--page-size") + 1], "1")
            self.assertNotIn("--yes", args)
            self.assertEqual(call.kwargs["timeout"], 15)

    def test_process_timeout_does_not_expose_command_or_imply_write(self):
        self.proc.side_effect = subprocess.TimeoutExpired(["sensitive-argument"], 180)
        with self.assertRaises(dws.DwsNetworkError) as raised:
            dws.read_records(["r1"])
        text = diag.describe(raised.exception)
        self.assertIn("按行号读取", text)
        self.assertIn("180 秒内没有返回", text)
        self.assertIn("只读查询", text)
        self.assertNotIn("sensitive-argument", text)
