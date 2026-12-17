# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.base import *


class Project(Model):
    _verbose_name = "Project"
    _global_search = True
    _order_by = ["sequence ASC", "name ASC"]
    _collaborate = True
    _track = True
    _follow_fields = ["manager", "members"]  # the PM and team members follow the project
    # A completed or cancelled project is closed; Reopen is the way back, and clears the
    # actual end in the same move. Board placement (sequence, colour) stays free — dragging
    # a closed card is arranging the board, not editing the project.
    _controlled_edits = [{
        "rows": False,
        "id": "project_closed",
        "condition": "Q(state__in=['Completed', 'Cancelled'])",
        "exclusions": ["state", "actual_end", "sequence", "color"],
        "message": "This project is closed. Reopen it to make changes.",
    }]

    name = Char(max_length=255, required=True, index=True, description="Project Name")
    # The record's stable cross-reference key — what data files link records by, and what
    # the engine auto-stamps (`Project_<uuid>`) when nothing supplies one. NOT a business
    # reference number: it was labelled one, put on the form with a "REF-001" placeholder,
    # and showed seeded projects their data-file key. Editing it breaks every file that
    # cross-references the record, and nothing reports that. Keep it off forms.
    # (It is the engine's own `identifier`. A narrower redeclaration here never took effect —
    # project_invoicing extends Project, and composition kept the engine's copy — so the
    # live column is the engine's 255; declaring 100 now would narrow it.)
    sequence = Integer(default=10)
    description = Text(description="Description")

    # Status
    state = Selection(
        choices=["Planning", "In Progress", "On Hold", "Completed", "Cancelled"],
        default="Planning",
        max_length=50,
        description="Status",
    )

    # Dates
    planned_start = Date(description="Planned Start")
    planned_end = Date(description="Planned End")
    actual_start = Date(description="Actual Start")
    actual_end = Date(description="Actual End")

    # Team
    manager = ManyToOne(
        "User",
        related_name="managed_projects",
        description="Project Manager",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )
    members = ManyToMany(
        "User",
        through="FkProjectMember",
        related_name="projects",
        description="Team Members",
        filter="Q(groups__identifier='core_internal')",
    )

    # Organization
    company = ManyToOne("Company", related_name="projects", description="Company", on_delete="CASCADE", required=True, default=lambda self: get_user_company(self))
    email_alias = Char(
        max_length=100,
        description="Email Alias",
        hint="Email to it becomes a task in the project. 'website' takes website@ any domain your "
        "mailboxes receive; write a full address (website@acme.com) when several companies share "
        "one mailbox.",
    )
    # The EmailRoute kept in sync with email_alias (EmailRoute.sync_alias).
    email_route = ManyToOne(
        "EmailRoute",
        related_name="projects",
        description="Email Route",
        on_delete="SET NULL",
    )
    contact = ManyToOne(
        "Contact",
        related_name="projects",
        description="Customer",
        on_delete="SET NULL",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
    )

    # Computed
    # Both resolve for the whole page in one grouped query. They each used to issue a
    # query PER RECORD — a list of 50 projects paid 100 round trips to show two columns.
    task_count = Integer(aggregate=Count("tasks"), store=False, description="Tasks")
    progress = Float(calculate="compute_progress", store=False, description="Progress %")
    total_hours = Float(
        aggregate=Sum("tasks__actual_hours"),
        store=False,
        description="Logged Hours",
        hint="Total hours logged across the project's tasks (effort/cost basis).",
    )

    milestones = OneToMany(
        "ProjectMilestone",
        related_name="project",
        description="Milestones",
        clone=True,
    )

    # Display color for Kanban / timeline
    color = Char(max_length=7, description="Color")



    async def action_view_tasks(self):
        """Open this project's task board.

        `default_project` is what makes the board this project's own: the kanban resolves
        `group_scope: project` against it, so the lanes are this project's stages plus the
        shared ones rather than every stage in the install — and a task created on the
        board lands in this project without anyone picking it.
        """
        return await get_action(
            identifier="project_task_action",
            global_filter=f"Q(project__id={self.id})",
            replace_filter=True,
            ctx={"default_project": self.id},
        )

    async def action_open_project(self):
        """Open this project's own record — its manager, customer, schedule and team.

        Reachable from the card's ⋮ menu because the card itself opens the task board: once
        clicking goes to the work, the project's own fields need a door of their own.
        """
        # By IDENTIFIER, not `model=`. With a `record_id` given, `model=` resolves no action
        # at all, so the views come from whatever the model composition offers rather than
        # from this action's own `form_identifier`.
        return await get_action(identifier="project_action", record_id=self.id)

    # === Status ===
    # The status is shown as the form's ribbon, and a ribbon is read, not edited — so these
    # buttons are the only way it moves. Before them no screen could change it at all: a
    # project stayed "Planning" for ever, and the Overview's "Active Projects" counted every
    # project ever created. Each transition also stamps the actual date it stands for.
    async def _move_status(self, allowed, state, **vals):
        if self.state not in allowed:
            raise UserError(t("This project is {state}, so it cannot be moved that way.", state=t(self.state)))
        await self.update(state=state, **vals)

    async def action_start(self):
        """Planning or On Hold → In Progress; the first start records the actual start."""
        vals = {} if self.actual_start else {"actual_start": await company_today(self.company_id)}
        await self._move_status(("Planning", "On Hold"), "In Progress", **vals)

    async def action_put_on_hold(self):
        await self._move_status(("Planning", "In Progress"), "On Hold")

    async def action_complete(self):
        """Finish the project; records the actual end."""
        await self._move_status(("In Progress", "On Hold"), "Completed", actual_end=await company_today(self.company_id))

    async def action_cancel(self):
        await self._move_status(("Planning", "In Progress", "On Hold"), "Cancelled")

    async def action_reopen(self):
        """Back to work after Completed or Cancelled — it is no longer finished, so the
        actual end goes."""
        await self._move_status(("Completed", "Cancelled"), "In Progress", actual_end=None)

    @Model.calculate("tasks", "tasks__progress")
    async def compute_progress(self):
        for record in self:
            tasks = record.tasks or []
            if not tasks:
                record.progress = 0
            else:
                total = sum(t.progress or 0 for t in tasks)
                record.progress = round(total / len(tasks), 1)

    async def create(cls, records):
        result = await super().create(records)
        for owner in result:
            if owner.email_alias:
                await owner._sync_project_alias()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "email_alias" in vals:
            for owner in records:
                await owner._sync_project_alias()
        return result

    async def _sync_project_alias(self):
        """Mail to the alias creates a task in this project (EmailRoute.sync_alias)."""
        await get_model("EmailRoute").sync_alias(self, "ProjectTask", {"project": self.id})


class FkProjectMember(Model):
    _verbose_name = "Project Member"

    project = ManyToOne("Project", related_name="member_links", on_delete="CASCADE")
    user = ManyToOne("User", related_name="project_member_links", on_delete="CASCADE")
    role = Selection(choices=["Member", "Lead", "Consultant"], default="Member", max_length=50, description="Role")
