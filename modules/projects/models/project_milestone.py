# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.base import *


class ProjectMilestone(Model):
    """A target date on a project that groups tasks toward a deliverable."""

    _verbose_name = "Milestone"
    _order_by = ["deadline ASC", "id ASC"]

    name = Char(max_length=200, required=True, description="Milestone")
    project = ManyToOne(
        "Project",
        related_name="milestones",
        required=True,
        description="Project",
        on_delete="CASCADE",
    )
    deadline = Date(description="Target Date")
    is_reached = Boolean(default=False, description="Reached")
    reached_date = Date(description="Reached On")

    tasks = OneToMany(
        "ProjectTask",
        related_name="milestone",
        description="Tasks",
    )

    task_count = Integer(
        default=0,
        description="Tasks",
        aggregate=Count("tasks"),
        store=False,
    )
    done_task_count = Integer(
        default=0,
        description="Done Tasks",
        calculate="compute_task_progress",
        store=False,
    )

    @Model.calculate("tasks", "tasks__stage")
    async def compute_task_progress(self):
        """Done tasks per milestone.

        `task_count` is an `aggregate=Count("tasks")` — resolved in the query. This one
        cannot be: "done" is the STAGE's `is_done`, and an aggregate's filter may only
        test the counted row's own columns (a FILTER clause has nowhere to put a join).
        So the tasks are loaded for the whole page — one query per level, not one per
        milestone — and counted in memory.
        """
        for record in self:
            record.done_task_count = sum(
                1 for t in (record.tasks or []) if t.stage and t.stage.is_done
            )

    async def update(cls, records, **vals):
        # "Reached On" follows "Reached" however it is set — the button, the switch on the
        # form, or an import. Only the button used to stamp it, so ticking the switch left a
        # reached milestone with no date, and unticking one kept the date it no longer had.
        if "is_reached" in vals:
            if not vals["is_reached"]:
                vals["reached_date"] = None
            elif "reached_date" not in vals:
                # Stamp only the ones being reached now; one already reached keeps its date.
                undated = [r for r in records if not r.reached_date]
                for milestone in undated:  # each on its own project's company's day
                    await super().update([milestone], reached_date=await milestone._company_today())
        return await super().update(records, **vals)

    async def action_mark_reached(self):
        await self.update(is_reached=True, reached_date=await self._company_today())

    async def _company_today(self):
        await self.fetch_related("project")
        return await company_today(self.project.company_id if self.project else None)

    async def action_view_tasks(self):
        """Open the tasks that lead to this milestone — and add more to it."""
        return await get_action(
            identifier="project_task_action",
            global_filter=f"Q(milestone__id={self.id})",
            replace_filter=True,
            ctx={"default_milestone": self.id, "default_project": self.project_id},
        )
