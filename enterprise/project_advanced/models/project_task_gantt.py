# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Enterprise Gantt scheduling for project tasks.

The base task's dates, progress and dependency links (the `depends_on` M2M and the
`FkTaskDependency` through model) live in the free `projects` module — they're general
task-management data. This add-on layers on the Gantt-facing pieces: the typed
dependency shape the timeline needs to draw FS/SS/FF/SF arrows, and the drag-to-link
helpers the Gantt view calls. `gantt_dependencies` is `store=False`, so this inherit
adds no column and needs no migration.
"""

from datetime import date as _date, datetime as _datetime, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.gantt import shift_subtree, whole_move_delta
from fullfinity.modules.core.models._gantt_reschedule import (
    MOVE_ONLY_THIS,
    REPLAN_WHAT_FOLLOWS,
    RESCHEDULE_MODES as _ALL_RESCHEDULE_MODES,
    resolve_reschedule_mode,
)

from . import _task_calendar as task_calendar


# The four link types, written once as the two questions a scheduler actually asks of
# them: how early may this task START, and how early may it FINISH. Everything else
# here (placing a task, judging whether a link is broken) reads them through these, so
# the meaning of "Start to Finish" is stated in one place instead of being re-derived
# at each site with a slightly different off-by-one.
#
# Dates are inclusive whole days, which is what makes Finish to Start the odd one out:
# a task finishing on Friday does not let its successor also start on Friday, so that
# constraint alone steps a day forward. The other three compare like with like.
def earliest_start_for(link_type, predecessor_start, predecessor_end):
    if link_type == "Finish to Start" and predecessor_end:
        return predecessor_end + timedelta(days=1)
    if link_type == "Start to Start":
        return predecessor_start
    return None


def earliest_end_for(link_type, predecessor_start, predecessor_end):
    if link_type == "Finish to Finish":
        return predecessor_end
    if link_type == "Start to Finish":
        return predecessor_start
    return None


def link_violated(link_type, predecessor, successor):
    """Whether a link is broken by where the two tasks currently sit. `predecessor` and
    `successor` are ``(start, end)`` pairs; a task missing either date constrains
    nothing and so can break nothing."""
    predecessor_start, predecessor_end = predecessor
    successor_start, successor_end = successor
    required_start = earliest_start_for(link_type, predecessor_start, predecessor_end)
    if required_start and successor_start and successor_start < required_start:
        return True
    required_end = earliest_end_for(link_type, predecessor_start, predecessor_end)
    if required_end and successor_end and successor_end < required_end:
        return True
    return False


def _as_date(value):
    """Dates arrive from the board as ISO datetime strings; the field stores a date."""
    if isinstance(value, _datetime):
        return value.date()
    if isinstance(value, _date):
        return value
    if isinstance(value, str):
        try:
            return _datetime.fromisoformat(value).date()
        except (ValueError, TypeError):
            return None
    return None


class ProjectTaskGantt(Model):
    __inherit__ = "ProjectTask"

    # The dependency itself lives here, with everything that acts on it.
    #
    # It used to be declared in the free module, which put the whole vocabulary of
    # dependency management on screen for someone who had none of it: a "Depends On"
    # list, a count of what was waiting, a button to open them — and then nothing moved
    # when a date changed, nothing re-planned a chain, and nothing objected to a task
    # being finished before the work it waited for. Showing the machinery without the
    # behaviour reads as broken rather than as a feature nobody has paid for.
    depends_on = ManyToMany(
        "ProjectTask",
        through="FkTaskDependency",
        through_fields=("task", "depends_on_task"),
        related_name="dependents",
        description="Dependencies",
    )



    # Typed dependency list for the Gantt: [{id, type}]. The M2M only yields the
    # related tasks (no link type), so this reads the through records to carry the
    # FS/SS/FF/SF type the Gantt needs to draw the right arrow.
    gantt_dependencies = JSON(
        description="Gantt Dependencies",
        calculate="compute_gantt_dependencies",
        store=False,
    )

    async def _would_cycle(self, depends_on_id):
        """True if depends_on_id already (transitively) depends on this task, so
        adding self→depends_on_id would close a loop."""
        Link = get_model("FkTaskDependency")
        seen = set()
        stack = [depends_on_id]
        while stack:
            cur = stack.pop()
            if cur == self.id:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            for link in await Link.filter(task=cur).all():
                await link.fetch_related("depends_on_task")
                if link.depends_on_task:
                    stack.append(link.depends_on_task.id)
        return False

    async def gantt_add_dependency(self, depends_on=None, dependency_type="Finish to Start"):
        """Create (or retype) a dependency: this task depends on `depends_on`.
        Used by the Gantt's connector-drag / type menu."""
        if not depends_on or depends_on == self.id:
            raise UserError("Invalid dependency target.")
        if await self._would_cycle(depends_on):
            raise UserError("That would create a circular dependency.")
        Link = get_model("FkTaskDependency")
        existing = await Link.filter(task=self.id, depends_on_task=depends_on).first()
        if existing:
            await existing.update(dependency_type=dependency_type)
        else:
            await Link.create(
                task=self.id,
                depends_on_task=depends_on,
                dependency_type=dependency_type,
            )
        return True

    async def gantt_remove_dependency(self, depends_on=None):
        """Remove the dependency this task has on `depends_on` (Gantt arrow delete)."""
        Link = get_model("FkTaskDependency")
        link = await Link.filter(task=self.id, depends_on_task=depends_on).first()
        if link:
            await link.delete()
        return True

    # The board offers all three; the picker's list is declared in the Gantt view's
    # `reschedule_modes` and pinned against this tuple by the module's tests.
    RESCHEDULE_MODES = _ALL_RESCHEDULE_MODES

    async def _frozen(self):
        """A task in a done or cancelled stage records what happened — a re-plan steps
        over it rather than rewriting history.

        The same test `_is_settled` applies to a predecessor, so "this has happened"
        means one thing wherever it is asked."""
        await self.fetch_related("stage")
        return _is_settled(self)

    async def _downstream(self, roots=None):
        """Everything that depends on this task, at any depth.

        `roots` widens "this task" to every task the move itself put somewhere new — the
        dragged task and the sub-tasks carried with it. None of them is downstream (each
        already sits where the planner put it); what depends on any of them is.

        Returns ``(tasks_by_id, order, incoming)`` — `order` topologically sorted so a
        task is placed only once everything feeding it has been, and `incoming` holding
        EVERY link into a downstream task, including links from tasks outside the set.
        Those are fixed points: a successor waiting on both this chain and something
        untouched must respect both, and dropping the second is how a re-plan produces
        a schedule that satisfies the arrow you dragged and quietly breaks another.
        """
        Link = get_model("FkTaskDependency")
        Task = get_model("ProjectTask")

        # Level by level rather than node by node: one query per depth of the graph.
        roots = set(roots or ()) | {self.id}
        downstream, frontier = set(), sorted(roots)
        while frontier:
            links = await Link.filter(depends_on_task__in=frontier).all()
            frontier = []
            for link in links:
                successor_id = link.task_id
                if successor_id in downstream or successor_id in roots:
                    continue
                downstream.add(successor_id)
                frontier.append(successor_id)

        if not downstream:
            return ({}, [], {})

        incoming = {}
        for link in await Link.filter(task__in=list(downstream)).all():
            incoming.setdefault(link.task_id, []).append(
                (link.depends_on_task_id, link.dependency_type or "Finish to Start")
            )

        needed = set(downstream) | roots
        for edges in incoming.values():
            needed.update(predecessor_id for predecessor_id, _ in edges)
        tasks_by_id = {
            task.id: task for task in await Task.filter(id__in=list(needed)).all()
        }

        # Kahn over the downstream subgraph only — an edge from outside it is a fixed
        # point, never something waiting to be placed.
        remaining = {
            task_id: {
                predecessor_id
                for predecessor_id, _ in incoming.get(task_id, ())
                if predecessor_id in downstream
            }
            for task_id in downstream
        }
        order, ready = [], sorted(t for t, deps in remaining.items() if not deps)
        while ready:
            current = ready.pop(0)
            order.append(current)
            for task_id, deps in remaining.items():
                if current in deps:
                    deps.discard(current)
                    if not deps and task_id not in order and task_id not in ready:
                        ready.append(task_id)
            ready.sort()
        # A cycle cannot be ordered; gantt_add_dependency refuses to create one, but a
        # graph that predates that guard still has to be handled rather than dropped.
        order.extend(sorted(downstream - set(order)))

        return (tasks_by_id, order, incoming)

    # What the "Dependent Tasks" button counts. Aggregated by the database over the whole
    # page in one grouped query — never a query per row.
    dependent_count = Integer(
        aggregate=Count("dependents"), store=False, description="Dependent Tasks"
    )

    # Whether the work this task waits for has actually happened. A dependency that
    # constrains nothing is a note; this is the part of it that means something without
    # the timeline add-on, and it is about task STATE, not dates — the add-on owns the
    # dates, and duplicating that is how the two would come to disagree.
    is_blocked = Boolean(
        default=False,
        description="Blocked",
        calculate="compute_is_blocked",
        store=False,
        hint="Something this task waits for is still open.",
    )

    @Model.calculate("depends_on")
    async def compute_is_blocked(self):
        """One query for the whole page — this is a list and kanban column, so a query
        per row would be one per card on every render."""
        Link = get_model("FkTaskDependency")
        ids = [record.id for record in self if record.id]

        blocked = set()
        if ids:
            links = await Link.filter(task__in=ids).prefetch_related(
                "depends_on_task", "depends_on_task__stage"
            ).all()
            for link in links:
                predecessor = link.depends_on_task
                if predecessor and not _is_settled(predecessor):
                    blocked.add(link.task_id)

        for record in self:
            record.is_blocked = record.id in blocked

    async def open_predecessors(self, settling_ids=()):
        """The tasks this one waits for that have not finished, by name.

        `settling_ids` are tasks being closed in the SAME write. Selecting a whole chain
        and closing it in one action is an ordinary thing to do — and checking each task
        against the state before the write would refuse it, because its predecessors are
        not done *yet* even though they are being closed by the very same instruction.
        Closing them one at a time in order already worked; this stops the batch being
        the one shape that did not.
        """
        Link = get_model("FkTaskDependency")
        settling = set(settling_ids or ())
        links = await Link.filter(task=self.id).prefetch_related(
            "depends_on_task", "depends_on_task__stage"
        ).all()
        return [
            link.depends_on_task.name
            for link in links
            if link.depends_on_task
            and link.depends_on_task.id not in settling
            and not _is_settled(link.depends_on_task)
        ]

    @Model.validate("depends_on")
    async def validate_no_dependency_cycle(self):
        """A task that waits for itself can never start.

        The timeline add-on refuses a loop drawn on its own board, but that guard sits in
        the drag handler — every other door writes `depends_on` straight through and
        reached none of it. So a loop made on the task form was accepted in both tiers,
        and the add-on's cascade then had a ring to walk.

        Read through the RELATION, not the link table: a validator runs while the write
        is still prospective, so the rows being added are not there to query yet and a
        query would approve the very cycle it was asked about.
        """
        ProjectTask = self.__class__
        await self.fetch_related("depends_on")
        seen = set()
        frontier = [task.id for task in (self.depends_on or [])]
        while frontier:
            current_id = frontier.pop()
            if current_id == self.id:
                raise ValidationError(
                    t("{task} would end up waiting for itself.", task=self.name)
                )
            if current_id in seen:
                continue
            seen.add(current_id)
            predecessor = await ProjectTask.filter(
                id=current_id
            ).prefetch_related("depends_on").first()
            if predecessor:
                frontier.extend(task.id for task in (predecessor.depends_on or []))

    async def create(cls, records):
        """The same gate on the way in.

        A task can arrive already closed — an import, an API call, a form that sets the
        stage and the dependencies together — and a rule that only guards `update` is a
        rule anything creating a record walks straight past.

        Checked AFTER the insert rather than from the incoming values: the links are
        written as part of this create, so before it there is nothing to read, and a
        check that queried the link table here would find none and approve everything.
        Raising rolls the whole create back.
        """
        result = await super().create(records)
        for record in result:
            await record.fetch_related("stage")
            if not (record.stage and record.stage.is_done and not record.stage.is_cancelled):
                continue
            waiting_on = await record.open_predecessors()
            if waiting_on:
                raise UserError(
                    t("{task} cannot be created closed — it waits for {blockers}.",
                      task=record.name, blockers=summarize_list(waiting_on))
                )
        return result

    async def update(cls, records, **vals):
        """Closing a task whose dependencies are still open is refused.

        A "Depends On" list that lets the thing depending on it be finished first is a
        note, not a dependency — and closing is how a task is finished in practice
        (dragging a card into Done, as often as pressing the button). Cancelling is
        deliberately still allowed: abandoning blocked work is a legitimate answer.
        """
        if "stage" in vals and await cls._stage_closes(vals["stage"]):
            # Everything being closed by this same write counts as settled for the check.
            settling_ids = {record.id for record in records if record.id}
            for record in records:
                waiting_on = await record.open_predecessors(settling_ids)
                if waiting_on:
                    raise UserError(
                        t("{task} cannot be closed yet — it waits for {blockers}.",
                          task=record.name, blockers=summarize_list(waiting_on))
                    )
        return await super().update(records, **vals)

    async def _stage_closes(cls, stage_ref):
        """Whether moving to this stage means the task is finished (not cancelled)."""
        if not stage_ref:
            return False
        Stage = get_model("ProjectTaskStage")
        stage_id = stage_ref if isinstance(stage_ref, int) else stage_ref.id
        stage = await Stage.filter(id=stage_id).first()
        return bool(stage and stage.is_done and not stage.is_cancelled)

    async def action_view_dependents(self):
        """Open the tasks that are waiting on this one.

        A button rather than a read-only picker on a tab: these are whole tasks with their
        own stage, assignee and dates, and the only useful thing to do with one is OPEN it.
        A disabled chip list can neither be edited (the edge is owned by the other task) nor
        followed, so it spent a tab saying names the reader could not act on.
        """
        return await get_action(
            identifier="project_task_action",
            global_filter=f"Q(depends_on__id={self.id})",
            replace_filter=True,
        )

    async def gantt_reschedule(self, planned_start=None, planned_end=None, mode=None, parent_field=None):
        """Move this task on the timeline.

        `mode` is the planner's answer to what happens to everything that depends on it:

          * Shift the Chain (the default) — every dependent moves by the same signed
            number of days. Correct whatever the link types are, since both ends of
            every task move together, so the gaps a planner left survive.
          * Re-plan What Follows — each dependent's earliest legal date is re-derived
            from the links into it and it is placed on the working days its assignee
            actually has free. A delay is absorbed into slack instead of propagated.
          * Move Only This — the dates are written as dropped and nothing else moves.
            The board is left drawing the links this broke, and the toast names them.

        `parent_field` is sent when the board draws tasks under their parent. A whole move
        (start and end by the same days — not a resize) then carries every sub-task by the
        same days first, so the plan inside the parent keeps its shape; a closed sub-task
        stays put, as a closed dependent does. The cascade above then runs from the task
        AND the sub-tasks that moved, since each of them now sits somewhere new. One
        request, one transaction: a sub-task whose write is refused raises, and nothing
        moves.
        """
        if not planned_start:
            raise UserError(t("A start date is required to reschedule a task."))

        mode = resolve_reschedule_mode(mode, self.RESCHEDULE_MODES)

        new_start = _as_date(planned_start)
        new_end = _as_date(planned_end) or new_start
        old_start = self.planned_start
        old_end = self.planned_end

        if await self._frozen():
            raise UserError(
                t("{task} is closed — its dates record what happened and cannot be moved.",
                  task=self.name)
            )

        await self.update(planned_start=new_start, planned_end=new_end)

        carried, held = [], []
        if parent_field:
            # A task with no end is drawn one day long, ending where it starts.
            delta = whole_move_delta(old_start, old_end or old_start, new_start, new_end)
            if delta:
                carried, held = await shift_subtree(
                    self, parent_field, "planned_start", "planned_end", delta,
                    stays_put=lambda task: task._frozen(),
                )
        result = await self._reschedule_cascade(
            mode, old_start, new_start, new_end, carried, {task.id for task in held}
        )
        return self._with_subtasks(result, carried, held)

    def _with_subtasks(self, result, carried, held):
        """Say what happened under the task, after what happened downstream of it."""
        if carried:
            result["message"] = t(
                "{outcome} {subtasks}", outcome=result["message"],
                subtasks=t_plural(
                    "{count} sub-task moved with it.", "{count} sub-tasks moved with it.",
                    count=len(carried),
                ),
            )
        if held:
            result["color"] = "orange"
            result["message"] = t(
                "{outcome} {subtasks}", outcome=result["message"],
                subtasks=t_plural(
                    "{names} is closed and stayed put.", "{names} are closed and stayed put.",
                    count=len(held), names=summarize_list([task.name for task in held]),
                ),
            )
        return result

    async def _reschedule_cascade(self, mode, old_start, new_start, new_end, carried, held_ids):
        """What the planner's `mode` does downstream, once the task (and the sub-tasks
        carried with it) sit at their new dates. `held_ids` are closed sub-tasks the move
        already reports as staying put, so a dependent among them is not named twice."""
        if mode == MOVE_ONLY_THIS:
            violated, seen_pairs = [], set()
            for task in [self, *carried]:
                for link in await task._violated_links():
                    pair = (link["from"], link["to"])
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        violated.append(link)
            if violated:
                return {
                    "type": "notify",
                    "color": "orange",
                    "message": t_plural(
                        "{task} moved. {names} now conflicts with it.",
                        "{task} moved. {names} now conflict with it.",
                        count=len(violated), task=self.name,
                        names=summarize_list([v["name"] for v in violated]),
                    ),
                    # The links the board should draw as broken. Reported rather than
                    # re-derived in the browser: these are inclusive whole days, so a
                    # task starting the day its predecessor finishes IS a conflict —
                    # a rule the timeline, which draws every bar half-open, cannot see.
                    "violations": [{"from": v["from"], "to": v["to"]} for v in violated],
                }
            return {"type": "notify", "color": "green",
                    "message": t("{task} rescheduled.", task=self.name),
                    "violations": []}

        carried_ids = {task.id for task in carried}
        tasks_by_id, order, incoming = await self._downstream(carried_ids)
        if not order:
            return {"type": "notify", "color": "green",
                    "message": t("{task} rescheduled.", task=self.name)}

        movable, frozen = [], []
        for task_id in order:
            task = tasks_by_id.get(task_id)
            if task is None:
                continue
            if await task._frozen():
                if task.id not in held_ids:
                    frozen.append(task.name)
            else:
                movable.append(task)

        # Where this pass has put things. Seeded with the task that was dragged, so a
        # dependent reads its new position rather than the copy fetched alongside it.
        placed = {self.id: (new_start, new_end)}
        for task in carried:
            placed[task.id] = (task.planned_start, task.planned_end)

        if mode == REPLAN_WHAT_FOLLOWS:
            moved = await self._replan_downstream(movable, tasks_by_id, incoming, placed)
        else:
            delta = (new_start - old_start).days if old_start else 0
            moved = 0
            if delta:
                for task in movable:
                    if not task.planned_start:
                        continue  # unscheduled: nothing to shift
                    shifted_end = (
                        task.planned_end + timedelta(days=delta)
                        if task.planned_end
                        else None
                    )
                    await task.update(
                        planned_start=task.planned_start + timedelta(days=delta),
                        planned_end=shifted_end,
                    )
                    moved += 1

        if frozen:
            return {
                "type": "notify",
                "color": "orange",
                "message": t_plural(
                    "Moved {count} dependent task. {names} is closed and stayed put.",
                    "Moved {count} dependent tasks. {names} are closed and stayed put.",
                    count=moved, names=summarize_list(frozen),
                ),
            }
        if not moved:
            return {"type": "notify", "color": "green",
                    "message": t("{task} rescheduled — nothing downstream had to move.",
                                 task=self.name)}
        return {
            "type": "notify",
            "color": "green",
            "message": t_plural(
                "Rescheduled, carrying {count} dependent task with it.",
                "Rescheduled, carrying {count} dependent tasks with it.",
                count=moved,
            ),
        }

    async def _replan_downstream(self, movable, tasks_by_id, incoming, placed):
        """Re-derive and re-place each downstream task in dependency order.

        Two things decide where a task lands: the links into it (which give the earliest
        day it may start or finish) and its assignee's own working days minus whatever
        they are already committed to. A task keeps its LENGTH — measured in working
        days, or taken from its estimate when it has one — so re-planning moves work
        without quietly resizing it.

        `placed` carries the dates this pass has already decided, seeded with the task
        the planner dragged. Predecessor dates are read from there rather than off the
        record, so a chain three deep uses each link's NEW position instead of whatever
        the in-memory copy happened to be holding.
        """
        Task = get_model("ProjectTask")
        replan_ids = {task.id for task in movable}

        # One calendar per assignee, and one occupancy set per assignee. Both are built
        # once and carried through the loop: each task marks its days as it lands, which
        # is what stops the pass from planning two of them onto the same person's day.
        calendars, occupied = {}, {}

        async def resources_for(task):
            user_id = task.assigned_user_id
            if user_id not in calendars:
                await task.fetch_related("assigned_user")
                calendars[user_id] = await task_calendar.working_calendar(
                    task.assigned_user
                )
                occupied[user_id] = set()
                if user_id:
                    # Everything else already on that person's plate. The tasks this
                    # pass is about to move are excluded — planning around a day that is
                    # about to be vacated is how a re-plan pushes work it did not need
                    # to.
                    committed = await Task.filter(
                        assigned_user=user_id, planned_start__isnull=False
                    ).exclude(id__in=list(replan_ids)).all()
                    for other in committed:
                        occupied[user_id].update(
                            task_calendar.span_days(
                                other.planned_start, other.planned_end
                            )
                        )
            return calendars[user_id], occupied[user_id]

        def dates_of(task_id):
            """Where a predecessor sits — as re-planned by this pass if it was, else as
            stored."""
            if task_id in placed:
                return placed[task_id]
            other = tasks_by_id.get(task_id)
            return (other.planned_start, other.planned_end) if other else (None, None)

        moved = 0
        for task in movable:
            earliest_start, earliest_end = None, None
            for predecessor_id, link_type in incoming.get(task.id, ()):
                predecessor_start, predecessor_end = dates_of(predecessor_id)
                start_bound = earliest_start_for(
                    link_type, predecessor_start, predecessor_end
                )
                if start_bound and (earliest_start is None or start_bound > earliest_start):
                    earliest_start = start_bound
                end_bound = earliest_end_for(
                    link_type, predecessor_start, predecessor_end
                )
                if end_bound and (earliest_end is None or end_bound > earliest_end):
                    earliest_end = end_bound

            if earliest_start is None and earliest_end is None:
                continue  # nothing constrains it; leave the planner's own dates alone

            assignee_calendar, taken_days = await resources_for(task)
            length = task_calendar.working_days_between(
                assignee_calendar, task.planned_start, task.planned_end
            )
            if not length:
                length = task_calendar.working_days_for_hours(
                    assignee_calendar,
                    task.estimated_hours,
                    earliest_start or earliest_end,
                )
            length = max(1, length)

            cursor = earliest_start or earliest_end
            start, end, days = task_calendar.place(
                assignee_calendar, taken_days, cursor, length
            )
            # A Finish-to-Finish or Start-to-Finish link constrains where the task ENDS,
            # which no forward placement can honour directly — push it out a day at a
            # time until its finish clears the bound.
            guard = 0
            while (
                earliest_end
                and end < earliest_end
                and guard < task_calendar.MAX_SEARCH_DAYS
            ):
                cursor = cursor + timedelta(days=1)
                start, end, days = task_calendar.place(
                    assignee_calendar, taken_days, cursor, length
                )
                guard += 1

            taken_days.update(days)
            placed[task.id] = (start, end)
            if (start, end) != (task.planned_start, task.planned_end):
                await task.update(planned_start=start, planned_end=end)
                moved += 1

        return moved

    async def _violated_links(self):
        """The links into and out of this task that no longer hold.

        Each is ``{"from", "to", "name"}`` — the pair so the board can draw that arrow
        as broken, the name so the toast can say which task it clashes with.

        Direct neighbours only: a break further down the chain is reachable only through
        a link that is itself either satisfied or already named here, so walking the
        whole graph would report the same conflict several times over.
        """
        Link = get_model("FkTaskDependency")
        Task = get_model("ProjectTask")
        mine = (self.planned_start, self.planned_end)
        violated = []

        for link in await Link.filter(task=self.id).all():
            predecessor = await Task.filter(id=link.depends_on_task_id).first()
            if predecessor and link_violated(
                link.dependency_type or "Finish to Start",
                (predecessor.planned_start, predecessor.planned_end),
                mine,
            ):
                violated.append(
                    {"from": predecessor.id, "to": self.id, "name": predecessor.name}
                )

        for link in await Link.filter(depends_on_task=self.id).all():
            successor = await Task.filter(id=link.task_id).first()
            if successor and link_violated(
                link.dependency_type or "Finish to Start",
                mine,
                (successor.planned_start, successor.planned_end),
            ):
                violated.append(
                    {"from": self.id, "to": successor.id, "name": successor.name}
                )

        return violated

    @Model.calculate("dependency_links")
    async def compute_gantt_dependencies(self):
        for record in self:
            result = []
            for link in record.dependency_links or []:
                await link.fetch_related("depends_on_task")
                if link.depends_on_task:
                    result.append(
                        {
                            "id": link.depends_on_task.id,
                            "type": link.dependency_type or "Finish to Start",
                        }
                    )
            record.gantt_dependencies = result


def _is_settled(task):
    """Whether a task is finished with — done or abandoned.

    The same test the timeline add-on uses to decide a task is frozen, so "this has
    happened" means one thing across both tiers.
    """
    stage = task.stage
    return bool(stage and (stage.is_done or stage.is_cancelled))


class FkTaskDependency(Model):
    _verbose_name = "Task Dependency"
    _unique_together = [("task", "depends_on_task")]

    task = ManyToOne("ProjectTask", related_name="dependency_links", on_delete="CASCADE")
    depends_on_task = ManyToOne("ProjectTask", related_name="dependent_links", on_delete="CASCADE")
    dependency_type = Selection(
        choices=["Finish to Start", "Start to Start", "Finish to Finish", "Start to Finish"],
        default="Finish to Start",
        max_length=30,
        description="Type",
    )
