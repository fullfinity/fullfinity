# SPDX-License-Identifier: Apache-2.0
"""Fixture tests for invoicing `data` ledger hooks (schema_changes.yaml).

Each `data` entry runs a hand-written hook whose correctness is only checkable by
example, so the schema gate requires a fixture that exercises it on a real database.
"""
import os
import shutil
import tempfile

import yaml

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import Model, env_ctx, get_model

from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase
from fullfinity.modules.invoicing.migrations import (
    adopt_base_chart_for_all_companies,
    clear_placeholder_document_numbers,
    backfill_account_company_overlays,
    carry_account_settings_into_key_accounts,
    carry_recurring_entry_columns,
    promote_terms_conditions_to_html,
    recompute_foreign_currency_totals,
    rename_stock_input_role_to_grni,
    sign_refund_tax_bases,
    stamp_currency_on_company_currency_lines,
    store_rule_mapped_line_taxes,
)


class BackfillAccountCompanyOverlaysTest(TestCase):
    """`data` id=2: scope existing accounts to companies that already adopted a fiscal
    localization, recording each company's national code/name overlay.

    Simulates a pre-fix database: a shared account with no company overlay, and a
    company whose `fiscal_localization` points at a (throwaway) localization module
    whose chart re-numbers/re-labels that account. The hook must create the
    FkAccountCompany overlay carrying the localization's code + name.
    """

    async def test_backfill_creates_per_company_overlay(self):
        Account = get_model("Account")
        Company = get_model("Company")
        CompanyConfig = get_model("CompanyConfig")
        Module = get_model("Module")
        Fk = get_model("FkAccountCompany")
        Currency = get_model("Currency")

        # A shared role account with the template (pre-localization) code/name.
        account = (await Account.create(
            identifier="acc_backfill_test",
            code="0000",
            name="Base Name",
            type="Receivable",
        ))[0]

        # A throwaway "localization" module whose chart re-codes/-labels that account.
        tmp = tempfile.mkdtemp(prefix="dev_scratch_l10n_")
        os.makedirs(os.path.join(tmp, "data"), exist_ok=True)
        with open(os.path.join(tmp, "data", "chart_of_accounts.yaml"), "w") as f:
            yaml.safe_dump(
                [{"data_type": "Account", "identifier": "acc_backfill_test",
                  "code": "XY99", "name": "Localized Name"}],
                f,
            )
        category = await get_model("ModuleCategory").filter().first()
        module = (await Module.create(
            identifier="l10n_backfill_test",
            name="Backfill Test",
            description="throwaway fixture localization",
            icon="Landmark",
            state="Installed",
            category=category.id,
            path=tmp,
        ))[0]

        cur = await Currency.filter().first()
        company = (await Company.create(name="Backfill Co", currency=cur.id))[0]
        await CompanyConfig.set_value("fiscal_localization", module.id, company.id)

        try:
            # No overlay before the hook runs.
            before = await Fk.filter(account__id=account.id, company__id=company.id).first()
            self.assertIsNone(before)

            await backfill_account_company_overlays(self.env)

            overlay = await Fk.filter(
                account__id=account.id, company__id=company.id
            ).bypass_cache().first()
            self.assertIsNotNone(overlay, "backfill must create the per-company overlay")
            self.assertEqual(overlay.code, "XY99")
            self.assertEqual(overlay.name, "Localized Name")

            # Idempotent: a second run updates in place, does not duplicate.
            await backfill_account_company_overlays(self.env)
            rows = await Fk.filter(
                account__id=account.id, company__id=company.id
            ).bypass_cache().all()
            self.assertEqual(len(rows), 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    async def test_no_op_without_localization(self):
        """A company with no fiscal localization configured is left untouched."""
        Company = get_model("Company")
        Currency = get_model("Currency")
        cur = await Currency.filter().first()
        await Company.create(name="No-l10n Co", currency=cur.id)
        # Must not raise.
        await backfill_account_company_overlays(self.env)


class CarryRecurringEntryColumnsTest(TestCase):
    """`data` id=8: carry pre-rename recurring-invoice columns into the generic
    recurring-entry columns after the RecurringInvoice → RecurringEntry model rename.

    Simulates a pre-rename database: re-add the legacy columns to the renamed tables,
    stash values there while nulling the new columns, then assert the hook copies each
    legacy value into its new counterpart (and is idempotent / a no-op on a fresh DB).
    """

    async def _legacy_columns_present(self, table):
        row = await self.env.conn.fetchrow(
            "SELECT 1 FROM information_schema.tables WHERE table_name = $1", table
        )
        return row is not None

    async def test_carry_copies_legacy_columns(self):
        RecurringEntry = get_model("RecurringEntry")
        RecurringEntryLine = get_model("RecurringEntryLine")
        Contact = get_model("Contact")
        Account = get_model("Account")
        conn = self.env.conn

        if not await self._legacy_columns_present("recurringentry"):
            self.skipTest("recurringentry table not present in this schema")

        customer = (await Contact.create(name="Carry Customer", is_customer=True))
        account = await Account.filter(type__eq="Income").first()
        if not account:
            self.skipTest("no Income account configured")

        # A schedule + line created on the NEW schema.
        from datetime import date
        rec = await RecurringEntry.create(
            name="Carry Schedule",
            contact=customer.id if hasattr(customer, "id") else customer[0].id,
            type="Customer Invoice",
            frequency=1,
            frequency_unit="Months",
            start_date=date.today(),
            next_date=date.today(),
        )
        rec_id = rec.id
        line = await RecurringEntryLine.create(
            recurring_entry=rec_id,
            description="Carry line",
            quantity=1.0,
            unit_price=10.0,
            account=account.id,
        )
        line_id = line.id

        # Simulate the pre-rename state: add legacy columns, stash values there, null the new
        # ones. During a real upgrade the new columns are added nullable (NOT NULL is enforced
        # only after the backfill), so drop the constraints to reproduce that mid-upgrade shape.
        await self.execute_ddl("ALTER TABLE recurringentry ADD COLUMN IF NOT EXISTS next_invoice_date date")
        await self.execute_ddl("ALTER TABLE recurringentry ADD COLUMN IF NOT EXISTS invoices_count integer")
        await self.execute_ddl("ALTER TABLE recurringentryline ADD COLUMN IF NOT EXISTS recurring_invoice_id integer")
        await self.execute_ddl("ALTER TABLE recurringentry ALTER COLUMN next_date DROP NOT NULL")
        await self.execute_ddl("ALTER TABLE recurringentry ALTER COLUMN entries_count DROP NOT NULL")
        await self.execute_ddl("ALTER TABLE recurringentryline ALTER COLUMN recurring_entry_id DROP NOT NULL")

        await conn.execute(
            "UPDATE recurringentry SET next_invoice_date = DATE '2030-01-15', invoices_count = 7, "
            "next_date = NULL, entries_count = NULL WHERE id = $1",
            rec_id,
        )
        await conn.execute(
            "UPDATE recurringentryline SET recurring_invoice_id = recurring_entry_id, "
            "recurring_entry_id = NULL WHERE id = $1",
            line_id,
        )

        await carry_recurring_entry_columns(self.env)

        row = await conn.fetchrow(
            "SELECT next_date, entries_count FROM recurringentry WHERE id = $1", rec_id
        )
        self.assertEqual(str(row["next_date"]), "2030-01-15")
        self.assertEqual(row["entries_count"], 7)

        line_row = await conn.fetchrow(
            "SELECT recurring_entry_id FROM recurringentryline WHERE id = $1", line_id
        )
        self.assertEqual(line_row["recurring_entry_id"], rec_id)

        # Idempotent: a second run does not error and leaves values intact.
        await carry_recurring_entry_columns(self.env)
        row2 = await conn.fetchrow("SELECT entries_count FROM recurringentry WHERE id = $1", rec_id)
        self.assertEqual(row2["entries_count"], 7)


class RenameStockInputRoleToGrniTest(TestCase):
    """`data` id=11: rename the GR/IR interim Account + AccountRole identifiers from the
    legacy ``stock_input`` to ``grni``, carrying the live records (and their mappings)
    rather than letting the re-seed create empty duplicates."""

    async def _revert_to_stock_input(self, role_name="Stock Input", account_name="Stock Input (GRNI)"):
        """Put the seeded `grni` Account + AccountRole back under the old `stock_input`
        identifier, reproducing an old (pre-rename) database. A fresh test install already
        seeds them as `grni` (new YAML), so we must undo that to exercise the migration."""
        Account = get_model("Account")
        AccountRole = get_model("AccountRole")
        role = await AccountRole.filter(identifier="grni").first()
        account = await Account.filter(identifier="grni").first()
        self.assertIsNotNone(role, "invoicing seed must ship the grni role")
        self.assertIsNotNone(account, "invoicing seed must ship the grni account")
        await role.update(identifier="stock_input", name=role_name, default_account_identifier="stock_input")
        await account.update(identifier="stock_input", name=account_name)
        return role.id, account.id

    async def test_renames_account_and_role_in_place(self):
        Account = get_model("Account")
        AccountRole = get_model("AccountRole")
        role_id, account_id = await self._revert_to_stock_input()

        await rename_stock_input_role_to_grni(self.env)

        # Same rows, new identifiers/names — ids preserved so FK mappings still resolve.
        role = await AccountRole.filter(id=role_id).first()
        self.assertEqual(role.identifier, "grni")
        self.assertEqual(role.name, "Goods Received Not Invoiced (GRNI)")
        self.assertEqual(role.default_account_identifier, "grni")
        account = await Account.filter(id=account_id).first()
        self.assertEqual(account.identifier, "grni")
        self.assertEqual(account.name, "Goods Received Not Invoiced (GRNI)")
        self.assertIsNone(await Account.filter(identifier="stock_input").first())

    async def test_preserves_customized_name(self):
        Account = get_model("Account")
        # A customer-renamed account keeps its name; only the identifier is carried.
        _, account_id = await self._revert_to_stock_input(account_name="My Custom GRNI Name")

        await rename_stock_input_role_to_grni(self.env)

        account = await Account.filter(id=account_id).first()
        self.assertEqual(account.identifier, "grni")
        self.assertEqual(account.name, "My Custom GRNI Name")  # not clobbered

    async def test_idempotent_no_old_row(self):
        # Records already carry `grni` (fresh install) → a clean no-op, no duplicate.
        Account = get_model("Account")
        await rename_stock_input_role_to_grni(self.env)
        self.assertEqual(len(await Account.filter(identifier="grni").all()), 1)


class CarryAccountSettingsIntoKeyAccountsTest(TestCase):
    """`data` id=13: move a stored account-setting override onto the company's Key
    Accounts mapping, now that the settings themselves are gone.

    The risk this covers is silent: with the field removed, nothing reads the customer's
    `CompanyConfig` row ever again, so a deliberately-chosen account would quietly revert
    to whatever the role resolves to. The hook must move the choice, not drop it.
    """

    async def _company(self, name):
        Company = get_model("Company")
        Currency = get_model("Currency")
        cur = await Currency.filter().first()
        return (await Company.create(name=name, currency=cur.id))[0]

    async def _mapped_account_id(self, company_id, role_slug):
        AccountRole = get_model("AccountRole")
        Mapping = get_model("AccountRoleMapping")
        role = await AccountRole.filter(identifier=role_slug).first()
        mapping = await Mapping.filter(
            company__id=company_id, role__id=role.id
        ).bypass_cache().first()
        return mapping.account_id if mapping else None

    async def test_stored_override_becomes_the_mapping(self):
        Account = get_model("Account")
        CompanyConfig = get_model("CompanyConfig")
        company = await self._company("Override Co")

        chosen = (await Account.create(
            identifier="acc_carry_income", code="4999", name="Chosen Revenue", type="Income",
        ))[0]
        await CompanyConfig.set_value("default_income_account", chosen.id, company.id)
        # The mapping starts on materialization's best guess, not the customer's answer.
        self.assertNotEqual(await self._mapped_account_id(company.id, "default_income"), chosen.id)

        await carry_account_settings_into_key_accounts(self.env)

        self.assertEqual(
            await self._mapped_account_id(company.id, "default_income"),
            chosen.id,
            "the explicit override must win over the materialized guess",
        )
        # The dead row is gone, so a re-run has nothing to carry.
        self.assertIsNone(
            await CompanyConfig.get_value("default_income_account", company.id)
        )

    async def test_global_row_lands_on_every_company_without_its_own(self):
        Account = get_model("Account")
        CompanyConfig = get_model("CompanyConfig")
        own = await self._company("Has Own Co")
        inherits = await self._company("Inherits Global Co")

        globally = (await Account.create(
            identifier="acc_carry_global", code="4998", name="Global Revenue", type="Income",
        ))[0]
        specific = (await Account.create(
            identifier="acc_carry_specific", code="4997", name="Specific Revenue", type="Income",
        ))[0]
        await CompanyConfig.set_value("default_income_account", globally.id, None)
        await CompanyConfig.set_value("default_income_account", specific.id, own.id)

        await carry_account_settings_into_key_accounts(self.env)

        self.assertEqual(
            await self._mapped_account_id(own.id, "default_income"), specific.id,
            "a company's own row must beat the global one",
        )
        self.assertEqual(
            await self._mapped_account_id(inherits.id, "default_income"), globally.id,
            "the global row applies to companies with no row of their own",
        )

    async def test_idempotent_and_noop_on_fresh_install(self):
        # No stored overrides anywhere (a fresh install) → nothing to do, no error.
        await carry_account_settings_into_key_accounts(self.env)
        await carry_account_settings_into_key_accounts(self.env)

    async def test_dangling_account_reference_is_dropped_not_carried(self):
        """A row pointing at a deleted account carries nothing, and still cleans up."""
        Account = get_model("Account")
        CompanyConfig = get_model("CompanyConfig")
        company = await self._company("Dangling Co")

        doomed = (await Account.create(
            identifier="acc_carry_doomed", code="4996", name="Doomed", type="Income",
        ))[0]
        doomed_id = doomed.id
        await CompanyConfig.set_value("default_income_account", doomed_id, company.id)
        before = await self._mapped_account_id(company.id, "default_income")
        await doomed.delete()

        await carry_account_settings_into_key_accounts(self.env)

        self.assertEqual(
            await self._mapped_account_id(company.id, "default_income"), before,
            "a dangling override must leave the mapping alone",
        )
        self.assertIsNone(
            await CompanyConfig.get_value("default_income_account", company.id)
        )


class AdoptBaseChartForAllCompaniesTest(TestCase):
    """`data` id=12: give every existing company its own link to the shipped base chart.

    Simulates a pre-fix database by stripping a company's chart links, which is the state
    every company was in before base-chart adoption existed: the chart was held unscoped
    and read through the record rules' `companies__isnull=True` branch, so the first
    company to adopt a localization claimed the shared rows and stranded the rest.
    """

    async def _company_without_chart(self, name):
        """A company whose base-chart links have been removed (pre-fix state)."""
        Company = get_model("Company")
        Currency = get_model("Currency")
        Fk = get_model("FkAccountCompany")

        cur = await Currency.filter().first()
        company = (await Company.create(name=name, currency=cur.id))[0]
        # Company.create now adopts the base chart — undo it to reproduce the old state.
        for row in await Fk.filter(company__id=company.id).all():
            await row.delete()
        remaining = await Fk.filter(company__id=company.id).bypass_cache().all()
        self.assertEqual(remaining, [], "fixture must start with no chart links")
        return company

    async def test_adopts_base_chart_for_company_with_none(self):
        Account = get_model("Account")
        Fk = get_model("FkAccountCompany")
        company = await self._company_without_chart("Chartless Co")

        await adopt_base_chart_for_all_companies(self.env)

        rows = await Fk.filter(company__id=company.id).bypass_cache().all()
        self.assertTrue(rows, "hook must link the base chart to the company")

        # A known seeded role account is now visible to this company, so resolve_role's
        # type fallback has something to land on instead of raising.
        valuation = await Account.filter(identifier="stock_valuation").first()
        self.assertIn(valuation.id, [r.account_id for r in rows])

        # Links carry NO code/name overlay: the base chart's own numbering IS this
        # company's until it adopts a localization. An unset Char reads back as "", and
        # _compute_display falls back to Account.code/name for any blank overlay.
        link = next(r for r in rows if r.account_id == valuation.id)
        self.assertFalse(link.code)
        self.assertFalse(link.name)

    async def test_idempotent(self):
        Fk = get_model("FkAccountCompany")
        company = await self._company_without_chart("Idempotent Co")

        await adopt_base_chart_for_all_companies(self.env)
        first = len(await Fk.filter(company__id=company.id).bypass_cache().all())
        await adopt_base_chart_for_all_companies(self.env)
        second = await Fk.filter(company__id=company.id).bypass_cache().all()

        self.assertEqual(first, len(second), "a re-run must not duplicate links")

    async def test_preserves_existing_localization_overlay(self):
        """A company that already adopted a localization keeps its national code/name."""
        Account = get_model("Account")
        Fk = get_model("FkAccountCompany")
        company = await self._company_without_chart("Localized Co")

        account = await Account.filter(identifier="stock_valuation").first()
        await Fk.create(account=account.id, company=company.id, code="9999", name="Národní")

        await adopt_base_chart_for_all_companies(self.env)

        rows = await Fk.filter(
            account__id=account.id, company__id=company.id
        ).bypass_cache().all()
        self.assertEqual(len(rows), 1, "must not add a second link for the same account")
        self.assertEqual(rows[0].code, "9999")
        self.assertEqual(rows[0].name, "Národní")


class RecomputeForeignCurrencyTotalsTest(TestCase):
    """`data` id=15: re-derive stored totals on foreign-currency documents.

    Simulates a pre-fix database by writing the old, company-currency `total_due` straight
    onto a posted foreign-currency invoice — which is what the old compute stored — and
    asserts the hook puts it back into the document's own currency (and clears the
    Partially Paid badge that number produced).
    """

    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Contact = get_model("Contact")

        cls.usd = await Currency.filter(name="USD").first()
        cls.eur = await Currency.filter(name="EUR").include_archived().first()
        cls.company = await Company.create(name="Replay FX Co", currency=cls.usd.id)
        cls.contact = await Contact.create(name="Replay FX Customer", is_customer=True)
        cls.receivable = await Account.create(
            name="AR - ReplayFX", code="1200-RFX", type="Receivable", reconcile=True
        )
        cls.income = await Account.create(name="Revenue - ReplayFX", code="4000-RFX", type="Income")
        cls.seq = await Sequence.create(prefix="RFX-INV-", size=4, next_number=1)
        cls.journal = await Journal.create(
            name="Sale - ReplayFX",
            type="Sale",
            default_account=cls.receivable.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=cls.seq.id,
        )

    async def _posted_invoice(self, amount, rate):
        FinancialDocument = get_model("FinancialDocument")
        from datetime import date, timedelta

        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.contact.id,
            journal=self.journal.id,
            company=self.company.id,
            currency=self.eur.id,
            exchange_rate=rate,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        await invoice.update(
            lines=[
                [
                    "create",
                    {
                        "description": "FX line",
                        "quantity": 1.0,
                        "unit_price": amount,
                        "account": self.income.id,
                    },
                ]
            ]
        )
        await invoice.post()
        return await FinancialDocument.filter(id=invoice.id).first()

    async def test_restores_document_currency_totals(self):
        invoice = await self._posted_invoice(amount=34040.16, rate=0.73358)
        conn = self.env.conn

        # Stage the stored state the old compute left behind. This has to go in below the
        # ORM: `total_due` is a stored CALCULATED field, so writing it through `update()`
        # re-runs the (now fixed) compute and lands the correct value again — the staging
        # would undo itself and the test would prove nothing.
        stale = round(34040.16 * 0.73358, 2)
        await conn.execute(
            "UPDATE financialdocument SET total_due = $1, amount_paid = $2, "
            "payment_status = 'Partially Paid' WHERE id = $3",
            stale, 34040.16 - stale, invoice.id,
        )
        staged = await conn.fetchrow(
            "SELECT total_due, payment_status FROM financialdocument WHERE id = $1", invoice.id
        )
        self.assertAlmostEqual(float(staged["total_due"]), stale, places=2)

        await recompute_foreign_currency_totals(self.env)

        # Read back through SQL too — the point is what the hook PERSISTED.
        row = await conn.fetchrow(
            "SELECT total_due, amount_paid, payment_status FROM financialdocument WHERE id = $1",
            invoice.id,
        )
        self.assertAlmostEqual(float(row["total_due"]), 34040.16, places=2)
        self.assertAlmostEqual(float(row["amount_paid"] or 0), 0.0, places=2)
        self.assertEqual(row["payment_status"], "Unpaid")

    async def test_idempotent_and_leaves_company_currency_documents_alone(self):
        FinancialDocument = get_model("FinancialDocument")
        same_currency = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.contact.id,
            journal=self.journal.id,
            company=self.company.id,
            currency=self.usd.id,
            date=__import__("datetime").date.today(),
        )
        await same_currency.update(
            lines=[
                [
                    "create",
                    {
                        "description": "USD line",
                        "quantity": 1.0,
                        "unit_price": 500.0,
                        "account": self.income.id,
                    },
                ]
            ]
        )
        await same_currency.post()

        await recompute_foreign_currency_totals(self.env)
        await recompute_foreign_currency_totals(self.env)

        same_currency = await FinancialDocument.filter(id=same_currency.id).first()
        self.assertAlmostEqual(same_currency.total_due, 500.0, places=2)


class PromoteInvoicingTermsToHtmlTest(TestCase):
    """`data` id=17: rewrite plain-text Terms & Conditions as the HTML every reader assumes.

    The customer portal renders this field unescaped and so does the printed invoice, so a
    value typed as plain text reached the customer with its blank lines gone. Its editor is
    now a rich-text one, which would have made that loss permanent on the first save. The
    company default that seeds new invoices is promoted with it — leaving it plain would
    keep re-introducing the collapsed text.
    """

    async def setUp(self):
        from datetime import date, timedelta

        self.FinancialDocument = get_model("FinancialDocument")
        self.CompanyConfig = get_model("CompanyConfig")
        Account = get_model("Account")
        Contact = get_model("Contact")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")

        contact = await Contact.create(name="Replay Terms Customer", is_customer=True)
        receivable = await Account.create(
            name="AR - ReplayTerms", code="1200-RTC", type="Receivable", reconcile=True
        )
        journal = await Journal.create(
            name="Sale - ReplayTerms",
            type="Sale",
            default_account=receivable.id,
            numbering_sequence=(await Sequence.create(prefix="RTC-INV-", size=4, next_number=1)).id,
        )
        self.invoice = await self.FinancialDocument.create(
            type="Customer Invoice",
            contact=contact.id,
            journal=journal.id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )

    async def _write(self, value):
        """Set the field and settle it, so the hook's `UPDATE` sees it.

        `Model.update` buffers a single-record write; ORM reads auto-flush but raw SQL does
        not, and the hook is raw SQL by design (one set-based statement over the whole
        table). A real upgrade never races a buffered write — it runs against committed
        data — so the flush belongs here in the fixture, not in the hook.
        """
        await self.invoice.update(terms_conditions=value)
        await Model.flush()

    async def _stored(self):
        """Read the column straight from the table — the hook's set-based `UPDATE` leaves
        the ORM's record cache holding the pre-migration value (harmless during a real
        upgrade, which rebuilds caches after it)."""
        env = env_ctx.get()
        table = env.model_registry["FinancialDocument"]["_table_name"]
        return await env.conn.fetchval(
            f'SELECT terms_conditions FROM "{table}" WHERE id = $1', self.invoice[0].id
        )

    async def test_plain_text_keeps_its_clause_breaks(self):
        await self._write(
            "Payment due in 30 days.\nBank details below.\n\nLate fees apply."
        )

        await promote_terms_conditions_to_html(env_ctx.get())

        assert (await self._stored()) == (
            "<p>Payment due in 30 days.<br>Bank details below.</p><p>Late fees apply.</p>"
        ), (
            "the blank line between clauses has to survive as a paragraph — the portal and "
            "the printed invoice both render this field as HTML"
        )

    async def test_markup_already_stored_is_untouched(self):
        already = "<p>Terms</p><ul><li>Net 30</li></ul>"
        await self._write(already)

        await promote_terms_conditions_to_html(env_ctx.get())

        assert (await self._stored()) == already

    async def test_replay_is_idempotent(self):
        await self._write("Net 30.")

        env = env_ctx.get()
        await promote_terms_conditions_to_html(env)
        once = (await self._stored())
        await promote_terms_conditions_to_html(env)

        assert (await self._stored()) == once == "<p>Net 30.</p>"

    async def test_the_company_default_setting_is_promoted_too(self):
        env = env_ctx.get()
        await self.CompanyConfig.set_value(
            "default_terms_conditions",
            "Standard terms.\n\nDisputes within 7 days.",
            env.company_id,
        )

        await promote_terms_conditions_to_html(env)

        assert await self.CompanyConfig.get_value(
            "default_terms_conditions", env.company_id
        ) == "<p>Standard terms.</p><p>Disputes within 7 days.</p>"


class ClearPlaceholderDocumentNumbersTest(TestCase):
    """`data` id=16: an unposted document holds NO number — clear the "Draft"/"New"
    placeholder that used to stand in for one.

    This is the entry that makes `_unique_together = [("company", "number")]` addable. Before
    it, every unposted document in a company carried the same literal, so the constraint could
    not be created at all. The test simulates a pre-fix database by dropping the constraint,
    seeding the placeholders, running the hook — and then proving the constraint can be added,
    which is the whole reason the entry exists.
    """

    async def setUp(self):
        await super().setUp()
        self.conn = env_ctx.get().conn
        self.constraint = "journalentry_company_number_uniq"
        # Pre-fix shape: without dropping it the placeholders below cannot even be written.
        await self.execute_ddl(
            f"ALTER TABLE journalentry DROP CONSTRAINT IF EXISTS {self.constraint}"
        )

    async def _entry(self, number, state="Draft"):
        """A journal entry written straight to the table — the pre-fix rows this hook exists
        to clean up were written by code that no longer runs."""
        Journal = get_model("Journal")
        journal = await Journal.filter().first()
        row = await self.conn.fetchrow(
            "INSERT INTO journalentry (number, date, journal_id, company_id, state) "
            "VALUES ($1, CURRENT_DATE, $2, $3, $4) RETURNING id",
            number, journal.id, journal.company_id, state,
        )
        return row["id"]

    async def _number(self, entry_id):
        return await self.conn.fetchval("SELECT number FROM journalentry WHERE id = $1", entry_id)

    async def test_placeholders_are_cleared_and_real_numbers_survive(self):
        first_draft = await self._entry("Draft")
        second_draft = await self._entry("Draft")
        posted = await self._entry("MJE-0001", state="Posted")

        await clear_placeholder_document_numbers(env_ctx.get())

        assert await self._number(first_draft) is None
        assert await self._number(second_draft) is None
        assert await self._number(posted) == "MJE-0001", "a real number is never touched"

    async def test_the_constraint_becomes_addable(self):
        """The point of the entry. Two drafts share the placeholder, so the constraint cannot
        be created; once they hold NULL it can, and both rows still coexist — Postgres treats
        every NULL as distinct."""
        await self._entry("Draft")
        await self._entry("Draft")

        await clear_placeholder_document_numbers(env_ctx.get())

        await self.execute_ddl(
            f"ALTER TABLE journalentry ADD CONSTRAINT {self.constraint} UNIQUE (company_id, number)"
        )
        assert await self.conn.fetchval(
            "SELECT COUNT(*) FROM journalentry WHERE number IS NULL"
        ) >= 2

    async def test_replay_is_idempotent(self):
        entry = await self._entry("Draft")
        env = env_ctx.get()

        await clear_placeholder_document_numbers(env)
        await clear_placeholder_document_numbers(env)

        assert await self._number(entry) is None


class StoreRuleMappedLineTaxesTest(TestCase):
    """`data` id=18: a document line stores the taxes its rule APPLIED.

    Simulates a pre-fix database: a line under a reverse-charge rule that stores the
    product's own 20% (the rule used to be applied on every total). The hook must store the
    0% the document charged, and change nothing on a second run."""

    async def test_stores_what_the_rule_applied(self):
        import uuid
        from datetime import date

        from fullfinity.engine.base import get_user_company

        unique = uuid.uuid4().hex[:6]
        company = await get_user_company(None)
        Tax = get_model("Tax")
        standard = await Tax.create(name=f"Replay Std {unique}", rate=20.0, applies_on="Both")
        zero = await Tax.create(name=f"Replay Zero {unique}", rate=0.0, applies_on="Both")
        account = await get_model("Account").create(
            name=f"Replay Tax {unique}", code=f"2290-{unique}", type="Current Liability"
        )
        for tax in (standard, zero):
            await get_model("TaxDistribution").create(
                tax=tax.id, account=account.id, refund_account=account.id, percentage=100.0
            )
        rule = await get_model("TaxRule").create(name=f"Replay RC {unique}", company=company.id)
        await get_model("TaxRuleTaxMapping").create(
            tax_rule=rule.id, tax_src=standard.id, tax_dest=zero.id
        )
        contact = await get_model("Contact").create(name=f"Replay Customer {unique}")
        journal = await get_model("Journal").resolve_default(company.id, "Sale")
        document = (
            await get_model("FinancialDocument").create(
                type="Customer Invoice", contact=contact.id, company=company.id,
                journal=journal.id, date=date.today(), tax_rule=rule.id,
            )
        )[0]
        line = (
            await get_model("FinancialDocumentLine").create(
                financial_document=document.id, description="Replay line", quantity=1,
                unit_price=100.0, taxes=[["set", [zero.id]]],
            )
        )[0]
        # The pre-fix state: the product's tax stored, the rule applied on top of it.
        LineTax = get_model("FkDocumentLineTax")
        await LineTax.filter(financial_document_line=line.id).delete()
        await LineTax.create(financial_document_line=line.id, tax=standard.id)

        async def stored():
            rows = await LineTax.filter(financial_document_line=line.id).all()
            return sorted(row.tax_id for row in rows)

        await store_rule_mapped_line_taxes(self.env)
        self.assertEqual(await stored(), [zero.id])
        await store_rule_mapped_line_taxes(self.env)
        self.assertEqual(await stored(), [zero.id])



class StampCurrencyOnCompanyCurrencyLinesTest(TestCase):
    """`data` id=19: a journal line that moved no foreign money is in its entry's currency,
    not in none — and a new one is written that way."""

    async def _entry(self):
        from datetime import date
        import uuid

        from fullfinity.engine.base import get_user_company

        company = await get_user_company(None)
        unique = uuid.uuid4().hex[:6]
        journal = await get_model("Journal").resolve_default(company.id, "Miscellaneous")
        Account = get_model("Account")
        debit = await Account.create(name=f"Replay Dr {unique}", code=f"1991-{unique}", type="Current Assets")
        credit = await Account.create(name=f"Replay Cr {unique}", code=f"2991-{unique}", type="Current Liability")
        entry = (await get_model("JournalEntry").create(
            journal=journal.id, date=date.today(), reference=f"Replay {unique}",
        ))[0]
        Line = get_model("JournalEntryLine")
        await Line.create([
            {"entry": entry.id, "account": debit.id, "debit": 10.0, "credit": 0.0, "label": "Dr"},
            {"entry": entry.id, "account": credit.id, "debit": 0.0, "credit": 10.0, "label": "Cr"},
        ])
        await Model.flush("JournalEntryLine")
        await entry.fetch_related("currency")
        return entry

    async def _currencies(self, entry):
        rows = await env_ctx.get().conn.fetch(
            "SELECT currency_id FROM journalentryline WHERE entry_id = $1", entry.id
        )
        return {row["currency_id"] for row in rows}

    async def test_a_new_line_is_in_its_entrys_currency(self):
        entry = await self._entry()
        self.assertIsNotNone(entry.currency)
        self.assertEqual(await self._currencies(entry), {entry.currency.id})

    async def test_the_hook_stamps_an_old_line_with_its_entrys_currency(self):
        entry = await self._entry()
        env = env_ctx.get()
        # The lines as the old code wrote them.
        await env.conn.execute(
            "UPDATE journalentryline SET currency_id = NULL WHERE entry_id = $1", entry.id
        )
        self.assertEqual(await self._currencies(entry), {None})

        await stamp_currency_on_company_currency_lines(env)
        self.assertEqual(await self._currencies(entry), {entry.currency.id})
        # Idempotent.
        await stamp_currency_on_company_currency_lines(env)
        self.assertEqual(await self._currencies(entry), {entry.currency.id})


class SignRefundTaxBasesTest(InvoicingGapsTestBase):
    """`data` id=20: a posted credit note's tax base, written positive before the fix, is
    turned negative; an invoice's stays positive; a second run changes nothing."""

    async def test_refund_bases_turn_negative_once(self):
        from datetime import date
        FD = get_model("FinancialDocument")
        Line = get_model("JournalEntryLine")
        env = env_ctx.get()
        invoice = await self._create_posted_invoice(amount=1000.0)
        note = (await FD.create(
            type="Credit Note", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company_a.id, currency=self.usd.id, date=date.today(),
        ))[0]
        await note.update(lines=[["create", {
            "description": "Refund", "quantity": 1.0, "unit_price": 400.0,
            "account": self.income_account.id, "taxes": [["link", self.tax_10.id]],
        }]])
        await note.post()
        note = await FD.filter(id=note.id).first()
        # The pre-fix state: the refund's base stored positive.
        await env.conn.execute(
            "UPDATE journalentryline SET tax_base = abs(tax_base) WHERE entry_id = $1 AND tax_id IS NOT NULL",
            note.entry_id,
        )

        async def bases(doc):
            return [l.tax_base for l in await Line.filter(entry__id=doc.entry_id, tax__isnotnull=True).all()]

        await sign_refund_tax_bases(env)
        self.assertEqual(await bases(note), [-400.0])
        self.assertEqual(await bases(invoice), [1000.0])
        await sign_refund_tax_bases(env)  # idempotent
        self.assertEqual(await bases(note), [-400.0])


class CarryFixedDueDateComputationTest(TestCase):
    """`rename_selection` id=21: a payment term line stored with the retired "Fixed" due date
    computation — which only ever meant its days after the invoice date — is carried to
    "Days After Invoice Date", the choice that says so, and still falls due on that date."""

    async def test_fixed_lines_are_carried_to_days_after_invoice_date(self):
        from datetime import date

        ledger_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "schema_changes.yaml")
        with open(ledger_path) as fh:
            entry = next(e for e in yaml.safe_load(fh)["changes"] if e["id"] == 21)
        terms = (await get_model("PaymentTerm").create(name="Replay Fixed Terms"))[0]
        Line = get_model("PaymentTermLine")
        line = (await Line.create(payment_term=terms.id, percentage=100.0, days=20))[0]
        env = env_ctx.get()
        # The value as the old form stored it.
        await env.conn.execute(
            "UPDATE paymenttermline SET due_date_computation = 'Fixed' WHERE id = $1", line.id
        )

        await get_model("Module")._apply_schema_change(env, entry)

        stored = await env.conn.fetchval(
            "SELECT due_date_computation FROM paymenttermline WHERE id = $1", line.id
        )
        self.assertEqual(stored, "Days After Invoice Date")
        self.assertEqual(
            await terms.schedule(100.0, date(2026, 1, 1), exchange_rate=1.0), [(date(2026, 1, 21), 100.0)]
        )
