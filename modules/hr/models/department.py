from fullfinity.engine.base import *


class Department(Model):
    """An organizational unit. Departments form a tree via ``parent`` (the
    hierarchy primitive maintains an indexed ``parent_path`` + cycle guard), and
    each carries an optional manager. A cost-center link is added by a separate
    bridge when ``cost_center`` is installed — base ``hr`` does not depend on it."""

    _verbose_name = "Department"
    _parent_field = "parent"
    _order_by = ["complete_name ASC"]

    name = Char(max_length=255, required=True, description="Department Name")
    active = Boolean(default=True, description="Active")
    parent = ManyToOne(
        "Department",
        related_name="child_departments",
        on_delete="SET NULL",
        description="Parent Department",
    )
    # Parent-qualified display name ("Sales / EMEA"), so same-named units at
    # different levels stay distinguishable. Re-propagates on rename/reparent.
    complete_name = Char(
        max_length=1024,
        calculate="compute_complete_name",
        store=True,
        description="Full Name",
    )
    manager = ManyToOne(
        "Employee",
        related_name="managed_departments",
        on_delete="SET NULL",
        description="Department Manager",
    )
    employees = OneToMany("Employee", related_name="department", description="Members")
    member_count = Integer(
        calculate="compute_member_count",
        store=False,
        description="Members",
    )
    company = ManyToOne(
        "Company",
        related_name="departments",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    @Model.calculate("name", "parent", "parent__complete_name")
    async def compute_complete_name(self):
        for record in self:
            await record.fetch_related("parent")
            if record.parent:
                parent_name = record.parent.complete_name or record.parent.name or ""
                record.complete_name = f"{parent_name} / {record.name}" if parent_name else record.name
            else:
                record.complete_name = record.name or ""

    @Model.calculate("employees")
    async def compute_member_count(self):
        for record in self:
            await record.fetch_related("employees")
            record.member_count = len(record.employees or [])
