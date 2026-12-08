import unittest
from contextlib import ExitStack
from unittest.mock import patch

from shopmap.publish import rowstore


class PublishReadbackTests(unittest.TestCase):
    def setUp(self):
        # 在命令行适配器处截断钉钉访问，保留 read_records 的真实请求构造。
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        self.run = mocks.enter_context(patch.object(rowstore._dws, "run"))
        self.write = mocks.enter_context(patch.object(rowstore._dws, "write_rows"))
        self.fields = mocks.enter_context(patch.object(rowstore, "existing_field_ids"))

    def test_read_current_complete_record_after_each_write(self):
        stored = {"other": "保留非本次写入的列"}
        sequence = []

        def write(rows, table, *, allow_write):
            self.assertTrue(allow_write)
            self.assertEqual(table, rowstore.MAIN_TABLE_ID)
            record, = rows
            self.assertEqual(record["recordId"], "sample")
            sequence.append(("write", record["cells"]))
            stored.update(record["cells"])

        def read(args):
            self.assertEqual(args, ["aitable", "record", "query", "--base-id",
                                    rowstore._dws.BASE_ID, "--table-id", rowstore.MAIN_TABLE_ID,
                                    "--record-ids", "sample"])
            sequence.append(("read", stored["status"]))
            return {"data": {"records": [{"recordId": "sample", "cells": dict(stored)}]}}

        self.fields.side_effect = [{"status", "note"}, {"status", "id"}]
        self.write.side_effect = write
        self.run.side_effect = read
        rowstore.write_cells("sample", {"status": "发布中", "note": "执行中"}, allow_write=True)
        result = rowstore.write_cells("sample", {"status": "成功", "id": "mock", "note": ""},
                                      allow_write=True)
        self.assertEqual(sequence, [
            ("write", {"status": "发布中", "note": "执行中"}), ("read", "发布中"),
            ("write", {"status": "成功", "id": "mock"}), ("read", "成功"),
        ])
        self.assertEqual(result, {"dry": False, "recordId": "sample", "verified": True,
                                  "row": {"recordId": "sample", "cells": stored},
                                  "skipped": ["note"]})

    def test_missing_wrong_record_and_stale_value_fail_verification(self):
        self.fields.return_value = {"status"}
        for records, why in [
            ([], "读不到记录"),
            ([{"recordId": "other", "cells": {"status": "成功"}}], "读不到记录"),
            ([{"recordId": "sample", "cells": {"status": "发布中"}}], "读回不一致"),
        ]:
            with self.subTest(records=records):
                self.run.return_value = {"data": {"records": records}}
                with self.assertRaisesRegex(rowstore._dws.DwsError, why):
                    rowstore.write_cells("sample", {"status": "成功"}, allow_write=True)
