# SPDX-License-Identifier: Apache-2.0
"""Projects: subtasks, milestones, deadline/SLA, and the hours rollup."""

from datetime import date, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestSubtasks(TestCase):
    async def test_parent_task_and_subtask_count(self):
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")

        proj = await Project.create(name="Subtask Project")
        parent = await ProjectTask.create(name="Parent", project=proj)
        await ProjectTask.create(name="Child 1", project=proj, parent_task=parent)
        await ProjectTask.create(name="Child 2", project=proj, parent_task=parent)

        # No compute to invoke: the field is an `aggregate=`, so reading the record IS the query.
        parent = await ProjectTask.filter(id=parent.id).first()
        self.assertEqual(parent.subtask_count, 2)


class TestTaskDeadlineSLA(TestCase):
    async def test_is_overdue(self):
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        Stage = get_model("ProjectTaskStage")

        proj = await Project.create(name="SLA Project")
        open_stage = await Stage.create(name="In Progress SLA")
        done_stage = await Stage.create(name="Done SLA", is_done=True)
        past = date.today() - timedelta(days=2)

        late = await ProjectTask.create(name="Late", project=proj, stage=open_stage, deadline=past)
        await late.compute_is_overdue()
        self.assertTrue(late.is_overdue)

        late_done = await ProjectTask.create(name="Late but done", project=proj, stage=done_stage, deadline=past)
        await late_done.compute_is_overdue()
        self.assertFalse(late_done.is_overdue)  # done → not overdue

        future = await ProjectTask.create(
            name="Future", project=proj, stage=open_stage, deadline=date.today() + timedelta(days=5)
        )
        await future.compute_is_overdue()
        self.assertFalse(future.is_overdue)


class TestMilestones(TestCase):
    async def test_milestone_progress_and_reached(self):
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        ProjectMilestone = get_model("ProjectMilestone")
        Stage = get_model("ProjectTaskStage")

        proj = await Project.create(name="Milestone Project")
        open_stage = await Stage.create(name="Open MS")
        done_stage = await Stage.create(name="Done MS", is_done=True)

        ms = await ProjectMilestone.create(name="Go-live", project=proj, deadline=date.today())
        await ProjectTask.create(name="MS done", project=proj, milestone=ms, stage=done_stage)
        await ProjectTask.create(name="MS open", project=proj, milestone=ms, stage=open_stage)

        # `task_count` is an `aggregate=Count("tasks")` — reading the record IS the query.
        # `done_task_count` still has a compute (it tests the stage's `is_done`), and a
        # re-read hydrates that too.
        ms = await ProjectMilestone.filter(id=ms.id).first()
        self.assertEqual(ms.task_count, 2)
        self.assertEqual(ms.done_task_count, 1)

        await ms.action_mark_reached()
        ms = await ProjectMilestone.filter(id=ms.id).first()
        self.assertTrue(ms.is_reached)
        self.assertIsNotNone(ms.reached_date)


class TestProjectHours(TestCase):
    async def test_total_hours_rolls_up(self):
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("Timesheet")

        admin = await self.ensure_admin_user()
        proj = await Project.create(name="Hours Project")
        task = await ProjectTask.create(name="Worked task", project=proj)
        await ProjectTimesheet.create(task=task, project=proj, user=admin, date=date.today(), hours=3.0)
        await ProjectTimesheet.create(task=task, project=proj, user=admin, date=date.today(), hours=2.0)

        # An aggregate resolves as the record is read — needing to invoke a compute
        # here would mean the field arrived unresolved.
        proj = await Project.filter(id=proj.id).first()
        self.assertAlmostEqual(proj.total_hours, 5.0, places=1)


class TestStageScoping(TestCase):
    """A stage that names a project is that project's alone. A new task started its life in
    the first stage of the whole install, and Mark Done picked the first done stage of the
    whole install — either could be another project's private stage."""

    async def test_new_task_starts_in_its_boards_first_stage(self):
        Project = get_model("Project")
        Stage = get_model("ProjectTaskStage")
        ProjectTask = get_model("ProjectTask")
        other = await Project.create(name="Other Board")
        mine = await Project.create(name="My Board")
        await Stage.create(name="Other's Intake", project=other.id, sequence=-100)
        own = await Stage.create(name="My Intake", project=mine.id, sequence=-50)

        defaults = await ProjectTask._default_get({"default_project": mine.id})
        self.assertEqual(defaults["stage"].id, own.id)  # a record, not a bare id

        shared_defaults = await ProjectTask._default_get({})
        self.assertIsNone(shared_defaults["stage"].project_id)  # no project: a shared stage

    async def test_mark_done_uses_this_projects_done_stage(self):
        Project = get_model("Project")
        Stage = get_model("ProjectTaskStage")
        ProjectTask = get_model("ProjectTask")
        other = await Project.create(name="Other Done")
        mine = await Project.create(name="Mine Done")
        await Stage.create(name="Other's Shipped", project=other.id, is_done=True, sequence=-100)
        task = (await ProjectTask.create(name="Close me", project=mine.id))[0]
        await task.action_mark_done()
        task = await ProjectTask.filter(id=task.id).prefetch_related("stage").get()
        self.assertTrue(task.stage.is_done)
        self.assertIsNone(task.stage.project_id)

        own_done = await Stage.create(name="Mine Shipped", project=mine.id, is_done=True, sequence=-90)
        task2 = (await ProjectTask.create(name="Close me too", project=mine.id))[0]
        await task2.action_mark_done()
        task2 = await ProjectTask.filter(id=task2.id).get()
        self.assertEqual(task2.stage_id, own_done.id)


class TestSubtaskAndMilestoneDoors(TestCase):
    async def test_subtasks_open_scoped_with_defaults(self):
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        proj = await Project.create(name="Doors")
        parent = (await ProjectTask.create(name="Parent", project=proj.id))[0]
        action = await parent.action_view_subtasks()
        self.assertIn(f"parent_task__id={parent.id}", str(action))
        ctx = action.get("ctx") or action.get("action_ctx") or {}
        self.assertEqual(ctx.get("default_parent_task"), parent.id)
        self.assertEqual(ctx.get("default_project"), proj.id)

    async def test_reached_switch_stamps_and_clears_the_date(self):
        Project = get_model("Project")
        Milestone = get_model("ProjectMilestone")
        proj = await Project.create(name="Switch")
        ms = (await Milestone.create(name="Beta", project=proj.id))[0]
        await ms.update(is_reached=True)  # the form's switch, not the button
        ms = await Milestone.filter(id=ms.id).get()
        self.assertEqual(ms.reached_date, date.today())
        await ms.update(is_reached=False)
        ms = await Milestone.filter(id=ms.id).get()
        self.assertIsNone(ms.reached_date)

    async def test_reached_switch_keeps_an_earlier_date(self):
        Project = get_model("Project")
        Milestone = get_model("ProjectMilestone")
        proj = await Project.create(name="Keep")
        earlier = date.today() - timedelta(days=5)
        ms = (await Milestone.create(name="Alpha", project=proj.id, is_reached=True, reached_date=earlier))[0]
        await ms.update(is_reached=True)
        ms = await Milestone.filter(id=ms.id).get()
        self.assertEqual(ms.reached_date, earlier)


class TestTimesheetFormHasTask(TestCase):
    """Time logged from Timesheets → New must be able to name its task; the field was on the
    list only."""

    async def test_task_composes_into_timesheet_form(self):
        from fullfinity.engine.action_builder import resolve_inheritance

        base = await get_model("UiView").filter(identifier="timesheet_form_view").get()
        resolved = await resolve_inheritance(base)
        names = set()
        stack = [resolved.arch]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                if node.get("type") == "field":
                    names.add(node.get("name"))
                stack.extend(v for v in node.values() if isinstance(v, (list, dict)))
        self.assertIn("task", names)


class TestProjectStatusButtons(TestCase):
    """The status ribbon is display-only, and nothing else could move it: every project stayed
    in Planning. The buttons move it and stamp the actual dates the moves stand for."""

    async def test_start_complete_reopen(self):
        from fullfinity.engine.base import UserError

        Project = get_model("Project")
        proj = (await Project.create(name="Lifecycle"))[0]
        self.assertEqual(proj.state, "Planning")
        await proj.action_start()
        proj = await Project.filter(id=proj.id).get()
        self.assertEqual(proj.state, "In Progress")
        self.assertEqual(proj.actual_start, date.today())

        await proj.action_put_on_hold()
        proj = await Project.filter(id=proj.id).get()
        self.assertEqual(proj.state, "On Hold")
        await proj.action_complete()
        proj = await Project.filter(id=proj.id).get()
        self.assertEqual(proj.state, "Completed")
        self.assertEqual(proj.actual_end, date.today())

        with self.assertRaises(UserError):
            await proj.action_put_on_hold()
        await proj.action_reopen()
        proj = await Project.filter(id=proj.id).get()
        self.assertEqual(proj.state, "In Progress")
        self.assertIsNone(proj.actual_end)

    async def test_restart_keeps_the_first_actual_start(self):
        Project = get_model("Project")
        earlier = date.today() - timedelta(days=10)
        proj = (await Project.create(name="Resume", state="On Hold", actual_start=earlier))[0]
        await proj.action_start()
        proj = await Project.filter(id=proj.id).get()
        self.assertEqual(proj.actual_start, earlier)


class TestDoneStageFinishesTheTask(TestCase):
    """Dragging a card into Done writes the stage through `update`; only the form's effect
    used to set progress to 100, so a task closed on the board stayed at its old progress."""

    async def test_moving_to_a_done_stage_sets_full_progress(self):
        Project = get_model("Project")
        Stage = get_model("ProjectTaskStage")
        ProjectTask = get_model("ProjectTask")
        proj = (await Project.create(name="Drag"))[0]
        done = await Stage.create(name="Drag Done", is_done=True, project=proj.id)
        task = (await ProjectTask.create(name="Half way", project=proj.id, progress=40))[0]
        await task.update(stage=done.id)
        task = await ProjectTask.filter(id=task.id).get()
        self.assertEqual(task.progress, 100)


class TestTimesheetWorkLabel(TestCase):
    """The shared approval queue names what each hour was for."""

    async def test_task_time_is_named_by_task_and_project(self):
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        Timesheet = get_model("Timesheet")
        proj = (await Project.create(name="Label Project"))[0]
        task = (await ProjectTask.create(name="Label Task", project=proj.id))[0]
        logged = (await Timesheet.create(task=task.id, hours=1.0, description="x"))[0]
        bare = (await Timesheet.create(hours=1.0, description="y"))[0]
        rows = await Timesheet.filter(id__in=[logged.id, bare.id]).order_by("id ASC").all()
        by_id = {r.id: r.work for r in rows}
        self.assertEqual(by_id[logged.id], "Label Task — Label Project")
        self.assertEqual(by_id[bare.id], "")


class TestProjectControlledEdits(TestCase):
    """The closed-project freeze (`Project._controlled_edits`), run as a real project manager —
    the harness's ambient elevate() lifts it. A completed project refuses an edit; Reopen
    (which clears the actual end in the same write) and arranging the board still work."""

    async def _completed(self, name):
        from fullfinity.engine.base import get_user_company

        Project = get_model("Project")
        company = await get_user_company(await self.role_user("projects_manager_group"))
        proj = (await Project.create(name=name, company=company.id))[0]
        await proj.action_start()
        proj = await Project.filter(id=proj.id).get()
        await proj.action_complete()
        return await Project.filter(id=proj.id).get()

    async def test_a_completed_project_refuses_an_edit(self):
        from fullfinity.engine.base import UserError

        proj = await self._completed("Frozen Project")
        with self.assertRaises(UserError) as caught:
            async with self.act_as_role("projects_manager_group"):
                await proj.update(description="Changed after completion")
        self.assertIn("This project is closed", str(caught.exception))

    async def test_reopen_and_board_arrangement_still_work(self):
        Project = get_model("Project")
        proj = await self._completed("Reopened Project")

        async with self.act_as_role("projects_manager_group"):
            await proj.update(sequence=42, color="#336699")
            proj = await Project.filter(id=proj.id).get()
            await proj.action_reopen()
            proj = await Project.filter(id=proj.id).get()
            await proj.update(description="Edited after reopening")

        proj = await Project.filter(id=proj.id).get()
        self.assertEqual(proj.state, "In Progress")
        self.assertIsNone(proj.actual_end)
        self.assertEqual(proj.sequence, 42)
        self.assertEqual(proj.description, "Edited after reopening")
