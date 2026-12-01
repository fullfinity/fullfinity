# SPDX-License-Identifier: Apache-2.0
"""A module operation must not inherit the caller's company selection.

Installing, updating or uninstalling a module is a database-wide administrative act. It
is not a person browsing, and it has no business behaving differently depending on which
companies the admin happens to have ticked in the company switcher.

It used to. A UI-triggered operation arrived with the admin's `X-Company-IDs` selection on
the env; the same operation from the CLI arrived with none. Install hooks that loop
companies ("does this company already have X? if not, create it") had their guard read
filtered to the selected companies, while the create they guard is an INSERT and is
filtered by nothing — so the CLI skipped correctly and the UI inserted a duplicate. That
is the crash this test exists to prevent, and it was invisible because every suite runs
via the CLI path.

`Module._system_operation()` clears the selection for the duration, so both paths are the
same path.
"""

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.context import system_ctx
from fullfinity.engine.testing import TestCase


class ModuleOperationScopeTest(TestCase):
    async def test_system_operation_clears_the_company_selection(self):
        """Inside a module operation the selection is empty and marked as system."""
        from fullfinity.modules.core.models.module import _system_operation

        Company = get_model("Company")
        company = await Company.filter().order_by("id ASC").first()
        assert company, "no company fixture"

        env = env_ctx.get()
        original = env.active_company_ids
        try:
            # Simulate a UI-triggered operation: the admin has one company ticked.
            env.active_company_ids = [company.id]
            with _system_operation():
                inside_selection = list(env.active_company_ids)
                inside_system = system_ctx.get()
            after_selection = list(env.active_company_ids)
        finally:
            env.active_company_ids = original

        assert inside_selection == [], (
            f"a module operation must not inherit the caller's company selection; saw "
            f"{inside_selection} — install hooks would behave differently from the CLI"
        )
        assert inside_system is True, (
            "the cleared selection must be marked as a system context, or it reads as "
            "'this user is allowed no companies' and every hook reads nothing"
        )
        assert after_selection == [company.id], "the caller's selection must be restored"

    async def test_guard_read_sees_other_companies_inside_a_module_operation(self):
        """The actual bug: a per-company 'already exists?' guard must see the row.

        This is the shape every install hook uses. With the caller's selection in force,
        the read is filtered to their companies and the guard reports 'nothing here' for
        every other company — then the unfiltered INSERT duplicates.
        """
        from fullfinity.modules.core.models.module import _system_operation

        Company = get_model("Company")
        Contact = get_model("Contact")

        company_a = await Company.create(name="ModOp Scope A")
        company_b = await Company.create(name="ModOp Scope B")
        existing_b = await Contact.create(name="ModOp Existing B", company=company_b.id)

        env = env_ctx.get()
        original = env.active_company_ids
        try:
            env.active_company_ids = [company_a.id]

            # Without the system operation: company B's row is invisible.
            filtered = await Contact.filter(
                company__id=company_b.id, name="ModOp Existing B"
            ).first()

            # Inside it: the guard works, so the hook skips instead of duplicating.
            with _system_operation():
                visible = await Contact.filter(
                    company__id=company_b.id, name="ModOp Existing B"
                ).first()
        finally:
            env.active_company_ids = original

        assert filtered is None, (
            "precondition: with a selection in force the other company's row is filtered "
            "out — if this fails the test is no longer reproducing the bug"
        )
        assert visible is not None and visible.id == existing_b.id, (
            "inside a module operation the guard read must see the existing row; "
            "otherwise every install hook re-creates records that already exist"
        )
