# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Demo seeding for Accounting Consolidation.

A meaningful consolidation demo needs something no static YAML can express: a
second legal entity keeping its books in a *different* currency, a posted
intercompany balance between the two, and exchange rates that move over the period
(so a translation adjustment actually arises). So the demo is built in code, gated
on demo mode and idempotent, and doubles as an end-to-end exercise of the engine:
two entities → translate → eliminate intercompany → carve out NCI → compute the CTA.
"""
from datetime import date

from fullfinity.engine.base import company_today, elevate, get_model
from fullfinity.engine.middleware import get_param, set_param

_FLAG = "accounting_consolidation_demo_seeded"


async def _acct(role, company_id):
    return await get_model("Account").resolve_role(role, company_id=company_id, required=False)


async def _acct_of_type(atype, company_id):
    Account = get_model("Account")
    from fullfinity.engine.Q import Q
    return await Account.filter(
        Q(type=atype) & (Q(companies__id=company_id) | Q(companies__isnull=True))
    ).order_by("code ASC").first()


async def _post_entry(journal, when, number, reference, narration, lines):
    """Create a POSTED journal entry with balanced lines. lines: list of
    (account, debit, credit, label, contact_or_None). Amounts are in the journal
    company's base currency."""
    JournalEntry = get_model("JournalEntry")
    JournalEntryLine = get_model("JournalEntryLine")
    existing = await JournalEntry.filter(number=number).first()
    if existing:
        return existing
    # Built as a draft and then posted, like any entry: a posted entry takes no new lines.
    entry = (await JournalEntry.create(
        number=number, date=when, journal=journal.id, state="Draft",
        reference=reference, narration=narration,
    ))[0]
    for (account, debit, credit, label, contact) in lines:
        await JournalEntryLine.create(
            entry=entry.id, account=account.id, label=label,
            debit=debit, credit=credit, contact=(contact.id if contact else None),
        )
    await entry.post()
    return entry


async def seed_demo(env):
    if await get_param("demo") != "true":
        return
    if await get_param(_FLAG) == "true":
        return

    Company = get_model("Company")
    Currency = get_model("Currency")
    Journal = get_model("Journal")
    Contact = get_model("Contact")
    CurrencyRate = get_model("CurrencyRate")
    ConsolidationGroup = get_model("ConsolidationGroup")
    ConsolidationEntity = get_model("ConsolidationEntity")
    ConsolidationRun = get_model("ConsolidationRun")

    parent = await Company.filter().order_by("id ASC").first()
    if not parent:
        return

    # The demo base company may ship without a base currency; consolidation needs one,
    # so assign the active default (USD, else the first active currency).
    if not parent.currency_id:
        base = await Currency.filter(name="USD").first() or await Currency.filter(active=True).first()
        if not base:
            return
        with elevate():
            await parent.update(currency=base.id)
        await parent.fetch_related("currency")
    parent_ccy_id = parent.currency_id
    parent_ccy = await Currency.filter(id=parent_ccy_id).first()

    # Subsidiary reports in a different currency so translation is exercised.
    # Currencies ship archived (inactive) until adopted, so look past the active filter;
    # assigning it as the subsidiary's base currency activates it.
    sub_code = "GBP" if (parent_ccy and parent_ccy.name == "EUR") else "EUR"
    sub_ccy = await Currency.filter(name=sub_code).include_archived().first()
    if not sub_ccy:
        return

    # Resolve the accounts we post to (shared chart — same identities span both
    # companies, which is exactly what makes them consolidate cleanly).
    bank = await _acct_of_type("Bank and Cash", parent.id)
    equity = await _acct_of_type("Equity", parent.id)
    revenue = await _acct("default_income", parent.id) or await _acct_of_type("Income", parent.id)
    expense = await _acct("default_expense", parent.id) or await _acct_of_type("Expense", parent.id)
    receivable = await _acct("accounts_receivable", parent.id) or await _acct_of_type("Receivable", parent.id)
    payable = await _acct("accounts_payable", parent.id) or await _acct_of_type("Payable", parent.id)
    if not all([bank, equity, revenue, expense, receivable, payable]):
        return

    year = (await company_today(parent.id)).year
    d_open = date(year, 1, 1)
    d_mid = date(year, 4, 15)
    d_close = date(year, 6, 30)

    Sequence = get_model("Sequence")

    with elevate():
        # --- Subsidiary company + its journal --------------------------------
        sub, _ = await Company.get_or_create(
            name="Meridian Europe GmbH",
            defaults={"currency": sub_ccy.id, "country": parent.country_id},
        )
        demo_seq, _ = await Sequence.get_or_create(
            name="Consolidation Demo Entries",
            defaults={"prefix": "CONSDEMO-", "size": 4},
        )
        parent_journal, _ = await Journal.get_or_create(
            name="Consolidation Demo (HQ)", company=parent.id,
            defaults={"type": "Miscellaneous", "default_account": bank.id,
                      "numbering_sequence": demo_seq.id},
        )
        sub_journal, _ = await Journal.get_or_create(
            name="Consolidation Demo (EU)", company=sub.id,
            defaults={"type": "Miscellaneous", "default_account": bank.id,
                      "numbering_sequence": demo_seq.id},
        )

        # --- Exchange rates on the parent (reference) — they MOVE over the period,
        #     which is what produces a translation adjustment. Rate = 1 sub-ccy unit
        #     in parent-ccy units.
        for (when, rate) in ((d_open, 1.05), (d_mid, 1.10), (d_close, 1.15)):
            exists = await CurrencyRate.filter(
                currency__id=sub_ccy.id, company__id=parent.id, date=when
            ).first()
            if not exists:
                await CurrencyRate.create(
                    currency=sub_ccy.id, company=parent.id, date=when, rate=rate,
                )

        # --- Intercompany contacts -----------------------------------
        # Deliberately company-less. Each of these represents one entity in EVERY other
        # member's books, so a contact pinned to a single company could not do the job in a
        # group of three or more — and would put the entity row and its contact in
        # different companies.
        sub_contact, _ = await Contact.get_or_create(
            name="Meridian Europe GmbH (Intercompany)",
            defaults={"is_customer": True, "is_vendor": True, "company": None},
        )
        parent_contact, _ = await Contact.get_or_create(
            name=f"{parent.name} (Intercompany)",
            defaults={"is_customer": True, "is_vendor": True, "company": None},
        )

        # Each contact stands for its company in the other member's books.
        Company = get_model("Company")
        if not parent.intercompany_contact_id:
            await Company.update([parent], intercompany_contact=parent_contact.id)
        if not sub.intercompany_contact_id:
            await Company.update([sub], intercompany_contact=sub_contact.id)

        # --- Parent ledger (parent currency) ---------------------------------
        await _post_entry(parent_journal, d_open, "CONSDEMO-HQ-1", "OPEN",
                          "Opening capital", [
                              (bank, 500000, 0, "Bank — opening", None),
                              (equity, 0, 500000, "Share capital", None),
                          ])
        await _post_entry(parent_journal, d_mid, "CONSDEMO-HQ-2", "SALES",
                          "External sales", [
                              (bank, 260000, 0, "Cash sales", None),
                              (revenue, 0, 260000, "Revenue", None),
                          ])
        await _post_entry(parent_journal, d_mid, "CONSDEMO-HQ-3", "OPEX",
                          "Operating costs", [
                              (expense, 140000, 0, "Operating expense", None),
                              (bank, 0, 140000, "Paid", None),
                          ])
        # Intercompany loan advanced to the subsidiary (tagged to the sub contact).
        await _post_entry(parent_journal, d_open, "CONSDEMO-HQ-4", "IC-LOAN",
                          "Intercompany loan to subsidiary", [
                              (receivable, 100000, 0, "IC loan receivable", sub_contact),
                              (bank, 0, 100000, "Funds advanced", None),
                          ])

        # --- Subsidiary ledger (subsidiary currency) -------------------------
        await _post_entry(sub_journal, d_open, "CONSDEMO-EU-1", "OPEN",
                          "Opening capital", [
                              (bank, 180000, 0, "Bank — opening", None),
                              (equity, 0, 180000, "Share capital", None),
                          ])
        await _post_entry(sub_journal, d_mid, "CONSDEMO-EU-2", "SALES",
                          "External sales", [
                              (bank, 90000, 0, "Cash sales", None),
                              (revenue, 0, 90000, "Revenue", None),
                          ])
        await _post_entry(sub_journal, d_mid, "CONSDEMO-EU-3", "OPEX",
                          "Operating costs", [
                              (expense, 55000, 0, "Operating expense", None),
                              (bank, 0, 55000, "Paid", None),
                          ])
        # The other leg of the intercompany loan, received at the opening spot rate
        # (100,000 / 1.05 ≈ 95,238 in sub currency) — the rate drift to the closing
        # rate is what surfaces as a small intercompany elimination difference.
        await _post_entry(sub_journal, d_open, "CONSDEMO-EU-4", "IC-LOAN",
                          "Intercompany loan from parent", [
                              (bank, 95238, 0, "Funds received", None),
                              (payable, 0, 95238, "IC loan payable", parent_contact),
                          ])

        # --- Consolidation group, entities and a computed run ----------------
        group, created = await ConsolidationGroup.get_or_create(
            name="Meridian Group",
            defaults={"currency": parent_ccy_id, "reference_company": parent.id,
                      "description": "Demo group: a domestic parent and an 80%-owned "
                                     "foreign subsidiary reporting in another currency."},
        )
        if created:
            await ConsolidationEntity.create([
                {"group": group.id, "company": parent.id, "ownership_percent": 100.0,
                 "method": "Full", "sequence": 10},
                {"group": group.id, "company": sub.id, "ownership_percent": 80.0,
                 "method": "Full", "sequence": 20},
            ])

        run = await ConsolidationRun.filter(name="Group Consolidation — H1", group__id=group.id).first()
        if not run:
            created = await ConsolidationRun.create(
                name="Group Consolidation — H1", group=group.id,
                date_from=d_open, date_to=d_close,
            )
            run = created[0] if hasattr(created, "__len__") else created
        if run and run.state == "Draft":
            from .models._engine import compute_run
            await compute_run(run)

    await set_param(_FLAG, "true")
