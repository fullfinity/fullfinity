# SPDX-License-Identifier: Apache-2.0
from datetime import timedelta

from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.Q import Count, DateTrunc


class ProjectsOverview(Model):
    """Projects at a glance — a transient dashboard of active projects, the open task
    load, what's overdue and upcoming milestones, with click-through to the underlying
    records. Values are computed on load (transient models don't persist)."""

    _verbose_name = "Projects Overview"
    _transient = True

    # --- delivery KPIs ---
    active_projects = Integer(description="Active Projects", store=False)
    open_tasks = Integer(description="Open Tasks", store=False)
    overdue_tasks = Integer(description="Overdue Tasks", store=False)
    upcoming_milestones = Integer(description="Upcoming Milestones", store=False)

    # --- charts ---
    tasks_trend = JSON(description="Tasks Created", store=False)
    tasks_by_stage = JSON(description="Open Tasks by Stage", store=False)

    # --- lists ---
    overdue_list = JSON(description="Overdue Tasks", store=False)
    milestones_list = JSON(description="Upcoming Milestones", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        env = env_ctx.get()
        metrics = await cls._compute(env, company_ids=env.active_company_ids)
        defaults.update(metrics)
        return defaults

    async def _compute(cls, env, company_ids=None):
        Project = get_model("Project")
        Task = get_model("ProjectTask")
        Milestone = get_model("ProjectMilestone")

        today = await company_today()

        proj_cid = Q(company__id__in=company_ids) if company_ids else Q()
        task_cid = Q(project__company__id__in=company_ids) if company_ids else Q()
        open_task = Q(stage__is_done=False) & Q(stage__is_cancelled=False)

        m = {}
        m["active_projects"] = await Project.filter(
            proj_cid & Q(state__in=["Planning", "In Progress", "On Hold"])
        ).count()
        m["open_tasks"] = await Task.filter(task_cid & open_task).count()
        m["overdue_tasks"] = await Task.filter(task_cid & open_task & Q(deadline__lt=today)).count()
        m["upcoming_milestones"] = await Milestone.filter(
            task_cid & Q(is_reached=False) & Q(deadline__gte=today)
        ).count()

        m["tasks_trend"] = await cls._trend(today, company_ids)
        m["tasks_by_stage"] = await cls._by_stage(company_ids)

        m["overdue_list"] = await cls._overdue_list(env, today, company_ids)
        m["milestones_list"] = await cls._milestones_list(env, today, company_ids)
        return m

    async def _trend(cls, today, company_ids):
        # Read through the ORM, so a user limited to some projects' tasks counts only those,
        # and a task's day is the company's day it was created on (the bounds and DateTrunc
        # alike — a day compared with a date-and-time field is the company's).
        start = today - timedelta(days=29)
        task_cid = Q(project__company__id__in=company_ids) if company_ids else Q()
        rows = await (
            get_model("ProjectTask")
            .filter(
                task_cid
                & Q(created_date__gte=start)
                & Q(created_date__lt=today + timedelta(days=1))
            )
            .order_by()
            .annotate(day=DateTrunc("day", "created_date"), total=Count("id"))
            .group_by("day")
            .all()
        )
        by_day = {row["day"].date(): int(row["total"]) for row in rows if row["day"]}
        data = []
        for i in range(29, -1, -1):
            day = today - timedelta(days=i)
            data.append({"day": format_localized(day, "%d %b"), "Tasks": by_day.get(day, 0)})
        return data

    async def _by_stage(cls, company_ids):
        task_cid = Q(project__company__id__in=company_ids) if company_ids else Q()
        rows = await (
            get_model("ProjectTask")
            .filter(task_cid & Q(stage__is_done=False) & Q(stage__is_cancelled=False))
            .order_by()
            .annotate(count=Count("id"))
            .group_by("stage__id")
            .all()
        )
        counts = {row["stage__id"]: int(row["count"]) for row in rows if row["stage__id"]}
        stages = await get_model("ProjectTaskStage").filter(Q(id__in=list(counts))).all() if counts else []
        # Projects carry their own stages, so several share a name ("In Progress"): the
        # chart shows one bar per name at its place in the sequence, as it always has.
        by_name = {}
        for stage in stages:
            key = (stage.sequence, stage.name)
            by_name[key] = by_name.get(key, 0) + counts[stage.id]
        return [
            {"stage": name, "Count": count}
            for (sequence, name), count in sorted(by_name.items(), key=lambda item: item[0][0])
            if count
        ]

    async def _overdue_list(cls, env, today, company_ids):
        Task = get_model("ProjectTask")
        task_cid = Q(project__company__id__in=company_ids) if company_ids else Q()
        open_task = Q(stage__is_done=False) & Q(stage__is_cancelled=False)
        tasks = (
            await Task.filter(task_cid & open_task & Q(deadline__lt=today))
            .prefetch_related("project")
            .order_by("deadline ASC")
            .limit(10)
            .all()
        )
        return [
            {
                "id": t.id,
                "name": t.name,
                "project": t.project.name if t.project else "—",
                "deadline": format_localized(t.deadline, "%d %b %Y") if t.deadline else "—",
            }
            for t in tasks
        ]

    async def _milestones_list(cls, env, today, company_ids):
        Milestone = get_model("ProjectMilestone")
        task_cid = Q(project__company__id__in=company_ids) if company_ids else Q()
        milestones = (
            await Milestone.filter(task_cid & Q(is_reached=False) & Q(deadline__gte=today))
            .prefetch_related("project")
            .order_by("deadline ASC")
            .limit(10)
            .all()
        )
        return [
            {
                "id": ms.id,
                "name": ms.name,
                "project": ms.project.name if ms.project else "—",
                "deadline": format_localized(ms.deadline, "%d %b %Y") if ms.deadline else "—",
            }
            for ms in milestones
        ]

    # === quick actions ===
    async def action_open_task(self, item_id=None, **kwargs):
        """Open the task behind a row of the overview lists."""
        if not item_id:
            raise UserError("No task specified.")
        return await get_action(identifier="project_task_action", model="ProjectTask", record_id=item_id)

    async def action_open_milestone(self, item_id=None, **kwargs):
        """Open the milestone behind a row of the overview lists."""
        if not item_id:
            raise UserError("No milestone specified.")
        return await get_action(identifier="project_milestone_action", model="ProjectMilestone", record_id=item_id)

    async def action_new_project(self):
        return await get_action(identifier="project_action", model="Project", record_id="new")

    async def action_view_projects(self):
        return await get_action(
            identifier="project_action",
            global_filter="Q(state__in=['Planning', 'In Progress', 'On Hold'])",
        )

    async def action_view_open_tasks(self):
        return await get_action(
            identifier="project_task_action",
            global_filter="Q(stage__is_done=False) & Q(stage__is_cancelled=False)",
        )

    async def action_view_overdue(self):
        return await get_action(
            identifier="project_task_action",
            global_filter="Q(stage__is_done=False) & Q(stage__is_cancelled=False) & Q(deadline__lt=D('today'))",
        )

    async def action_view_milestones(self):
        return await get_action(identifier="project_milestone_action", global_filter="Q(is_reached=False)")
