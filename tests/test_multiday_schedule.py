import unittest
from pathlib import Path

from shopmap.material_importer import VideoItem
from shopmap.publish import batch


def videos(folder, count):
    return [VideoItem(Path(folder) / f"KF123456 ({i}).mp4", f"KF123456 ({i}).mp4",
                      kuanhao="KF123456", hit=True, goods={"光合商品ID": "1"})
            for i in range(count)]


class MultiDayTests(unittest.TestCase):
    def test_independent_folders_across_month(self):
        groups = [(f"d{i}", videos(f"d{i}", 3)) for i in range(31)]
        plan = batch.build_days(groups, 2, "2030-01-31", existing={})["plan"]
        self.assertEqual(len(plan), 62)
        self.assertEqual(plan[2]["text"], "2030-02-01 07:00")
        self.assertEqual((plan[-1]["day"], plan[-1]["text"]), (31, "2030-03-02 07:30"))
        self.assertNotEqual(plan[0]["recordId"], plan[2]["recordId"])
        groups[2] = ("d2", [])
        with self.assertRaisesRegex(batch.BatchError, "第 3 天.*还缺2条"):
            batch.build_days(groups, 2, "2030-01-31", existing={})

    def test_cross_midnight_does_not_double_book(self):
        groups = [(name, videos(name, 96)) for name in ("a", "b")]
        for n, start in [(34, "02-01"), (40, "02-01"), (48, "02-01"), (49, "02-02"), (96, "02-02")]:
            plan = batch.build_days(groups, n, "2030-01-31", existing={})["plan"]
            self.assertEqual(plan[n]["text"], f"2030-{start} 07:00")
            self.assertEqual(len({p["ms"] for p in plan}), 2*n)

    def test_only_eligible_rows_per_folder_and_no_repeated_record(self):
        a, b = videos("a", 2), videos("b", 2)
        a[0].hit = False
        plan = batch.build_days([("a", a), ("b", b)], 1, "2030-03-01", existing={})["plan"]
        self.assertEqual([p["视频"] for p in plan], [a[1].abs_path,b[0].abs_path])
        with self.assertRaisesRegex(batch.BatchError, "第 2 天重复"):
            batch.build_days([("a", a), ("a", a)], 1, "2030-03-01", existing={})
