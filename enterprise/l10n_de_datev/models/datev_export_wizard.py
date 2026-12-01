# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import base64
import io
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from fullfinity.engine.base import *
from fullfinity.engine.fields import field_labels

from . import _extf

# DATEV tax keys whose rate is chosen per posting ("wählbar" in DATEV's tax key table) that
# shipped taxes use: the general output- and input-VAT keys and the intra-EU acquisition. A
# posting under one states its rate in the Steuersatz column; every other key carries its own.
_RATE_SELECTABLE_KEYS = frozenset({"100", "400", "700"})

# DATEV tax keys that carry EU information (an "x" in the EU column of DATEV's tax key
# table, Steuerschlüssel-Tabelle SKR03/SKR04): the posting states the customer's or
# supplier's VAT id, which the EC Sales List (ZM) and the intra-EU boxes are built from.
_EU_INFO_KEYS = frozenset({
    "10", "11", "12", "13", "14", "15", "16", "17", "18", "19", "44", "47",
    "220", "221", "222", "230", "231", "232", "233", "234", "235", "236",
    "240", "241", "242", "243", "250", "251", "252", "253", "260", "270", "280",
    "285", "286", "290", "291", "295", "296", "700", "701", "702", "705", "706", "708",
    "709", "720", "721", "730", "731", "732", "750", "781",
})

# Buchungsschlüssel 40: "Aufhebung der Automatik" — a posting to an automatic account
# that must not have DATEV's VAT booked on it.
_SUSPEND_AUTOMATIC = "40"
# Buchungsschlüssel 5000: a § 17 reduction (Kz 50 / Kz 37) on an automatic account. With a tax
# key it is written 5 + the key padded to four digits (5003, 5009); on an automatic account
# whose own key that is, DATEV takes 5000.
_REDUCTION = "5"
_REDUCTION_ON_AUTOMATIC = "5000"

_PARTNER_TYPES = ("Receivable", "Payable")
_NOT_TAX_BASE_TYPES = ("Bank and Cash", "Receivable", "Payable", "Credit Card")


async def _previous_month_start():
    first = (await company_today()).replace(day=1)
    return (first - timedelta(days=1)).replace(day=1)


async def _previous_month_end():
    return (await company_today()).replace(day=1) - timedelta(days=1)


def _share(total: Decimal, part: Decimal, whole: Decimal) -> Decimal:
    if not whole:
        return Decimal(0)
    return (total * part / whole).quantize(_extf.CENT, rounding=ROUND_HALF_UP)


class _Group:
    """One side of a DATEV posting: a personal account or a ledger account with its tax,
    summed over an entry's lines, signed debit-positive, in the company's currency (`eur`)
    and the document's (`fx`)."""

    def __init__(self, partner, account_id=None, tax=None, contact=None):
        self.partner = partner            # the personal account number, for a partner line
        self.account_id = account_id
        self.tax = tax
        self.contact = contact
        self.eur = Decimal(0)
        self.fx = Decimal(0)
        self.label = None
        # Filled when the posting is composed.
        self.number = None
        self.key = None                   # the tax key the posting's tax answers to
        self.bu = None                    # what goes in BU-Schlüssel
        self.plain_tax = False            # a tax line DATEV books on its own account


class DatevExportWizard(Model):
    """The company's books for a period as the DATEV files a tax adviser imports
    (DATEV-Format, EXTF 700): the posting batch (Buchungsstapel), the customer and vendor
    master data (Debitoren/Kreditoren) and the account labels (Kontenbeschriftungen), in
    one ZIP.

    Read from what was posted — every posted journal entry dated in the period. DATEV
    takes a posting as ONE amount between an account (Konto) and a contra account
    (Gegenkonto), the amount gross and a tax key beside it, and books the VAT itself. So
    an entry is folded before it is written: its VAT lines are added back onto the lines
    they taxed (the tax is known per line from the invoice or bill behind the entry, or —
    for an entry made by hand — from its tax lines), receivables and payables go to the
    contact's personal account, and the debits are paired with the credits. A
    self-assessed tax (an intra-EU acquisition, a reverse-charge service) nets to nothing
    and is exported as the net amount under its key, which makes DATEV book both halves.
    """

    _verbose_name = "DATEV Export"
    _transient = True

    company = ManyToOne(
        "Company",
        related_name="datev_export_wizards",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )
    date_from = Date(description="From Date", required=True, default=lambda self: _previous_month_start())
    date_to = Date(description="To Date", required=True, default=lambda self: _previous_month_end())
    include_postings = Boolean(
        default=True,
        description="Postings",
        hint="Every posted journal entry of the period, as DATEV's posting batch (Buchungsstapel).",
    )
    include_contacts = Boolean(
        default=True,
        description="Customers and Vendors",
        hint="The name, address and VAT number behind each customer and vendor account "
        "(Debitoren/Kreditoren).",
    )
    include_account_labels = Boolean(
        default=True,
        description="Account Labels",
        hint="The name of every account in the chart (Kontenbeschriftungen).",
    )

    @Model.client_callable
    async def action_download_datev(self):
        await self.fetch_related("company")
        files = await self.datev_files()
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, content in files.items():
                archive.writestr(name, content)
        settings = await self._datev_settings()
        return {
            "type": "file_download",
            "filename": f"DATEV_{settings['client']}_{self.date_from:%Y%m%d}_{self.date_to:%Y%m%d}.zip",
            "content": base64.b64encode(buffer.getvalue()).decode("ascii"),
            "mimetype": "application/zip",
        }

    # --- settings -----------------------------------------------------------------------

    async def _datev_settings(self) -> dict:
        Configuration = get_model("Configuration")
        company_id = self.company_id
        get = Configuration.get_config
        settings = {
            "consultant": await get("datev_consultant_number", company_id),
            "client": await get("datev_client_number", company_id),
            "chart": await get("datev_chart", company_id) or "SKR 03",
            "length": await get("datev_account_length", company_id) or 4,
            "locked": bool(await get("datev_lock_postings", company_id)),
        }
        missing = [
            name for name, key in (("datev_consultant_number", "consultant"), ("datev_client_number", "client"))
            if not settings[key]
        ]
        if missing:
            raise UserError(t(
                "Enter {settings} for this company under Invoicing settings before exporting to DATEV.",
                settings=summarize_list(field_labels(Configuration, missing)),
            ))
        low, high = _extf.CONSULTANT_RANGE
        if not low <= settings["consultant"] <= high:
            raise UserError(t("A DATEV consultant number lies between {low} and {high}.", low=low, high=high))
        low, high = _extf.CLIENT_RANGE
        if not low <= settings["client"] <= high:
            raise UserError(t("A DATEV client number lies between {low} and {high}.", low=low, high=high))
        low, high = _extf.ACCOUNT_LENGTH_RANGE
        if not low <= settings["length"] <= high:
            raise UserError(t("A DATEV ledger account has between {low} and {high} digits.", low=low, high=high))
        return settings

    # --- the files ----------------------------------------------------------------------

    async def datev_files(self) -> dict:
        """{file name: bytes} of the files chosen — what the ZIP holds."""
        if not (self.include_postings or self.include_contacts or self.include_account_labels):
            raise UserError(t("Choose at least one file to export."))
        if self.date_to < self.date_from:
            raise UserError(t("The period ends before it begins."))
        await self.fetch_related("company", "company__currency")
        company = self.company
        settings = await self._datev_settings()
        fiscal_start, fiscal_end = await get_model("Configuration").fiscal_year(self.date_from, company.id)
        if self.date_to > fiscal_end:
            raise UserError(t(
                "DATEV takes one fiscal year per posting batch: export up to {end} and the rest separately.",
                end=readable_date(fiscal_end),
            ))
        env = env_ctx.get()
        header = {
            "created": datetime.now(timezone.utc),
            "exported_by": env.user.name if env.user else "",
            "consultant": settings["consultant"],
            "client": settings["client"],
            "fiscal_year_start": fiscal_start,
            "account_length": settings["length"],
            "chart": settings["chart"].replace("SKR ", ""),
        }
        suffix = f"{self.date_from:%Y%m%d}_{self.date_to:%Y%m%d}"
        files = {}
        with as_company(company.id):
            if self.include_postings:
                records = await self._booking_records(settings)
                lines = [
                    _extf.header_line(
                        _extf.BOOKINGS, **header, title=self._batch_title(),
                        date_from=self.date_from, date_to=self.date_to, locked=settings["locked"],
                        currency=company.currency.name if company.currency else "EUR",
                    ),
                    ";".join(_extf.BOOKING_COLUMNS),
                    *(_extf.booking_line(record) for record in records),
                ]
                files[f"EXTF_Buchungsstapel_{suffix}.csv"] = _extf.encode(lines)
            if self.include_contacts:
                lines = [
                    _extf.header_line(_extf.PERSONAL_ACCOUNTS, **header, title="Debitoren/Kreditoren"),
                    ";".join(_extf.PERSONAL_COLUMNS),
                    *await self._personal_lines(settings),
                ]
                files[f"EXTF_Debitoren_Kreditoren_{suffix}.csv"] = _extf.encode(lines)
            if self.include_account_labels:
                lines = [
                    _extf.header_line(_extf.ACCOUNT_LABELS, **header, title="Kontenbeschriftungen"),
                    ";".join(_extf.LABEL_COLUMNS),
                    *await self._label_lines(settings),
                ]
                files[f"EXTF_Kontenbeschriftungen_{suffix}.csv"] = _extf.encode(lines)
        return files

    def _batch_title(self) -> str:
        start, end = self.date_from, self.date_to
        next_month = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        if start.day == 1 and end == next_month - timedelta(days=1):
            return f"Buchungen {start:%m/%Y}"
        return f"Buchungen {start:%d.%m.}-{end:%d.%m.%Y}"

    # --- account numbers ----------------------------------------------------------------

    async def _account_numbers(self, account_ids, length: int) -> tuple:
        """({account id: DATEV number}, {account id: (code, name)}) for the company — its
        own code for each account (the per-company code overlay), as the chart shows it."""
        accounts = await get_model("Account").filter(id__in=list(account_ids)).all() if account_ids else []
        numbers, shown = {}, {}
        for account in accounts:
            code = (account.display_code or "").strip()
            shown[account.id] = (code, account.display_name)
            if code.isdigit() and len(code) <= length and int(code):
                numbers[account.id] = code.zfill(length)
        return numbers, shown

    # --- postings -----------------------------------------------------------------------

    async def _booking_records(self, settings: dict) -> list:
        company = self.company
        length = settings["length"]
        JournalEntryLine = get_model("JournalEntryLine")
        entries = await get_model("JournalEntry").filter(
            Q(company=company.id) & Q(state="Posted")
            & Q(date__gte=self.date_from) & Q(date__lte=self.date_to)
        ).order_by("date ASC", "id ASC").prefetch_related("currency").all()
        if not entries:
            return []
        entry_ids = [entry.id for entry in entries]
        lines_by_entry = defaultdict(list)
        all_lines = await JournalEntryLine.filter(entry__in=entry_ids).order_by("id ASC").prefetch_related(
            "account", "contact", "tax",
        ).all()
        for line in all_lines:
            lines_by_entry[line.entry_id].append(line)

        documents = {
            document.entry_id: document
            for document in await get_model("FinancialDocument").filter(entry__in=entry_ids).prefetch_related(
                "contact", "lines", "lines__taxes",
            ).all()
        }
        numbers, shown = await self._account_numbers({line.account_id for line in all_lines}, length)
        automatic = await get_model("DatevAutomaticAccount").keys_for(settings["chart"], company.id)

        # Every contact on a receivable or payable line gets its personal account first —
        # the one place numbers are handed out.
        wanted = {
            ("Customer" if line.account.type == "Receivable" else "Vendor", line.contact_id)
            for line in all_lines
            if line.account.type in _PARTNER_TYPES and line.contact_id
        }
        personal = await get_model("DatevPersonalAccount").assign(company.id, wanted, length)
        PersonalAccount = get_model("DatevPersonalAccount")
        misfits = sorted(
            number for (kind, _contact), number in personal.items()
            if not PersonalAccount.range_for(kind, length)[0] <= number <= PersonalAccount.range_for(kind, length)[1]
        )
        if misfits:
            customers = PersonalAccount.range_for("Customer", length)
            vendors = PersonalAccount.range_for("Vendor", length)
            raise UserError(t(
                "These DATEV customer or vendor account numbers do not fit {length}-digit ledger "
                "accounts: {numbers}. A customer account runs from {customer_low} to "
                "{customer_high} and a vendor account from {vendor_low} to {vendor_high} — "
                "correct them under DATEV Personal Accounts.",
                length=length, numbers=summarize_list([str(n) for n in misfits]),
                customer_low=customers[0], customer_high=customers[1],
                vendor_low=vendors[0], vendor_high=vendors[1],
            ))

        cited = await self._cited_documents(entries, lines_by_entry, documents)

        problems = defaultdict(set)
        records = []
        currency_code = company.currency.name if company.currency else "EUR"
        for entry in entries:
            document = documents.get(entry.id)
            entry_label = (document.number if document else None) or entry.number or str(entry.id)
            groups = self._entry_groups(
                entry, lines_by_entry[entry.id], document, personal, problems, entry_label,
            )
            if groups is None:
                continue
            for group in groups:
                self._compose(group, numbers, shown, automatic, problems, entry_label, length)
            reference = (document.number if document else None) or cited.get(entry.id) or entry.number or entry.reference
            field = _extf.document_field(reference)
            if field and not _extf.document_field_ok(field):
                problems["document_field"].add(reference)
            contact = document.contact if document else next(
                (group.contact for group in groups if group.contact), None
            )
            vat_id = _extf.split_vat_id(contact.tax_number if contact else None)
            foreign = bool(entry.currency_id and company.currency_id and entry.currency_id != company.currency_id)
            for debit, credit, amount, fx in self._pair(groups):
                # The tax key belongs to the contra account (Gegenkonto), and Soll/Haben
                # to the account: the taxed side becomes the Gegenkonto, whichever side
                # of the entry it was on.
                debit_taxed, credit_taxed = self._taxed(debit), self._taxed(credit)
                if debit_taxed and credit_taxed and not (debit.bu == credit.bu == _SUSPEND_AUTOMATIC):
                    problems["two_keys"].add(entry_label)
                    continue
                if debit_taxed and not credit_taxed:
                    account, contra, side = credit, debit, "H"
                else:
                    account, contra, side = debit, credit, "S"
                tax_group = contra
                if not _extf.amount_fits(amount):
                    problems["amount"].add(entry_label)
                    continue
                record = {
                    "Soll/Haben-Kennzeichen": side,
                    "Konto": account.number,
                    "Gegenkonto (ohne BU-Schlüssel)": contra.number,
                    "BU-Schlüssel": tax_group.bu or "",
                    "Belegdatum": f"{entry.date:%d%m}",
                    "Belegfeld 1": field,
                    "Buchungstext": _extf.clean_text(
                        (contact.name if contact else None) or tax_group.label or account.label or entry_label,
                        _extf.TEXT_LENGTH,
                    ),
                    "Festschreibung": "1" if settings["locked"] else "0",
                }
                fx_amount = fx.get(id(tax_group), Decimal(0))
                if foreign and fx_amount > 0:
                    record.update({
                        "Umsatz (ohne Soll/Haben-Kz)": _extf.amount(fx_amount),
                        "WKZ Umsatz": entry.currency.name,
                        "Kurs": _extf.rate(fx_amount / amount),
                        "Basis-Umsatz": _extf.amount(amount),
                        "WKZ Basis-Umsatz": currency_code,
                    })
                else:
                    record["Umsatz (ohne Soll/Haben-Kz)"] = _extf.amount(amount)
                if tax_group.key in _EU_INFO_KEYS and vat_id[0]:
                    record["EU-Land u. UStID (Bestimmung)"] = f"{vat_id[0]}{vat_id[1]}"
                if tax_group.bu in _RATE_SELECTABLE_KEYS and tax_group.tax is not None:
                    record["Steuersatz"] = _extf.amount(Decimal(str(tax_group.tax.rate)))
                records.append(record)

        if problems:
            raise UserError(self._problem_message(problems, length))
        return records

    async def _cited_documents(self, entries, lines_by_entry, documents) -> dict:
        """{entry id: document number} for an entry with no document of its own (a payment)
        whose receivable or payable lines settle exactly one invoice or bill — DATEV clears
        an open item only when the payment's Belegfeld 1 repeats the invoice's."""
        partner_lines = {
            line.id: entry.id
            for entry in entries if entry.id not in documents
            for line in lines_by_entry[entry.id]
            if line.account.type in _PARTNER_TYPES
        }
        if not partner_lines:
            return {}
        ids = list(partner_lines)
        matches = await get_model("Reconciliation").filter(
            Q(debit_line__in=ids) | Q(credit_line__in=ids)
        ).all()
        other_side = defaultdict(set)
        for match in matches:
            if match.debit_line_id in partner_lines:
                other_side[partner_lines[match.debit_line_id]].add(match.credit_line_id)
            if match.credit_line_id in partner_lines:
                other_side[partner_lines[match.credit_line_id]].add(match.debit_line_id)
        line_ids = {line_id for found in other_side.values() for line_id in found}
        if not line_ids:
            return {}
        entry_of = {
            line.id: line.entry_id
            for line in await get_model("JournalEntryLine").filter(id__in=list(line_ids)).all()
        }
        numbers = {
            document.entry_id: document.number
            for document in await get_model("FinancialDocument").filter(
                entry__in=list(set(entry_of.values()))
            ).all()
        }
        cited = {}
        for entry_id, found in other_side.items():
            settled = {numbers[entry_of[line_id]] for line_id in found if entry_of.get(line_id) in numbers}
            if len(settled) == 1:
                cited[entry_id] = settled.pop()
        return cited

    def _entry_groups(self, entry, lines, document, personal, problems, entry_label):
        """The entry's sides as `_Group`s, its VAT folded into the lines it taxed. None when
        the entry cannot be expressed (the reason is recorded in `problems`)."""
        # A tax DATEV books without a key (a return correction on a function account, import
        # VAT) is not folded: its lines are postings to their own accounts.
        plain = {line.id for line in lines if line.tax_id and line.tax.datev_untaxed}
        tax_lines = [line for line in lines if line.tax_id and line.id not in plain]
        taxes_of = self._line_taxes([line for line in lines if line.id not in plain], tax_lines, document)
        if taxes_of is None:
            problems["untraceable"].add(entry_label)
            return None

        groups = {}
        order = []
        for line in lines:
            if line.tax_id and line.id not in plain:
                continue
            amount = _extf.money(line.debit) - _extf.money(line.credit)
            fx = _extf.money(line.amount_currency)
            if line.account.type in _PARTNER_TYPES:
                if not line.contact_id:
                    problems["no_contact"].add(entry_label)
                    return None
                kind = "Customer" if line.account.type == "Receivable" else "Vendor"
                number = personal[(kind, line.contact_id)]
                key = ("P", number)
                if key not in groups:
                    groups[key] = _Group(partner=number, contact=line.contact)
            else:
                taxes = [] if line.id in plain else taxes_of.get(line.id, [])
                if len(taxes) > 1:
                    problems["two_keys"].add(entry_label)
                    return None
                tax = taxes[0] if taxes else None
                key = ("G", line.account_id, tax.id if tax else None, line.id in plain)
                if key not in groups:
                    groups[key] = _Group(partner=None, account_id=line.account_id, tax=tax)
                    groups[key].plain_tax = line.id in plain
            group = groups[key]
            if key not in order:
                order.append(key)
            group.eur += amount
            group.fx += fx
            group.label = group.label or line.label

        # Fold each tax's lines into the lines it taxed, in proportion to their amounts.
        by_tax = defaultdict(list)
        for line in tax_lines:
            by_tax[line.tax_id].append(line)
        for tax_id, its_lines in by_tax.items():
            tax_total = sum((_extf.money(line.debit) - _extf.money(line.credit) for line in its_lines), Decimal(0))
            fx_total = sum((_extf.money(line.amount_currency) for line in its_lines), Decimal(0))
            targets = [groups[key] for key in order if key[0] == "G" and groups[key].tax and groups[key].tax.id == tax_id]
            if not targets:
                if tax_total or fx_total:
                    problems["untraceable"].add(entry_label)
                    return None
                continue
            whole = sum((group.eur for group in targets), Decimal(0))
            whole_fx = sum((group.fx for group in targets), Decimal(0))
            left, left_fx = tax_total, fx_total
            for index, group in enumerate(targets):
                if index == len(targets) - 1:
                    part, part_fx = left, left_fx
                else:
                    part = _share(tax_total, group.eur, whole) if whole else Decimal(0)
                    part_fx = _share(fx_total, group.fx, whole_fx) if whole_fx else Decimal(0)
                group.eur += part
                group.fx += part_fx
                left -= part
                left_fx -= part_fx
        # A personal account stays even when it nets to nothing (an invoice settled by the
        # down payment it releases): the other sides are still posted against it.
        return [groups[key] for key in order if groups[key].eur or key[0] == "P"]

    def _line_taxes(self, lines, tax_lines, document):
        """{line id: [Tax]} for the lines an entry taxed, or None when that cannot be told.

        An invoice or bill says it per line: each journal line it posted is one of its
        product lines, found by amount and description. An entry made by hand says it only
        through its tax lines: with one tax, every line it could tax carries it; with
        several, each account's lines must add up to exactly one tax's base."""
        candidates = [
            line for line in lines
            if not line.tax_id and line.account.type not in _NOT_TAX_BASE_TYPES
        ]
        if document is not None:
            pool = [
                doc_line for doc_line in document.lines
                if doc_line.display_type == "Product"
            ]
            found = {}
            for line in candidates:
                amount = abs(_extf.money(line.amount_currency))
                match = next(
                    (doc_line for doc_line in pool
                     if _extf.money(doc_line.subtotal) == amount and (doc_line.description or "")[:255] == line.label),
                    None,
                ) or next((doc_line for doc_line in pool if _extf.money(doc_line.subtotal) == amount), None)
                if match is None:
                    continue
                pool.remove(match)
                found[line.id] = list(match.taxes or [])
            return found
        taxes = {line.tax_id: line.tax for line in tax_lines}
        if not taxes:
            return {}
        if not candidates:
            return None
        if len(taxes) == 1:
            tax = next(iter(taxes.values()))
            return {line.id: [tax] for line in candidates}
        bases = {}
        for tax_id, tax in taxes.items():
            base = sum((abs(_extf.money(line.tax_base)) for line in tax_lines if line.tax_id == tax_id), Decimal(0))
            if tax.self_assessed:
                base = (base / 2).quantize(_extf.CENT)
            bases[tax_id] = base
        by_account = defaultdict(list)
        for line in candidates:
            by_account[line.account_id].append(line)
        found = {}
        for account_lines in by_account.values():
            total = abs(sum((_extf.money(line.debit) - _extf.money(line.credit) for line in account_lines), Decimal(0)))
            matching = [tax_id for tax_id, base in bases.items() if base == total]
            if len(matching) != 1:
                return None
            bases.pop(matching[0])
            for line in account_lines:
                found[line.id] = [taxes[matching[0]]]
        return found

    def _compose(self, group, numbers, shown, automatic, problems, entry_label, length):
        """Fill in the group's DATEV number, tax key and what goes in BU-Schlüssel."""
        if group.partner is not None:
            group.number = str(group.partner)
            return
        number = numbers.get(group.account_id)
        if number is None:
            code, name = shown.get(group.account_id, ("", ""))
            problems["account"].add(f"{code} {name}".strip())
            group.number = ""
            return
        group.number = number
        tax = group.tax
        if tax is not None:
            if tax.datev_tax_key:
                group.key = tax.datev_tax_key.strip()
            elif not tax.datev_untaxed:
                problems["tax_key"].add(tax.name)
        auto = next((key for low, high, key in automatic if low <= int(number) <= high), None)
        if auto is None:
            group.bu = group.key
        elif group.key == auto:
            group.bu = ""          # the account books the tax itself: the gross, no key
        elif (group.key and len(group.key) == 4 and group.key[0] == _REDUCTION
              and group.key[1:].lstrip("0") == auto):
            group.bu = _REDUCTION_ON_AUTOMATIC
        elif group.key is None:
            group.bu = _SUSPEND_AUTOMATIC
        else:
            problems["automatic"].add(entry_label)
            group.bu = group.key

    def _taxed(self, group) -> bool:
        """Whether the group carries a tax key — its own, or 40 suspending an automatic
        account. An automatic account's own tax counts: it is still the taxed side."""
        return group.key is not None or bool(group.bu)

    def _pair(self, groups):
        """[(debit group, credit group, amount, {id(group): document-currency amount})].

        An entry with one personal account — an invoice, a bill, a payment — is posted as
        DATEV keeps it: every other side against that customer or vendor, each for its own
        amount. So a down payment released on the final invoice is its own posting that
        reduces the customer's balance, under its own tax key, instead of meeting the
        revenue across the entry. Any other entry has its debits matched against its credits
        in turn, the taxed sides first."""
        partners = [group for group in groups if group.partner is not None]
        if len(partners) == 1:
            hub = partners[0]
            # Tax lines DATEV books on their own accounts (import VAT and its clearing) meet
            # each other first; only what is left of them is posted against the contact.
            # They are VAT, in the company's currency whatever the document's.
            plain = [group for group in groups if group.plain_tax]
            pairs = [(debit, credit, amount, {}) for debit, credit, amount, _fx in self._match(plain)]
            for debit, credit, amount, _fx in pairs:
                debit.eur -= amount
                credit.eur += amount
            for group in groups:
                if group is hub or not group.eur:
                    continue
                amount = abs(group.eur)
                if group.plain_tax:
                    fx = {}
                else:
                    fx = {id(group): abs(group.fx), id(hub): _share(abs(hub.fx), amount, abs(hub.eur))}
                pairs.append((group, hub, amount, fx) if group.eur > 0 else (hub, group, amount, fx))
            return pairs

        return self._match(groups)

    def _match(self, groups):
        """Debits matched against credits in turn, personal accounts and taxed sides first."""
        def rank(group):
            if group.partner is not None:
                return 0
            return 1 if self._taxed(group) else 2

        debits = sorted((g for g in groups if g.eur > 0), key=rank)
        credits = sorted((g for g in groups if g.eur < 0), key=rank)
        remaining = {id(g): abs(g.eur) for g in groups}
        remaining_fx = {id(g): abs(g.fx) for g in groups}
        pairs = []
        i = j = 0
        while i < len(debits) and j < len(credits):
            debit, credit = debits[i], credits[j]
            amount = min(remaining[id(debit)], remaining[id(credit)])
            fx = {}
            for group in (debit, credit):
                if amount == remaining[id(group)]:
                    fx[id(group)] = remaining_fx[id(group)]
                else:
                    fx[id(group)] = _share(abs(group.fx), amount, abs(group.eur))
                remaining[id(group)] -= amount
                remaining_fx[id(group)] -= fx[id(group)]
            if amount:
                pairs.append((debit, credit, amount, fx))
            if not remaining[id(debit)]:
                i += 1
            if not remaining[id(credit)]:
                j += 1
        return pairs

    def _problem_message(self, problems, length) -> str:
        parts = []
        if problems.get("tax_key"):
            parts.append(t(
                "Give these taxes a DATEV tax key, or mark them exported without one: {taxes}.",
                taxes=summarize_list(sorted(problems["tax_key"])),
            ))
        if problems.get("account"):
            parts.append(t(
                "These accounts have no number of up to {length} digits for DATEV: {accounts}.",
                length=length, accounts=summarize_list(sorted(problems["account"])),
            ))
        if problems.get("no_contact"):
            parts.append(t(
                "These entries post a receivable or payable without a contact, so there is no "
                "customer or vendor account to post it to: {entries}.",
                entries=summarize_list(sorted(problems["no_contact"])),
            ))
        if problems.get("untraceable"):
            parts.append(t(
                "In these entries it cannot be told which lines a tax was charged on: {entries}.",
                entries=summarize_list(sorted(problems["untraceable"])),
            ))
        if problems.get("two_keys"):
            parts.append(t(
                "These entries charge two taxes on one line, or tax both sides of a posting, "
                "which DATEV cannot take: {entries}.",
                entries=summarize_list(sorted(problems["two_keys"])),
            ))
        if problems.get("automatic"):
            parts.append(t(
                "These entries post a tax to a DATEV automatic account that books a different "
                "one: {entries}. Post them to an account without an automatic function.",
                entries=summarize_list(sorted(problems["automatic"])),
            ))
        if problems.get("document_field"):
            parts.append(t(
                "These document numbers are longer than DATEV's 36 characters: {numbers}.",
                numbers=summarize_list(sorted(problems["document_field"])),
            ))
        if problems.get("amount"):
            parts.append(t(
                "These entries hold an amount too large for DATEV: {entries}.",
                entries=summarize_list(sorted(problems["amount"])),
            ))
        return " ".join(parts)

    # --- master data --------------------------------------------------------------------

    async def _personal_lines(self, settings: dict) -> list:
        rows = await get_model("DatevPersonalAccount").filter(company=self.company_id).prefetch_related(
            "contact", "contact__country",
        ).order_by("number ASC").all()
        lines = []
        for row in rows:
            contact = row.contact
            country, vat_number = _extf.split_vat_id(contact.tax_number)
            is_company = contact.entity_type == "Company"
            values = {
                "Konto": row.number,
                "Name (Adressatentyp Unternehmen)" if is_company else "Name (Adressatentyp keine Angabe)": contact.name,
                "Adressatentyp": _extf.ADDRESSEE_COMPANY if is_company else _extf.ADDRESSEE_NONE,
                "Kurzbezeichnung": contact.name,
                "EU-Land": country,
                "EU-USt-IdNr.": vat_number,
                "Adressart": "STR" if contact.street else "",
                "Straße": contact.street,
                "Postleitzahl": contact.zip,
                "Ort": contact.city,
                "Land": contact.country.iso_alpha_2() if contact.country else "",
                "Telefon": contact.phone,
                "E-Mail": contact.email,
                "Internet": contact.website,
                "Kundennummer": contact.reference,
            }
            lines.append(_extf.personal_line(values))
        return lines

    async def _label_lines(self, settings: dict) -> list:
        company_id = self.company_id
        accounts = await get_model("Account").filter(
            Q(companies__in=[company_id]) | Q(companies__isnull=True)
        ).all()
        labels = {}
        for account in accounts:
            code = (account.display_code or "").strip()
            if code.isdigit() and len(code) <= settings["length"] and int(code):
                labels.setdefault(code.zfill(settings["length"]), account.display_name)
        return [_extf.label_line(number, labels[number]) for number in sorted(labels)]
