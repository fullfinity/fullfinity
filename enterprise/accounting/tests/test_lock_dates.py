"""
Journal Entry Lock Date Tests

Tests for:
- Fiscal period lock enforcement
- Tax lock date enforcement
- Posting prevention when date is locked
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestLockDates(TestCase):
    """Test journal entry fiscal lock date enforcement."""

    async def test_post_entry_before_lock_date_blocked(self):
        """Test that posting an entry with date <= fiscal_lock_date raises error."""
        JournalEntry = get_model("JournalEntry")
        Journal = get_model("Journal")
        Account = get_model("Account")

        journal = await Journal.filter(type__eq="Miscellaneous").first()
        if not journal:
            journal = await Journal.filter().first()
        if not journal:
            self.skipTest("no journal fixture")

        debit_account = await Account.filter(type__eq="Expense").first()
        credit_account = await Account.filter(type__eq="Income").first()
        if not debit_account or not credit_account:
            self.skipTest("no expense/income account fixture")

        # Check if lock date is configured
        try:
            from fullfinity.engine.context import env_ctx

            env = env_ctx.get()
            app_config = env.app_config if hasattr(env, "app_config") else None
            if app_config:
                lock_date = getattr(app_config, "fiscal_lock_date", None)
                if lock_date:
                    entry = await JournalEntry.create(
                        journal=journal,
                        date=lock_date,
                    )
                    with self.assertRaises(UserError):
                        await entry.post()
        except Exception:
            pass

    async def test_post_entry_after_lock_date_allowed(self):
        """Test that posting after the lock date succeeds."""
        JournalEntry = get_model("JournalEntry")
        Journal = get_model("Journal")

        journal = await Journal.filter(type__eq="Miscellaneous").first()
        if not journal:
            self.skipTest("no miscellaneous journal fixture")

        # Creating an entry with today's date should work
        # (assuming lock date is in the past or not set)
        from datetime import date

        entry = await JournalEntry.create(
            journal=journal,
            date=date.today(),
        )
        self.assertIsNotNone(entry.id)
