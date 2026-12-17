# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProjectTaskStage(Model):
    _verbose_name = "Task Stage"
    _order_by = ["sequence ASC"]

    name = Char(max_length=100, required=True, description="Stage Name", translate=True)
    identifier = Char(max_length=100, unique=True, description="Identifier")
    sequence = Integer(default=10)
    fold = Boolean(default=False, description="Collapsed by Default")

    # BLANK MEANS SHARED — the same convention `company` uses. A stage with no project is
    # the organisation's standard workflow and appears on every project's board; a stage
    # that names one belongs to it alone.
    #
    # This is what lets most projects run the standard set while the one that needs "Legal
    # Review" adds it to itself without putting it on everyone else's board. It also means
    # nothing had to be converted to introduce it: every stage that existed before stays
    # blank and goes on behaving exactly as it did.
    project = ManyToOne(
        "Project",
        related_name="stages",
        description="Project",
        on_delete="CASCADE",
        hint="Leave empty to offer this stage to every project.",
    )

    # Semantic flags
    is_done = Boolean(default=False, description="Done", hint="Tasks moved to this stage count as done.")
    is_cancelled = Boolean(default=False, description="Cancelled", hint="Tasks moved to this stage count as cancelled.")


class ProjectTask(Model):
    _verbose_name = "Task"
    _global_search = True
    _order_by = ["sequence ASC", "planned_start ASC"]
    _collaborate = True
    _track = True
    _follow_fields = ["assigned_user"]  # the assignee follows the task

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

    # Scheduling dates
    planned_start = Date(description="Planned Start")
    planned_end = Date(description="Planned End")

    # Completion progress
    # Reaching a done stage completes the task (compute_progress); otherwise as reported.
    progress = Float(
        min_value=0, max_value=100, description="Progress %",
        calculate="compute_progress", store=True, readonly=False,
    )

    # Priority
    priority = Selection(
        choices=["Low", "Normal", "High", "Urgent"], default="Normal", max_length=20, description="Priority"
    )

    # Assignment
    assigned_user = ManyToOne(
        "User",
        related_name="assigned_tasks",
        description="Assigned To",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )

    # Task dependencies (ManyToMany to self); the typed link drives timeline arrows
    # Time tracking
    estimated_hours = Float(default=0, description="Estimated Hours")
    # Actual effort rolls up from logged timesheets (read-only in the UI).
    actual_hours = Float(
        default=0,
        aggregate=Sum("timesheets__hours"),
        store=True,
        description="Actual Hours",
    )
    timesheets = OneToMany(
        "Timesheet",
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
        aggregate=Count("subtasks"),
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

    # Display color override
    color = Char(max_length=7, description="Color")

    @Model.calculate("deadline", "stage")
    async def compute_is_overdue(self):
        await self.fetch_related("project")
        for record in self:
            overdue = False
            if record.deadline and record.deadline < await company_today(
                record.project.company_id if record.project else None
            ):
                done = record.stage and (record.stage.is_done or record.stage.is_cancelled)
                overdue = not done
            record.is_overdue = overdue

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)

        # A new task starts in the first stage its board shows: the shared stages, plus the
        # project's own when the project is already known (opened from its board, which puts
        # `default_project` in the context). It used to take the first stage in the whole
        # install — another project's private "Intake" could land on this one's task, in a
        # lane its board does not even draw — and handed the form a bare id where a relation
        # default must be the record.
        if not defaults.get("stage"):
            # `_default_get` hands relations back as records (see CLAUDE.md, "A relation is a
            # RECORD on the form path").
            project = defaults.get("project")
            first_stage = await cls._first_stage_for(project.id if project else None)
            if first_stage:
                defaults["stage"] = first_stage

        return defaults

    async def _first_stage_for(cls, project_id):
        """The first stage, by sequence, on the board of `project_id` (shared stages only
        when no project is given)."""
        scope = Q(project__isnull=True)
        if project_id:
            scope = scope | Q(project__id=project_id)
        return await get_model("ProjectTaskStage").filter(scope).order_by("sequence ASC", "id ASC").first()

    async def _done_stage(self):
        """The stage that closes THIS task: its project's own done stage if it has one,
        else the shared one. Never another project's private stage."""
        Stage = get_model("ProjectTaskStage")
        own = await Stage.filter(Q(is_done=True) & Q(project__id=self.project_id)).order_by("sequence ASC").first()
        if own:
            return own
        return await Stage.filter(Q(is_done=True) & Q(project__isnull=True)).order_by("sequence ASC").first()

    async def action_view_subtasks(self):
        """Open this task's sub-tasks — and add new ones under it.

        The parent picker lives on the CHILD, so without this a parent task said nothing
        about what it had been broken into: the count existed, no screen showed it.
        """
        return await get_action(
            identifier="project_task_action",
            global_filter=f"Q(parent_task__id={self.id})",
            replace_filter=True,
            ctx={"default_parent_task": self.id, "default_project": self.project_id},
        )

    async def update(cls, records, **vals):
        # A task moved into a done stage is finished, however it got there. Only the form's
        # stage effect set this, so a card dragged into Done on the board — the way most
        # tasks are closed — kept whatever progress it had, and the project's progress (the
        # average of its tasks) never reached 100%. A caller that sets progress itself wins.
        if vals.get("stage") and "progress" not in vals:
            stage_ref = vals["stage"]
            stage_id = stage_ref if isinstance(stage_ref, int) else stage_ref.id
            stage = await get_model("ProjectTaskStage").filter(id=stage_id).first()
            if stage and stage.is_done:
                vals["progress"] = 100
        return await super().update(records, **vals)

    @Model.calculate("stage")
    async def compute_progress(self):
        """A task moved into a done stage is 100% complete — dragged on the board, moved
        through the API or on the form. Any other stage keeps the progress reported."""
        await self.fetch_related("stage")
        for task in self:
            task.progress = 100 if task.stage and task.stage.is_done else task.progress

    async def action_mark_done(self):
        """Mark task as done — through `update`, so the dependency check applies here too.

        It used to assign the stage and call `save()`, which is a different door into the
        same transition: a button that skips the rule the kanban drag obeys is a rule with
        a hole in it.
        """
        done_stage = await self._done_stage()
        if done_stage:
            await self.update(stage=done_stage.id, progress=100)
