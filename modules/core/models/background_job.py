# SPDX-License-Identifier: Apache-2.0
from datetime import timedelta
from html import escape

from fullfinity.engine.base import *
from fullfinity.engine.jobs import QUEUED, RUNNING, DONE, FAILED, wake_after_commit
from fullfinity.engine.licensing.seats import SYSTEM_USER_IDS

# A job held back this long (by a lapsed licence, say) is reported, not just left waiting.
_HELD_TOO_LONG = timedelta(days=1)


class BackgroundJob(Model):
    """One piece of work on the background queue (`enqueue`), and its outcome.

    Written by `enqueue` in the caller's transaction and by the job runner around each run; a
    scheduled job's run is one of these too (`cron`). Read by the Background Jobs screen and a
    scheduled job's Runs tab.
    """

    _verbose_name = "Background Job"
    _order_by = ["id DESC"]
    # `state` is the queue's own bookkeeping, written by the runner (claim, lease, outcome) — not
    # a workflow anyone advances. Nothing locks: the only edit offered is Retry on a failed job.
    _controlled_edits = []

    name = Char(max_length=255, required=True, description="Job", searchable=True)
    model_name = Char(max_length=255, description="Model", required=True)
    method = Char(max_length=255, description="Method", required=True)
    record_ref = Integer(nullable=True, description="Record",
                         hint="The record the method was called on; blank for a method of the model.")
    args = JSON(description="Arguments")
    key = Char(max_length=255, index=True, description="Key",
               hint="At most one job with this key runs at a time.")
    state = Selection(choices=[QUEUED, RUNNING, DONE, FAILED], default=QUEUED, required=True,
                      index=True, description="State")
    run_after = Datetime(index=True, description="Not Before")
    attempts = Integer(default=0, description="Attempts")
    max_attempts = Integer(default=5, description="Attempts Allowed")
    interruptions = Integer(default=0, description="Interruptions",
                            hint="How many times the worker running it stopped before it finished "
                                 "(a restart, a deploy). Not counted as attempts.")
    lease_until = Datetime(description="Lease Expires")
    started_at = Datetime(description="Started")
    finished_at = Datetime(description="Finished")
    duration = Float(description="Duration (s)")
    error = Text(description="Error")
    held_reason = Char(max_length=255, description="Waiting Because",
                       hint="Why the runner last handed it back unstarted. It runs once that is over.")
    traceback = Text(description="Traceback")
    user = ManyToOne("User", related_name="background_jobs", on_delete="SET NULL", description="Runs As")
    company_ids = JSON(description="Selected Companies")
    acting_company = Integer(nullable=True, description="Acting Company")
    elevated = Boolean(default=False, description="Elevated")
    system = Boolean(default=False, description="System")
    progress_task = Char(max_length=64, description="Progress Task")
    progress_model = Char(max_length=255, description="Progress Model")
    progress_record = Integer(nullable=True, description="Progress Record")
    cron = ManyToOne("CronJob", related_name="runs", on_delete="CASCADE", index=True,
                     description="Scheduled Job")

    def progress_result(self):
        """The action result that shows this job's progress (it must have been queued with a
        title): the page shows it in place, anywhere else a toast follows it to its end."""
        return {"type": "progress", "task": self.progress_task}

    async def action_retry(self):
        """Put a failed job back on the queue with its attempts restored."""
        if self.state != FAILED:
            raise UserError(t("Only a failed job can be retried."))
        if self.cron_id:
            # A scheduled job's methods are not written to be repeated; it runs again on its
            # schedule, or from Run Now on the scheduled job.
            raise UserError(t("A run of a scheduled job is not retried. Use Run Now on the scheduled job."))
        await self.update(state=QUEUED, attempts=0, error=None, traceback=None,
                          run_after=utc_now(), finished_at=None)
        wake_after_commit(env_ctx.get())
        return {"type": "notify", "color": "green", "title": t("Queued"),
                "message": t("{job} is back on the queue.", job=self.name)}

    async def action_retry_failed(cls, records):
        """Retry the ticked jobs that failed — after an update that failed several at once.
        A job that did not fail, or a scheduled job's run, is left as it is and counted."""
        retry = [job for job in records if job.state == FAILED and not job.cron_id]
        if retry:
            await cls.update(retry, state=QUEUED, attempts=0, error=None, traceback=None,
                             run_after=utc_now(), finished_at=None)
            wake_after_commit(env_ctx.get())
        message = t_plural("{count} job is back on the queue.", "{count} jobs are back on the queue.",
                           count=len(retry))
        left = len(records) - len(retry)
        if left:
            message += " " + t_plural(
                "{count} was left as it is: only a failed job that is not a scheduled run is retried.",
                "{count} were left as they are: only a failed job that is not a scheduled run is retried.",
                count=left)
        return {"type": "notify", "color": "green" if retry and not left else "orange",
                "title": t("Retry"), "message": message}

    async def cron_prune(cls):
        """Forget finished jobs: done ones after three days, failed ones after thirty."""
        # One statement each, not a fetch-then-delete: a busy database finishes tens of thousands
        # of jobs a day, and nothing hangs off a finished one.
        conn = env_ctx.get().conn
        await cls.flush()
        await conn.execute(
            "DELETE FROM backgroundjob WHERE state = $1 AND finished_at < now() AT TIME ZONE 'UTC' - interval '3 days'",
            DONE)
        await conn.execute(
            "DELETE FROM backgroundjob WHERE state = $1 AND finished_at < now() AT TIME ZONE 'UTC' - interval '30 days'",
            FAILED)

    async def cron_report_failures(cls):
        """Once a day, tell the administrators what went wrong in the background — the jobs that
        failed in the last day, and any held back for more than a day — and nothing on a day when
        nothing did. One message, however many jobs: it names a few and counts the rest, and is
        posted on the newest of them, so opening the notification opens a job and its error.
        Returns how many jobs it reported."""
        since = utc_now() - _HELD_TOO_LONG
        failed = await cls.filter(Q(state=FAILED) & Q(finished_at__gte=since)).order_by("finished_at DESC").all()
        held = await cls.filter(
            Q(state=QUEUED) & Q(held_reason__isnull=False) & Q(created_date__lt=since)).order_by("id DESC").all()
        if not failed and not held:
            return 0
        admins = await get_model("User").filter(Q(groups__identifier="core_admin")).all()
        admins = [u for u in admins if u.id not in SYSTEM_USER_IDS and u.contact_id]
        if not admins:
            return 0
        contacts = []
        for admin in admins:
            await admin.fetch_related("contact")
            contacts.append(admin.contact)

        paragraphs = []
        if failed:
            paragraphs.append(t_plural(
                "{count} background job failed in the last day: {jobs}.",
                "{count} background jobs failed in the last day: {jobs}.",
                count=len(failed), jobs=summarize_list([j.name for j in failed])))
        if held:
            reasons = summarize_list(sorted({j.held_reason for j in held}))
            paragraphs.append(t_plural(
                "{count} background job has been waiting for more than a day: {reasons}",
                "{count} background jobs have been waiting for more than a day: {reasons}",
                count=len(held), reasons=reasons))
        paragraphs.append(t("Each job's error is on the job. They are all listed under Settings → "
                            "Developer → Background Jobs."))
        anchor = failed[0] if failed else held[0]
        await get_model("Message").create_message(
            body="".join(f"<p>{escape(text)}</p>" for text in paragraphs),
            subject=t("Background jobs need attention"), author=None, message_type="Note",
            model="BackgroundJob", document=anchor.id, contacts=[], attachments=[], send=False,
            notify=contacts)
        return len(failed) + len(held)
