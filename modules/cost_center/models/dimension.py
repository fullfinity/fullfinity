# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

# Revenue documents credit income (+), cost documents debit expense (−); the reversal notes
# flip. Keeps a document line's contribution signed consistently with a journal line's.
_DOC_SIGN = {"Customer Invoice": 1.0, "Debit Note": 1.0, "Credit Note": -1.0, "Vendor Bill": -1.0}


def _signed_line_amount(jel=None, doc_line=None, doc=None) -> float:
    """The signed base amount a split's `percent` applies to.

    ONE formula with two callers — the query-derived value balance and the stored `amount`
    reporting column — so the dimension report can never disagree with a value's balance.
    Positive = net credit (revenue), negative = net debit (cost).

    Always in the COMPANY's currency: a journal line's debit/credit already are, and a
    document line's subtotal (in the document's currency) is converted at the document's own
    rate — the rate it posted at, so the dimension figure agrees with the ledger. Adding a
    foreign document's face amount to company-currency journal amounts summed two currencies
    as one number.
    """
    if jel is not None:
        return (jel.credit) - jel.debit
    if doc_line is not None and doc is not None:
        return _DOC_SIGN.get(doc.type, 0.0) * doc_line.subtotal * (doc.exchange_rate or 1.0)
    return 0.0


class Dimension(Model):
    """A way of slicing the books — Departments, Projects, Regions, Cost Centers… Each holds a
    set of values; a booking line can be split across the values of any number of dimensions
    at once, so one line can be both "Sales" (Departments) and "Apex" (Projects)."""

    _verbose_name = "Dimension"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, description="Name")
    sequence = Integer(default=10, description="Sequence")
    active = Boolean(default=True, description="Active")
    company = ManyToOne(
        "Company",
        related_name="dimensions",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    dimension_values = OneToMany("DimensionValue", related_name="dimension", description="Values", clone=True)


class DimensionValue(Model):
    """A value within a dimension (e.g. 'Marketing' in Departments).

    Its balance is DERIVED, not stored: the sum of its share of every posted line split
    across it. There is no materialised ledger to keep in sync."""

    _verbose_name = "Dimension Value"
    _order_by = ["code ASC", "name ASC"]

    name = Char(max_length=255, required=True, description="Name")
    code = Char(max_length=64, description="Reference")
    active = Boolean(default=True, description="Active")
    dimension = ManyToOne(
        "Dimension",
        related_name="dimension_values",
        on_delete="RESTRICT",
        description="Dimension",
        hint="The dimension this value belongs to, such as Departments or Projects.",
    )
    company = ManyToOne(
        "Company",
        related_name="dimension_values",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
        required=True,
    )
    # Defaults to the company's own base currency — the amounts on this record are
    # held in it, and a blank leaves every Monetary here with no currency to render
    # or convert against. A caller that means another currency simply passes one.
    currency = ManyToOne(
        "Currency",
        related_name="dimension_values",
        on_delete="RESTRICT",
        description="Currency",
        default=lambda self: get_user_company_currency(self),
    )

    # Derived, not stored: computed on read from the splits on posted lines,
    # so there's a single source of truth (the split) and nothing to reconcile on
    # reverse/edit. Positive = net credit (revenue), negative = net debit (cost).
    balance = Monetary(
        default=0.0,
        currency_field="currency",
        store=False,
        calculate="compute_balance",
        description="Balance",
    )

    @Model.calculate()
    async def compute_balance(self):
        for record in self:
            record.balance = await get_model("DimensionValue").balance_between(record.id)

    @staticmethod
    async def balance_between(tag_id, date_from=None, date_to=None):
        """A value's net amount over POSTED lines, optionally within a date range.

        Derived by query from the splits on the lines they were entered on — manual journal
        lines and source-document (invoice/bill) lines. The two are disjoint (a document's
        generated journal lines carry no split), so summing both never
        double-counts, and there is no materialised ledger to reconcile. Reused by budgets.
        """
        Distribution = get_model("DimensionSplit")
        total = 0.0

        jq = Distribution.filter(dimension_value=tag_id, journal_entry_line__entry__state="Posted")
        if date_from:
            jq = jq.filter(journal_entry_line__entry__date__gte=date_from)
        if date_to:
            jq = jq.filter(journal_entry_line__entry__date__lte=date_to)
        for d in await jq.prefetch_related("journal_entry_line").all():
            jel = d.journal_entry_line
            if jel:
                total += _signed_line_amount(jel=jel) * d.percent / 100.0

        dq = Distribution.filter(dimension_value=tag_id, document_line__financial_document__state="Posted")
        if date_from:
            dq = dq.filter(document_line__financial_document__date__gte=date_from)
        if date_to:
            dq = dq.filter(document_line__financial_document__date__lte=date_to)
        for d in await dq.prefetch_related("document_line", "document_line__financial_document").all():
            dl = d.document_line
            doc = dl.financial_document if dl else None
            if doc:
                total += _signed_line_amount(doc_line=dl, doc=doc) * d.percent / 100.0

        return round(total, 2)


class DimensionSplit(Model):
    """One slice of a booking line's split: `percent` of the line's amount goes to
    `dimension_value`. A line carries N of these — across values and dimensions — and the
    percents within any one dimension sum to at most 100 (less = the rest unassigned).

    Attached to either a journal line or a source document line (invoice/bill); each counts
    once it is posted."""

    _verbose_name = "Dimension Split"
    _name_field = "dimension_value"
    _order_by = ["id ASC"]

    dimension_value = ManyToOne(
        "DimensionValue",
        related_name="splits",
        required=True,
        on_delete="CASCADE",
        description="Value",
    )
    percent = Float(default=100.0, precision=2, description="Percent", hint="Share of the line's amount (0–100).")

    journal_entry_line = ManyToOne(
        "JournalEntryLine",
        related_name="dimension_splits",
        on_delete="CASCADE",
        description="Journal Item",
    )
    document_line = ManyToOne(
        "FinancialDocumentLine",
        related_name="dimension_splits",
        on_delete="CASCADE",
        description="Document Line",
    )

    # ---- Reporting projection -------------------------------------------------------
    # The dimension Pivot/Chart aggregate server-side, and SQL GROUP BY needs real columns —
    # it can't traverse a relation at read time. So the two possible parents (a manual
    # journal item OR a source-document line) are flattened here into one shape: which axis
    # (`dimension`), how much (`amount`), when (`date`), and does it count yet (`posted`).
    # `dimension`/`currency` mirror the value via related_field (ORM-maintained columns).
    dimension = ManyToOne(
        "Dimension",
        related_name="splits",
        related_field="dimension_value__dimension",
        on_delete="SET NULL",
        description="Dimension",
    )
    currency = ManyToOne(
        "Currency",
        related_name="dimension_splits",
        related_field="dimension_value__currency",
        on_delete="SET NULL",
        description="Currency",
    )
    amount = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_reporting",
        description="Amount",
        hint="This slice's signed share of the line: positive = revenue, negative = cost.",
    )
    date = Date(store=True, calculate="compute_reporting", description="Date")
    posted = Boolean(
        default=False,
        store=True,
        calculate="compute_reporting",
        description="Posted",
        hint="The parent journal entry or document is posted, so this slice counts.",
    )

    @Model.calculate(
        "percent",
        "journal_entry_line__debit",
        "journal_entry_line__credit",
        "journal_entry_line__entry__date",
        "journal_entry_line__entry__state",
        "document_line__subtotal",
        "document_line__financial_document__date",
        "document_line__financial_document__state",
        "document_line__financial_document__type",
        "document_line__financial_document__exchange_rate",
    )
    async def compute_reporting(self):
        """Flatten whichever parent this slice hangs off into amount/date/posted.

        The money math is `_signed_line_amount` — the same helper the value balance uses — so
        the report and the balance are one formula, not two that can drift apart.
        """
        for record in self:
            jel = record.journal_entry_line
            dl = record.document_line
            doc = dl.financial_document if dl else None
            entry = jel.entry if jel else None

            base = _signed_line_amount(jel=jel, doc_line=dl, doc=doc)
            record.amount = round(base * record.percent / 100.0, 2)
            record.date = (entry.date if entry else None) or (doc.date if doc else None)
            record.posted = bool((entry and entry.state == "Posted") or (doc and doc.state == "Posted"))

    async def carry_to_document_lines(cls, splits, document_line_ids):
        """Give each invoice/bill line in `document_line_ids` that has no split of its own a
        copy of `splits` (the split decided upstream, on the order line it was raised from).
        A line someone already split keeps theirs."""
        if not splits or not document_line_ids:
            return
        with elevate():
            already = {
                split.document_line_id
                for split in await cls.filter(Q(document_line__in=list(document_line_ids))).all()
            }
            vals = [
                {"document_line": line_id, "dimension_value": split.dimension_value_id,
                 "percent": split.percent}
                for line_id in document_line_ids if line_id not in already
                for split in splits
            ]
            if vals:
                await cls.create(vals)

    def _split_parent(self):
        """`{field: id}` for the line this slice splits, or None. A module that lets another
        kind of line carry a split (an order line) answers for its own field, then defers to
        `super()`."""
        if self.journal_entry_line_id:
            return {"journal_entry_line": self.journal_entry_line_id}
        if self.document_line_id:
            return {"document_line": self.document_line_id}
        return None

    @Model.validate("journal_entry_line")
    async def validate_not_a_generated_line(self):
        """A document's split counts once the document posts, and the journal lines that
        posting generates deliberately carry none — so a split on one of those lines would
        count the same amount twice, in the value's balance and in the report, with nothing
        raised. Invoices and bills are the only records that generate entries and carry
        splits, so the entry's own documents decide it."""
        if not self.journal_entry_line_id:
            return
        with elevate():
            generated = await get_model("FinancialDocument").filter(
                entry__lines__id=self.journal_entry_line_id
            ).exists()
        if generated:
            raise ValidationError(t(
                "This journal item was generated by an invoice or bill. Split the document's "
                "line instead; the split counts when the document is posted."
            ))

    @Model.validate("percent")
    async def validate_percent(self):
        p = self.percent
        if p < 0 or p > 100:
            raise ValidationError(t("A dimension value's percentage must be between 0 and 100 (got {p}).", p=p))
        # No over-allocation: the percents for one dimension on one line can't exceed 100
        # (partial — under 100 — is fine, meaning the rest is unallocated on that axis).
        await self.fetch_related("dimension_value")
        dim_id = self.dimension_value.dimension_id if self.dimension_value else None
        parent = self._split_parent()
        if parent is None:
            return
        siblings = await (
            get_model("DimensionSplit").filter(Q(**parent)).exclude(id=self.id)
            .prefetch_related("dimension_value").all()
        )
        same_dim = p + sum(
            s.percent
            for s in siblings
            if (s.dimension_value.dimension_id if s.dimension_value else None) == dim_id
        )
        if round(same_dim, 2) > 100.0:
            raise ValidationError(
                t("A line's values in one dimension can't add up to more than 100% (this one's would be {t}%).", t=round(same_dim, 2))
            )
