# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.utils import round_money
import base64

from ._bank_import_parsers import parse_bank_file, BankImportError


class BankStatementImportWizard(Model):
    """Import a bank statement file (CSV / OFX / CAMT.053) into a Bank Statement.

    Upload → the wizard parses and previews the transactions → confirm creates a
    ``BankStatement`` with one ``BankStatementLine`` per transaction, landing in the
    same Draft → reconcile flow as a hand-entered statement (the existing payment
    auto-matcher then works against the imported lines)."""

    _transient = True
    _verbose_name = "Import Bank Statement"

    journal = ManyToOne(
        "Journal",
        related_name="import_wizards",
        required=True,
        on_delete="CASCADE",
        description="Bank Account",
        hint="The bank/cash journal this statement belongs to.",
        filter="Q(type__in=['Bank', 'Cash'])",
    )
    statement_name = Char(
        max_length=100,
        description="Statement Name",
        hint="Left blank, a name is generated from the account and the statement period.",
    )
    file_format = Selection(
        choices=["Auto-detect", "CSV", "OFX", "CAMT.053"],
        default="Auto-detect",
        description="File Format",
        max_length=20,
    )
    upload_file = File(
        description="Statement File",
        hint="CSV, OFX/QFX, or ISO 20022 CAMT.053 (.xml) export from your bank.",
    )

    # CSV column overrides — only needed when auto-detection can't map an unusual export.
    csv_date_col = Char(max_length=100, description="Date Column")
    csv_description_col = Char(max_length=100, description="Description Column")
    csv_amount_col = Char(
        max_length=100,
        description="Amount Column",
        hint="Single signed-amount column (leave blank if the file uses separate Debit/Credit columns).",
    )
    csv_debit_col = Char(max_length=100, description="Debit Column")
    csv_credit_col = Char(max_length=100, description="Credit Column")
    csv_reference_col = Char(max_length=100, description="Reference Column")
    csv_date_format = Char(
        max_length=30,
        description="Date Format",
        hint="Optional strptime pattern, e.g. %d/%m/%Y. Auto-detected when blank.",
    )

    # --- preview (populated on upload) ---
    preview_count = Integer(default=0, store=False, readonly=True, description="Transactions")
    detected_format = Char(max_length=20, store=False, readonly=True, description="Detected Format")
    period_from = Date(store=False, readonly=True, description="Period From")
    period_to = Date(store=False, readonly=True, description="Period To")
    preview_lines = JSON(store=False, readonly=True, description="Preview")
    parse_error = Char(max_length=500, store=False, readonly=True, description="Problem")

    def _csv_options(self):
        return {
            "date_col": self.csv_date_col or None,
            "description_col": self.csv_description_col or None,
            "amount_col": self.csv_amount_col or None,
            "debit_col": self.csv_debit_col or None,
            "credit_col": self.csv_credit_col or None,
            "reference_col": self.csv_reference_col or None,
            "date_format": self.csv_date_format or None,
        }

    def _decode_upload(self):
        """Decode the ``File`` value (``filename;content_type;base64,<data>``) into
        ``(filename, text)``. Returns ``(None, None)`` when nothing is uploaded."""
        file_value = self.upload_file
        if not file_value or not isinstance(file_value, str):
            return None, None
        try:
            parts = file_value.split(";")
            if len(parts) != 3 or "," not in parts[2]:
                raise BankImportError(t("Unrecognised upload payload."))
            filename = parts[0]
            base64_data = parts[2].split(",", 1)[1]
            raw = base64.b64decode(base64_data)
        except BankImportError:
            raise
        except Exception as exc:
            raise BankImportError(t("Could not read the uploaded file: {error}", error=exc))
        # Bank files are ASCII/UTF-8/Latin-1 in practice; fall back rather than crash.
        for encoding in ("utf-8-sig", "utf-8", "latin-1"):
            try:
                return filename, raw.decode(encoding)
            except UnicodeDecodeError:
                continue
        return filename, raw.decode("utf-8", errors="replace")

    def _parse(self):
        filename, text = self._decode_upload()
        if text is None:
            return None
        return parse_bank_file(filename, text, self.file_format, self._csv_options())

    @Model.ui_effect(
        "upload_file", "file_format", "csv_date_col", "csv_description_col",
        "csv_amount_col", "csv_debit_col", "csv_credit_col", "csv_reference_col",
        "csv_date_format",
    )
    async def compute_preview(self):
        """Parse the upload on change and surface a preview (or a friendly error) so the
        user sees what will be imported before committing."""
        self.parse_error = ""
        self.preview_lines = []
        self.preview_count = 0
        self.detected_format = ""
        self.period_from = None
        self.period_to = None
        try:
            parsed = self._parse()
        except BankImportError as exc:
            self.parse_error = str(exc)
            return
        if not parsed:
            return
        lines = parsed["lines"]
        self.preview_count = len(lines)
        self.detected_format = parsed["detected_format"]
        self.period_from = parsed["date_from"]
        self.period_to = parsed["date_to"]
        self.preview_lines = [
            {
                "date": l["date"].isoformat(),
                "description": l["description"],
                "reference": l["reference"],
                "amount": l["amount"],
            }
            for l in lines[:15]
        ]

    async def _resolve_currency(self, journal, currency_code):
        """Statement currency: the journal's currency wins (it's the account's book
        currency); otherwise map the file's ISO code; otherwise the company currency."""
        if journal.currency:
            return journal.currency
        if currency_code:
            Currency = get_model("Currency")
            # The file's currency may not be an enabled one — match it regardless so
            # a foreign statement resolves to the right currency instead of silently
            # falling through to the company currency.
            cur = await Currency.filter(name=currency_code).include_archived().first()
            if cur:
                return cur
        await journal.fetch_related("company", "company__currency")
        if journal.company and journal.company.currency:
            return journal.company.currency
        env = env_ctx.get()
        company_id = env.default_company_id
        if company_id:
            company = await get_model("Company").filter(id=company_id).prefetch_related("currency").first()
            if company:
                return company.currency
        return None

    async def _skip_already_imported(self, journal, lines, currency):
        """Split the file's lines into the new ones and a count of those this account
        already holds (matched on date, amount, reference and description, by count)."""
        if not lines:
            return [], 0

        # Amounts compare at the statement currency's own precision: rounded to two
        # decimals, a dinar line of 1.004 matched a held 1.001 and was skipped as
        # "already imported" — a real transaction silently dropped.

        def key(date_value, amount, reference, description):
            return (date_value, round_money(float(amount or 0), currency), (reference or "")[:100], (description or "")[:255])

        held = {}
        existing = await get_model("BankStatementLine").filter(
            statement__journal=journal.id,
            date__gte=min(line["date"] for line in lines),
            date__lte=max(line["date"] for line in lines),
        ).all()
        for row in existing:
            k = key(row.date, row.amount, row.reference, row.description)
            held[k] = held.get(k, 0) + 1

        fresh, skipped = [], 0
        for line in lines:
            k = key(line["date"], line["amount"], line["reference"], line["description"])
            if held.get(k):
                held[k] -= 1
                skipped += 1
            else:
                fresh.append(line)
        return fresh, skipped

    async def _default_get(cls, context=None):
        # Open on the account the statement most likely belongs to — the company's Bank
        # journal — rather than a required blank; the user can still pick another.
        defaults = await super()._default_get(context)
        await get_model("Journal").apply_defaults(defaults, {"journal": "Bank"})
        return defaults

    async def action_import(self):
        """Parse the file and create the Bank Statement + lines, then open it."""
        await self.fetch_related("journal", "journal__currency", "journal__company")
        if not self.journal:
            raise UserError("Select a bank account.")

        try:
            parsed = self._parse()
        except BankImportError as exc:
            raise UserError(str(exc))
        if not parsed:
            raise UserError("Upload a statement file first.")

        journal = self.journal
        company = journal.company
        if not company:
            env = env_ctx.get()
            company = await get_model("Company").filter(id=env.default_company_id).first()
        if not company:
            raise UserError("No company on the journal and no active company to fall back to.")

        currency = await self._resolve_currency(journal, parsed["currency_code"])
        today = await company_today(company)  # the statement's company's day, if the file carries none
        date_from = parsed["date_from"] or today
        date_to = parsed["date_to"] or today

        name = self.statement_name or f"{journal.name} {date_from.isoformat()} – {date_to.isoformat()}"

        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")

        # A bank file re-imported — the same export twice, or a new export overlapping the
        # last — must not book the same transactions a second time: duplicated lines get
        # reconciled against the same payments and the bank balance doubles. Each file line
        # is matched against what this account already holds for its date, amount, reference
        # and description, COUNTED (two identical card payments on one day are two lines,
        # and only as many as are already held are treated as already imported).
        transactions, already_imported = await self._skip_already_imported(journal, parsed["lines"], currency)
        if parsed["lines"] and not transactions:
            raise UserError(t(
                "Every transaction in this file has already been imported into {journal} — "
                "nothing new to add.",
                journal=journal.name,
            ))

        statement = await BankStatement.create(
            name=name,
            journal=journal.id,
            date_from=date_from,
            date_to=date_to,
            opening_balance=parsed["opening_balance"] or 0.0,
            closing_balance=parsed["closing_balance"] or 0.0,
            currency=currency.id if currency else None,
            company=company.id,
            state="Draft",
        )

        line_vals = [
            {
                "statement": statement.id,
                "date": line["date"],
                "description": (line["description"] or "")[:255],
                "reference": (line["reference"] or "")[:100],
                "amount": line["amount"],
                "currency": currency.id if currency else None,
                "company": company.id,
                "status": "Unmatched",
            }
            for line in transactions
        ]
        if line_vals:
            await BankStatementLine.create(line_vals)
        if already_imported:
            # Said on the statement itself, where the user reconciling it will look.
            await get_model("Message").create(
                content=t_plural(
                    "{count} transaction in the file was already imported into this account and was skipped.",
                    "{count} transactions in the file were already imported into this account and were skipped.",
                    count=already_imported,
                ),
                model="BankStatement",
                document=statement.id,
                message_type="Note",
            )

        # A resolved action payload — a bare {type: "action", …} descriptor is not
        # something the client can act on, so the import used to end in a blank success
        # toast with the statement never opening.
        return await get_action(identifier="bank_statement_action", record_id=statement.id)
