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
        calculate="compute_task_progress",
        store=False,
    )
    done_task_count = Integer(
        default=0,
        description="Done Tasks",
        calculate="compute_task_progress",
        store=False,
    )

    @Model.calculate("tasks")
    async def compute_task_progress(self):
        Task = get_model("ProjectTask")
        for record in self:
            if not record.id:
                record.task_count = 0
                record.done_task_count = 0
                continue
            tasks = await Task.filter(milestone=record.id).prefetch_related("stage").all()
            record.task_count = len(tasks)
            record.done_task_count = sum(1 for t in tasks if t.stage and t.stage.is_done)

    async def action_mark_reached(self):
        from datetime import date

        await self.update(is_reached=True, reached_date=date.today())
