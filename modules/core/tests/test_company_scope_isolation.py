# SPDX-License-Identifier: Apache-2.0
"""The multi-company read filter must fail CLOSED for a user, OPEN for the system.

`env.active_company_ids` is the company switcher's SELECTION (which companies are ticked),
and the middleware builds it from the user's `allowed_companies`. An empty selection is
therefore ambiguous, and the two readings are opposites:

  - no user at all (CLI, cron, module install, anonymous public request) -> unfiltered;
    every system-level operation depends on this
  - an authenticated user whose selection is empty -> they are allowed NO companies, so
    they must see NOTHING

Both once returned "no filter", so the second case failed open: a user with no companies
could read every company's rows. These tests pin both branches so the fail-open cannot
come back.
"""

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.models import system_context  # engine-internal, not a `base` export
from fullfinity.engine.testing import TestCase


class CompanyScopeIsolationTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        Company = get_model("Company")
        Contact = get_model("Contact")

        cls.co_a = await Company.create(name="Scope Isolation A")
        cls.co_b = await Company.create(name="Scope Isolation B")

        cls.contact_a = await Contact.create(name="Scope Contact A", company=cls.co_a.id)
        cls.contact_b = await Contact.create(name="Scope Contact B", company=cls.co_b.id)

    async def _read_both(self):
        Contact = get_model("Contact")
        rows = await Contact.filter(
            id__in=[self.contact_a.id, self.contact_b.id]
        ).all()
        return sorted(r.name for r in rows)

    async def test_selection_scopes_reads_to_the_selected_company(self):
        env = env_ctx.get()
        original = env.active_company_ids
        try:
            env.active_company_ids = [self.co_a.id]
            names = await self._read_both()
        finally:
            env.active_company_ids = original

        assert names == ["Scope Contact A"], (
            f"a selection of [A] must return only company A's row, got {names}"
        )

    async def test_empty_selection_with_a_user_returns_nothing(self):
        """THE fail-open regression. A user allowed no companies sees no company data."""
        env = env_ctx.get()
        original_companies = env.active_company_ids
        original_user_id = env.user_id
        try:
            env.active_company_ids = []
            env.user_id = original_user_id or 1  # any authenticated user
            names = await self._read_both()
        finally:
            env.active_company_ids = original_companies
            env.user_id = original_user_id

        assert names == [], (
            f"an authenticated user with an empty company selection must read NOTHING; "
            f"got {names} — the company filter has failed open"
        )

    async def test_empty_selection_without_a_user_is_unfiltered(self):
        """The system branch. CLI, cron and module installs depend on reading every
        company, so a no-user context must stay unfiltered."""
        env = env_ctx.get()
        original_companies = env.active_company_ids
        original_user_id = env.user_id
        try:
            env.active_company_ids = []
            env.user_id = None
            names = await self._read_both()
        finally:
            env.active_company_ids = original_companies
            env.user_id = original_user_id

        assert names == ["Scope Contact A", "Scope Contact B"], (
            f"a system context (no user) must read across companies, got {names}"
        )

    async def test_system_context_with_a_bot_user_is_unfiltered(self):
        """A cron/automation attributes a bot user for AUTHORSHIP but carries no company
        selection. Without the system marker that looks identical to a user allowed no
        companies, and every scheduled job silently reads nothing."""
        env = env_ctx.get()
        original_companies = env.active_company_ids
        original_user_id = env.user_id
        try:
            env.active_company_ids = []
            env.user_id = original_user_id or 1
            with system_context():
                names = await self._read_both()
        finally:
            env.active_company_ids = original_companies
            env.user_id = original_user_id

        assert names == ["Scope Contact A", "Scope Contact B"], (
            f"a system job (bot user, no selection) must still read across companies, "
            f"got {names} — scheduled jobs would silently do nothing"
        )
