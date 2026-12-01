# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Tests for AccountGroup — the type-backed grouping used by configurable reports.

Covers: type-backed membership data, hierarchy (parent/child + parent_path),
account-type validation, and is_system deletion protection (the ORM _system_protected
guard) for shipped/standard groups.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, ValidationError, UserError


class TestAccountGroup(TestCase):
    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        sfx = str(uuid.uuid4())[:6]
        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"AG Co {sfx}", currency=cls.usd.id)

    async def test_type_backed_group(self):
        AccountGroup = get_model("AccountGroup")
        g = await AccountGroup.create(
            name="Current Assets",
            types=["Bank and Cash", "Receivable", "Current Assets", "Prepayments"],
        )
        g = await AccountGroup.filter(id=g.id).first()
        self.assertEqual(len(g.types), 4)
        self.assertTrue("Receivable" in g.types)

    async def test_hierarchy_parent_path(self):
        AccountGroup = get_model("AccountGroup")
        assets = await AccountGroup.create(name="Assets")
        current = await AccountGroup.create(name="Current Assets (child)", parent=assets.id)
        current = await AccountGroup.filter(id=current.id).first()
        # parent_path is the id-based materialised path maintained by the tree primitive
        self.assertTrue(str(assets.id) in (current.parent_path or ""))
        # descendant rollup query
        descendants = await AccountGroup.filter(parent_path__startswith=assets.parent_path).all()
        self.assertTrue(any(d.id == current.id for d in descendants))

    async def test_invalid_type_rejected(self):
        AccountGroup = get_model("AccountGroup")
        with self.assertRaises(ValidationError):
            await AccountGroup.create(name="Bad", types=["Not A Real Type"])

    async def test_system_group_cannot_be_deleted(self):
        AccountGroup = get_model("AccountGroup")
        g = await AccountGroup.create(name="Standard Group", is_system=True)
        with self.assertRaises(UserError):
            await g.delete()
        # bypass for programmatic teardown still works
        await g.with_ctx(allow_system_delete=True).delete()

    async def test_explicit_account_membership(self):
        AccountGroup = get_model("AccountGroup")
        Account = get_model("Account")
        sfx = str(uuid.uuid4())[:6]
        acc = await Account.create(name="Special", code=f"9-{sfx}", type="Other Income")
        # M2M assignment uses command notation: ["link", id] links an existing record.
        g = await AccountGroup.create(name="Custom", types=[], accounts=[["link", acc.id]])
        g = await AccountGroup.filter(id=g.id).prefetch_related("accounts").first()
        self.assertTrue(any(a.id == acc.id for a in (g.accounts or [])))
