# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Gantt dependency editing — typed links, and the cycle guard behind them.

The Gantt lets a user drag an arrow between two task bars. That gesture writes a
dependency, and the only thing standing between it and an unschedulable project
is `_would_cycle`: a loop in the dependency graph has no valid ordering, so a
scheduler either hangs or silently drops links. The guard has to be
**transitive** — A→B→C→A is just as broken as A→B→A, and only the direct case is
obvious enough to catch by eye.

`gantt_dependencies` is the typed read side: the base M2M yields related tasks
but loses the FS/SS/FF/SF type, which is exactly what the timeline needs to draw
the right arrow.

Run with:
    ./fullfinity-server -c config.yaml test --module project_advanced
"""

from datetime import date

from fullfinity.engine.base import ConfigurationError, get_model, UserError
from fullfinity.engine.testing import TestCase


class GanttTestBase(TestCase):
    async def setUp(self):
        self.ProjectTask = get_model("ProjectTask")
        self.Project = get_model("Project")
        self.Link = get_model("FkTaskDependency")
        self.Company = get_model("Company")

        self.company = await self.Company.filter().first()
        self.project = (await self.Project.create(
            name="Gantt Test Project", company=self.company.id,
        ))[0]

    async def _task(self, name):
        task = (await self.ProjectTask.create(
            name=name, project=self.project.id,
        ))[0]
        return await self.ProjectTask.filter(id=task.id).first()

    async def _reload(self, task):
        return await self.ProjectTask.filter(id=task.id).first()

    async def _deps(self, task):
        fresh = await self._reload(task)
        await fresh.hydrate_calculated_fields(only_fields={"gantt_dependencies"})
        return fresh.gantt_dependencies or []


class TestAddDependency(GanttTestBase):
    async def test_dragging_a_link_creates_a_typed_dependency(self):
        first = await self._task("Design")
        second = await self._task("Build")

        await second.gantt_add_dependency(depends_on=first.id)

        links = await self.Link.filter(task=second.id).all()
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0].depends_on_task_id, first.id)
        self.assertEqual(links[0].dependency_type, "Finish to Start")

    async def test_an_explicit_type_is_stored(self):
        first = await self._task("Design")
        second = await self._task("Build")

        await second.gantt_add_dependency(depends_on=first.id, dependency_type="Start to Start")

        link = await self.Link.filter(task=second.id).first()
        self.assertEqual(link.dependency_type, "Start to Start")

    async def test_relinking_retypes_rather_than_duplicating(self):
        """Changing an arrow's type from the Gantt menu must not leave two links
        between the same pair — the timeline would draw both."""
        first = await self._task("Design")
        second = await self._task("Build")

        await second.gantt_add_dependency(depends_on=first.id)
        await (await self._reload(second)).gantt_add_dependency(
            depends_on=first.id, dependency_type="Finish to Finish"
        )

        links = await self.Link.filter(task=second.id).all()
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0].dependency_type, "Finish to Finish")

    async def test_a_task_cannot_depend_on_itself(self):
        task = await self._task("Lonely")
        with self.assertRaises(UserError):
            await task.gantt_add_dependency(depends_on=task.id)

    async def test_a_missing_target_is_refused(self):
        task = await self._task("Orphan")
        with self.assertRaises(UserError):
            await task.gantt_add_dependency(depends_on=None)


class TestCycleGuard(GanttTestBase):
    async def test_a_direct_loop_is_refused(self):
        first = await self._task("A")
        second = await self._task("B")
        await second.gantt_add_dependency(depends_on=first.id)

        with self.assertRaises(UserError):
            await (await self._reload(first)).gantt_add_dependency(depends_on=second.id)

    async def test_a_transitive_loop_is_refused(self):
        """A→B→C→A. The two-step case is the one a user cannot see on the
        timeline, and an unbroken cycle makes the project unschedulable."""
        a = await self._task("A")
        b = await self._task("B")
        c = await self._task("C")

        await b.gantt_add_dependency(depends_on=a.id)
        await c.gantt_add_dependency(depends_on=b.id)

        with self.assertRaises(UserError):
            await (await self._reload(a)).gantt_add_dependency(depends_on=c.id)

    async def test_a_long_chain_loop_is_refused(self):
        tasks = [await self._task(f"Step {n}") for n in range(6)]
        for earlier, later in zip(tasks, tasks[1:]):
            await (await self._reload(later)).gantt_add_dependency(depends_on=earlier.id)

        with self.assertRaises(UserError):
            await (await self._reload(tasks[0])).gantt_add_dependency(depends_on=tasks[-1].id)

    async def test_a_diamond_is_allowed(self):
        """Two independent paths converging is normal project structure, not a
        cycle — refusing it would make the guard useless in practice."""
        a = await self._task("Start")
        b = await self._task("Left")
        c = await self._task("Right")
        d = await self._task("Join")

        await b.gantt_add_dependency(depends_on=a.id)
        await c.gantt_add_dependency(depends_on=a.id)
        await (await self._reload(d)).gantt_add_dependency(depends_on=b.id)
        await (await self._reload(d)).gantt_add_dependency(depends_on=c.id)

        self.assertEqual(len(await self.Link.filter(task=d.id).all()), 2)

    async def test_a_refused_link_is_not_partially_written(self):
        a = await self._task("A")
        b = await self._task("B")
        await b.gantt_add_dependency(depends_on=a.id)

        try:
            await (await self._reload(a)).gantt_add_dependency(depends_on=b.id)
        except UserError:
            pass

        self.assertEqual(await self.Link.filter(task=a.id).count(), 0)


class TestRemoveDependency(GanttTestBase):
    async def test_deleting_an_arrow_removes_the_link(self):
        first = await self._task("Design")
        second = await self._task("Build")
        await second.gantt_add_dependency(depends_on=first.id)

        await (await self._reload(second)).gantt_remove_dependency(depends_on=first.id)

        self.assertEqual(await self.Link.filter(task=second.id).count(), 0)

    async def test_removing_a_link_that_is_not_there_is_harmless(self):
        first = await self._task("Design")
        second = await self._task("Build")
        result = await second.gantt_remove_dependency(depends_on=first.id)
        self.assertTrue(result)

    async def test_removing_one_link_leaves_the_others(self):
        a = await self._task("A")
        b = await self._task("B")
        c = await self._task("C")
        await c.gantt_add_dependency(depends_on=a.id)
        await (await self._reload(c)).gantt_add_dependency(depends_on=b.id)

        await (await self._reload(c)).gantt_remove_dependency(depends_on=a.id)

        links = await self.Link.filter(task=c.id).all()
        self.assertEqual([l.depends_on_task_id for l in links], [b.id])

    async def test_a_removed_dependency_frees_the_reverse_direction(self):
        a = await self._task("A")
        b = await self._task("B")
        await b.gantt_add_dependency(depends_on=a.id)
        await (await self._reload(b)).gantt_remove_dependency(depends_on=a.id)

        await (await self._reload(a)).gantt_add_dependency(depends_on=b.id)
        self.assertEqual(await self.Link.filter(task=a.id).count(), 1)


class TestGanttDependencyPayload(GanttTestBase):
    async def test_a_task_with_no_dependencies_reports_an_empty_list(self):
        task = await self._task("Standalone")
        self.assertEqual(await self._deps(task), [])

    async def test_the_payload_carries_the_id_and_type(self):
        """The M2M alone loses the type, which is the whole reason this field
        exists — an untyped arrow is drawn as the wrong relationship."""
        first = await self._task("Design")
        second = await self._task("Build")
        await second.gantt_add_dependency(depends_on=first.id, dependency_type="Start to Finish")

        deps = await self._deps(second)
        self.assertEqual(deps, [{"id": first.id, "type": "Start to Finish"}])

    async def test_multiple_dependencies_are_all_reported(self):
        a = await self._task("A")
        b = await self._task("B")
        c = await self._task("C")
        await c.gantt_add_dependency(depends_on=a.id, dependency_type="Finish to Start")
        await (await self._reload(c)).gantt_add_dependency(
            depends_on=b.id, dependency_type="Start to Start"
        )

        deps = {d["id"]: d["type"] for d in await self._deps(c)}
        self.assertEqual(deps, {a.id: "Finish to Start", b.id: "Start to Start"})

    async def test_the_payload_follows_a_removal(self):
        first = await self._task("Design")
        second = await self._task("Build")
        await second.gantt_add_dependency(depends_on=first.id)
        await (await self._reload(second)).gantt_remove_dependency(depends_on=first.id)

        self.assertEqual(await self._deps(second), [])


class RescheduleTestBase(GanttTestBase):
    """A three-task chain: Design -> Build -> Ship, plus a second feed into Ship."""

    async def setUp(self):
        await super().setUp()
        self.Stage = get_model("ProjectTaskStage")

    async def _dated(self, name, start, end, **vals):
        task = (await self.ProjectTask.create(
            name=name, project=self.project.id,
            planned_start=start, planned_end=end, **vals,
        ))[0]
        return await self._reload(task)


class TestRescheduleModes(RescheduleTestBase):

    async def test_the_declared_modes_are_the_ones_the_method_accepts(self):
        """The picker's list is in the view YAML, the dispatch is in Python, and
        nothing at runtime compares them — so they are pinned to each other here."""
        import yaml
        from pathlib import Path

        path = (
            Path(__file__).resolve().parents[1] / "views/gantt_views.yaml"
        )
        records = yaml.safe_load(path.read_text())
        gantt = next(
            r for r in records if r.get("identifier") == "project_task_gantt_view"
        )
        declared = gantt["arch"][0]["reschedule_modes"]
        self.assertEqual(list(declared), list(self.ProjectTask.RESCHEDULE_MODES))

    async def test_an_unknown_mode_is_refused_rather_than_guessed_at(self):
        task = await self._dated("Design", date(2026, 3, 2), date(2026, 3, 3))
        with self.assertRaises(ConfigurationError):
            await task.gantt_reschedule(
                planned_start="2026-03-09T00:00:00", mode="Auto-Reschedule (Use Buffer)"
            )

    async def test_shifting_carries_the_chain_by_the_same_days(self):
        design = await self._dated("Design", date(2026, 3, 2), date(2026, 3, 3))
        build = await self._dated("Build", date(2026, 3, 4), date(2026, 3, 5))
        await build.gantt_add_dependency(depends_on=design.id)

        await design.gantt_reschedule(
            planned_start="2026-03-04T00:00:00",
            planned_end="2026-03-05T00:00:00",
            mode="Shift the Chain",
        )

        moved = await self._reload(build)
        self.assertEqual(moved.planned_start, date(2026, 3, 6))
        self.assertEqual(moved.planned_end, date(2026, 3, 7))

    async def test_move_only_this_leaves_the_chain_alone(self):
        design = await self._dated("Design", date(2026, 3, 2), date(2026, 3, 3))
        build = await self._dated("Build", date(2026, 3, 4), date(2026, 3, 5))
        await build.gantt_add_dependency(depends_on=design.id)

        await design.gantt_reschedule(
            planned_start="2026-03-04T00:00:00",
            planned_end="2026-03-05T00:00:00",
            mode="Move Only This",
        )

        unmoved = await self._reload(build)
        self.assertEqual(unmoved.planned_start, date(2026, 3, 4))

    async def test_move_only_this_reports_the_link_it_broke(self):
        """These are inclusive whole days, so a successor starting the day its
        predecessor finishes IS a conflict — the half-open bars the timeline draws
        cannot see that, which is why the model reports it rather than the browser
        working it out."""
        design = await self._dated("Design", date(2026, 3, 2), date(2026, 3, 3))
        build = await self._dated("Build", date(2026, 3, 4), date(2026, 3, 5))
        await build.gantt_add_dependency(depends_on=design.id)

        result = await design.gantt_reschedule(
            planned_start="2026-03-04T00:00:00",
            planned_end="2026-03-04T00:00:00",
            mode="Move Only This",
        )

        self.assertEqual(result["color"], "orange")
        self.assertIn({"from": design.id, "to": build.id}, result["violations"])

    async def test_replanning_pulls_a_dependent_no_earlier_than_its_other_feed(self):
        """Two tasks feed Ship. Dragging one of them earlier and carrying the chain by
        the same delta would pull Ship back past the other; re-planning re-derives it
        from both."""
        design = await self._dated("Design", date(2026, 3, 9), date(2026, 3, 10))
        survey = await self._dated("Survey", date(2026, 3, 9), date(2026, 3, 13))
        ship = await self._dated("Ship", date(2026, 3, 16), date(2026, 3, 17))
        await ship.gantt_add_dependency(depends_on=design.id)
        await ship.gantt_add_dependency(depends_on=survey.id)

        await design.gantt_reschedule(
            planned_start="2026-03-02T00:00:00",
            planned_end="2026-03-03T00:00:00",
            mode="Re-plan What Follows",
        )

        moved = await self._reload(ship)
        survey_now = await self._reload(survey)
        self.assertGreater(moved.planned_start, survey_now.planned_end)

    async def test_replanning_absorbs_slack_and_skips_the_weekend(self):
        """Build has a week of slack after Design. Re-planning takes it back to the
        earliest day it may legally start — and that day is the MONDAY, because the
        working calendar decides, not calendar arithmetic on the predecessor's end.

        Started deliberately far away so the assertion cannot pass by the task simply
        being left alone: it has to have moved, and moved to the right day.
        """
        design = await self._dated("Design", date(2026, 3, 2), date(2026, 3, 3))
        build = await self._dated("Build", date(2026, 3, 16), date(2026, 3, 16))
        await build.gantt_add_dependency(depends_on=design.id)

        # Design now ends on Friday 2026-03-06, so Build's earliest FS start is the
        # Saturday — which is not a working day.
        await design.gantt_reschedule(
            planned_start="2026-03-05T00:00:00",
            planned_end="2026-03-06T00:00:00",
            mode="Re-plan What Follows",
        )

        moved = await self._reload(build)
        self.assertEqual(moved.planned_start, date(2026, 3, 9))  # the Monday
        self.assertEqual(moved.planned_start.isoweekday(), 1)

    async def test_replanning_does_not_stack_two_tasks_on_one_person(self):
        """The capacity half of the answer: a re-planned task lands on a day its
        assignee still has, not on top of work they are already committed to."""
        User = get_model("User")
        assignee = await User.filter().first()

        design = await self._dated("Design", date(2026, 3, 2), date(2026, 3, 3))
        # Already committed: the Monday and Tuesday after Design finishes.
        await self._dated(
            "Support Rota", date(2026, 3, 9), date(2026, 3, 10),
            assigned_user=assignee.id,
        )
        build = await self._dated(
            "Build", date(2026, 3, 23), date(2026, 3, 23), assigned_user=assignee.id,
        )
        await build.gantt_add_dependency(depends_on=design.id)

        await design.gantt_reschedule(
            planned_start="2026-03-05T00:00:00",
            planned_end="2026-03-06T00:00:00",
            mode="Re-plan What Follows",
        )

        moved = await self._reload(build)
        # Not the Monday or Tuesday (taken), not the weekend — the Wednesday.
        self.assertEqual(moved.planned_start, date(2026, 3, 11))

    async def test_replanning_keeps_a_start_to_start_link_aligned(self):
        """Not every link is finish-to-start, and a mode that only understood FS would
        quietly mis-place three-quarters of the arrows the board draws."""
        design = await self._dated("Design", date(2026, 3, 9), date(2026, 3, 10))
        parallel = await self._dated("Copywriting", date(2026, 3, 9), date(2026, 3, 10))
        await parallel.gantt_add_dependency(
            depends_on=design.id, dependency_type="Start to Start"
        )

        await design.gantt_reschedule(
            planned_start="2026-03-16T00:00:00",
            planned_end="2026-03-17T00:00:00",
            mode="Re-plan What Follows",
        )

        moved = await self._reload(parallel)
        self.assertGreaterEqual(moved.planned_start, date(2026, 3, 16))

    async def test_a_closed_task_is_not_carried(self):
        done = (await self.Stage.create(
            name="Done", identifier="reschedule_done_stage", is_done=True,
        ))[0]
        design = await self._dated("Design", date(2026, 3, 2), date(2026, 3, 3))
        build = await self._dated(
            "Build", date(2026, 3, 4), date(2026, 3, 5), stage=done.id
        )
        await build.gantt_add_dependency(depends_on=design.id)

        result = await design.gantt_reschedule(
            planned_start="2026-03-09T00:00:00",
            planned_end="2026-03-10T00:00:00",
            mode="Shift the Chain",
        )

        unmoved = await self._reload(build)
        self.assertEqual(unmoved.planned_start, date(2026, 3, 4))
        self.assertEqual(result["color"], "orange")


class TestParentMoveCarriesSubtasks(RescheduleTestBase):
    """On a board that draws sub-tasks under their parent, dragging the parent moves the
    whole subtree by the same days; resizing it moves nothing else. The board sends
    `parent_field` only while it draws the hierarchy, so a flat board is unchanged."""

    async def _child(self, name, parent, start=None, end=None, **vals):
        return await self._dated(name, start, end, parent_task=parent.id, **vals)

    async def _move(self, task, start, end, mode="Shift the Chain", parent_field="parent_task"):
        return await task.gantt_reschedule(
            planned_start=f"{start.isoformat()}T00:00:00",
            planned_end=f"{end.isoformat()}T00:00:00",
            mode=mode, parent_field=parent_field,
        )

    async def test_dragging_a_parent_moves_every_level_by_the_same_days(self):
        parent = await self._dated("Launch", date(2026, 3, 2), date(2026, 3, 13))
        child = await self._child("Brief", parent, date(2026, 3, 3), date(2026, 3, 4))
        grandchild = await self._child("Copy", child, date(2026, 3, 5), date(2026, 3, 9))
        undated = await self._child("Someday", parent)

        result = await self._move(parent, date(2026, 3, 9), date(2026, 3, 20))

        child, grandchild, undated = [await self._reload(t) for t in (child, grandchild, undated)]
        self.assertEqual((child.planned_start, child.planned_end), (date(2026, 3, 10), date(2026, 3, 11)))
        self.assertEqual((grandchild.planned_start, grandchild.planned_end), (date(2026, 3, 12), date(2026, 3, 16)))
        self.assertIsNone(undated.planned_start)  # not on the timeline: nothing to shift
        self.assertEqual(result["color"], "green")
        self.assertIn("2 sub-tasks moved with it", result["message"])

    async def test_resizing_a_parent_leaves_its_subtasks_alone(self):
        parent = await self._dated("Launch", date(2026, 3, 2), date(2026, 3, 13))
        child = await self._child("Brief", parent, date(2026, 3, 3), date(2026, 3, 4))

        await self._move(parent, date(2026, 3, 2), date(2026, 3, 20))  # end only
        await self._move(await self._reload(parent), date(2026, 2, 23), date(2026, 3, 20))  # start only

        child = await self._reload(child)
        self.assertEqual(child.planned_start, date(2026, 3, 3))

    async def test_a_flat_board_moves_only_the_task(self):
        parent = await self._dated("Launch", date(2026, 3, 2), date(2026, 3, 13))
        child = await self._child("Brief", parent, date(2026, 3, 3), date(2026, 3, 4))

        await self._move(parent, date(2026, 3, 9), date(2026, 3, 20), parent_field=None)

        self.assertEqual((await self._reload(child)).planned_start, date(2026, 3, 3))

    async def test_a_closed_subtask_stays_put_and_is_named(self):
        done = (await self.Stage.create(
            name="Done", identifier="subtree_done_stage", is_done=True,
        ))[0]
        parent = await self._dated("Launch", date(2026, 3, 2), date(2026, 3, 13))
        closed = await self._child("Signed Off", parent, date(2026, 3, 3), date(2026, 3, 4), stage=done.id)
        open_under_closed = await self._child("Follow-up", closed, date(2026, 3, 5), date(2026, 3, 5))

        result = await self._move(parent, date(2026, 3, 9), date(2026, 3, 20))

        self.assertEqual((await self._reload(closed)).planned_start, date(2026, 3, 3))
        self.assertEqual((await self._reload(open_under_closed)).planned_start, date(2026, 3, 12))
        self.assertEqual(result["color"], "orange")
        self.assertIn("Signed Off is closed and stayed put", result["message"])

    async def test_what_depends_on_a_carried_subtask_follows_the_chain_once(self):
        """A sub-task now sits somewhere new, so its own dependents cascade from it — and
        a sub-task that also depends on the parent is moved once, not twice."""
        parent = await self._dated("Launch", date(2026, 3, 2), date(2026, 3, 6))
        child = await self._child("Brief", parent, date(2026, 3, 3), date(2026, 3, 4))
        await child.gantt_add_dependency(depends_on=parent.id, dependency_type="Start to Start")
        review = await self._dated("Review", date(2026, 3, 5), date(2026, 3, 5))
        await review.gantt_add_dependency(depends_on=child.id)

        await self._move(parent, date(2026, 3, 9), date(2026, 3, 13))

        self.assertEqual((await self._reload(child)).planned_start, date(2026, 3, 10))
        self.assertEqual((await self._reload(review)).planned_start, date(2026, 3, 12))

    async def test_move_only_this_still_carries_the_subtree_but_not_dependents(self):
        parent = await self._dated("Launch", date(2026, 3, 2), date(2026, 3, 6))
        child = await self._child("Brief", parent, date(2026, 3, 3), date(2026, 3, 4))
        review = await self._dated("Review", date(2026, 3, 5), date(2026, 3, 5))
        await review.gantt_add_dependency(depends_on=child.id)

        result = await self._move(parent, date(2026, 3, 9), date(2026, 3, 13), mode="Move Only This")

        self.assertEqual((await self._reload(child)).planned_start, date(2026, 3, 10))
        self.assertEqual((await self._reload(review)).planned_start, date(2026, 3, 5))
        # The carried sub-task's broken link is reported like the parent's own would be.
        self.assertIn({"from": child.id, "to": review.id}, result["violations"])

    async def test_a_refused_subtask_write_moves_nothing(self):
        """The whole subtree moves in one transaction: a sub-task the user may not write
        raises, and the parent's own write is taken back with it."""
        from fullfinity.engine.base import AccessError
        from fullfinity.engine.savepoint import savepoint

        RecordRule = get_model("RecordRule")
        Group = get_model("Group")
        group = await Group.filter(identifier="projects_manager_group").first()
        await RecordRule.create(
            name="Test: signed-off tasks are read-only",
            model="ProjectTask",
            groups=[["link", [group.id]]],
            rule="Q(name__ne='Signed Off')",
            read_perm=False, write_perm=True, create_perm=False, delete_perm=False,
        )
        parent = await self._dated("Launch", date(2026, 3, 2), date(2026, 3, 13))
        await self._child("Brief", parent, date(2026, 3, 3), date(2026, 3, 4))
        await self._child("Signed Off", parent, date(2026, 3, 5), date(2026, 3, 6))

        async with self.act_as_role("projects_manager_group"):
            # The record rule's refusal, raised by the sub-task's write, reaches the user
            # as a toast naming the sub-task that stopped the move.
            with self.assertRaises(AccessError) as refused:
                async with savepoint():
                    task = await self.ProjectTask.filter(id=parent.id).first()
                    await self._move(task, date(2026, 3, 9), date(2026, 3, 20))
        # Names both the sub-task that refused and the bar the user dragged — the engine's
        # own refusal names only the sub-task, so the move's rewording is what says which drag.
        self.assertIn("Signed Off", str(refused.exception))
        self.assertIn("Launch", str(refused.exception))

        parent = await self._reload(parent)
        self.assertEqual(parent.planned_start, date(2026, 3, 2))
        brief = await self.ProjectTask.filter(name="Brief", parent_task=parent.id).first()
        self.assertEqual(brief.planned_start, date(2026, 3, 3))

    async def test_a_parent_field_that_is_not_a_self_relation_is_refused(self):
        parent = await self._dated("Launch", date(2026, 3, 2), date(2026, 3, 13))
        with self.assertRaises(ConfigurationError):
            await self._move(parent, date(2026, 3, 9), date(2026, 3, 20), parent_field="project")


class TestGenericGanttMove(RescheduleTestBase):
    """The base `gantt_move` — what a Gantt with a parent field but no `reschedule_method`
    calls. Exercised on tasks because they have the hierarchy; nothing in it is task-specific."""

    async def test_a_whole_move_carries_the_subtree_and_a_resize_does_not(self):
        parent = await self._dated("Launch", date(2026, 3, 2), date(2026, 3, 13))
        child = await self._dated("Brief", date(2026, 3, 3), date(2026, 3, 4), parent_task=parent.id)

        result = await parent.gantt_move(
            start_field="planned_start", end_field="planned_end",
            start="2026-03-09T00:00:00", end="2026-03-20T00:00:00", parent_field="parent_task",
        )
        self.assertEqual((await self._reload(child)).planned_start, date(2026, 3, 10))
        self.assertEqual(result["type"], "notify")

        await (await self._reload(parent)).gantt_move(
            start_field="planned_start", end_field="planned_end",
            start="2026-03-09T00:00:00", end="2026-03-27T00:00:00", parent_field="parent_task",
        )
        self.assertEqual((await self._reload(child)).planned_start, date(2026, 3, 10))

    async def test_the_view_declares_it_only_where_a_gantt_draws_a_parent(self):
        from fullfinity.engine.client_callable import (
            collect_view_method_references,
            view_method_index,
        )

        index = await view_method_index()
        self.assertIn("gantt_move", index.get("ProjectTask") or {})

        parent_node = {"type": "field", "name": "parent_task", "display_mode": "parent"}
        flat = [{"content": [{"type": "field", "name": "name", "display_mode": "title"}]}]
        names = lambda arch, kind: {m for _, m, _ in collect_view_method_references(
            type(self).env, "ProjectTask", kind, arch)}
        self.assertIn("gantt_move", names([{"content": [parent_node]}], "Gantt"))
        self.assertNotIn("gantt_move", names(flat, "Gantt"))
        self.assertNotIn("gantt_move", names([{"content": [parent_node]}], "List"))

    async def test_a_field_that_holds_no_date_is_refused(self):
        parent = await self._dated("Launch", date(2026, 3, 2), date(2026, 3, 13))
        with self.assertRaises(ConfigurationError):
            await parent.gantt_move(start_field="name", start="2026-03-09T00:00:00")
