# SPDX-License-Identifier: Apache-2.0
"""Fixture tests for projects `data` ledger hooks (schema_changes.yaml).

Each `data` entry runs a hand-written hook whose correctness is only checkable by example,
so the schema gate requires a fixture that exercises it on a real database.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

from fullfinity.modules.projects.migrations import migrate_project_timesheets


class MigrateProjectTimesheetsTest(TestCase):
    """`data` id=1: copy legacy ProjectTimesheet rows into the unified Timesheet.

    The standalone `projecttimesheet` table no longer exists in the current schema, so the
    fixture simulates a pre-migration DB by re-creating it, seeding a row, and asserting the
    hook copies it into `timesheet` against the same task.
    """

    async def test_legacy_rows_copied(self):
        conn = self.env.conn
        Project = get_model("Project")
        ProjectTask = get_model("ProjectTask")
        Timesheet = get_model("Timesheet")

        project = (await Project.create(name="Replay Project"))[0]
        task = (await ProjectTask.create(name="Replay Task", project=project))[0]

        await self.execute_ddl(
            "CREATE TABLE IF NOT EXISTS projecttimesheet ("
            "id serial PRIMARY KEY, user_id integer, date date, hours double precision, "
            "description varchar(255), task_id integer, project_id integer)"
        )
        try:
            await conn.execute(
                "INSERT INTO projecttimesheet (date, hours, description, task_id, project_id) "
                "VALUES (CURRENT_DATE, 4.0, 'legacy work', $1, $2)",
                task.id, project.id,
            )

            await migrate_project_timesheets(self.env)

            rows = await Timesheet.filter(task=task.id).bypass_cache().all()
            self.assertEqual(len(rows), 1)
            self.assertAlmostEqual(rows[0].hours, 4.0, places=2)
        finally:
            await self.execute_ddl("DROP TABLE IF EXISTS projecttimesheet")

    async def test_no_op_without_legacy_table(self):
        """A clean no-op when the legacy table is absent (fresh DB / second run)."""
        await migrate_project_timesheets(self.env)
