# SPDX-License-Identifier: Apache-2.0
"""Sales ↔ Projects linking.

Confirming a sale order turns its timesheet-tracked service lines into project
tasks; logged time on those tasks then flows back as the line's delivered
quantity (see timesheet_billing.py), and the order is invoiced on delivered
quantity at the line's pricelist price. This is the bridge that ties the two
domains together — base ``projects`` stays independent of ``sales``.
"""

from fullfinity.engine.base import *


# Service products whose delivery is fulfilled by logged time create a task on
# order confirmation. The two "Create Task …" modes mirror the configured
# decision: a fresh project per order, or a task in a designated project.
_TASK_TRACKING = ("Create Task in New Project", "Create Task in Existing Project")


class ProductProjectTracking(Model):
    """How a (service) product behaves when sold: does it generate project work?"""

    __inherit__ = "Product"

    service_tracking = Selection(
        choices=[
            "Manually Set Quantities",
            "Create Task in New Project",
            "Create Task in Existing Project",
        ],
        default="Manually Set Quantities",
        description="Service Tracking",
        hint=(
            "For service products: confirming a sale order line can create a project task "
            "whose logged hours become the line's delivered (invoiceable) quantity."
        ),
    )
    service_default_project = ManyToOne(
        "Project",
        related_name="default_service_products",
        on_delete="SET NULL",
        description="Default Project",
        hint="Project new tasks are created in when tracking is 'Create Task in Existing Project'.",
    )


class ProductVariantProjectTracking(Model):
    """The template's service settings, editable from the variant form.

    A sales order line points at a VARIANT, so that's the form a user reaches when they
    question how a line behaves — a template-only setting would be invisible exactly there.
    Writable related_field, matching the other template settings on this model: the setting
    belongs to the product, so every variant of it moves together.
    """

    __inherit__ = "ProductVariant"

    service_tracking = Selection(
        choices=[
            "Manually Set Quantities",
            "Create Task in New Project",
            "Create Task in Existing Project",
        ],
        description="Service Tracking",
        hint=(
            "For service products: confirming a sale order line can create a project task "
            "whose logged hours become the line's delivered (invoiceable) quantity. "
            "Shared by every variant."
        ),
        related_field="product__service_tracking",
        store=False,
        readonly=False,
    )
    service_default_project = ManyToOne(
        "Project",
        related_name="default_service_product_variants",
        on_delete="SET NULL",
        description="Default Project",
        hint="Project new tasks are created in when tracking is 'Create Task in Existing Project'. Shared by every variant.",
        related_field="product__service_default_project",
        store=False,
        readonly=False,
    )


class ProjectTaskSaleLink(Model):
    """Link a task back to the order line it delivers."""

    __inherit__ = "ProjectTask"

    sale_line = ManyToOne(
        "SaleOrderLine",
        related_name="tasks",
        on_delete="SET NULL",
        description="Sales Order Line",
        hint="The order line this task delivers; logged hours feed its delivered quantity.",
    )

    async def action_view_sale_line(self):
        """Open the order this task's line belongs to.

        A SaleOrderLine has no form of its own — it is a row on its order — so the button
        opens the ORDER. A read-only picker could do neither: it showed the line's name and
        went nowhere.
        """
        await self.fetch_related("sale_line")
        line = self.sale_line
        if not line:
            raise UserError(t("This task is not linked to a sales order line."))
        await line.fetch_related("order")
        return await get_action(identifier="sale_order_action", record_id=line.order.id)


class ProjectSaleLink(Model):
    """Link a project to the order it was created from."""

    __inherit__ = "Project"

    sale_order = ManyToOne(
        "SaleOrder",
        related_name="projects",
        on_delete="SET NULL",
        description="Sales Order",
        hint="The order this project was created from.",
    )

    async def action_view_sale_order(self):
        """Open the order this project was created from."""
        if not self.sale_order_id:
            raise UserError(t("This project was not created from a sales order."))
        return await get_action(identifier="sale_order_action", record_id=self.sale_order_id)


class SaleOrderProject(Model):
    """Create project tasks for timesheet-tracked service lines on confirmation."""

    __inherit__ = "SaleOrder"

    # The way back from an order to the work it created. A "New Project" order is linked
    # from its project (Project.sale_order); an "Existing Project" line's task lives in a
    # project that knows nothing of the order, so projects are counted through the tasks too.
    project_count = Integer(
        description="Projects", calculate="compute_project_task_counts", store=False,
    )
    project_task_count = Integer(
        description="Tasks", calculate="compute_project_task_counts", store=False,
    )

    @Model.calculate()
    async def compute_project_task_counts(self):
        """Both counts for the whole page in two grouped queries."""
        ids = [r.id for r in self if isinstance(r.id, int) and r.id > 0]
        projects = {}
        tasks = {}
        if ids:
            for project in await get_model("Project").filter(sale_order__in=ids).all():
                projects.setdefault(project.sale_order_id, set()).add(project.id)
            rows = await (
                get_model("ProjectTask").filter(sale_line__order__in=ids)
                .order_by()
                .annotate(n=Count())
                .group_by("sale_line__order__id", "project__id")
                .all()
            )
            for row in rows:
                order_id = row["sale_line__order__id"]
                tasks[order_id] = tasks.get(order_id, 0) + (row.get("n") or 0)
                if row.get("project__id"):
                    projects.setdefault(order_id, set()).add(row["project__id"])
        for record in self:
            record.project_count = len(projects.get(record.id, ()))
            record.project_task_count = tasks.get(record.id, 0)

    async def _project_ids(self):
        """This order's projects — the one it created and those its lines' tasks live in."""
        ids = {p.id for p in await get_model("Project").filter(sale_order=self.id).all()}
        for task in await get_model("ProjectTask").filter(sale_line__order=self.id).all():
            if task.project_id:
                ids.add(task.project_id)
        return sorted(ids)

    async def action_view_projects(self):
        ids = await self._project_ids()
        if not ids:
            raise UserError(t("This order has no projects."))
        if len(ids) == 1:
            return await get_action(identifier="project_action", record_id=ids[0])
        return await get_action(identifier="project_action", global_filter=f"Q(id__in={ids})")

    async def action_view_project_tasks(self):
        ids = [task.id for task in await get_model("ProjectTask").filter(sale_line__order=self.id).all()]
        if not ids:
            raise UserError(t("This order has no tasks."))
        if len(ids) == 1:
            return await get_action(identifier="project_task_action", record_id=ids[0])
        return await get_action(identifier="project_task_action", global_filter=f"Q(id__in={ids})")

    async def action_confirm(self):
        result = await super().action_confirm()
        await self._create_project_tasks()
        return result

    async def _create_project_tasks(self):
        """For each timesheet-tracked service line without a task yet, create one.

        "New Project" lines share a single project created once for this order;
        "Existing Project" lines go to the product's configured default project.
        The line is then marked Timesheets-delivered so its delivered quantity is
        owned by logged time (read-only, billed on delivered).
        """
        ProjectTask = get_model("ProjectTask")
        SaleOrderLine = get_model("SaleOrderLine")
        await self.fetch_related("lines", "contact", "company")

        new_project = None  # one project per order, created lazily on first need
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            await line.fetch_related("product_variant", "product_variant__product", "tasks")
            product = line.product_variant.product
            if not product or product.service_tracking not in _TASK_TRACKING:
                continue
            if line.tasks:
                continue  # idempotent: line already has its task

            if product.service_tracking == "Create Task in Existing Project":
                await product.fetch_related("service_default_project")
                project = product.service_default_project
                if not project:
                    raise UserError(
                        t(
                            "Product '{product_name}' creates tasks in an existing project, "
                            "but it has no Default Project configured.",
                            product_name=product.name,
                        )
                    )
            else:  # New Project — shared across this order's new-project lines
                if new_project is None:
                    new_project = await self._find_or_create_project()
                project = new_project

            # Provisioning project tasks on sale confirm is a cross-domain write the salesperson
            # has no access to — trusted side-effect of the confirm; elevate it.
            with elevate():
                await ProjectTask.create(
                    name=line.description or product.name or "Task",
                    project=project.id,
                    sale_line=line.id,
                )
            await SaleOrderLine.update([line], delivery_source="Timesheets")

    async def _find_or_create_project(self):
        """The project for this order (reused if already created)."""
        Project = get_model("Project")
        existing = await Project.filter(sale_order=self.id).first()
        if existing:
            return existing

        await self.fetch_related("contact", "company")
        title = self.name
        if self.contact:
            title = f"{self.name} — {self.contact.name}"
        # Same trusted cross-domain cascade as the task creation above; elevate the Project write.
        with elevate():
            return await Project.create(
                name=title,
                contact=self.contact.id if self.contact else None,
                company=self.company.id if self.company else None,
                sale_order=self.id,
                state="In Progress",
            )


class SaleOrderLineProject(Model):
    """A service line added to a CONFIRMED order still gets its task.

    `_create_project_tasks` runs inside `action_confirm`, so a line added afterwards had
    no task, no project, and no way for the work to reach anyone's board — while its
    delivered quantity still expected to come from logged time. The warehouse and
    purchase sides carry the same guarantee for their own demand; this is it for work.
    """

    __inherit__ = "SaleOrderLine"

    async def create(cls, records):
        lines = await super().create(records)

        for line in lines:
            await line.fetch_related("order")
            order = line.order
            if not order or order.state != "Confirmed" or line.display_type != "Product":
                continue
            # The order's own routine decides what qualifies and is idempotent per line
            # (it skips any line that already has a task), so it is safe to re-run for
            # the whole order rather than duplicating the service-tracking rules here.
            await order._create_project_tasks()

        return lines
