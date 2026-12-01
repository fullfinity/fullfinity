# SPDX-License-Identifier: Apache-2.0
"""A project's email alias: mail to it becomes a task in the project.

Run: ./fullfinity-server -c config.yaml test --module projects -k test_project_email_alias
"""
import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestProjectEmailAlias(TestCase):
    async def test_mail_to_the_alias_becomes_a_task_in_the_project(self):
        alias = f"proj-{uuid.uuid4().hex[:6]}"
        project = (await get_model("Project").create(name="Website Rebuild", email_alias=alias))[0]
        route, task = await get_model("EmailRoute").route_inbound(
            [f"{alias}@example.test"], "client@example.test", "Fix the footer", "Body")
        self.assertIsNotNone(route)
        task = await get_model("ProjectTask").filter(id=task.id).first()
        self.assertEqual((task.name, task.project_id), ("Fix the footer", project.id))
        # The route says who it belongs to, so nobody edits it in the wrong place.
        self.assertEqual(route.managed_by, "Project: Website Rebuild")

    async def test_clearing_the_alias_stops_the_route(self):
        alias = f"proj-{uuid.uuid4().hex[:6]}"
        project = (await get_model("Project").create(name="Paused", email_alias=alias))[0]
        await project.update(email_alias="")
        route, _ = await get_model("EmailRoute").route_inbound(
            [f"{alias}@example.test"], "client@example.test", "Anyone?", "Body")
        self.assertIsNone(route)
