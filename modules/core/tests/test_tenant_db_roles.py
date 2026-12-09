# SPDX-License-Identifier: Apache-2.0
"""Per-tenant DB isolation (SaaS pool): the role name + password are derived deterministically from
the db name (no credential storage), and the whole mechanism is OFF by default — so self-hosted /
Deploy / every test keeps using the configured global user unchanged."""
from fullfinity.engine import db
from fullfinity.engine.testing import TestCase


class TestTenantDbRoles(TestCase):
    async def test_role_name_deterministic_and_bounded(self):
        # A long tenant db name still yields a ≤63-char, deterministic role starting with t_.
        name = "saas_a_really_long_organization_slug_that_exceeds_limits_1234567890"
        r1, r2 = db.tenant_db_role(name), db.tenant_db_role(name)
        self.assertEqual(r1, r2)
        self.assertTrue(r1.startswith("t_"))
        self.assertLessEqual(len(r1), 63)
        # Different tenants → different roles.
        self.assertNotEqual(db.tenant_db_role("saas_acme_1"), db.tenant_db_role("saas_globex_2"))

    async def test_password_deterministic_and_per_tenant(self):
        self.assertEqual(db.tenant_db_password("saas_acme_1"), db.tenant_db_password("saas_acme_1"))
        self.assertNotEqual(db.tenant_db_password("saas_acme_1"), db.tenant_db_password("saas_globex_2"))

    async def test_flag_off_uses_global_user(self):
        orig = db.per_tenant_roles_enabled
        db.per_tenant_roles_enabled = lambda: False
        try:
            user, _pw = db.pool_credentials("saas_acme_1")
            self.assertFalse(str(user).startswith("t_"))   # the configured global user, not a role
        finally:
            db.per_tenant_roles_enabled = orig

    async def test_flag_on_uses_scoped_tenant_role(self):
        orig = db.per_tenant_roles_enabled
        db.per_tenant_roles_enabled = lambda: True
        try:
            user, pw = db.pool_credentials("saas_acme_1")
            self.assertEqual(user, db.tenant_db_role("saas_acme_1"))
            self.assertEqual(pw, db.tenant_db_password("saas_acme_1"))
        finally:
            db.per_tenant_roles_enabled = orig


class TestTenantRoleExistsWithItsDatabase(TestCase):
    async def test_creating_a_database_creates_its_role_with_it(self):
        """The schema build connects as the tenant role, so the role must exist the moment the
        database does. Created afterwards (by the deploy agent, once the build had finished), the
        build asked for a role nobody had made yet, and no workspace on a SaaS node could be
        created at all."""
        import secrets

        name = f"dev_scratch_role_{secrets.token_hex(4)}"
        manager = db.DatabaseManager()
        made = []

        async def record(db_name):
            made.append(db_name)

        orig = db.create_tenant_role
        db.create_tenant_role = record
        try:
            await manager.create_database(name)
            self.assertEqual(made, [name])
            # Adopting a database that already exists makes sure of its role too.
            await manager.create_database(name)
            self.assertEqual(made, [name, name])
        finally:
            db.create_tenant_role = orig
            await manager.drop_database(name)
