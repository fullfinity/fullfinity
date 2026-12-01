# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProjectTimesheet(Model):
    """Projects' extension of the shared Timesheet: the task (and its project) the time
    was logged against. Time-on-task is the source of truth for a task's actual effort
    (the task's `actual_hours` rolls up from these)."""

    __inherit__ = "Timesheet"

    task = ManyToOne(
        "ProjectTask",
        related_name="timesheets",
        description="Task",
        on_delete="CASCADE",
    )
    # Denormalized from the task for grouping/reporting; auto-derived.
    project = ManyToOne(
        "Project",
        related_name="timesheets",
        description="Project",
        related_field="task__project",
        on_delete="CASCADE",
    )

    # Time logged against a task belongs to that task's project's company (it bills that
    # project), not the logging user's — so override the base user-company default to derive
    # from the task's project. Task-less (payroll) time keeps the base fallback. `task_id` is
    # set when this default runs (vals are applied before defaults).
    company = ManyToOne(
        "Company",
        related_name="timesheets",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: self._default_company(),
    )

    async def _default_company(self):
        if self.task_id:
            await self.fetch_related("task", "task__project", "task__project__company")
            if self.task and self.task.project and self.task.project.company:
                return self.task.project.company
        return await get_user_company(self)

    async def _work_labels(cls, records):
        """Time logged on a task is named "Task — Project"."""
        labels = await super()._work_labels(records)
        for record in records:
            if record.id in labels or not record.task_id:
                continue
            await record.fetch_related("task", "task__project")  # delegates to the whole page
            project = record.task.project
            labels[record.id] = f"{record.task.name} — {project.name}" if project else record.task.name
        return labels
