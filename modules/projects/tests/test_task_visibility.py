# SPDX-License-Identifier: Apache-2.0
"""Record-rule scoping for ProjectTask.

Policy (see security/security.yaml):
- A contributor (projects_user_group) READS only tasks they're involved in — assigned to
  them, or in a project they're a member of / manage. This is what scopes the timesheet
  grid's task picker (an unfiltered task read) to a user's own work.
- Managers (projects_manager_group) and admins read every task.

Each check runs de-elevated (record rules ON) as the real user, exactly as the API runs it.
Fixtures are staged elevated, then `_as(user)` drops elevation for the assertions.

Run with:
    ./fullfinity-server -c config.yaml test --module projects -k test_task_visibility
"""

from contextlib import asynccontextmanager

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import elevate_ctx


class TestTaskVisibilityRule(TestCase):
    @classmethod
    async def setUpClass(cls):
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        cls.company = await get_model("Company").filter().first()

        cls.contributor = await cls._make_user("Con T", "con_t@task.test", "projects_user_group")
        cls.manager = await cls._make_user("Mgr T", "mgr_t@task.test", "projects_manager_group")

        # Involved via project membership.
        cls.p_member = await Project.create(name="Task Vis — Member", company=cls.company.id)
        await cls.p_member.update(members=[["link", cls.contributor.id]])
        cls.t_member = (await ProjectTask.create(name="Member task", project=cls.p_member.id))[0]

        # Involved via direct assignment (not a project member).
        cls.p_assigned = await Project.create(name="Task Vis — Assigned", company=cls.company.id)
        cls.t_assigned = (
            await ProjectTask.create(
                name="Assigned task", project=cls.p_assigned.id, assigned_user=cls.contributor.id
            )
        )[0]

        # Not involved at all.
        cls.p_other = await Project.create(name="Task Vis — Other", company=cls.company.id)
        cls.t_other = (await ProjectTask.create(name="Other task", project=cls.p_other.id))[0]

    @classmethod
    async def _make_user(cls, name, email, group_identifier):
        User = get_model("User")
        Group = get_model("Group")
        user = (
            await User.create(
                name=name, email=email, state="Activated", default_company=cls.company
            )
        )[0]
        group = await Group.filter(identifier__eq=group_identifier).first()
        await user.update(groups=[["link", group.id]])
        return user

    @asynccontextmanager
    async def _as(self, user):
        env = type(self).env
        orig_user, orig_user_id = env._user, env.user_id
        orig_cids = env.active_company_ids
        env.user = user
        env.active_company_ids = [self.company.id]
        await env.build_caches(only_user_registry=True)
        token = elevate_ctx.set(False)
        try:
            yield
        finally:
            elevate_ctx.reset(token)
            env._user, env.user_id = orig_user, orig_user_id
            env.active_company_ids = orig_cids

    async def test_contributor_sees_only_involved_tasks(self):
        ProjectTask = get_model("ProjectTask")
        async with self._as(self.contributor):
            visible = {t.id for t in await ProjectTask.filter().all()}
        self.assertIn(self.t_member.id, visible, "member of the project → visible")
        self.assertIn(self.t_assigned.id, visible, "assigned to the task → visible")
        self.assertNotIn(self.t_other.id, visible, "uninvolved task must be hidden")

    async def test_uninvolved_task_not_directly_readable(self):
        """The picker can't surface it and a direct fetch returns nothing."""
        ProjectTask = get_model("ProjectTask")
        async with self._as(self.contributor):
            self.assertIsNone(await ProjectTask.filter(id=self.t_other.id).first())

    async def test_manager_sees_all_tasks(self):
        ProjectTask = get_model("ProjectTask")
        async with self._as(self.manager):
            visible = {t.id for t in await ProjectTask.filter().all()}
        for tid in (self.t_member.id, self.t_assigned.id, self.t_other.id):
            self.assertIn(tid, visible)

    async def test_creator_sees_the_tasks_of_a_project_they_created(self):
        """The project rule lets its creator see a project before a team is set; the task
        rule did not, so the creator's own project showed no tasks at all."""
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        async with self._as(self.contributor):
            mine = (await Project.create(name="Task Vis — Created", company=self.company.id))[0]
            task = (await ProjectTask.create(name="Created task", project=mine.id))[0]
            visible = {t.id for t in await ProjectTask.filter().all()}
        self.assertIn(task.id, visible)
