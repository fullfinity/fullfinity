# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.numbering import ISSUING_NUMBER
from fullfinity.engine.utils import is_zero
from fullfinity.engine.utils import round_float


class JournalEntry(Model):
    _verbose_name = "Journal Entry"
    # An entry number is unique within its company. Unposted entries carry NULL.
    _unique_together = [("company", "number")]
    # Numbered from the JOURNAL's own series when it posts, scoped to the company — the
    # boundary the unique constraint above is keyed on. `assign` because an unposted entry
    # must not spend a number, and because an entry that MIRRORS a document is not the
    # thing being numbered: it is created Draft and posted by the document, which is where
    # its number comes from.
    #
    # The declared format is the journal's `numbering_sequence`, which IS the entry series
    # for a Bank, Cash or Miscellaneous journal. A Sale or Purchase journal's is the
    # DOCUMENT series (INV-, BILL-), and an entry must never spend an invoice number — so
    # `_numbering_sequence` below resolves those two to the journal-entry series instead.
    _numbering = {
        "number": {
            "when": "assign",
            "sequence_path": "journal__numbering_sequence",
            "date": "date",
        },
    }
    _name_field = "number"
    _order_by = ["date DESC", "id DESC"]  # newest entries first; id breaks same-date ties
    _track = True
    _controlled_edits = [{"exclusions": ["state", "cancelled_with"], "condition": "Q(state__in=['Posted', 'Cancelled'])"}]
    _collaborate = True

    # EMPTY until posted — see FinancialDocument.number. Assigned in `post()` from the
    # journal's sequence, and journals belong to a company.
    number = Char(max_length=50, description="Number")
    date = Date(
        description="Date",
        required=True,
    )
    journal = ManyToOne(
        "Journal",
        related_name="entries",
        required=True,
        description="Journal",
        on_delete="RESTRICT",
    )
    state = Selection(
        choices=["Draft", "Posted", "Cancelled"],
        description="State",
        default="Draft",
    )
    reference = Char(
        max_length=255,
        description="Reference",
        searchable=True,
    )
    narration = Text(
        description="Narration",
    )
    # An entry that restates foreign-currency balances at a rate (a period-end revaluation, and
    # its reversal) moves no money: its gain or loss is unrealised. Returns that report the
    # exchange differences of the period from the books — Singapore's GST F5 Box 3 takes the
    # net REALISED gain or loss — leave these entries out.
    unrealized_revaluation = Boolean(
        default=False,
        readonly=True,
        description="Unrealised Revaluation",
        hint="Set on a currency revaluation and its reversal: the gain or loss it books is not realised.",
    )
    recurring_entry = ManyToOne(
        "RecurringEntry",
        related_name="generated_entries",
        description="Recurring Entry",
        hint="The recurring schedule that generated this entry.",
        on_delete="SET NULL",
        clone=False,
    )
    lines = OneToMany(
        "JournalEntryLine",
        related_name="entry",
        required=True,
        description="Lines",
        clone=True,
    )
    contact = ManyToOne(
        "Contact",
        related_name="journal_entries",
        description="Contact",
        on_delete="SET NULL",
        calculate="get_contact",
        store=True,
        hint="Derived from the entry's lines — shown only when every contact-bearing line shares one contact",
    )
    company = ManyToOne(
        "Company",
        related_name="journal_entries",
        description="Company",
        related_field="journal__company",
        on_delete="CASCADE",
    )
    currency = ManyToOne(
        "Currency",
        related_name="journal_entries",
        description="Currency",
        on_delete="SET NULL",
        # The journal's own currency, else its company's base currency — on every way an
        # entry is raised, and still editable. A blank would leave every Monetary here with
        # no currency to render or convert against. A caller that means another currency
        # simply passes one.
        calculate="compute_currency",
        store=True,
        readonly=False,
    )
    company_currency = ManyToOne(
        "Currency",
        related_name="company_currency_journal_entries",
        description="Company Currency",
        related_field="company__currency",
        on_delete="SET NULL",
    )
    # Totals are in COMPANY CURRENCY (same as journal entry lines debit/credit)
    # Both totals are one grouped query over the lines — no line row is fetched to add
    # up a column the database can add up itself.
    total_debit = Monetary(
        description="Total Debit",
        default=0.0,
        aggregate=Sum("lines__debit"),
        store=False,
        currency_field="company_currency",
        hint="Sum of all debit amounts in company currency",
    )
    total_credit = Monetary(
        description="Total Credit",
        default=0.0,
        aggregate=Sum("lines__credit"),
        store=False,
        currency_field="company_currency",
        hint="Sum of all credit amounts in company currency",
    )
    # How many records BOOKED this entry — an invoice, a payment, a payslip, a register
    # session… Non-zero means the entry is that record's effect on the books and changes
    # only through it: the form hides Cancel Entry / Reset to Draft, and the button methods
    # refuse. One number every owning module contributes to through `_entry_owners`, so
    # the form's rule never has to learn about a new module.
    # Stamped when a record cancels the entry it booked. A document that is reset and posted
    # again books a NEW entry and lets go of this one, so the live owner link alone cannot
    # say the entry was ever owned — and a cancelled entry nobody owns can be reset to draft
    # and posted by hand, booking the document a second time. The stamp keeps it terminal.
    cancelled_with = Char(
        max_length=255,
        readonly=True,
        clone=False,
        description="Cancelled With",
        hint="The record that cancelled this entry. It stays cancelled; that record books a new entry if it is posted again.",
    )
    owner_count = Integer(
        default=0,
        description="Owning Records",
        calculate="_compute_owner_count",
        store=False,
    )
    total_amount = Monetary(
        description="Total Amount",
        default=0.0,
        calculate="_compute_total_amount",
        store=False,
        currency_field="company_currency",
        hint="Absolute value of total debit",
    )


    async def get_display_name(self) -> str:
        # `number` is EMPTY until the entry posts, so a draft has no number to show. Returning
        # it left the breadcrumb, the record header and every picker BLANK; the base fallback
        # would label it with its row id, which reads like an entry number and is not one.
        for record in self:
            if record.number:
                record.display_name = record.number
            elif record.date:
                record.display_name = t("Draft Entry of {date}", date=readable_date(record.date))
            else:
                record.display_name = t("Draft Entry")

    @Model.calculate("journal")
    async def compute_currency(self):
        await self.fetch_related(
            "journal", "journal__currency", "journal__company", "journal__company__currency"
        )
        fallback = None
        for record in self:
            journal = record.journal
            if journal and journal.currency:
                record.currency = journal.currency
            elif journal and journal.company and journal.company.currency:
                record.currency = journal.company.currency
            else:
                # No journal yet, or one shared by every company: the acting company's.
                if fallback is None:
                    fallback = await get_user_company_currency(record)
                record.currency = fallback

    @Model.calculate("lines", "lines__contact")
    async def get_contact(self):
        for record in self:
            contact_ids = {line.contact.id for line in (record.lines or []) if line.contact}
            if len(contact_ids) == 1:
                record.contact = next(
                    line.contact for line in record.lines if line.contact
                )
            else:
                # No contact, or lines span multiple contacts — no single owner to show
                record.contact = None

    @Model.calculate("total_debit")
    async def _compute_total_amount(self):
        for record in self:
            record.total_amount = abs(record.total_debit)

    # A journal whose series numbers DOCUMENTS keeps that series for its documents; the
    # entries in it number from the journal-entry series shipped for that kind of book.
    # Keyed by journal type because that is what decides whether a journal raises
    # documents at all — nothing to configure, so nothing to misconfigure.
    _ENTRY_SERIES_BY_JOURNAL_TYPE = {
        "Sale": "sales_journal_seq",
        "Purchase": "purchase_journal_seq",
    }

    async def _numbering_sequence(cls, field_name: str, spec: dict, record=None):
        """An entry never spends an invoice or bill number.

        A Sale journal's `numbering_sequence` is the INVOICE series and a Purchase
        journal's is the BILL series — documents number from them, and gapless numbering
        of those documents is a legal requirement in a good many jurisdictions. An entry
        that is not a document (a register's shift close, an adjustment, a revaluation)
        must therefore take its number from somewhere else, or it silently punches a hole
        in the invoice run: a POS session close took INV-00007 and the invoices carried on
        at 00008, with nothing raised anywhere.

        Bank, Cash and Miscellaneous journals need no redirection — their series already
        number entries, which is what they were seeded as.
        """
        if field_name == "number":
            journal = await cls.numbering_field(record, "journal")
            if journal is not None:
                target = cls._ENTRY_SERIES_BY_JOURNAL_TYPE.get(journal.type)
                if target:
                    sequence = await get_model("Sequence").filter(identifier=target).first()
                    # A missing series is not a reason to refuse to post: fall through to
                    # the journal's own, which is what this did before the entry series
                    # existed. It ships with the module, so this is the case where someone
                    # deleted it.
                    if sequence:
                        return sequence
        return await super()._numbering_sequence(field_name, spec, record)

    async def locked_through(cls, company_id):
        """The last day of ``company_id``'s closed books: nothing dated on or before it may
        be posted or cancelled. The one answer to "how far are the books closed" — asked by
        the entry lock itself and by anything that writes into the books' periods (a stock
        movement's effective date). None here: invoicing keeps no lock date; the accounting
        app answers it."""
        return None

    async def post(self):
        """
        Post the journal entry, ensuring it is balanced and has valid lines.
        """
        await self.fetch_related("lines")
        if not self.lines or len(self.lines) < 2:
            raise UserError("A journal entry must have at least 2 lines to be posted")
        # Say precisely what is missing before numbering does. `assign_number` can only
        # report that a series could not be resolved; these name the thing the user has
        # to go and set.
        await self.fetch_related("journal", "journal__numbering_sequence")
        if not self.journal:
            raise UserError(
                "A journal entry cannot be posted without a journal. Select a journal to post the entry."
            )
        if not self.journal.numbering_sequence:
            raise UserError(
                t("The journal '{name}' has no numbering sequence configured.", name=self.journal.name)
            )
        await self.assign_number("number")
        await self.is_balanced()
        self.state = "Posted"
        # Use with_ctx to allow the state change during posting
        await self.with_ctx(posting=True).save()


    async def update(cls, records, **vals):
        # Prevent modification of posted entries (except state changes for cancellation)
        # Allow updates during posting process (via with_ctx(posting=True))
        for record in records:
            # A compute cascade is engine churn, not someone editing the books: it only ever
            # re-stamps a denormalised copy (company_currency mirroring company__currency).
            # Blocking it made changing a company's currency fail outright once ANY entry was
            # posted, and left the mirror permanently disagreeing with the company it mirrors.
            # Issuing its number is the engine finishing the posting: inside a request the
            # number is taken just before commit, after the entry was posted (engine/numbering.py).
            if (
                record.state == "Posted"
                and not record.ctx.get("posting")
                and not record.ctx.get("_from_calculate_cascade")
                and not record.ctx.get(ISSUING_NUMBER)
            ):
                allowed_fields = {"state", "cancelled_with"}
                if not set(vals.keys()).issubset(allowed_fields):
                    raise UserError("Posted journal entries cannot be modified. Cancel the entry first.")

        # Balance is NOT checked here. A draft entry is legitimately unbalanced while it is
        # being built — between its first line and its second, it is 100 to 0 — so a check on
        # every write is asserting an invariant that does not hold yet. It survived only
        # because nothing used to call update() mid-construction; a recomputed column now
        # does, and the check failed on an entry that was about to be perfectly balanced.
        #
        # `post()` is where the invariant is real, and it checks there: an unbalanced entry
        # cannot be posted. That is the accounting rule — a draft may be anything.
        return await super().update(records, **vals)

    async def create(cls, records):
        result = await super().create(records)

        # Validate balance for each created entry
        for instance in result:
            await instance.is_balanced()

        return result

    @Model.calculate()
    async def _compute_owner_count(self):
        records = [record for record in self]
        ids = [record.id for record in records if record.id]
        owners = await get_model("JournalEntry")._entry_owners(ids) if ids else {}
        for record in records:
            # A superseded entry still counts as owned: see `cancelled_with`.
            record.owner_count = len(owners.get(record.id, [])) or (1 if record.cancelled_with else 0)

    async def _entry_owners(cls, entry_ids) -> dict:
        """Entry id -> the records that booked it, for every id in `entry_ids` (one query
        per owning model for the whole page).

        An entry an invoice, bill or payment posted is that document's effect on the books:
        cancelling or reopening it by hand leaves the document Posted while its entry no
        longer counts — or counts twice once re-posted. Every module whose records book
        entries of their own extends this: `super()` first, then add its owners with
        `_add_entry_owners`. Name the record a user ACTS through (the asset, not its
        depreciation line), since the refusal tells them to correct it there.

        Elevated: whether an entry is owned is a fact about the books, and a user who may
        read journal entries but not, say, payslips must still get the answer (and must not
        have the entry list fail on the payslip ACL).
        """
        owners = {}
        if not entry_ids:
            return owners
        await cls._add_entry_owners(
            owners, entry_ids,
            get_model("FinancialDocument").filter(entry__in=list(entry_ids)),
            lambda document: [document.entry_id],
        )
        await cls._add_entry_owners(
            owners, entry_ids,
            get_model("Payment").filter(entry__in=list(entry_ids)),
            lambda payment: [payment.entry_id],
        )
        # A realized exchange difference belongs to the settlement that booked it; it goes
        # when that match is undone (`Reconciliation.delete`).
        await cls._add_entry_owners(
            owners, entry_ids,
            get_model("Reconciliation").filter(exchange_entry__in=list(entry_ids)),
            lambda match: [match.exchange_entry_id],
        )
        return owners

    async def _add_entry_owners(cls, owners, entry_ids, query, entries_of, owner_of=None):
        """Run `query` (elevated) and file each row under every id in `entries_of(row)` that
        was asked about. `owner_of(row)` reports another record instead of the row — the
        asset of a depreciation line; the query must prefetch what it reads."""
        wanted = set(entry_ids)
        with elevate():
            rows = await query.all()
        for row in rows:
            owner = owner_of(row) if owner_of else row
            for entry_id in entries_of(row):
                if entry_id in wanted:
                    owners.setdefault(entry_id, []).append(owner)
        return owners

    async def _owner_name(self):
        """The display name of the record that booked this entry, or None for a manual one."""
        owners = (await get_model("JournalEntry")._entry_owners([self.id])).get(self.id)
        if owners:
            await owners[0].get_display_name()
            return owners[0].display_name
        return None

    async def _refuse_if_owned(self):
        document = await self._owner_name() or self.cancelled_with
        if document:
            raise UserError(
                t(
                    "This entry belongs to {document}. Cancel or correct {document} instead, "
                    "so the document and its entry stay in step.",
                    document=document,
                )
            )

    async def action_cancel(self):
        """The Cancel Entry button: only for an entry no document owns. A document cancels
        its own entry through `cancel()`, as part of cancelling itself."""
        await self._refuse_if_owned()
        await self.cancel()

    async def action_reset_to_draft(self):
        """The Reset to Draft button: reopening an entry a document cancelled would let it be
        posted again while the document stays Cancelled — booking it with nothing behind it."""
        await self._refuse_if_owned()
        await self.reset_to_draft()

    async def cancel(self):
        """
        Cancel the journal entry. Called by the documents that own entries as part of their
        own cancellation; a user reaches it only through `action_cancel`.
        """
        if self.state == "Cancelled":
            raise UserError("Journal entry is already cancelled")
        owner = await self._owner_name()
        if owner:
            self.cancelled_with = owner
        self.state = "Cancelled"
        await self.save()

    async def delete(cls, records):
        """An entry that was ever posted holds its journal's number; deleting it — reset to
        draft first, which is the only state a posted entry can be deleted in — would leave a
        gap in that numbering nobody could account for. It stays on file, cancelled, and a
        correction is a further entry."""
        for record in records:
            if record.number:
                raise UserError(t(
                    "{number} was posted once, so it cannot be deleted. Cancel it instead.",
                    number=record.number,
                ))
        return await super().delete(records)

    async def reset_to_draft(self):
        """
        Reset a cancelled journal entry back to draft.
        """
        if self.state != "Cancelled":
            raise UserError("Only cancelled journal entries can be reset to draft")
        self.state = "Draft"
        await self.save()

    async def is_balanced(self) -> bool:
        """
        Check if the journal entry is balanced (total debit equals total credit).
        debit/credit are in COMPANY CURRENCY, so use company_currency rounding.
        """
        await self.fetch_related("lines", "company_currency")
        # Use company currency rounding since debit/credit are in company currency
        rounding = self.company_currency.rounding if self.company_currency and self.company_currency.rounding else 0.01

        # Sum all debits and credits (in company currency)
        # Round the sums to avoid floating point precision errors from addition
        total_debit = round_float(sum(line.debit for line in self.lines), rounding=rounding)
        total_credit = round_float(sum(line.credit for line in self.lines), rounding=rounding)

        # Balanced means equal at the currency's precision — no tolerance. (A one-cent gap
        # used to pass, or not, depending on float noise in the subtraction.)
        difference = round_float(abs(total_debit - total_credit), rounding=rounding)

        if not is_zero(difference, rounding=rounding):
            raise UserError(
                t(
                    "A journal entry's debit and credit must be balanced. "
                    "Debit: {total_debit}, Credit: {total_credit}, Difference: {difference}",
                    total_debit=total_debit,
                    total_credit=total_credit,
                    difference=difference,
                )
            )

        return True

    async def _default_get(cls, context=None):
        # Open with the journal this would have posted to (editable) rather than a
        # required blank — `Journal.resolve_default` already knows the answer.
        defaults = await super()._default_get(context)
        await get_model("Journal").apply_defaults(defaults, {"journal": "Miscellaneous"})
        return defaults
