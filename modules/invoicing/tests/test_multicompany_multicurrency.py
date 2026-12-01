# SPDX-License-Identifier: Apache-2.0
"""
Tests for multi-company and multi-currency functionality in the invoicing module.

These tests verify:
1. Company data isolation across all financial operations
2. Correct currency conversion and rounding
3. Account company validation during posting
4. Report filtering by company
5. Payment direction and exchange rate handling
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.Q import Q
from datetime import date, timedelta


class TestReportWizardFilters(TestCase):
    """Tests for report wizard multi-company filtering functions."""

    @classmethod
    async def setUpClass(cls):
        """Set up test data."""
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")

        cls.usd = await Currency.filter(name__eq="USD").first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)

        cls.company_a = await Company.create(name="Report Test Company A", currency=cls.usd.id)
        cls.company_b = await Company.create(name="Report Test Company B", currency=cls.usd.id)

        # Create company-specific accounts
        cls.receivable_a = await Account.create(
            name="AR - Report A",
            code="1100-RPT-A",
            type="Receivable",
        )
        # Link to company A after creation
        await cls.receivable_a.update(companies=[["link", cls.company_a.id]])

        cls.receivable_b = await Account.create(
            name="AR - Report B",
            code="1100-RPT-B",
            type="Receivable",
        )
        await cls.receivable_b.update(companies=[["link", cls.company_b.id]])

        cls.income_a = await Account.create(
            name="Income - Report A",
            code="4000-RPT-A",
            type="Income",
        )
        await cls.income_a.update(companies=[["link", cls.company_a.id]])

        cls.income_b = await Account.create(
            name="Income - Report B",
            code="4000-RPT-B",
            type="Income",
        )
        await cls.income_b.update(companies=[["link", cls.company_b.id]])

        # Shared account (no company restriction)
        cls.shared_account = await Account.create(
            name="Shared Account",
            code="1000-SHARED-RPT",
            type="Bank and Cash",
        )

    async def test_aged_receivables_company_filter(self):
        """Test that aged receivables report filters accounts by company."""
        from fullfinity.modules.invoicing.models.report_wizards import _get_accounts_for_company

        Account = get_model("Account")

        # Get receivable accounts for Company A
        accounts_a = await _get_accounts_for_company(Account, "Receivable", self.company_a.id)

        # Should include Company A's account but not Company B's
        self.assertIn(self.receivable_a.id, accounts_a)
        self.assertNotIn(self.receivable_b.id, accounts_a)

    async def test_profit_loss_company_filter(self):
        """Test that P&L report filters income/expense accounts by company."""
        from fullfinity.modules.invoicing.models.report_wizards import _get_accounts_for_company

        Account = get_model("Account")

        # Get income accounts for Company A
        income_a = await _get_accounts_for_company(Account, "Income", self.company_a.id)

        self.assertIn(self.income_a.id, income_a)
        self.assertNotIn(self.income_b.id, income_a)

    async def test_all_accounts_for_company(self):
        """Test that trial balance gets all accounts for a company."""
        from fullfinity.modules.invoicing.models.report_wizards import _get_all_accounts_for_company

        Account = get_model("Account")

        # Get all accounts for Company A
        accounts_a = await _get_all_accounts_for_company(Account, self.company_a.id)
        account_ids_a = [a.id for a in accounts_a]

        # Should include Company A's accounts
        self.assertIn(self.receivable_a.id, account_ids_a)
        self.assertIn(self.income_a.id, account_ids_a)

        # Should NOT include Company B's accounts
        self.assertNotIn(self.receivable_b.id, account_ids_a)
        self.assertNotIn(self.income_b.id, account_ids_a)

        # Shared account should be included (no company restriction)
        self.assertIn(self.shared_account.id, account_ids_a)

    async def test_shared_account_available_to_all(self):
        """Test that accounts without company restriction are available to all."""
        from fullfinity.modules.invoicing.models.report_wizards import _get_all_accounts_for_company

        Account = get_model("Account")

        # Get accounts for Company A
        accounts_a = await _get_all_accounts_for_company(Account, self.company_a.id)
        account_ids_a = [a.id for a in accounts_a]

        # Get accounts for Company B
        accounts_b = await _get_all_accounts_for_company(Account, self.company_b.id)
        account_ids_b = [a.id for a in accounts_b]

        # Shared account should be in both
        self.assertIn(self.shared_account.id, account_ids_a)
        self.assertIn(self.shared_account.id, account_ids_b)


class TestTaxComputation(TestCase):
    """Tests for tax computation with multi-company validation."""

    @classmethod
    async def setUpClass(cls):
        """Set up test data."""
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Tax = get_model("Tax")
        TaxDistribution = get_model("TaxDistribution")

        cls.usd = await Currency.filter(name__eq="USD").first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)

        cls.company_a = await Company.create(name="Tax Test Company A", currency=cls.usd.id)
        cls.company_b = await Company.create(name="Tax Test Company B", currency=cls.usd.id)

        # Shared tax account
        cls.tax_account_shared = await Account.create(
            name="Tax Payable - Shared",
            code="2200-TAX-SHARED",
            type="Current Liability",
        )

        # Company A only tax account
        cls.tax_account_a = await Account.create(
            name="Tax Payable - Company A",
            code="2200-TAX-A",
            type="Current Liability",
        )
        await cls.tax_account_a.update(companies=[["link", cls.company_a.id]])

        # Tax with shared account
        cls.tax_shared = await Tax.create(
            name="Shared Tax 5%",
            rate=5.0,
            computation_method="Exclusive",
            applies_on="Both",
        )
        await TaxDistribution.create(
            tax=cls.tax_shared.id,
            account=cls.tax_account_shared.id,
            refund_account=cls.tax_account_shared.id,
            percentage=100.0,
        )

        # Tax with company-restricted account
        cls.tax_restricted = await Tax.create(
            name="Restricted Tax 10%",
            rate=10.0,
            computation_method="Exclusive",
            applies_on="Both",
        )
        await TaxDistribution.create(
            tax=cls.tax_restricted.id,
            account=cls.tax_account_a.id,
            refund_account=cls.tax_account_a.id,
            percentage=100.0,
        )

    async def test_tax_computation_shared_account(self):
        """Test tax computation with shared (unrestricted) account works for any company."""
        Tax = get_model("Tax")

        # Should work for Company A
        result_a = await Tax.compute_tax([self.tax_shared], 100.0, False, company_id=self.company_a.id)
        self.assertEqual(result_a["total"], 5.0)

        # Should work for Company B
        result_b = await Tax.compute_tax([self.tax_shared], 100.0, False, company_id=self.company_b.id)
        self.assertEqual(result_b["total"], 5.0)

    async def test_tax_computation_restricted_account_valid(self):
        """Test tax computation works when account is valid for company."""
        Tax = get_model("Tax")

        # Should work for Company A (account is restricted to A)
        result = await Tax.compute_tax([self.tax_restricted], 100.0, False, company_id=self.company_a.id)
        self.assertEqual(result["total"], 10.0)

    async def test_tax_computation_restricted_account_invalid(self):
        """Test tax computation fails when account is not valid for company."""
        Tax = get_model("Tax")

        # Should fail for Company B (account is restricted to A)
        with self.assertRaises(Exception) as context:
            await Tax.compute_tax([self.tax_restricted], 100.0, False, company_id=self.company_b.id)

        self.assertIn("not available for the document's company", str(context.exception))

    async def test_tax_computation_negative_amount(self):
        """Test tax computation preserves sign for credit notes."""
        Tax = get_model("Tax")

        result = await Tax.compute_tax([self.tax_shared], -100.0, False, company_id=self.company_a.id)
        self.assertEqual(result["total"], -5.0)  # Should be negative

    async def test_tax_inclusive_computation(self):
        """Test inclusive tax computation."""
        Tax = get_model("Tax")
        TaxDistribution = get_model("TaxDistribution")
        Account = get_model("Account")

        # Create inclusive tax
        tax_inclusive = await Tax.create(
            name="Inclusive Tax 10%",
            rate=10.0,
            computation_method="Inclusive",
            applies_on="Both",
        )

        tax_account = await Account.create(
            name="Tax Payable - Inclusive Test",
            code="2200-TAX-INC",
            type="Current Liability",
        )

        await TaxDistribution.create(
            tax=tax_inclusive.id,
            account=tax_account.id,
            refund_account=tax_account.id,
            percentage=100.0,
        )

        # For inclusive: base 110, rate 10%
        # Tax = 110 - (110 / 1.10) = 110 - 100 = 10
        result = await Tax.compute_tax([tax_inclusive], 110.0, False, company_id=self.company_a.id)
        self.assertAlmostEqual(result["total"], 10.0, places=2)


class TestCurrencyRateConversion(TestCase):
    """Tests for currency rate fetching and conversion."""

    @classmethod
    async def setUpClass(cls):
        """Set up test data."""
        Currency = get_model("Currency")
        Company = get_model("Company")
        CurrencyRate = get_model("CurrencyRate")

        cls.usd = await Currency.filter(name__eq="USD").first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)

        cls.eur = await Currency.filter(name__eq="EUR").include_archived().first()
        if not cls.eur:
            cls.eur = await Currency.create(name="EUR", symbol="€", rounding=0.01, active=True)

        cls.gbp = await Currency.filter(name__eq="GBP").include_archived().first()
        if not cls.gbp:
            cls.gbp = await Currency.create(name="GBP", symbol="£", rounding=0.01, active=True)

        cls.company = await Company.create(name="Currency Test Company", currency=cls.usd.id)

        # Create historical rates
        await CurrencyRate.create(
            currency=cls.eur.id,
            company=cls.company.id,
            date=date.today() - timedelta(days=30),
            rate=1.05,  # Old rate
        )
        await CurrencyRate.create(
            currency=cls.eur.id,
            company=cls.company.id,
            date=date.today(),
            rate=1.10,  # Current rate
        )

    async def test_get_rate_returns_most_recent(self):
        """Test that get_rate returns the most recent rate on or before the date."""
        CurrencyRate = get_model("CurrencyRate")

        rate = await CurrencyRate.get_rate(self.eur.id, self.company.id, date.today())
        self.assertAlmostEqual(rate, 1.10, places=2)

        # Get rate for a date between the two rates
        rate_old = await CurrencyRate.get_rate(self.eur.id, self.company.id, date.today() - timedelta(days=15))
        self.assertAlmostEqual(rate_old, 1.05, places=2)

    async def test_get_rate_company_currency_returns_1(self):
        """Test that getting rate for company's own currency returns 1.0."""
        CurrencyRate = get_model("CurrencyRate")

        rate = await CurrencyRate.get_rate(self.usd.id, self.company.id, date.today())
        self.assertEqual(rate, 1.0)

    async def test_a_currency_with_no_rate_is_unanswerable_never_1(self):
        """A currency with no rate on file answers None — it does not default to par.

        1.0 is a plausible number nobody measured: it says these two currencies trade at par
        and it multiplies silently, so a foreign-currency document booked at par and looked
        entirely correct. None cannot be multiplied by accident, which forces each caller to
        say what it wants — display surfaces degrade, anything that books money raises.
        """
        CurrencyRate = get_model("CurrencyRate")

        # GBP has no rate defined
        self.assertIsNone(await CurrencyRate.get_rate(self.gbp.id, self.company.id, date.today()))
        with self.assertRaises(UserError):
            await CurrencyRate.get_rate(
                self.gbp.id, self.company.id, date.today(), required=True
            )

    async def test_currency_conversion(self):
        """Test converting between currencies."""
        CurrencyRate = get_model("CurrencyRate")

        # Convert 100 EUR to USD (rate 1.10)
        # 100 EUR * 1.10 = 110 USD
        amount = await CurrencyRate.convert(100.0, self.eur.id, self.usd.id, self.company.id, date.today())
        self.assertAlmostEqual(amount, 110.0, places=2)

        # Convert 110 USD to EUR
        # 110 USD / 1.10 = 100 EUR
        amount_back = await CurrencyRate.convert(110.0, self.usd.id, self.eur.id, self.company.id, date.today())
        self.assertAlmostEqual(amount_back, 100.0, places=2)


class TestFloatRounding(TestCase):
    """Tests for float rounding functions."""

    async def test_round_float_basic(self):
        """Test basic float rounding with rounding factor."""
        from fullfinity.engine.utils import round_float

        # Standard rounding (0.01)
        self.assertEqual(round_float(100.125, rounding=0.01), 100.13)
        self.assertEqual(round_float(100.124, rounding=0.01), 100.12)
        self.assertEqual(round_float(100.1249, rounding=0.01), 100.12)

    async def test_round_float_digits(self):
        """Test float rounding with digits parameter."""
        from fullfinity.engine.utils import round_float

        self.assertEqual(round_float(100.125, digits=2), 100.13)
        self.assertEqual(round_float(100.1234, digits=3), 100.123)

    async def test_round_float_jpy(self):
        """Test JPY-style rounding (whole numbers)."""
        from fullfinity.engine.utils import round_float

        # JPY rounding (1 = no decimals)
        self.assertEqual(round_float(100.5, rounding=1), 101)
        self.assertEqual(round_float(100.4, rounding=1), 100)
        self.assertEqual(round_float(100.49, rounding=1), 100)

    async def test_round_float_none(self):
        """Test that None returns 0.0."""
        from fullfinity.engine.utils import round_float

        self.assertEqual(round_float(None, rounding=0.01), 0.0)

    async def test_is_zero(self):
        """Test is_zero function."""
        from fullfinity.engine.utils import is_zero

        self.assertTrue(is_zero(0.001, rounding=0.01))
        self.assertFalse(is_zero(0.01, rounding=0.01))

    async def test_compare(self):
        """Test compare function."""
        from fullfinity.engine.utils import compare

        self.assertEqual(compare(1.001, 1.002, rounding=0.01), 0)  # Equal after rounding
        self.assertEqual(compare(1.01, 1.02, rounding=0.01), -1)  # First is smaller
        self.assertEqual(compare(1.02, 1.01, rounding=0.01), 1)  # First is larger


class TestPaymentDirection(TestCase):
    """Tests for payment direction logic."""

    async def test_payment_direction_mapping(self):
        """Test that document types map to correct payment direction."""
        # Payment direction logic:
        # is_inbound = True means we RECEIVE money (deposit to bank)
        # is_inbound = False means we PAY money (withdrawal from bank)

        # Customer Invoice: Customer owes us → We RECEIVE payment
        doc_type = "Customer Invoice"
        is_inbound = doc_type in ["Customer Invoice", "Debit Note"]
        self.assertTrue(is_inbound)

        # Vendor Bill: We owe vendor → We PAY vendor
        doc_type = "Vendor Bill"
        is_inbound = doc_type in ["Customer Invoice", "Debit Note"]
        self.assertFalse(is_inbound)

        # Credit Note: We owe customer (refund) → We PAY out
        doc_type = "Credit Note"
        is_inbound = doc_type in ["Customer Invoice", "Debit Note"]
        self.assertFalse(is_inbound)

        # Debit Note: Vendor owes us more → We RECEIVE payment
        doc_type = "Debit Note"
        is_inbound = doc_type in ["Customer Invoice", "Debit Note"]
        self.assertTrue(is_inbound)


class TestAccountCompanyFiltering(TestCase):
    """Tests for account company filtering helper functions."""

    @classmethod
    async def setUpClass(cls):
        """Set up test data."""
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")

        cls.usd = await Currency.filter(name__eq="USD").first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)

        cls.company_x = await Company.create(name="Account Filter Test X", currency=cls.usd.id)
        cls.company_y = await Company.create(name="Account Filter Test Y", currency=cls.usd.id)

        # Create accounts with different company restrictions
        cls.account_x_only = await Account.create(
            name="Account X Only",
            code="TEST-X-ONLY",
            type="Expense",
        )
        await cls.account_x_only.update(companies=[["link", cls.company_x.id]])

        cls.account_y_only = await Account.create(
            name="Account Y Only",
            code="TEST-Y-ONLY",
            type="Expense",
        )
        await cls.account_y_only.update(companies=[["link", cls.company_y.id]])

        cls.account_both = await Account.create(
            name="Account Both",
            code="TEST-BOTH",
            type="Expense",
        )
        await cls.account_both.update(companies=[["link", cls.company_x.id], ["link", cls.company_y.id]])

        cls.account_shared = await Account.create(
            name="Account No Restriction",
            code="TEST-SHARED",
            type="Expense",
        )

    async def test_company_restricted_accounts(self):
        """Test that company-restricted accounts are properly filtered."""
        from fullfinity.modules.invoicing.models.report_wizards import _get_accounts_for_company

        Account = get_model("Account")

        # Get expense accounts for Company X
        accounts_x = await _get_accounts_for_company(Account, "Expense", self.company_x.id)

        # X-only and Both should be included
        self.assertIn(self.account_x_only.id, accounts_x)
        self.assertIn(self.account_both.id, accounts_x)
        self.assertIn(self.account_shared.id, accounts_x)

        # Y-only should NOT be included
        self.assertNotIn(self.account_y_only.id, accounts_x)

    async def test_unrestricted_accounts_available_everywhere(self):
        """Test that unrestricted accounts are available to all companies."""
        from fullfinity.modules.invoicing.models.report_wizards import _get_accounts_for_company

        Account = get_model("Account")

        # Get expense accounts for both companies
        accounts_x = await _get_accounts_for_company(Account, "Expense", self.company_x.id)
        accounts_y = await _get_accounts_for_company(Account, "Expense", self.company_y.id)

        # Shared account should be in both
        self.assertIn(self.account_shared.id, accounts_x)
        self.assertIn(self.account_shared.id, accounts_y)

    async def test_multi_company_account(self):
        """Test that accounts with multiple companies are correctly filtered."""
        from fullfinity.modules.invoicing.models.report_wizards import _get_accounts_for_company
        from fullfinity.engine.base import get_model

        Account = get_model("Account")

        # Account with both companies should be available to both
        accounts_x = await _get_accounts_for_company(Account, "Expense", self.company_x.id)
        accounts_y = await _get_accounts_for_company(Account, "Expense", self.company_y.id)

        self.assertIn(self.account_both.id, accounts_x)
        self.assertIn(self.account_both.id, accounts_y)


class TestSharedCompanyReferenceValidation(TestCase):
    """The engine's cross-company reference check understands SHARED master data.

    A model declaring `company` (M2O) is owned by one company; a model declaring
    `companies` (M2M) — Account, Tax — is shared: usable by the companies linked to it, and
    by everyone while that set is empty. Before the set-valued form existed, the check
    resolved a shared target's company to None and waved EVERY reference through, so only
    the app-level guards that happened to be written caught a company-B document pointing
    at a company-A-only account.
    """

    @classmethod
    async def setUpClass(cls):
        Company = get_model("Company")
        Currency = get_model("Currency")
        Account = get_model("Account")

        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)

        cls.co_a = await Company.create(name="Shared Ref Co A", currency=cls.usd.id)
        cls.co_b = await Company.create(name="Shared Ref Co B", currency=cls.usd.id)

        cls.acct_a_only = await Account.create(
            name="A Only", code="SREF-A", type="Expense",
        )
        await cls.acct_a_only.update(companies=[["link", cls.co_a.id]])

        cls.acct_unlinked = await Account.create(
            name="Unlinked", code="SREF-NONE", type="Expense",
        )

        cls.acct_both = await Account.create(
            name="Both", code="SREF-BOTH", type="Expense",
        )
        await cls.acct_both.update(companies=[["link", cls.co_a.id], ["link", cls.co_b.id]])

    async def _company_ids_of(self, record):
        """Resolve a target's company set through the engine helper under test."""
        Account = get_model("Account")
        probe = await Account.filter(id=record.id).first()
        return await probe._company_ids_of(Account, record.id)

    async def test_linked_account_resolves_to_its_companies(self):
        ids = await self._company_ids_of(self.acct_a_only)
        self.assertEqual(ids, frozenset([self.co_a.id]))

    async def test_multi_linked_account_resolves_to_all_of_them(self):
        ids = await self._company_ids_of(self.acct_both)
        self.assertEqual(ids, frozenset([self.co_a.id, self.co_b.id]))

    async def test_unlinked_account_objects_to_nothing(self):
        """An empty set is what lets shipped master data work before anyone adopts it."""
        ids = await self._company_ids_of(self.acct_unlinked)
        self.assertEqual(ids, frozenset())

    async def test_declaration_is_keyed_on_field_name_not_type(self):
        """`User.allowed_companies` is also an M2M to Company but means "may act for".

        Reading it as ownership would refuse any write referencing a user whose grant list
        does not happen to include the writing company.
        """
        Account = get_model("Account")
        User = get_model("User")
        probe = await Account.filter(id=self.acct_both.id).first()

        self.assertEqual(probe._company_declaration(Account)[0], "shared")
        self.assertIsNone(probe._company_declaration(User))

    async def test_visibility_predicate_matches_linked_and_unlinked(self):
        """`company_visibility_q` — one predicate instead of one per call site."""
        Account = get_model("Account")
        visible = await Account.filter(
            Account.company_visibility_q(self.co_b.id) & Q(code__startswith="SREF-")
        ).all()
        codes = {a.code for a in visible}
        self.assertIn("SREF-BOTH", codes)
        self.assertIn("SREF-NONE", codes, "an unlinked account stays available to everyone")
        self.assertNotIn("SREF-A", codes, "another company's account must not be visible")
