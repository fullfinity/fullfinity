# SPDX-License-Identifier: Apache-2.0
"""Every scheduled job names a method its model has.

A job naming a method that does not exist installs without complaint and then fails on every
run, unattended: the work it owes never happens and the only trace is an error in the log.
Renaming the inventory reports' `rebuild` to `refresh` left their three daily jobs calling
`rebuild` — the reports went stale, every day, with nothing in the app to say so.

Run: ./fullfinity-server -c config.yaml test -k test_cron_methods_exist
(no --module: the whole install, so every module's jobs are checked)
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class CronMethodsExistTest(TestCase):
    async def test_every_scheduled_job_names_a_method_its_model_has(self):
        jobs = await get_model("CronJob").filter().include_archived().prefetch_related("model").all()
        self.assertTrue(jobs, "no scheduled jobs found — did the data stop loading?")
        broken = []
        for job in jobs:
            name = job.model.name if job.model else None
            try:
                model = get_model(name)
            except Exception:
                broken.append(f"{job.name}: model {name!r} is not installed")
                continue
            if not callable(getattr(model, job.method or "", None)):
                broken.append(f"{job.name}: {name} has no method {job.method!r}")
        self.assertEqual(broken, [], "scheduled jobs that would fail on every run:\n  "
                         + "\n  ".join(broken))
