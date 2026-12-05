# SPDX-License-Identifier: Apache-2.0
"""Invoicing data migrations — hooks referenced by `data` ledger entries (schema_changes.yaml)."""
import logging

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.utils import money_is_zero
from fullfinity.engine.migration_helpers import (
    promote_config_plaintext_to_html,
    promote_plaintext_to_html,
)

logger = logging.getLogger(__name__)


async def backfill_account_company_overlays(env):
    """Scope existing accounts to the companies that already adopted a fiscal
    localization, and record each company's national code/name overlay.

    Before the shared-chart fix, `Account.companies` was never populated and there was
    no per-company code/name overlay — a single-company (or a group sharing one chart)
    worked, but multi-company isolation and per-country numbering did not. This
    backfills existing databases so they match what a fresh adoption now produces: for
    every company that has a fiscal localization configured (its own value, else the
    global default), re-adopt that localization's chart via the same path the settings
    screen uses.

    Idempotent — `Account.apply_localization_chart` upserts the overlay, so a second run
    (or a DB that has no localization set) is a no-op. Existing installs that never set a
    localization keep their accounts global (visible to all), exactly as before.
    """
    Company = get_model("Company")
    CompanyConfig = get_model("CompanyConfig")
    Module = get_model("Module")
    Account = get_model("Account")

    companies = await Company.filter().all()
    if not companies:
        return

    scoped = 0
    for company in companies:
        module_id = await CompanyConfig.get_value("fiscal_localization", company.id)
        if not module_id:
            continue
        module = await Module.filter(id=int(module_id)).first()
        if not module:
            continue
        await Account.apply_localization_chart(module, company.id)
        scoped += 1

    if scoped:
        logger.info("Backfilled account company overlays for %s company(ies)", scoped)


async def backfill_tax_company_adoptions(env):
    """Adopt each company's fiscal-localization taxes into the new `Tax.companies`
    overlay, so existing databases match what a fresh adoption now produces.

    Before taxes became company-scoped, every l10n pack's taxes were global (company-
    less) and every company saw all of them — an Indian company's tax pickers listed a
    US company's taxes and vice-versa. For every company that has a fiscal localization
    configured (its own value, else the legacy global default), this adopts that
    localization's taxes via the same path the settings screen uses.

    Idempotent — `Tax.apply_localization_taxes` upserts one `FkTaxCompany` row per tax,
    so a second run (or a company with no localization) is a no-op. Taxes never adopted
    by any company stay global (visible to all), exactly as before — so a single-country
    install is unaffected and custom/demo taxes remain shared. Mirrors
    `backfill_account_company_overlays` (id 2).
    """
    Company = get_model("Company")
    CompanyConfig = get_model("CompanyConfig")
    Module = get_model("Module")
    Tax = get_model("Tax")

    companies = await Company.filter().all()
    if not companies:
        return

    scoped = 0
    for company in companies:
        module_id = await CompanyConfig.get_value("fiscal_localization", company.id)
        if not module_id:
            continue
        module = await Module.filter(id=int(module_id)).first()
        if not module:
            continue
        await Tax.apply_localization_taxes(module, company.id)
        scoped += 1

    if scoped:
        logger.info("Backfilled tax company adoptions for %s company(ies)", scoped)


async def adopt_base_chart_for_all_companies(env):
    """Give every existing company its own link to the shipped base chart.

    Until now the base chart was held UNSCOPED (no `companies` link) and every company
    read it through the record rules' `companies__isnull=True` branch. That collapses the
    moment one company adopts a fiscal localization: because every l10n pack reuses the
    same account records (deduped by `identifier`), adoption scoped those shared rows to
    the adopting company, and the companies that had not adopted lost not "another
    country's chart" but THE BASE CHART — empty account/tax pickers for
    invoicing_user/invoicing_admin, and `Account.resolve_role`'s type fallback finding
    nothing (so any role without an existing mapping raised "Open Setup → Key Accounts").

    Adopting the base chart per company makes `companies` non-empty for every chart
    account, so no company's chart can be claimed by another company's adoption, and
    `isnull=True` goes back to meaning a genuinely global account.

    Idempotent — `adopt_base_chart` skips an account already linked to the company, so a
    company that had already adopted a localization keeps its national code/name overlay
    untouched, and a re-run is a no-op.
    """
    Company = get_model("Company")
    Account = get_model("Account")

    companies = await Company.filter().all()
    if not companies:
        return

    for company in companies:
        await Account.adopt_base_chart(company.id)

    logger.info("Adopted the base chart for %s company(ies)", len(companies))


async def rename_stock_input_role_to_grni(env):
    """Rename the ``stock_input`` Account + AccountRole identifiers to ``grni``.

    The GR/IR interim account and its resolve-role were shipped under the identifier
    ``stock_input``, which named the account after one inbound flow rather than after what
    it holds (goods received, not yet invoiced). Both are now ``grni``. On an existing DB the seed
    row still carries the old identifier, and re-importing the (renamed) seed would
    ``apply_once``-create a *second*, empty ``grni`` record — orphaning every live
    AccountRoleMapping and account balance under the old ``stock_input`` row. This
    replay runs BEFORE the seed re-import (ledger replay precedes ``import_views`` in
    ``update_modules``), so renaming in place makes the re-import see ``grni`` already
    present and skip it. ``identifier`` is unique, so there is exactly one row each.

    Idempotent: a fresh install (seed already wrote ``grni``) and a re-run both find no
    ``stock_input`` row and no-op. Display names are only rewritten where they still
    equal the shipped default, so a customer-renamed account/role is left untouched.
    """
    Account = get_model("Account")
    AccountRole = get_model("AccountRole")

    renames = [
        (AccountRole, "Stock Input", "Goods Received Not Invoiced (GRNI)"),
        (Account, "Stock Input (GRNI)", "Goods Received Not Invoiced (GRNI)"),
    ]
    for model, old_name, new_name in renames:
        old = await model.filter(identifier="stock_input").include_archived().first()
        if not old:
            continue
        # Defensive: never collide with an already-present grni row (unique identifier).
        if await model.filter(identifier="grni").include_archived().first():
            continue
        vals = {"identifier": "grni"}
        if old.name == old_name:
            vals["name"] = new_name
        if model is AccountRole and old.default_account_identifier == "stock_input":
            vals["default_account_identifier"] = "grni"
        await old.update(**vals)
        logger.info("Renamed %s identifier stock_input -> grni", model.__name__)


# The account settings that were removed in favour of Setup → Key Accounts, mapped to the
# role each one named. Every entry was a company_scoped `ManyToOne("Account")` on some
# module's Configuration tab that resolved exactly this role when left blank — the same
# account asked for in two places. Keys are matched as plain strings, so an entry whose
# module is not installed simply finds no rows.
_REMOVED_ACCOUNT_SETTINGS = {
    "default_income_account": "default_income",
    "default_expense_account": "default_expense",
    "default_downpayment_account": "customer_down_payments",
    "exchange_gain_account": "currency_exchange_gain",
    "exchange_loss_account": "currency_exchange_loss",
    "employee_payable_account": "employee_payable",
    "default_stock_valuation_account": "stock_valuation",
    "default_grni_account": "grni",
    # The pre-rename spelling of the GRNI key (inventory_accounting carries
    # default_stock_input_account -> default_grni_account in its own ledger). Listed so a
    # customer's choice is carried whichever order the two replays run in.
    "default_stock_input_account": "grni",
    "default_stock_adjustment_account": "stock_adjustment",
    "default_deferred_cogs_account": "deferred_cogs",
    "salary_expense_account": "salary_expense",
    "net_pay_payable_account": "net_pay_payable",
    "deduction_payable_account": "deduction_payable",
    "contribution_payable_account": "contribution_payable",
    "bank_fees_account": "bank_charges",
}


async def carry_account_settings_into_key_accounts(env):
    """Move every stored account-setting override into the company's Key Accounts mapping.

    Those settings are gone: each named one account role at the role's own granularity, so
    it could only ever hold what Key Accounts already said. But a company that had actually
    SET one holds a `CompanyConfig` row, and with the field removed nothing reads that row
    ever again — the customer's deliberate choice would silently revert to whatever the
    role resolves to. So the stored value is written onto the role mapping (where it now
    lives) and the dead row is deleted.

    An explicit override WINS over an existing mapping: materialization pre-binds every
    role to a best guess, so the mapping is usually a guess while the setting is the answer
    a human typed. A global (company-less) row applies to every company that has no row of
    its own, mirroring how `get_value` resolved it.

    Idempotent: the rows are deleted as they are carried, so a re-run — and a fresh install,
    which has none — finds nothing to do.
    """
    CompanyConfig = get_model("CompanyConfig")
    Mapping = get_model("AccountRoleMapping")
    Company = get_model("Company")
    Account = get_model("Account")

    rows = await CompanyConfig.filter(
        key__in=list(_REMOVED_ACCOUNT_SETTINGS)
    ).include_archived().all()
    if not rows:
        return

    companies = await Company.filter().all()
    carried = 0

    for row in rows:
        account_id = CompanyConfig._deserialize(row.value)
        role_slug = _REMOVED_ACCOUNT_SETTINGS[row.key]
        # A row whose account has since been deleted carries nothing; drop it either way.
        if account_id and await Account.filter(id=int(account_id)).exists():
            # A company-less row was the fallback for every company, so it lands on each
            # company that has no row of its own for this key.
            targets = [row.company_id] if row.company_id else [c.id for c in companies]
            for company_id in targets:
                if not row.company_id and await CompanyConfig.filter(
                    key=row.key, company__id__eq=company_id
                ).exists():
                    continue  # that company's own row carries its own answer
                if await Mapping.set_account(role_slug, int(account_id), company_id):
                    carried += 1
        with elevate():
            await row.delete()

    if carried:
        logger.info(
            "Carried %s account setting override(s) into Key Accounts mappings", carried
        )


# Columns carried after the RecurringInvoice → RecurringEntry model rename
# (schema_changes ids 5-7). A model rename renames the TABLE but leaves the old
# scalar / FK column names in place; the additive step then adds the generic columns
# empty. Each tuple copies (table, old_column, new_column).
_RECURRING_ENTRY_COLUMN_CARRIES = [
    ("recurringentry", "next_invoice_date", "next_date"),
    ("recurringentry", "invoices_count", "entries_count"),
    ("recurringentry", "last_invoice_date", "last_date"),
    ("recurringentryline", "recurring_invoice_id", "recurring_entry_id"),
    ("fkrecurringentrylinetax", "recurring_invoice_line_id", "recurring_entry_line_id"),
]


async def carry_recurring_entry_columns(env):
    """Carry pre-rename recurring-invoice column values into the generic
    recurring-entry columns after the RecurringInvoice → RecurringEntry rename.

    The model rename renames the tables but keeps the old column names; the additive
    step adds the new columns empty. Without this, a live upgrade would detach every
    schedule's lines (the new required ``recurring_entry_id`` FK would be NULL) and lose
    each schedule's next/last date + run counter. Each copy is guarded by
    information_schema, so it is a no-op on a fresh install (old columns absent) and on a
    re-run (only fills rows whose new column is still NULL).
    """
    for table, old_col, new_col in _RECURRING_ENTRY_COLUMN_CARRIES:
        await env.conn.execute(
            f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM information_schema.columns
                           WHERE table_name = '{table}' AND column_name = '{old_col}')
                   AND EXISTS (SELECT 1 FROM information_schema.columns
                               WHERE table_name = '{table}' AND column_name = '{new_col}') THEN
                    UPDATE {table} SET {new_col} = {old_col}
                        WHERE {old_col} IS NOT NULL AND {new_col} IS NULL;
                END IF;
            END $$;
            """
        )


async def recompute_foreign_currency_totals(env):
    """Re-derive `total_due` / `amount_paid` / `payment_status` on foreign-currency documents.

    `total_due` is stored, and it used to be summed straight off the journal-entry residuals
    — which are in COMPANY currency — while the field itself is the document's own. On any
    document whose currency is not the company's, the stored number was therefore the
    company-currency value wearing the document's symbol, and because `payment_status`
    compares it against `total_amount` (which IS in document currency), a freshly posted
    invoice in a weaker currency badged itself Partially Paid with nothing paid at all.

    The compute is fixed, but a stored field does not re-derive itself: existing rows keep
    the old number until something recomputes them. Only documents with a rate other than
    1.0 were ever affected, so only those are touched.

    Idempotent — it recomputes from the ledger, so a second run lands on the same values.
    """
    FinancialDocument = get_model("FinancialDocument")

    with elevate():
        documents = await FinancialDocument.filter(
            exchange_rate__isnull=False,
            exchange_rate__neq=1.0,
        ).all()
        if not documents:
            return

        for document in documents:
            await document.compute_totals()
            await document.compute_payment_status()
            await document.save()

    logger.info(
        "Recomputed totals on %s foreign-currency document(s) after the total_due "
        "currency fix.",
        len(documents),
    )


async def clear_placeholder_document_numbers(env):
    """An unposted document has NO number — clear the placeholder that stood in for one.

    `number` used to default to the literal "Draft" (and "New" for a payment), so every
    unposted document in a company held the same value. That is what made a unique
    constraint impossible on exactly the documents where the law is strictest: invoice
    numbers had no uniqueness at all, and the same company could issue one twice.

    NULL says what is true — this document has not been numbered yet — and Postgres treats
    every NULL as distinct, so any number of drafts coexist while two posted documents
    cannot share a number. Posting fills it, from the journal's own sequence.

    Only placeholders are cleared. A real number is never touched.
    """
    conn = env.conn
    for table, placeholder in (
        ("financialdocument", "Draft"),
        ("journalentry", "Draft"),
        ("payment", "New"),
    ):
        await conn.execute(
            f"UPDATE {table} SET number = NULL WHERE number = $1", placeholder
        )


async def promote_terms_conditions_to_html(env):
    """Rewrite plain-text Terms & Conditions as HTML, keeping the line structure the author
    typed.

    Covers both the terms on each document and the company default that seeds them. The
    field's editor is now a rich-text one, but every reader already treated the value as
    HTML — the customer portal renders it unescaped and so does the printed invoice — so a
    value typed as plain text reached the customer with its blank lines gone and its clauses
    run together. Left alone, the first save from the rich editor would drop those newlines
    permanently.

    Only rows that are still plain text are touched, so a replay changes nothing.
    """
    if env.model_registry.get("FinancialDocument") is not None:
        rewritten = await promote_plaintext_to_html(env, "FinancialDocument", "terms_conditions")
        if rewritten:
            logger.info(
                "Rewrote the terms & conditions on %d financial document(s) as HTML, so the "
                "clause breaks the author typed survive on the portal and in print",
                rewritten,
            )

    settings = await promote_config_plaintext_to_html(env, "default_terms_conditions")
    if settings:
        logger.info(
            "Rewrote the default terms & conditions setting for %d company/companies as HTML",
            settings,
        )


async def store_rule_mapped_line_taxes(env):
    """Store on each document line the taxes its document's tax rule actually applied.

    A line used to store the product's taxes and have its document's rule applied to them
    on every total, every posting and the tax breakdown — so a reverse-charge invoice
    printed "VAT 20%" on lines that charged none, and lines whose taxes the form had
    ALREADY mapped were mapped a second time. Lines now store the applied taxes
    (`TaxRule.line_taxes`) and nothing maps them again.

    For a document with a rule, this writes the rule applied to the stored taxes — exactly
    the set its totals and its posted entry were computed from, so no figure moves. The
    join rows are rewritten directly: a posted document's amounts do not change, and its
    lines must not be pushed through an edit. Idempotent for every rule whose mapping
    settles in one step (the usual swap or drop); a chained rule was already charging the
    chain, which is what gets stored.
    """
    FinancialDocument = get_model("FinancialDocument")
    LineTax = get_model("FkDocumentLineTax")
    TaxRule = get_model("TaxRule")
    rewritten = 0
    Tax = get_model("Tax")
    with elevate():
        documents = (
            await FinancialDocument.filter(tax_rule__isnull=False)
            .prefetch_related("tax_rule", "lines")
            .all()
        )
        for document in documents:
            line_ids = [line.id for line in document.lines or []]
            if not line_ids:
                continue
            # The join rows ARE what is stored; read them, not a relation cached on the line.
            stored_by_line = {}
            for row in await LineTax.filter(financial_document_line__in=line_ids).all():
                stored_by_line.setdefault(row.financial_document_line_id, []).append(row.tax_id)
            for line_id, tax_ids in stored_by_line.items():
                stored = await Tax.filter(id__in=tax_ids).all()
                applied = await TaxRule.applied_taxes(stored, document.tax_rule)
                if sorted(t.id for t in applied) == sorted(tax_ids):
                    continue
                await LineTax.filter(financial_document_line=line_id).delete()
                if applied:
                    await LineTax.create(
                        [{"financial_document_line": line_id, "tax": tax.id} for tax in applied]
                    )
                rewritten += 1
    if rewritten:
        logger.info(
            "Stored the rule-applied taxes on %s document line(s), so each shows and posts "
            "the tax it charges.",
            rewritten,
        )


async def stamp_currency_on_company_currency_lines(env):
    """Give every journal line a document currency — its entry's.

    A line that moved no foreign money used to be written with no currency at all, so its
    "amount in document currency" had nothing to be in. New lines now default to their
    entry's currency (`JournalEntryLine._default_currency`); this gives the existing ones the
    same answer, so there is one convention rather than two. Nothing that reads a line's
    currency changes its result: revaluation skips company-currency lines exactly as it
    skipped blank ones.

    The entry's currency first, else its company's. Raw SQL with literal table names: this
    must keep meaning the same thing after the models move on. Idempotent — it touches only
    lines still without one.
    """
    from_entry = await env.conn.execute(
        "UPDATE journalentryline AS l SET currency_id = e.currency_id "
        "FROM journalentry AS e "
        "WHERE l.currency_id IS NULL AND l.entry_id = e.id AND e.currency_id IS NOT NULL"
    )
    from_company = await env.conn.execute(
        "UPDATE journalentryline AS l SET currency_id = e.company_currency_id "
        "FROM journalentry AS e "
        "WHERE l.currency_id IS NULL AND l.entry_id = e.id AND e.company_currency_id IS NOT NULL"
    )
    logger.info("Stamped a currency on journal lines: %s / %s", from_entry, from_company)


async def sign_refund_tax_bases(env):
    """A credit or debit note's tax base is negative — it takes that base back off the
    period's taxable sales or purchases.

    It used to be written positive, the same as the invoice it reversed, so the tax return
    ADDED every refunded sale to the period's sales. New postings write it negative; this
    turns the existing ones round. Only tax lines of posted refunds still positive are
    touched, so it is idempotent. Raw SQL with literal table names: this must keep meaning
    the same thing after the models move on.
    """
    result = await env.conn.execute(
        "UPDATE journalentryline AS l SET tax_base = -l.tax_base "
        "FROM financialdocument AS d "
        "WHERE d.entry_id = l.entry_id AND d.type IN ('Credit Note', 'Debit Note') "
        "AND l.tax_id IS NOT NULL AND l.tax_base > 0"
    )
    logger.info("Signed refund tax bases: %s", result)


async def fold_company_currency_statements(env):
    """Carry the two old switches — "Tax in Company Currency" and "All Amounts in Company
    Currency" — into the one scale that replaces them, `company_currency_amounts`.

    Every Amount where every amount was stated, Tax where only the tax was, else Not Stated.
    Runs before the old columns are dropped; raw SQL with literal names, because the model no
    longer has those fields. A database that never had them (or ran this already and lost
    them) has nothing to carry.
    """
    present = await env.conn.fetchval(
        "SELECT count(*) FROM information_schema.columns WHERE table_name = 'invoiceregime' "
        "AND column_name IN ('tax_in_company_currency', 'all_amounts_in_company_currency')"
    )
    if present != 2:
        return
    result = await env.conn.execute(
        "UPDATE invoiceregime SET company_currency_amounts = CASE "
        "WHEN all_amounts_in_company_currency THEN 'Every Amount' "
        "WHEN tax_in_company_currency THEN 'Tax' "
        "ELSE 'Not Stated' END"
    )
    logger.info("Folded company-currency statements: %s", result)


async def _shipped_regimes():
    """(regime, shipped entry) for every installed localization's invoicing regime, read from
    the pack's `data/invoice_regime.yaml` — the file a fresh install loads, so an upgrade and
    a fresh install can never disagree. Regimes are seeded once, which is why this is needed."""
    import os
    import yaml

    Regime = get_model("InvoiceRegime")
    modules = await get_model("Module").filter(identifier__startswith="l10n_", state="Installed").all()
    pairs = []
    for module in modules:
        path = os.path.join(module.path or "", "data", "invoice_regime.yaml")
        if not os.path.exists(path):
            continue
        with open(path) as fh:
            entries = yaml.safe_load(fh) or []
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("data_type") != "InvoiceRegime":
                continue
            regime = await Regime.filter(identifier=entry.get("identifier")).first()
            if regime is not None:
                pairs.append((regime, entry))
    return pairs


async def ship_invoice_rules(env):
    """Bring each installed localization's invoicing regime up to what its pack now ships:
    the totals Singapore wants restated in dollars, and the credit-note rules (cite the
    invoice: Bahrain, the UK, Singapore; state the reason: Australia).

    Only ever adds a statement, and only where the regime still says what it said before these
    existed: a new rule turns on (nobody could have turned it off), and Tax becomes Totals
    where the pack ships Totals (nobody could have chosen Totals). A regime somebody set to Not
    Stated keeps it.
    """
    with elevate():
        for regime, entry in await _shipped_regimes():
            current = {
                "credit_note_cites_invoice": regime.credit_note_cites_invoice,
                "credit_note_states_reason": regime.credit_note_states_reason,
            }
            vals = {rule: True for rule, on in current.items() if entry.get(rule) and not on}
            if entry.get("company_currency_amounts") == "Totals" and regime.company_currency_amounts == "Tax":
                vals["company_currency_amounts"] = "Totals"
            if vals:
                await regime.update(**vals)


async def ship_copy_marking_and_signatory(env):
    """Give each installed localization's regime the copy marking and signature block its pack
    now ships (India: "Original for Recipient", and the authorised signatory's space). New
    settings nobody could have set, so they are filled only where still blank or off."""
    with elevate():
        for regime, entry in await _shipped_regimes():
            vals = {}
            if entry.get("copy_label") and not (regime.copy_label or "").strip():
                vals["copy_label"] = entry["copy_label"]
            if entry.get("show_signatory") and not regime.show_signatory:
                vals["show_signatory"] = True
            if vals:
                await regime.update(**vals)


async def return_accounts_taken_by_another_adoption(env):
    """Give a company back the chart accounts another company's adoption took from it.

    A chart account seeded by an update was shared until a company adopted a chart listing
    it, and that adoption linked only itself — so the account became the adopter's alone,
    while every other company's Key Accounts (and books) still used it. Their next posting
    to it was refused as another company's account: an unbuild could not book its
    production variance. Adoption now keeps such an account shared
    (`Account._keep_unheld_accounts_shared`); this repairs the databases it already
    happened to.

    A company gets back exactly the accounts it USES — mapped in its Key Accounts or
    posted to in its journal items — that other companies hold and it does not. Read with
    SQL because those are precisely the accounts its own reads cannot see. Idempotent: a
    second run finds nothing to link.
    """
    rows = await env.conn.fetch(
        "SELECT DISTINCT used.company_id, used.account_id FROM ("
        "  SELECT company_id, account_id FROM accountrolemapping"
        "  WHERE company_id IS NOT NULL AND account_id IS NOT NULL"
        "  UNION"
        "  SELECT company_id, account_id FROM journalentryline"
        "  WHERE company_id IS NOT NULL AND account_id IS NOT NULL"
        ") used "
        "WHERE EXISTS (SELECT 1 FROM fkaccountcompany f WHERE f.account_id = used.account_id) "
        "AND NOT EXISTS (SELECT 1 FROM fkaccountcompany f "
        "                WHERE f.account_id = used.account_id AND f.company_id = used.company_id) "
        "ORDER BY used.company_id, used.account_id"
    )
    if not rows:
        return
    Fk = get_model("FkAccountCompany")
    by_company = {}
    for row in rows:
        by_company.setdefault(row["company_id"], []).append(row["account_id"])
    with elevate():
        for company_id, account_ids in by_company.items():
            with as_company(company_id):
                await Fk.create([{"account": account_id, "company": company_id} for account_id in account_ids])
    logger.info("Returned %s account(s) to the companies that use them", len(rows))


async def settle_open_full_reversals(env):
    """Settle each invoice (or bill) that was reversed in full against its reversal.

    Posting a reversal now sets it against what it reverses
    (`FinancialDocument._settle_against_reversed`); before, both stayed open — the cancelled
    invoice read as owed and its credit note as unused credit. This settles the pairs already
    left that way, and ONLY exact full reversals: a Posted credit (debit) note naming a Posted
    invoice (bill) of its company as its source, for the same contact, in the same currency,
    for the same total, with neither touched by any payment or credit — and the only such note
    for that invoice. Anything else (a partial reversal, a document already part-settled, two
    candidate notes) is a judgement left to a person with the Apply Credit button.

    Settled through the same credit application the button makes. Idempotent: a settled pair
    is no longer wholly open, so a second run finds nothing.
    """
    FinancialDocument = get_model("FinancialDocument")
    Wizard = get_model("ApplyCreditWizard")
    source_type = {"Credit Note": "Customer Invoice", "Debit Note": "Vendor Bill"}

    def wholly_open(doc):
        return doc.total_due > 0 and money_is_zero(doc.total_due - doc.total_amount, doc.currency)

    settled = 0
    with elevate():
        notes = await FinancialDocument.filter(
            Q(type__in=list(source_type)) & Q(state="Posted") & Q(source_document__isnotnull=True)
            & ~Q(source_document="") & ~Q(payment_status="Paid")
        ).prefetch_related("currency").order_by("id ASC").all()
        candidates = {}
        for note in notes:
            if wholly_open(note):
                key = (note.company_id, source_type[note.type], note.source_document)
                candidates.setdefault(key, []).append(note)
        for (company_id, kind, number), group in candidates.items():
            sources = await FinancialDocument.filter(
                company=company_id, type=kind, number=number, state="Posted",
            ).prefetch_related("currency").all()
            if len(sources) != 1:
                continue
            source = sources[0]
            matching = [n for n in group
                        if n.contact_id == source.contact_id and n.currency_id == source.currency_id
                        and money_is_zero(n.total_amount - source.total_amount, source.currency)]
            if len(matching) != 1 or not wholly_open(source):
                continue
            note = matching[0]
            with as_company(company_id):
                wizard = await Wizard.new({
                    "target_document": source.id,
                    "credit_document": note.id,
                    "amount": float(source.total_due),
                    "currency": source.currency_id,
                })
                await wizard.action_confirm()
            settled += 1
    if settled:
        logger.info("Settled %s fully reversed document(s) against their reversals", settled)
