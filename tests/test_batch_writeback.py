from unittest import TestCase
from unittest.mock import patch

from shopmap import activity, ailabel, dws_client as api
from shopmap.publish import batch
from shopmap.settings import MAIN_FIELD


class BatchWriteTest(TestCase):
    def setUp(self):
        self.when = MAIN_FIELD["定时发布"]
        self.tmall, self.douyin = ailabel.FIELD["tmall"], ailabel.FIELD["douyin"]
        self.rows = {"a": {self.tmall: ailabel.NEED}, "b": {"kw": "已有活动"}}
        self.plan = [{"recordId": rid, "ms": 1896066000000, "text": "2030-01-31 07:00"}
                     for rid in self.rows]
        self.kw = [("a","冬季上新")]
        self.labels = [("a", {"tmall": True}), ("b", {"douyin": True})]
        self.enterContext(patch.object(activity, "field_id", return_value="kw"))

    def read(self, ids, fields):
        return [{"recordId": rid, "cells": dict(self.rows[rid])} for rid in reversed(ids)]

    def write(self, records, table, *, allow_write):
        self.assertTrue(allow_write)
        self.assertEqual(len(records), 2)
        self.assertNotIn(self.tmall, records[0]["cells"])  # 原标注相同，不重写
        self.assertNotIn("kw", records[1]["cells"])       # 未指定的关键词保留
        for r in records:
            self.rows[r["recordId"]].update(r["cells"])

    def test_one_write_and_independent_readback(self):
        stamp = batch.dws._cmp_key(self.plan[0]["ms"])
        for row in self.plan:
            row["text"] = stamp
        with patch.object(api, "write_rows", side_effect=self.write) as write, \
             patch.object(api, "read_records", side_effect=self.read) as read:
            self.assertTrue(batch.write_reviewed_plan(self.plan, self.kw, self.labels)["verified"])
        self.assertEqual(write.call_count, 1)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(self.rows["b"]["kw"], "已有活动")
        self.assertEqual(self.rows["a"][self.douyin], ailabel.NO)

    def test_missing_row_or_changed_field_never_reported_as_success(self):
        for row in self.plan:
            row["text"] = batch.dws._cmp_key(row["ms"])
        for bad in ("missing", "time", "kw", self.tmall, self.douyin):
            def read(ids, fields):
                records = self.read(ids, fields)
                if self.when not in fields:
                    return records
                if bad == "missing":
                    return records[:1]
                records[-1]["cells"][self.when if bad == "time" else bad] = "错误值"
                return records
            def store(records, *_args, **_kwargs):
                for r in records:
                    self.rows[r["recordId"]].update(r["cells"])
            with self.subTest(bad=bad), patch.object(api,"write_rows",side_effect=store), \
                 patch.object(api,"read_records",side_effect=read), self.assertRaises(batch.BatchError):
                batch.write_reviewed_plan(self.plan, self.kw, self.labels)

    def test_unmatched_record_rejected_before_write(self):
        with patch.object(api,"write_rows") as write, self.assertRaises(batch.BatchError):
            batch.write_reviewed_plan(self.plan, [("other","活动")], [])
        write.assert_not_called()
