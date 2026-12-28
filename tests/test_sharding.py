import json
import tempfile
import unittest
from pathlib import Path

from sharding import (
    assign_shards,
    group_durations,
    group_key,
    load_durations,
    parse_shard,
    select,
)

NODEIDS = [
    "tests/test_a.py::ATests::test_one",
    "tests/test_a.py::ATests::test_two",
    "tests/test_a.py::ATests::test_three",
    "tests/test_a.py::BTests::test_one",
    "tests/test_b.py::test_function",
    "tests/test_b.py::test_other[param-1]",
    "tests/test_c.py::CTests::test_one",
    "tests/test_c.py::CTests::test_two",
]


class ParseShardTests(unittest.TestCase):
    def test_unset_runs_everything(self):
        self.assertIsNone(parse_shard(""))
        self.assertIsNone(parse_shard("  "))

    def test_valid_values(self):
        self.assertEqual(parse_shard("1/1"), (1, 1))
        self.assertEqual(parse_shard(" 2/3 "), (2, 3))

    def test_invalid_values_are_refused(self):
        for value in ("3", "0/3", "4/3", "1/0", "a/3", "1/b", "1/2/3", "-1/3"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_shard(value)


class SelectTests(unittest.TestCase):
    def test_group_keys(self):
        self.assertEqual(group_key("tests/test_a.py::ATests::test_one"), "tests/test_a.py::ATests")
        self.assertEqual(group_key("tests/test_b.py::test_function"), "tests/test_b.py")
        self.assertEqual(group_key("tests/test_b.py"), "tests/test_b.py")
        self.assertEqual(group_key("tests/test_b.py::test_url[https://[::1]/]"), "tests/test_b.py")

    def test_shards_are_disjoint_and_complete(self):
        for count in range(1, 6):
            with self.subTest(count=count):
                chosen = [select(NODEIDS, index, count) for index in range(1, count + 1)]
                for position in range(len(NODEIDS)):
                    self.assertEqual(sum(shard[position] for shard in chosen), 1)

    def test_a_class_or_module_group_stays_in_one_shard(self):
        for count in (2, 3, 4):
            with self.subTest(count=count):
                for index in range(1, count + 1):
                    keep = select(NODEIDS, index, count)
                    kept = {group_key(n) for n, k in zip(NODEIDS, keep, strict=True) if k}
                    dropped = {group_key(n) for n, k in zip(NODEIDS, keep, strict=True) if not k}
                    self.assertFalse(kept & dropped)
        self.assertEqual(len(assign_shards(NODEIDS, 3)), 4)

    def test_split_is_balanced_and_independent_of_order(self):
        nodeids = [
            f"tests/test_{m}.py::T{m}::test_{n}" for m in range(30) for n in range(m % 7 + 1)
        ]
        forward = [select(nodeids, index, 3) for index in (1, 2, 3)]
        backward = [select(list(reversed(nodeids)), index, 3)[::-1] for index in (1, 2, 3)]
        self.assertEqual(forward, backward)
        sizes = [sum(shard) for shard in forward]
        self.assertLessEqual(max(sizes) - min(sizes), 7)


class DurationTests(unittest.TestCase):
    def test_measured_durations_outweigh_test_counts(self):
        durations = {
            "tests/test_a.py::ATests": 3.0,
            "tests/test_a.py::BTests": 100.0,
            "tests/test_b.py": 2.0,
            "tests/test_c.py::CTests": 2.0,
        }
        assignment = assign_shards(NODEIDS, 2, durations)
        slow = assignment["tests/test_a.py::BTests"]
        self.assertEqual(
            [key for key, shard in assignment.items() if shard == slow],
            ["tests/test_a.py::BTests"],
        )

    def test_an_unmeasured_group_weighs_its_count_at_the_median_per_test_time(self):
        # Measured per-test times are 1, 1 and 10 seconds, so the median is 1 second and
        # the unmeasured three-test ATests weighs 3 seconds, not 0 and not 30.
        durations = {"tests/test_a.py::BTests": 1.0, "tests/test_b.py": 2.0}
        durations["tests/test_c.py::CTests"] = 20.0
        assignment = assign_shards(NODEIDS, 2, durations)
        light = assignment["tests/test_a.py::ATests"]
        self.assertNotEqual(assignment["tests/test_c.py::CTests"], light)
        self.assertEqual(
            {key for key, shard in assignment.items() if shard == light},
            {"tests/test_a.py::ATests", "tests/test_a.py::BTests", "tests/test_b.py"},
        )

    def test_shards_stay_disjoint_and_complete_with_durations(self):
        durations = {"tests/test_a.py::ATests": 5.0, "tests/test_c.py::CTests": 0.5}
        for count in range(1, 6):
            with self.subTest(count=count):
                chosen = [select(NODEIDS, index, count, durations) for index in range(1, count + 1)]
                for position in range(len(NODEIDS)):
                    self.assertEqual(sum(shard[position] for shard in chosen), 1)

    def test_group_durations_sums_by_group(self):
        grouped = group_durations(
            {
                "tests/test_a.py::ATests::test_one": 1.004,
                "tests/test_a.py::ATests::test_two": 2.0,
                "tests/test_b.py::test_function": 0.5,
            }
        )
        self.assertEqual(grouped, {"tests/test_a.py::ATests": 3.0, "tests/test_b.py": 0.5})

    def test_load_durations(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "durations.json"
            self.assertEqual(load_durations(path), {})
            path.write_text(json.dumps({"tests/test_b.py": 2}), encoding="utf-8")
            self.assertEqual(load_durations(path), {"tests/test_b.py": 2.0})

    def test_the_committed_durations_name_groups(self):
        durations = load_durations()
        self.assertTrue(durations)
        for key, seconds in durations.items():
            with self.subTest(key=key):
                self.assertEqual(group_key(f"{key}::test"), key)
                self.assertRegex(key, r"^tests/[\w/]+\.py(::\w+)?$")
                self.assertGreaterEqual(seconds, 0)
