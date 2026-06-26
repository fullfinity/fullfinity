from fullfinity.engine.base import *
from datetime import date


class ProjectTaskStage(Model):
    _verbose_name = "Task Stage"
    _order_by = ["sequence ASC"]

    name = Char(max_length=100, required=True, description="Stage Name")
    identifier = Char(max_length=100, unique=True, description="Identifier")
    sequence = Integer(default=10)
    fold = Boolean(default=False, description="Folded in Kanban")

    # Semantic flags
    is_done = Boolean(default=False, description="Is Done Stage")
    is_cancelled = Boolean(default=False, description="Is Cancelled Stage")


class ProjectTask(Model):
    _verbose_name = "Task"
    _order_by = ["sequence ASC", "planned_start ASC"]
    _collaborate = True
    _track = True
    _collaborate_contact = ["assigned_user"]

    name = Char(max_length=255, required=True, index=True, description="Task Name")
    sequence = Integer(default=10)
    description = Text(description="Description")

    # Project relationship
    project = ManyToOne(
        "Project",
        related_name="tasks",
        required=True,
        description="Project",
        on_delete="CASCADE",
    )

    # Stage for Kanban
    stage = ManyToOne(
        "ProjectTaskStage",
        related_name="tasks",
        description="Stage",
        on_delete="SET NULL",
    )

    # Dates for Gantt
    planned_start = Date(description="Planned Start")
    planned_end = Date(description="Planned End")

    # Progress for Gantt bar fill
    progress = Float(default=0, min_value=0, max_value=100, description="Progress %")

    # Priority
    priority = Selection(
        choices=["Low", "Normal", "High", "Urgent"], default="Normal", max_length=20, description="Priority"
    )

    # Assignment
    assigned_user = ManyToOne("User", related_name="assigned_tasks", description="Assigned To", on_delete="SET NULL")

    # Dependencies for Gantt arrows (ManyToMany to self)
    depends_on = ManyToMany(
        "ProjectTask",
        through="FkTaskDependency",
        through_fields=("task", "depends_on_task"),
        related_name="dependents",
        description="Dependencies",
    )

    # Typed dependency list for the Gantt: [{id, type}]. The M2M only yields the
    # related tasks (no link type), so this reads the through records to carry the
    # FS/SS/FF/SF type the Gantt needs to draw the right arrow.
    gantt_dependencies = JSON(
        description="Gantt Dependencies",
        calculate="compute_gantt_dependencies",
        store=False,
    )

    # Time tracking
    estimated_hours = Float(default=0, description="Estimated Hours")
    # Actual effort rolls up from logged timesheets (read-only in the UI).
    actual_hours = Float(
        default=0,
        calculate="compute_actual_hours",
        store=True,
        description="Actual Hours",
    )
    timesheets = OneToMany(
        "ProjectTimesheet",
        related_name="task",
        description="Timesheets",
    )

    # Sub-tasks (self-referential parent/child)
    parent_task = ManyToOne(
        "ProjectTask",
        related_name="subtasks",
        description="Parent Task",
        on_delete="CASCADE",
        hint="If set, this is a sub-task of the parent.",
    )
    subtask_count = Integer(
        default=0,
        description="Sub-tasks",
        calculate="compute_subtask_count",
        store=False,
    )

    # Milestone this task belongs to
    milestone = ManyToOne(
        "ProjectMilestone",
        related_name="tasks",
        description="Milestone",
        on_delete="SET NULL",
    )

    # Commitment date / SLA
    deadline = Date(description="Deadline", hint="Committed due date (SLA).")
    is_overdue = Boolean(
        default=False,
        description="Overdue",
        calculate="compute_is_overdue",
        store=False,
        hint="Past the deadline and not in a Done/Cancelled stage.",
    )

    # Color override for Gantt
    color = Char(max_length=7, description="Color")

    @Model.calculate()
    async def compute_subtask_count(self):
        Task = get_model("ProjectTask")
        for record in self:
            record.subtask_count = await Task.filter(parent_task=record.id).count() if record.id else 0

    async def _would_cycle(self, depends_on_id):
        """True if depends_on_id already (transitively) depends on this task, so
        adding self→depends_on_id would close a loop."""
        Link = get_model("FkTaskDependency")
        seen = set()
        stack = [depends_on_id]
        while stack:
            cur = stack.pop()
            if cur == self.id:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            for link in await Link.filter(task=cur).all():
                await link.fetch_related("depends_on_task")
                if link.depends_on_task:
                    stack.append(link.depends_on_task.id)
        return False

    async def gantt_add_dependency(self, depends_on=None, dependency_type="Finish to Start"):
        """Create (or retype) a dependency: this task depends on `depends_on`.
        Used by the Gantt's connector-drag / type menu."""
        if not depends_on or depends_on == self.id:
            raise UserError("Invalid dependency target.")
        if await self._would_cycle(depends_on):
            raise UserError("That would create a circular dependency.")
        Link = get_model("FkTaskDependency")
        existing = await Link.filter(task=self.id, depends_on_task=depends_on).first()
        if existing:
            await existing.update(dependency_type=dependency_type)
        else:
            await Link.create(
                task=self.id,
                depends_on_task=depends_on,
                dependency_type=dependency_type,
            )
        return True

    async def gantt_remove_dependency(self, depends_on=None):
        """Remove the dependency this task has on `depends_on` (Gantt arrow delete)."""
        Link = get_model("FkTaskDependency")
        link = await Link.filter(task=self.id, depends_on_task=depends_on).first()
        if link:
            await link.delete()
        return True

    @Model.calculate("dependency_links")
    async def compute_gantt_dependencies(self):
        for record in self:
            await record.fetch_related("dependency_links")
            result = []
            for link in record.dependency_links or []:
                await link.fetch_related("depends_on_task")
                if link.depends_on_task:
                    result.append(
                        {
                            "id": link.depends_on_task.id,
                            "type": link.dependency_type or "Finish to Start",
                        }
                    )
            record.gantt_dependencies = result

    @Model.calculate("deadline", "stage")
    async def compute_is_overdue(self):
        today = date.today()
        for record in self:
            overdue = False
            if record.deadline and record.deadline < today:
                await record.fetch_related("stage")
                done = record.stage and (record.stage.is_done or record.stage.is_cancelled)
                overdue = not done
            record.is_overdue = overdue

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)

        # Set default stage to first stage
        if not defaults.get("stage"):
            Stage = get_model("ProjectTaskStage")
            first_stage = await Stage.filter().order_by("sequence ASC").first()
            if first_stage:
                defaults["stage"] = first_stage.id

        return defaults

    @Model.calculate("timesheets", "timesheets__hours")
    async def compute_actual_hours(self):
        for record in self:
            await record.fetch_related("timesheets")
            record.actual_hours = sum(t.hours or 0 for t in (record.timesheets or []))

    @Model.ui_effect("stage")
    async def on_stage_change(self):
        if self.stage:
            await self.fetch_related("stage")
            if self.stage.is_done:
                self.progress = 100

    async def action_mark_done(self):
        """Mark task as done"""
        Stage = get_model("ProjectTaskStage")
        done_stage = await Stage.filter(is_done=True).first()
        if done_stage:
            self.stage = done_stage
            self.progress = 100
            await self.save()


class FkTaskDependency(Model):
    _verbose_name = "Task Dependency"
    _unique_together = [("task", "depends_on_task")]

    task = ManyToOne("ProjectTask", related_name="dependency_links", on_delete="CASCADE")
    depends_on_task = ManyToOne("ProjectTask", related_name="dependent_links", on_delete="CASCADE")
    dependency_type = Selection(
        choices=["Finish to Start", "Start to Start", "Finish to Finish", "Start to Finish"],
        default="Finish to Start",
        max_length=30,
        description="Type",
    )
