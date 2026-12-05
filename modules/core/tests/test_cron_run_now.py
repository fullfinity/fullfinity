# SPDX-License-Identifier: Apache-2.0
"""The Run Now button on a background job.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_cron_run_now
"""
from fullfinity.engine.base import get_model, UserError, Q
from fullfinity.engine.testing import TestCase


class TestCronRunNow(TestCase):
    async def _job(self, model_name="CronJob", method="calculate_next_run", **vals):
        registry = await get_model("ModelRegistry").filter(name=model_name).first()
        return await get_model("CronJob").create(
            name=vals.pop("name", "Test Job"),
            model=registry.id if registry else None,
            method=method,
            frequency=1,
            frequency_unit="Hours",
            **vals,
        )

    async def test_a_job_with_no_method_is_refused_by_name(self):
        """The message names the job and the LABELS of what is missing, not field identifiers —
        the person reading it is looking at a form, not at the model."""
        job = await self._job(method="")
        with self.assertRaises(UserError) as caught:
            await job.action_run_now()
        message = str(caught.exception)
        self.assertIn("Test Job", message)
        self.assertNotIn("frequency_unit", message, "a field identifier leaked into the message")

    async def test_a_missing_method_is_a_message_not_a_traceback(self):
        """The method name is DATA on the record, so a typo is user error. Checked before
        dispatch so it reads as a sentence rather than an AttributeError in a modal."""
        job = await self._job(method="no_such_method_here")
        with self.assertRaises(UserError) as caught:
            await job.action_run_now()
        self.assertIn("no_such_method_here", str(caught.exception))

    async def test_a_job_already_running_is_reported_not_started_twice(self):
        """Running it twice concurrently is the one outcome this button must never produce."""
        job = await self._job(model_name="IdempotencyKey", method="purge_stale")
        await job.update(status="Running")
        result = await job.action_run_now()
        self.assertEqual(result["type"], "notify")
        self.assertEqual(result["color"], "orange")

    async def test_an_instance_method_is_refused_before_it_runs(self):
        """A job is invoked as `Model.method()` with no record. An instance method resolves and
        then dies on a missing `self` inside the runner — Python's wording, several frames
        deep. Caught here so the message says what to change."""
        job = await self._job(method="calculate_next_run")
        with self.assertRaises(UserError) as caught:
            await job.action_run_now()
        self.assertIn("single record", str(caught.exception))

    async def test_run_now_queues_the_run_and_returns_at_once(self):
        """The request only queues the run: the toast follows its progress, and the run itself
        is stamped exactly as a scheduled one, so the next sweep does not immediately re-run a
        job someone just ran by hand."""
        job = await self._job(model_name="IdempotencyKey", method="purge_stale")
        if not hasattr(get_model("IdempotencyKey"), "purge_stale"):
            self.skipTest("no known classmethod cron target in this install")

        result = await job.action_run_now()
        self.assertEqual(result["type"], "progress")
        self.assertTrue(result["task"])
        reread = await get_model("CronJob").filter(Q(id=job.id)).first()
        self.assertEqual(reread.status, "Queued")
        self.assertIsNone(reread.last_run, "the job ran inside the request")

        again = await reread.action_run_now()
        self.assertEqual(again["color"], "orange", "a second run was queued while one was waiting")

        await self.run_jobs()
        reread = await get_model("CronJob").filter(Q(id=job.id)).first()
        self.assertEqual(reread.status, "Scheduled")
        self.assertIsNotNone(reread.last_run, "last_run was not stamped")
