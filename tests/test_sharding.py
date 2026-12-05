import unittest

from sharding import assign_shards, group_key, parse_shard, select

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
