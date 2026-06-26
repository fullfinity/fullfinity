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

        await parent.compute_subtask_count()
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

        await ms.compute_task_progress()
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
        ProjectTimesheet = get_model("ProjectTimesheet")

        admin = await self.ensure_admin_user()
        proj = await Project.create(name="Hours Project")
        task = await ProjectTask.create(name="Worked task", project=proj)
        await ProjectTimesheet.create(task=task, project=proj, user=admin, date=date.today(), hours=3.0)
        await ProjectTimesheet.create(task=task, project=proj, user=admin, date=date.today(), hours=2.0)

        proj = await Project.filter(id=proj.id).first()
        await proj.compute_total_hours()
        self.assertAlmostEqual(proj.total_hours, 5.0, places=1)
