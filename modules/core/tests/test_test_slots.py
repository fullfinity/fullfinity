# SPDX-License-Identifier: Apache-2.0
"""A full test run waits while two other test runs are going on the machine (engine/test_slots.py).

Three sessions once each started a full run on one machine and filled swap; four killed the
editor. The count is of live processes, so a crashed run never blocks anyone — and of WORKING
ones: two runs waiting behind one real run used to count each other and wait forever.
"""

from fullfinity.engine import test_slots
from fullfinity.engine.test_slots import TestRun, describe, wait_for_room
from fullfinity.engine.testing import TestCase


class TestTestSlots(TestCase):
    def _wait(self, sequence, **kw):
        """Run wait_for_room against a scripted list of what is alive at each look."""
        looks = iter(sequence)
        said, slept = [], []
        wait_for_room(list_runs=lambda: next(looks), sleep=slept.append, say=said.append,
                      environ=kw.pop("environ", {}), started=kw.pop("started", 0), **kw)
        return said, slept

    def _runs(self, n):
        return [TestRun(100 + i, f"/wt/{i}", "--shard 2/2") for i in range(n)]

    async def test_a_full_run_waits_for_one_of_two_others_to_end(self):
        said, slept = self._wait([self._runs(2), self._runs(2), self._runs(1)], module=None, shard=(2, 2))
        self.assertEqual(len(slept), 2, "it looked again until one of them ended")
        self.assertEqual(len(said), 2, "said once what it waits for (unchanged list), then that it starts")
        self.assertIn("pid 100", said[0])
        self.assertIn("/wt/1", said[0], "names whose runs they are")

    async def test_one_other_run_is_room_enough(self):
        said, slept = self._wait([self._runs(1)], module=None, shard=None)
        self.assertEqual((said, slept), ([], []))

    async def test_a_run_of_named_modules_never_waits(self):
        said, slept = self._wait([self._runs(5)], module="invoicing", shard=None)
        self.assertEqual(slept, [])

    async def test_a_shard_of_named_modules_is_still_a_full_run(self):
        _said, slept = self._wait([self._runs(2), self._runs(0)], module="core", shard=(1, 2))
        self.assertEqual(len(slept), 1)

    async def test_ci_and_no_wait_start_at_once(self):
        self.assertEqual(self._wait([self._runs(4)], module=None, shard=None, environ={"CI": "true"}), ([], []))
        self.assertEqual(self._wait([self._runs(4)], module=None, shard=None, no_wait=True), ([], []))

    async def test_a_waiting_run_is_not_counted_as_running(self):
        """One real run and one other waiter: room for this one, not a deadlock."""
        working = TestRun(100, "/wt/a", "--shard 1/2", started=10)
        waiting = TestRun(101, "/wt/b", "--shard 1/2", waiting=True, started=30)
        said, slept = self._wait([[working, waiting]], module=None, shard=(1, 2), started=20)
        self.assertEqual((said, slept), ([], []), "the later waiter holds nothing, so this one starts")

    async def test_an_earlier_waiter_keeps_its_place(self):
        """Two waiters and one free room: the one that queued first gets it."""
        working = TestRun(100, "/wt/a", "--shard 1/2", started=10)
        earlier = TestRun(101, "/wt/b", "--shard 1/2", waiting=True, started=15)
        _said, slept = self._wait([[working, earlier], [working]], module=None, shard=(1, 2), started=20)
        self.assertEqual(len(slept), 1, "waited until the earlier waiter had started (and so left the queue)")

    async def test_a_wrapping_script_is_not_a_second_run(self):
        self.assertIsNone(describe(["/bin/bash", "/tmp/waitslot.sh", ".venv/bin/python", "./fullfinity-server",
                                    "-c", "c.yaml", "test", "--shard", "1/2"]),
                          "the Python process inside the script is the run; counting the script too "
                          "made one run look like two")

    async def test_a_waiter_marks_itself_and_clears_the_mark(self):
        import os
        own = os.getpid()
        test_slots._mark_waiting(own)
        try:
            self.assertTrue(test_slots._marked_waiting(own, test_slots._start_ticks(own)))
            self.assertFalse(test_slots._marked_waiting(own, test_slots._start_ticks(own) + 1),
                             "a reused pid (another start time) is not taken for the waiter")
        finally:
            test_slots._unmark_waiting(own)
        self.assertFalse(test_slots._marked_waiting(own, test_slots._start_ticks(own)))

    async def test_only_fullfinity_test_processes_count(self):
        self.assertEqual(describe([".venv/bin/python", "./fullfinity-server", "-c", "c.yaml", "test",
                                   "--shard", "2/2"]), "--shard 2/2")
        self.assertEqual(describe(["python3", "/repo/fullfinity-server", "test"]), "full")
        self.assertEqual(describe(["python3", "./fullfinity-server", "test", "--module", "core"]),
                         "--module core")
        self.assertIsNone(describe(["python3", "./fullfinity-server", "-c", "c.yaml", "-u", "all"]),
                          "a server or an upgrade is not a test run")
        self.assertIsNone(describe(["grep", "fullfinity-server test"]))

    async def test_this_machine_is_read_without_counting_itself(self):
        import os
        runs = test_slots.running_tests(exclude=os.getpid())
        self.assertNotIn(os.getpid(), [r.pid for r in runs])
