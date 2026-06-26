from fullfinity.engine.base import *


class CompanyInvoicing(Model):
    """Extend Company to auto-create journals on company creation."""

    __inherit__ = "Company"

    async def create(cls, records):
        """Create company and auto-generate default journals."""
        result = await super().create(records)

        for company in result:
            # Check if invoicing module is installed before creating journals
            Module = get_model("Module")
            invoicing_module = await Module.filter(identifier="invoicing", state="Installed").first()

            if invoicing_module:
                Journal = get_model("Journal")
                Sequence = get_model("Sequence")
                Account = get_model("Account")

                # Get existing sequences (created by seed data)
                inv_seq = await Sequence.filter(identifier="customer_invoice_seq").first()
                credit_seq = await Sequence.filter(identifier="credit_note_seq").first()
                bill_seq = await Sequence.filter(identifier="vendor_bill_seq").first()
                debit_seq = await Sequence.filter(identifier="debit_note_seq").first()
                bank_seq = await Sequence.filter(identifier="bank_journal_seq").first()
                cash_seq = await Sequence.filter(identifier="cash_journal_seq").first()
                misc_seq = await Sequence.filter(identifier="misc_journal_seq").first()

                # Get default accounts by identifier (created by localization module)
                accounts_receivable = await Account.filter(identifier="accounts_receivable").first()
                accounts_payable = await Account.filter(identifier="accounts_payable").first()
                checking_account = await Account.filter(identifier="checking_account").first()
                petty_cash = await Account.filter(identifier="petty_cash").first()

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
                            payment_debit_account=accounts_receivable,
                            payment_credit_account=accounts_payable,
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
                            payment_debit_account=accounts_receivable,
                            payment_credit_account=accounts_payable,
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

        return result
