# SPDX-License-Identifier: Apache-2.0
"""A request may name only a database this deployment serves.

The `X-DB-NAME` header or `db` cookie used to open any database the role could connect to:
DB_FILTER was consulted only to list databases in the selector, and nothing asked who owned
the one named.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k NamedDatabaseAdmission
"""
from unittest import mock

from starlette.requests import Request

from fullfinity.engine import middleware
from fullfinity.engine.db import DatabaseManager
from fullfinity.engine.testing import TestCase


def _request(host):
    return Request({"type": "http", "method": "GET", "path": "/", "query_string": b"",
                    "headers": [(b"host", host.encode())]})


class TestNamedDatabaseAdmission(TestCase):
    def _with_filter(self, value):
        from fullfinity.engine import config as config_module

        merged = dict(config_module.GLOBAL_CONFIG or {}, DB_FILTER=value)
        return mock.patch.object(config_module, "GLOBAL_CONFIG", merged)

    def test_db_filter_applies_to_a_named_database(self):
        with self._with_filter("^%s$"):
            self.assertTrue(middleware._host_serves(_request("acme.example.app"), "acme"))
            self.assertFalse(middleware._host_serves(_request("acme.example.app"), "beta"))

    def test_no_filter_serves_any_name(self):
        with self._with_filter(None):
            self.assertTrue(middleware._host_serves(_request("acme.example.app"), "beta"))

    async def test_only_databases_the_role_owns_are_served(self):
        manager = DatabaseManager()
        self.assertTrue(await manager.database_owned(self.env.db_name))
        self.assertFalse(await manager.database_owned("template1"))
        self.assertFalse(await manager.database_owned("postgres"))

    async def test_another_applications_database_is_neither_listed_nor_served(self):
        # One Postgres role often owns every application's databases on a developer's machine
        # or a small server; the control panel listed Odoo databases and a request could name
        # one. A real database the role owns, with no Fullfinity tables, must be refused.
        import uuid

        import asyncpg

        from fullfinity.engine import db
        from fullfinity.engine.api.database import get_filtered_databases
        from fullfinity.engine.config import get_config

        name = f"dev_scratch_foreign_{uuid.uuid4().hex[:8]}"

        async def admin():
            return await asyncpg.connect(
                user=get_config("DB_USERNAME"), password=get_config("DB_PASSWORD"),
                host=get_config("DB_HOST"), port=get_config("DB_PORT"), database="postgres")

        conn = await admin()
        try:
            await conn.execute(f'CREATE DATABASE "{name}"')
        finally:
            await conn.close()
        try:
            db.database_list_changed()
            self.assertFalse(await DatabaseManager().database_owned(name))
            self.assertNotIn(name, await get_filtered_databases())
            # And this suite's own database still is both.
            self.assertTrue(await DatabaseManager().database_owned(self.env.db_name))
            self.assertIn(self.env.db_name, await get_filtered_databases())
        finally:
            conn = await admin()
            try:
                await conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
            finally:
                await conn.close()
            db.database_list_changed()
