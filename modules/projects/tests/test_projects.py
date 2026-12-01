# SPDX-License-Identifier: Apache-2.0
"""
Tests for Projects module.

Covers:
- Project lifecycle, task count, and progress computation
- Task workflow: default stage, stage change, mark done, manual progress
- Task dependencies and unique constraint

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module projects -k test_projects
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestProjectLifecycle(TestCase):
    """Test project creation, computed task count, and progress."""

    async def _get_or_create_user(self):
        """Helper to get a user for manager/member assignment."""
        return await self.ensure_admin_user()

    async def test_project_creation_with_members(self):
        """Test creating a project and assigning team members via M2M."""
        Project = get_model("Project")
        user = await self._get_or_create_user()
        if not user:
            self.skipTest("no user available")

        project = await Project.create(
            name="Test Project Members",
            state="Planning",
            manager=user,
        )
        await project.update(members=[["link", user.id]])
        await project.fetch_related("members")

        self.assertIsNotNone(project.id)
        self.assertEqual(project.state, "Planning")
        self.assertGreaterEqual(len(project.members), 1)

        member_ids = {m.id for m in project.members}
        self.assertIn(user.id, member_ids)

    async def test_project_task_count_computed(self):
        """Test that task_count reflects the number of tasks in the project."""
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")

        project = await Project.create(name="Task Count Test Project")

        await ProjectTask.create(name="Task A", project=project)
        await ProjectTask.create(name="Task B", project=project)

        # Refetch — the count is an aggregate, resolved by the read itself
        project = await Project.filter(id=project.id).first()
        self.assertEqual(project.task_count, 2)

    async def test_project_progress_is_average_task_progress(self):
        """Test that project progress equals the average of task progress values."""
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")

        project = await Project.create(name="Progress Avg Test Project")

        await ProjectTask.create(name="Task 1", project=project, progress=40)
        await ProjectTask.create(name="Task 2", project=project, progress=80)

        project = await Project.filter(id=project.id).first()
        await project.compute_progress()

        # Average of 40 and 80 = 60
        self.assertAlmostEqual(project.progress, 60.0, places=1)

    async def test_project_progress_with_no_tasks(self):
        """Test that progress is 0 when project has no tasks."""
        Project = get_model("Project")

        project = await Project.create(name="No Tasks Progress Test")
        await project.compute_progress()

        self.assertEqual(project.progress, 0)


class TestTaskWorkflow(TestCase):
    """Test task stage transitions, default stage, and progress updates."""

    async def _create_project(self):
        """Helper to create a test project."""
        Project = get_model("Project")
        return await Project.create(name="Task Workflow Test Project")

    async def _get_done_stage(self):
        """Helper to get or identify the done stage."""
        ProjectTaskStage = get_model("ProjectTaskStage")
        return await ProjectTaskStage.filter(is_done=True).first()

    async def _get_first_stage(self):
        """Helper to get the first stage by sequence."""
        ProjectTaskStage = get_model("ProjectTaskStage")
        return await ProjectTaskStage.filter().order_by("sequence ASC").first()

    async def _get_non_done_stage(self):
        """Helper to get a stage that is NOT done."""
        ProjectTaskStage = get_model("ProjectTaskStage")
        return await ProjectTaskStage.filter(is_done=False, is_cancelled=False).first()

    async def test_task_default_stage_assigned(self):
        """Test that a new task gets the first stage by sequence as default."""
        ProjectTask = get_model("ProjectTask")
        project = await self._create_project()
        first_stage = await self._get_first_stage()

        if not first_stage:
            self.skipTest("no task stage configured")

        task = await ProjectTask.create(name="Default Stage Task", project=project)
        await task.fetch_related("stage")

        self.assertIsNotNone(task.stage)
        self.assertEqual(task.stage.id, first_stage.id)

    async def test_stage_change_to_done_sets_progress_100(self):
        """A task moved into a done stage is 100% complete — through the API (a board drag
        writes only the stage) and on the form alike."""
        ProjectTask = get_model("ProjectTask")
        project = await self._create_project()
        done_stage = await self._get_done_stage()

        if not done_stage:
            self.skipTest("no Done stage configured")

        task = await ProjectTask.create(
            name="Done Stage Task",
            project=project,
            progress=50,
        )
        self.assertEqual((await ProjectTask.filter(id=task.id).first()).progress, 50)

        await task.update(stage=done_stage.id)
        self.assertEqual((await ProjectTask.filter(id=task.id).first()).progress, 100)

        created_done = await ProjectTask.create(
            name="Created Done", project=project, stage=done_stage.id,
        )
        self.assertEqual((await ProjectTask.filter(id=created_done.id).first()).progress, 100)

        other = await ProjectTask.create(name="Form Done Task", project=project, progress=40)
        on_form = await ProjectTask.new({"id": other.id, "stage": done_stage.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("stage")
        self.assertEqual(on_form.progress, 100)
        self.assertIn("progress", changed)

    async def test_action_mark_done_sets_done_stage(self):
        """Test that action_mark_done sets the done stage and progress to 100."""
        ProjectTask = get_model("ProjectTask")
        project = await self._create_project()
        done_stage = await self._get_done_stage()

        if not done_stage:
            self.skipTest("no Done stage configured")

        task = await ProjectTask.create(
            name="Mark Done Task",
            project=project,
            progress=30,
        )

        await task.action_mark_done()

        await task.fetch_related("stage")
        self.assertTrue(task.stage.is_done)
        self.assertEqual(task.progress, 100)

    async def test_task_stage_change_without_done_flag_no_progress_update(self):
        """Test that changing to a non-done stage does not auto-set progress to 100."""
        ProjectTask = get_model("ProjectTask")
        project = await self._create_project()
        non_done_stage = await self._get_non_done_stage()

        if not non_done_stage:
            self.skipTest("no non-Done stage configured")

        task = await ProjectTask.create(
            name="Non-Done Stage Task",
            project=project,
            progress=25,
        )

        await task.update(stage=non_done_stage.id)

        # Progress should remain unchanged since stage is not done
        self.assertEqual((await ProjectTask.filter(id=task.id).first()).progress, 25)

    async def test_task_manual_progress_update(self):
        """Test that task progress can be set independently of stage."""
        ProjectTask = get_model("ProjectTask")
        project = await self._create_project()

        task = await ProjectTask.create(
            name="Manual Progress Task",
            project=project,
            progress=0,
        )

        await task.update(progress=75)
        self.assertEqual(task.progress, 75)


class TestTimesheets(TestCase):
    """Timesheets roll up into a task's actual_hours."""

    async def test_actual_hours_rolls_up_from_timesheets(self):
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("Timesheet")

        project = await Project.create(name="Timesheet Rollup Project")
        task = await ProjectTask.create(name="Build", project=project)

        await ProjectTimesheet.create(task=task, hours=3.0, description="Day 1")
        await ProjectTimesheet.create(task=task, hours=2.5, description="Day 2")

        task = await ProjectTask.filter(id=task.id).first()
        self.assertAlmostEqual(task.actual_hours, 5.5, places=2)

    async def test_timesheet_project_derived_from_task(self):
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("Timesheet")

        project = await Project.create(name="Derived Project")
        task = await ProjectTask.create(name="Scope", project=project)
        ts = await ProjectTimesheet.create(task=task, hours=1.0)

        ts = await ProjectTimesheet.filter(id=ts.id).prefetch_related("project").first()
        self.assertEqual(ts.project.id, project.id)

    async def test_negative_hours_rejected(self):
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        ProjectTimesheet = get_model("Timesheet")

        project = await Project.create(name="Negative Hours Project")
        task = await ProjectTask.create(name="Oops", project=project)
        with self.assertRaises(Exception):
            await ProjectTimesheet.create(task=task, hours=-1.0)
