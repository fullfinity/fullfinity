# SPDX-License-Identifier: Apache-2.0
"""Clearing one company's `company_scoped` value leaves every other company's alone.

The per-company values share one JSONB column, written with `jsonb_set`. Postgres' jsonb_set
is STRICT: handed a NULL value it returns NULL — so clearing a value (writing None) while
acting for company B set the whole column to NULL and wiped company A's credentials, with
nothing raised. Pinned on Integration because credentials are where it bites: an admin
clearing a field for one company silently disconnected the others.
"""

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class CompanyScopedClearTest(TestCase):
    async def test_clearing_one_company_keeps_the_others(self):
        Company = get_model("Company")
        Integration = get_model("Integration")
        a = (await Company.create(name="Scoped Clear A"))[0]
        b = (await Company.create(name="Scoped Clear B"))[0]
        integration = (await Integration.create(name="Scoped clear probe"))[0]

        with as_company(a.id):
            await integration.update(sandbox_url="http://a.example")
        with as_company(b.id):
            await integration.update(sandbox_url="http://b.example")
        with as_company(b.id):
            await integration.update(sandbox_url=None)

        with as_company(a.id):
            read_a = await Integration.filter(id=integration.id).bypass_cache().first()
            self.assertEqual(read_a.sandbox_url, "http://a.example")
        with as_company(b.id):
            read_b = await Integration.filter(id=integration.id).bypass_cache().first()
            self.assertFalse(read_b.sandbox_url)
