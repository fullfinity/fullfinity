# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

from . import _fiscal
from ._ledger import KEPT_STATES, kept_by_the_books


class CompanyInvoicing(Model):
    """Extend Company to give each company its own chart, journals and role mappings."""

    __inherit__ = "Company"

    # Who this company IS in the other companies' books. Several companies in one database
    # trade with each other through ordinary documents: a sale from A to B is A's invoice to
    # the contact that stands for B. That contact is the one fact every inter-company feature
    # needs — consolidation finds the postings to eliminate by it, and inter-company
    # transactions recognise "this customer is one of our own companies" by it — so it has
    # one home, here, rather than one per feature.
    intercompany_contact = ManyToOne(
        "Contact",
        related_name="intercompany_of",
        on_delete="SET NULL",
        description="Inter-Company Contact",
        hint="The contact that stands for this company when another company in this database sells to "
        "it or buys from it. Use a contact shared by every company.",
    )

    @Model.validate("intercompany_contact")
    async def validate_intercompany_contact(self):
        """The contact is usable from every company's books, and stands for one company only.

        A contact restricted to one company could not appear on the other companies'
        documents, and one contact standing for two companies would make every document
        addressed to it ambiguous."""
        if not self.intercompany_contact_id:
            return
        with elevate():
            # A contact restricted to a company outside this read is not found at all — and
            # is just as unusable from the other companies as one restricted to this one.
            contact = await get_model("Contact").filter(id=self.intercompany_contact_id).include_archived().first()
            if not contact or contact.company_id:
                raise ValidationError(
                    t("Choose a contact that is shared by every company, so each of them can address it.")
                )
            other = await get_model("Company").filter(
                Q(intercompany_contact=self.intercompany_contact_id) & ~Q(id=self.id)
            ).include_archived().first()
        if other:
            raise ValidationError(
                t("This contact already stands for {company}.", company=other.name)
            )

    @Model.client_callable
    async def report_periods(cls, company_id: int = None):
        """One-click periods for a report toolbar, on this company's FISCAL year: ranges
        (This Month … Last Fiscal Year) for a From–To report, dates (Today … End of Last
        Fiscal Year) for an As-of report. Labels translated; values ISO dates.

        On Company so any user who can run a report can ask — the year end it reads is the
        one `Configuration.fiscal_year` reads, never a second copy."""
        company_id = company_id or env_ctx.get().company_id
        Configuration = get_model("Configuration")
        month = await Configuration.get_config("fiscal_year_end_month", company_id) or "December"
        day = await Configuration.get_config("fiscal_year_end_day", company_id) or 31
        periods = _fiscal.report_periods(await company_today(company_id), month, day)
        # Each label as a literal t() call, so the extractor finds it.
        labels = {
            "This Month": t("This Month"),
            "Last Month": t("Last Month"),
            "This Fiscal Quarter": t("This Fiscal Quarter"),
            "Last Fiscal Quarter": t("Last Fiscal Quarter"),
            "Fiscal Year to Date": t("Fiscal Year to Date"),
            "This Fiscal Year": t("This Fiscal Year"),
            "Last Fiscal Year": t("Last Fiscal Year"),
            "Today": t("Today"),
            "End of Last Month": t("End of Last Month"),
            "End of Last Fiscal Quarter": t("End of Last Fiscal Quarter"),
            "End of Last Fiscal Year": t("End of Last Fiscal Year"),
        }
        return {
            "ranges": [
                {"label": labels[label], "value": [start.isoformat(), end.isoformat()]}
                for label, (start, end) in periods["ranges"]
            ],
            "dates": [{"label": labels[label], "value": day_.isoformat()} for label, day_ in periods["dates"]],
        }

    async def create(cls, records):
        """Create company and auto-generate its invoicing defaults."""
        result = await super().create(records)

        for company in result:
            await cls.setup_invoicing_defaults(company)

        return result

    async def update(cls, records, **vals):
        """Adopt the matching localization when a company's country is FILLED IN later.

        A company is very often created with no country and the country set afterwards, so
        creation alone is not enough to catch it — that path would leave the company on the
        base chart forever even though we ship a pack for its country. Country changes are
        rare, and `adopt_country_localization` returns immediately when the company already
        has a `fiscal_localization`, so this never rewrites a deliberate pick and never
        installs a module.
        """
        result = await super().update(records, **vals)

        if "country" in vals and vals.get("country"):
            Configuration = get_model("Configuration")
            for company in records:
                await Configuration.adopt_country_localization(company)

        return result

    async def delete(cls, records):
        """A company that has kept books is kept with them. Its journal entries, documents
        and payments belong to it (`on_delete="CASCADE"`), so deleting it would destroy
        bookings the law requires to be retained for years. Archive it instead."""
        for company in records:
            if company.id and await kept_by_the_books("JournalEntry", company=company.id, state__in=KEPT_STATES):
                raise UserError(
                    t(
                        "{company} has posted journal entries, so it cannot be deleted. Archive it instead.",
                        company=company.name,
                    )
                )
        return await super().delete(records)

    async def adopt_installed_modules(cls, identifiers):
        """A country's accounting package installed by any route — from Apps too — is
        adopted by every company in that country that has none yet. The country decides
        which package a company gets, as everywhere else; a company that already has one,
        chosen or adopted, is never moved (`Configuration.adopt_country_localization`)."""
        await super().adopt_installed_modules(identifiers)
        # Only a localization can be one; which package each company takes is
        # decided by the country match itself, so the naming is stated once, there.
        if not any(identifier.startswith("l10n_") for identifier in identifiers):
            return
        Configuration = get_model("Configuration")
        for company in await cls.filter().order_by("id ASC").all():
            await Configuration.adopt_country_localization(company)

    async def adopt_first_run_setup(cls, company):
        """The administrator has just confirmed this company's country on the first-run
        screen, so its accounting package is installed and adopted now — including when
        invoicing was already installed under a different (or no) country, the case a plain
        country change deliberately leaves alone. A company that already has a package keeps
        it (`adopt_country_localization` returns at once)."""
        await super().adopt_first_run_setup(company)
        await get_model("Configuration").adopt_country_localization(company, allow_install=True)

    async def setup_invoicing_defaults(cls, company):
        """Give ONE company everything invoicing needs to post out of the box: its own
        chart of accounts, its own journals, and its own account-role mappings.

        Split out of `create` so `invoicing.post_install` can run it for companies that
        already existed when invoicing was installed — previously only the install-time
        company got journals, and every other company was left unable to post at all
        (`Journal.resolve_default` deliberately never returns another company's journal).

        Every step is idempotent, so this is safe on a fresh company and on a re-run.
        """
        Module = get_model("Module")
        invoicing_module = await Module.filter(identifier="invoicing", state="Installed").first()
        if not invoicing_module:
            return

        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Account = get_model("Account")

        # Order matters. The chart comes first (the roles bind to it), then the role
        # mappings (the journals resolve their control accounts through them), then the
        # journals. See Account.adopt_base_chart for why every company adopts a chart
        # instead of sharing an unscoped one.
        await Account.adopt_base_chart(company.id)
        await get_model("AccountRole").materialize_mappings(company.id)

        # Get existing sequences (created by seed data)
        inv_seq = await Sequence.filter(identifier="customer_invoice_seq").first()
        credit_seq = await Sequence.filter(identifier="credit_note_seq").first()
        bill_seq = await Sequence.filter(identifier="vendor_bill_seq").first()
        debit_seq = await Sequence.filter(identifier="debit_note_seq").first()
        bank_seq = await Sequence.filter(identifier="bank_journal_seq").first()
        cash_seq = await Sequence.filter(identifier="cash_journal_seq").first()
        misc_seq = await Sequence.filter(identifier="misc_journal_seq").first()

        # Resolve the journals' default accounts from this company's own chart.
        accounts_receivable = await Account.resolve_role(
            "accounts_receivable", company_id=company.id, required=False
        )
        accounts_payable = await Account.resolve_role(
            "accounts_payable", company_id=company.id, required=False
        )
        checking_account = await Account.filter(identifier="checking_account").first()
        petty_cash = await Account.filter(identifier="petty_cash").first()
        # The in-transit accounts a payment's cash waits in until the bank statement clears
        # it (the outstanding-funds flow) — what the shipped Bank and Cash journals carry.
        # Never the receivable/payable: those are the payment's OTHER leg, and a bank
        # reconciliation that took them for in-transit money drained the customer's
        # balance into the bank.
        outstanding_receipts = await Account.resolve_role(
            "outstanding_receipts", company_id=company.id, required=False
        )
        outstanding_payments = await Account.resolve_role(
            "outstanding_payments", company_id=company.id, required=False
        )

        # Check if company already has journals (avoid duplicates)
        existing = await Journal.filter(company__id__eq=company.id).first()
        if not existing:
            # Create Sale journal
            if inv_seq:
                await Journal.create(
                    name="Sales",
                    type="Sale",
                    company=company,
                    numbering_sequence=inv_seq,
                    reversal_numbering_sequence=credit_seq,
                    default_account=accounts_receivable,
                    sequence=1,
                )

            # Create Purchase journal
            if bill_seq:
                await Journal.create(
                    name="Purchase",
                    type="Purchase",
                    company=company,
                    numbering_sequence=bill_seq,
                    reversal_numbering_sequence=debit_seq,
                    default_account=accounts_payable,
                    sequence=2,
                )

            # Create Bank journal
            if bank_seq:
                await Journal.create(
                    name="Bank",
                    type="Bank",
                    company=company,
                    numbering_sequence=bank_seq,
                    default_account=checking_account,
                    payment_debit_account=outstanding_receipts,
                    payment_credit_account=outstanding_payments,
                    sequence=3,
                )

            # Create Cash journal
            if cash_seq:
                await Journal.create(
                    name="Cash",
                    type="Cash",
                    company=company,
                    numbering_sequence=cash_seq,
                    default_account=petty_cash,
                    payment_debit_account=outstanding_receipts,
                    payment_credit_account=outstanding_payments,
                    sequence=4,
                )

            # Create Miscellaneous journal
            if misc_seq:
                await Journal.create(
                    name="Miscellaneous",
                    type="Miscellaneous",
                    company=company,
                    numbering_sequence=misc_seq,
                    sequence=5,
                )

        # Finally, if this company's country has a localization pack that is ALREADY
        # installed, adopt it so the company gets national numbering and taxes without a
        # trip to Settings. Never installs a module, and never overrides a localization the
        # company already has — see Configuration.adopt_country_localization.
        await get_model("Configuration").adopt_country_localization(company)
