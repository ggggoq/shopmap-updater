import json
import tempfile
from datetime import datetime
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from shopmap import dws_client as api
from shopmap.settings import MAIN_FIELD


class UpdateConfirmationTest(TestCase):
    def setUp(self):
        self.chunk = api.WRITE_CHUNK
        self.rows = [{"recordId": str(i), "cells": {"title": str(i)}} for i in range(self.chunk * 2 + 1)]
        self.write = self.enterContext(patch.object(api, "write_rows"))
        self.read = self.enterContext(patch.object(api, "read_records"))
        self.enterContext(patch.object(api.time, "sleep"))

    def test_lost_receipt_then_delayed_exact_values_no_replay(self):
        self.write.side_effect = [api.DwsNetworkError("更新超时"), {}, {}]
        when = "2030-01-31T11:00:00+08:00"
        self.rows[0]["cells"].update({MAIN_FIELD["定时发布"]: int(datetime.fromisoformat(when).timestamp() * 1000),
                                     MAIN_FIELD["光合AI标注"]: "需要标注"})
        found = [dict(self.rows[0], cells={
            "title": "0", MAIN_FIELD["定时发布"]: when,
            MAIN_FIELD["光合AI标注"]: {"name": "需要标注", "id": "opt"},
        }), *self.rows[1:self.chunk]]
        self.read.side_effect = [found[:-1], found[::-1]]
        api.update_main_rows(self.rows)
        self.assertEqual(
            [c.args[0] for c in self.write.call_args_list],
            [self.rows[:self.chunk], self.rows[self.chunk:self.chunk * 2], self.rows[self.chunk * 2:]],
        )
        for call in self.read.call_args_list:
            self.assertEqual(call.args[0], [r["recordId"] for r in self.rows[:self.chunk]])

    def test_partial_update_stops_later_batches(self):
        self.write.side_effect = api.DwsNetworkError("更新超时")
        self.read.return_value = [*self.rows[1:self.chunk], dict(self.rows[0], cells={"title": "other"})]
        with self.assertRaisesRegex(api.DwsNetworkError, "仍有 1 行未确认"):
            api.update_main_rows(self.rows)
        self.write.assert_called_once()

    def test_failed_readback_and_duplicate_results_do_not_confirm(self):
        self.write.side_effect = api.DwsNetworkError("更新超时")
        self.read.side_effect = api.DwsNetworkError("未能读取")
        with self.assertRaisesRegex(api.DwsNetworkError, "读回也失败"):
            api.update_main_rows(self.rows)
        self.write.assert_called_once()
        self.read.side_effect = None
        self.read.return_value = [*self.rows[:self.chunk], self.rows[0]]
        with self.assertRaisesRegex(api.DwsNetworkError, "首个行号 0"):
            api.update_main_rows(self.rows)
        self.assertEqual(self.write.call_count, 2)


class RealChunkBoundaryConfirmationTest(TestCase):
    """走真实 write_rows + read_records 分片循环，仅在底层 dws_client.run 截断，验证提交与核对边界一致。"""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("shopmap.settings.work_dir", return_value=self.root))
        self.enterContext(patch.object(api.time, "sleep"))
        self.rows = [{"recordId": f"r{i}", "cells": {"title": f"v{i}"}} for i in range(41)]

    def test_first_chunk_timeout_verifies_only_first_20_and_reports_21_unsent(self):
        submitted_batches = []
        queried_id_sets = []

        def fake_run(args, timeout=180, allow_write=False):
            if args[:3] == ["aitable", "record", "update"]:
                payload = json.loads(Path(args[args.index("--records-file") + 1]).read_text("utf-8"))
                submitted_batches.append([r["recordId"] for r in payload])
                raise api.DwsNetworkError("更新超时")
            if args[:3] == ["aitable", "record", "query"]:
                ids = args[args.index("--record-ids") + 1].split(",")
                queried_id_sets.append(ids)
                # 仅前 19 条落盘，第 20 条仍为旧值
                return {"data": {"records": [
                    {"recordId": f"r{i}", "cells": {"title": f"v{i}" if i < 19 else "old"}}
                    for i in range(20)
                ]}}
            raise AssertionError(f"unexpected args: {args}")

        with patch.object(api, "run", side_effect=fake_run):
            with self.assertRaises(api.DwsNetworkError) as raised:
                api.update_main_rows(self.rows)

        self.assertEqual(submitted_batches, [[f"r{i}" for i in range(20)]])
        self.assertTrue(queried_id_sets)
        for qids in queried_id_sets:
            self.assertEqual(qids, [f"r{i}" for i in range(20)])
        msg = str(raised.exception)
        self.assertIn("第 1–20 行", msg)
        self.assertIn("后续 21 行尚未提交", msg)
        self.assertIn("首个行号 r19", msg)

    def test_second_chunk_timeout_never_replays_first_and_verifies_only_21_to_40(self):
        submitted_batches = []
        queried_id_sets = []

        def fake_run(args, timeout=180, allow_write=False):
            if args[:3] == ["aitable", "record", "update"]:
                payload = json.loads(Path(args[args.index("--records-file") + 1]).read_text("utf-8"))
                submitted_batches.append([r["recordId"] for r in payload])
                if len(submitted_batches) == 2:
                    raise api.DwsNetworkError("第二批超时")
                return {"ok": True}
            if args[:3] == ["aitable", "record", "query"]:
                ids = args[args.index("--record-ids") + 1].split(",")
                queried_id_sets.append(ids)
                # 第 2 批全部未落盘
                return {"data": {"records": [
                    {"recordId": rid, "cells": {"title": "old"}} for rid in ids
                ]}}
            raise AssertionError(f"unexpected args: {args}")

        with patch.object(api, "run", side_effect=fake_run):
            with self.assertRaises(api.DwsNetworkError) as raised:
                api.update_main_rows(self.rows)

        # 只提交了第 1 批（0..19）和第 2 批（20..39），绝不重放第 1 批，也不提交第 41 行
        self.assertEqual(submitted_batches, [
            [f"r{i}" for i in range(20)],
            [f"r{i}" for i in range(20, 40)],
        ])
        for qids in queried_id_sets:
            self.assertEqual(qids, [f"r{i}" for i in range(20, 40)])
        msg = str(raised.exception)
        self.assertIn("第 21–40 行", msg)
        self.assertIn("后续 1 行尚未提交", msg)
        self.assertIn("首个行号 r20", msg)

    def test_second_chunk_timeout_confirmed_by_readback_continues_to_third_without_replay(self):
        submitted_batches = []
        query_count = 0

        def fake_run(args, timeout=180, allow_write=False):
            nonlocal query_count
            if args[:3] == ["aitable", "record", "update"]:
                payload = json.loads(Path(args[args.index("--records-file") + 1]).read_text("utf-8"))
                submitted_batches.append([r["recordId"] for r in payload])
                if len(submitted_batches) == 2:
                    raise api.DwsNetworkError("第二批回执丢失")
                return {"ok": True}
            if args[:3] == ["aitable", "record", "query"]:
                query_count += 1
                ids = args[args.index("--record-ids") + 1].split(",")
                self.assertEqual(ids, [f"r{i}" for i in range(20, 40)])
                if query_count == 1:
                    return {"data": {"records": [
                        {"recordId": f"r{i}", "cells": {"title": f"v{i}" if i < 39 else "old"}}
                        for i in range(20, 40)
                    ]}}
                return {"data": {"records": [
                    {"recordId": f"r{i}", "cells": {"title": f"v{i}"}} for i in range(20, 40)
                ]}}
            raise AssertionError(f"unexpected args: {args}")

        with patch.object(api, "run", side_effect=fake_run):
            api.update_main_rows(self.rows)

        # 三批恰好各提交一次（20 + 20 + 1），无重放
        self.assertEqual(submitted_batches, [
            [f"r{i}" for i in range(20)],
            [f"r{i}" for i in range(20, 40)],
            ["r40"],
        ])
        self.assertEqual(query_count, 2)
