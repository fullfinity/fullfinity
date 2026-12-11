# SPDX-License-Identifier: Apache-2.0
"""Guard: `test --shard i/N` shards together run exactly what one full run does.

The failure this exists for is silent: a split that drops a file leaves every shard green while
that file's tests never run anywhere, and one that duplicates a file only costs time. Neither
raises. So the partition is checked against the REAL discovery of this checkout, not a toy list
— a discovery change that the split mishandled would show up here first.
"""

from fullfinity.engine.testing import (
    TestCase,
    TestRunner,
    durations_key,
    load_test_durations,
    parse_shard,
    select_shard,
)


def _flatten(tests_by_module):
    return [(module_id, str(path)) for module_id, files in tests_by_module.items() for path in files]


def _flatten_paths(tests_by_module):
    return [(module_id, path) for module_id, files in tests_by_module.items() for path in files]


class TestShardPartition(TestCase):
    async def test_shards_cover_every_file_exactly_once(self):
        discovered = TestRunner(env=None).discover_tests()
        everything = sorted(_flatten(discovered))
        self.assertGreater(len(everything), 1)

        for total in (1, 2, 3, 4, 7):
            seen = []
            for index in range(1, total + 1):
                seen.extend(_flatten(select_shard(discovered, index, total)))
            self.assertEqual(sorted(seen), everything, f"{total} shards did not partition the files")

    async def test_shards_are_balanced_by_time(self):
        # A run lasts as long as its slowest shard, so the split evens out the measured TIME:
        # no two shards differ by more than the longest single file, which cannot be divided.
        discovered = TestRunner(env=None).discover_tests()
        durations = load_test_durations()
        self.assertTrue(durations, "tests/test_durations.json is missing or empty")
        fallback = sorted(durations.values())[len(durations) // 2]

        def seconds(path):
            return durations.get(durations_key(path), fallback)

        loads = [
            sum(seconds(path) for _module, path in _flatten_paths(select_shard(discovered, i, 4)))
            for i in range(1, 5)
        ]
        longest = max(seconds(path) for _module, path in _flatten_paths(discovered))
        self.assertLessEqual(max(loads) - min(loads), longest)

    async def test_without_durations_the_files_are_shared_evenly(self):
        discovered = TestRunner(env=None).discover_tests()
        sizes = [len(_flatten(select_shard(discovered, i, 4, durations={}))) for i in range(1, 5)]
        self.assertLessEqual(max(sizes) - min(sizes), 1)

    async def test_split_ignores_discovery_order(self):
        discovered = TestRunner(env=None).discover_tests()
        reordered = {m: list(reversed(files)) for m, files in reversed(list(discovered.items()))}
        for index in range(1, 4):
            self.assertEqual(
                sorted(_flatten(select_shard(discovered, index, 3))),
                sorted(_flatten(select_shard(reordered, index, 3))),
            )

    async def test_parse_shard(self):
        self.assertEqual(parse_shard("2/4"), (2, 4))
        self.assertEqual(parse_shard("1/1"), (1, 1))
        for bad in ("0/4", "5/4", "4", "a/b", "1/0", "2/4/6"):
            with self.assertRaises(ValueError):
                parse_shard(bad)
