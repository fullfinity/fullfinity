from fullfinity.engine.base import *


class Project(Model):
    _verbose_name = "Project"
    _order_by = ["sequence ASC", "name ASC"]
    _collaborate = True
    _track = True

    name = Char(max_length=255, required=True, index=True, description="Project Name")
    identifier = Char(max_length=100, unique=True, description="Reference")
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
    manager = ManyToOne("User", related_name="managed_projects", description="Project Manager", on_delete="SET NULL")
    members = ManyToMany("User", through="FkProjectMember", related_name="projects", description="Team Members")

    # Organization
    company = ManyToOne("Company", related_name="projects", description="Company", on_delete="CASCADE")
    contact = ManyToOne("Contact", related_name="projects", description="Customer", on_delete="SET NULL")

    # Computed
    task_count = Integer(calculate="compute_task_count", store=False, description="Tasks")
    progress = Float(calculate="compute_progress", store=False, description="Progress %")
    total_hours = Float(
        calculate="compute_total_hours",
        store=False,
        description="Logged Hours",
        hint="Total hours logged across the project's tasks (effort/cost basis).",
    )

    milestones = OneToMany(
        "ProjectMilestone",
        related_name="project",
        description="Milestones",
    )

    # Color for Gantt/Kanban
    color = Char(max_length=7, description="Color")

    @Model.calculate("tasks")
    async def compute_total_hours(self):
        Task = get_model("ProjectTask")
        for record in self:
            if not record.id:
                record.total_hours = 0
                continue
            tasks = await Task.filter(project__id__eq=record.id).all()
            record.total_hours = sum(t.actual_hours or 0 for t in tasks)

    @Model.calculate("tasks")
    async def compute_task_count(self):
        """Get task count using efficient COUNT query instead of fetching all tasks."""
        for record in self:
            if record.id:
                Task = get_model("ProjectTask")
                record.task_count = await Task.filter(project__id__eq=record.id).count()
            else:
                record.task_count = 0

    @Model.calculate("tasks", "tasks.progress")
    async def compute_progress(self):
        for record in self:
            await record.fetch_related("tasks")
            tasks = record.tasks or []
            if not tasks:
                record.progress = 0
            else:
                total = sum(t.progress or 0 for t in tasks)
                record.progress = round(total / len(tasks), 1)


class FkProjectMember(Model):
    _verbose_name = "Project Member"

    project = ManyToOne("Project", related_name="member_links", on_delete="CASCADE")
    user = ManyToOne("User", related_name="project_member_links", on_delete="CASCADE")
    role = Selection(choices=["Member", "Lead", "Consultant"], default="Member", max_length=50, description="Role")
