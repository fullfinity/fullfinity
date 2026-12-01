# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A task dependency as a fact about sequence, not only about dates.

The timeline moves a task around what it waits for and draws the arrows. This is the
other half of the same feature, and it is about task STATE: a list called "Depends On"
that lets the thing depending on it be finished first is a note, not a dependency.

Two holes this closes, both of which were open even with the timeline installed:

* a cycle made anywhere except the timeline's own drag handler — that guard lives inside
  `gantt_add_dependency`, and every other door writes `depends_on` straight past it;
* closing a task whose dependencies are still open, by button, by kanban drag, or by
  creating it closed in the first place.
"""

from fullfinity.engine.base import get_model, UserError, ValidationError
from fullfinity.engine.testing import TestCase


class TaskDependencyBase(TestCase):
    async def setUp(self):
        Project = get_model("Project")
        Stage = get_model("ProjectTaskStage")
        self.Task = get_model("ProjectTask")
        self.Link = get_model("FkTaskDependency")

        self.project = await Project.create(name="Dependency Enforcement Project")
        self.open_stage = await Stage.filter(is_done=False, is_cancelled=False).first()
        if not self.open_stage:
            self.open_stage = await Stage.create(name="Open", sequence=1)
        self.done_stage = await Stage.filter(is_done=True).first()
        if not self.done_stage:
            self.done_stage = await Stage.create(name="Done", sequence=90, is_done=True)
        self.cancelled_stage = await Stage.filter(is_cancelled=True).first()

    async def _task(self, name, stage=None):
        return await self.Task.create(
            name=name, project=self.project, stage=(stage or self.open_stage)
        )

    async def _waits_for(self, task, predecessor):
        await self.Link.create(task=task, depends_on_task=predecessor)

    async def _reload(self, task):
        return await self.Task.filter(id=task.id).first()


class TestBlockedIsVisible(TaskDependencyBase):

    async def test_a_task_waiting_on_open_work_reads_as_blocked(self):
        first = await self._task("Foundations")
        second = await self._task("Walls")
        await self._waits_for(second, first)

        second = await self._reload(second)
        await second.compute_is_blocked()
        self.assertTrue(second.is_blocked)

    async def test_finishing_what_it_waits_for_unblocks_it(self):
        first = await self._task("Foundations")
        second = await self._task("Walls")
        await self._waits_for(second, first)

        await (await self._reload(first)).update(stage=self.done_stage.id)

        second = await self._reload(second)
        await second.compute_is_blocked()
        self.assertFalse(second.is_blocked)

    async def test_a_task_waiting_on_nothing_is_never_blocked(self):
        lone = await self._task("Alone")
        lone = await self._reload(lone)
        await lone.compute_is_blocked()
        self.assertFalse(lone.is_blocked)

    async def test_an_abandoned_predecessor_stops_blocking(self):
        """Cancelled work has been dealt with — it is not still owed."""
        if not self.cancelled_stage:
            self.skipTest("no cancelled stage in this install")
        first = await self._task("Dropped")
        second = await self._task("Next")
        await self._waits_for(second, first)

        await (await self._reload(first)).update(stage=self.cancelled_stage.id)

        second = await self._reload(second)
        await second.compute_is_blocked()
        self.assertFalse(second.is_blocked)


class TestClosingIsRefusedWhileBlocked(TaskDependencyBase):

    async def test_the_button_refuses(self):
        first = await self._task("Foundations")
        second = await self._task("Walls")
        await self._waits_for(second, first)

        with self.assertRaises(UserError):
            await (await self._reload(second)).action_mark_done()

    async def test_dragging_into_done_refuses_too(self):
        """The kanban drag is a plain stage write — the button is not the only door."""
        first = await self._task("Foundations")
        second = await self._task("Walls")
        await self._waits_for(second, first)

        with self.assertRaises(UserError):
            await (await self._reload(second)).update(stage=self.done_stage.id)

    async def test_the_refusal_names_what_it_waits_for(self):
        first = await self._task("Foundations")
        second = await self._task("Walls")
        await self._waits_for(second, first)

        try:
            await (await self._reload(second)).update(stage=self.done_stage.id)
        except UserError as error:
            self.assertIn("Foundations", str(error))
        else:
            self.fail("closing a blocked task should be refused")

    async def test_creating_a_task_already_closed_is_refused(self):
        """A rule that only guards `update` is one an import walks straight past."""
        first = await self._task("Foundations")

        with self.assertRaises(UserError):
            await self.Task.create(
                name="Imported Closed",
                project=self.project,
                stage=self.done_stage,
                depends_on=[["link", [first.id]]],
            )

    async def test_closing_is_allowed_once_the_chain_is_finished(self):
        first = await self._task("Foundations")
        second = await self._task("Walls")
        await self._waits_for(second, first)

        await (await self._reload(first)).update(stage=self.done_stage.id)
        await (await self._reload(second)).update(stage=self.done_stage.id)

        self.assertEqual((await self._reload(second)).stage_id, self.done_stage.id)

    async def test_closing_a_whole_chain_at_once_is_allowed(self):
        """Selecting a chain and closing it in one action is an ordinary thing to do.
        Checking each task against the state BEFORE the write would refuse it — its
        predecessors are not done yet, though the same instruction is closing them."""
        first = await self._task("Foundations")
        second = await self._task("Walls")
        third = await self._task("Roof")
        await self._waits_for(second, first)
        await self._waits_for(third, second)

        await self.Task.update(
            [await self._reload(t) for t in (first, second, third)],
            stage=self.done_stage.id,
        )

        for task in (first, second, third):
            self.assertEqual((await self._reload(task)).stage_id, self.done_stage.id)

    async def test_a_batch_still_refuses_a_dependency_left_outside_it(self):
        """The rule is not waived by batching — only predecessors in the same write
        count as settled."""
        outside = await self._task("Not Selected")
        first = await self._task("Foundations")
        second = await self._task("Walls")
        await self._waits_for(second, first)
        await self._waits_for(second, outside)

        with self.assertRaises(UserError):
            await self.Task.update(
                [await self._reload(t) for t in (first, second)],
                stage=self.done_stage.id,
            )

    async def test_abandoning_blocked_work_is_still_allowed(self):
        """Cancelling is a legitimate answer to work that cannot proceed."""
        if not self.cancelled_stage:
            self.skipTest("no cancelled stage in this install")
        first = await self._task("Foundations")
        second = await self._task("Walls")
        await self._waits_for(second, first)

        await (await self._reload(second)).update(stage=self.cancelled_stage.id)
        self.assertEqual((await self._reload(second)).stage_id, self.cancelled_stage.id)


class TestACycleIsRefusedFromEveryDoor(TaskDependencyBase):

    async def test_a_task_cannot_wait_for_itself(self):
        task = await self._task("Loop")
        with self.assertRaises(ValidationError):
            await task.update(depends_on=[["link", [task.id]]])

    async def test_a_cycle_through_another_task_is_refused(self):
        """The timeline's own guard covers its drag handler only; the task form writes
        `depends_on` directly and reached none of it."""
        first = await self._task("First")
        second = await self._task("Second")
        await self._waits_for(second, first)

        with self.assertRaises(ValidationError):
            await (await self._reload(first)).update(
                depends_on=[["link", [second.id]]]
            )

    async def test_a_longer_ring_is_refused(self):
        first = await self._task("First")
        second = await self._task("Second")
        third = await self._task("Third")
        await self._waits_for(second, first)
        await self._waits_for(third, second)

        with self.assertRaises(ValidationError):
            await (await self._reload(first)).update(
                depends_on=[["link", [third.id]]]
            )

    async def test_an_ordinary_dependency_is_still_allowed(self):
        first = await self._task("First")
        second = await self._task("Second")
        await (await self._reload(second)).update(depends_on=[["link", [first.id]]])

        second = await self._reload(second)
        await second.fetch_related("depends_on")
        self.assertEqual([t.id for t in second.depends_on], [first.id])


class TestTaskDependencies(TestCase):
    """Test task dependencies (M2M self-referential) and unique constraint."""

    async def _create_project_with_tasks(self):
        """Helper to create a project with two tasks."""
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")

        project = await Project.create(name="Dependency Test Project")
        task_a = await ProjectTask.create(name="Task A", project=project)
        task_b = await ProjectTask.create(name="Task B", project=project)
        return project, task_a, task_b

    async def test_task_dependency_created(self):
        """Test that a dependency link can be created between two tasks."""
        FkTaskDependency = get_model("FkTaskDependency")

        _, task_a, task_b = await self._create_project_with_tasks()

        dep = await FkTaskDependency.create(
            task=task_a,
            depends_on_task=task_b,
        )

        self.assertIsNotNone(dep.id)

    async def test_task_dependency_type_stored(self):
        """Test that dependency_type 'Finish to Start' is correctly preserved."""
        FkTaskDependency = get_model("FkTaskDependency")

        _, task_a, task_b = await self._create_project_with_tasks()

        dep = await FkTaskDependency.create(
            task=task_a,
            depends_on_task=task_b,
            dependency_type="Finish to Start",
        )

        self.assertEqual(dep.dependency_type, "Finish to Start")

    async def test_duplicate_dependency_rejected(self):
        """Test that unique_together (task, depends_on_task) rejects duplicates."""
        FkTaskDependency = get_model("FkTaskDependency")

        _, task_a, task_b = await self._create_project_with_tasks()

        await FkTaskDependency.create(
            task=task_a,
            depends_on_task=task_b,
        )

        with self.assertRaises(Exception):
            await FkTaskDependency.create(
                task=task_a,
                depends_on_task=task_b,
            )
