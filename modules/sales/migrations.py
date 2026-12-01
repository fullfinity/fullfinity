# SPDX-License-Identifier: Apache-2.0
"""Data migrations for the sales module (replayed once per database by `-u all`)."""

import logging

from fullfinity.engine.base import get_model
from fullfinity.engine.migration_helpers import promote_plaintext_to_html, remap_column

logger = logging.getLogger("fullfinity")


async def unscope_default_pricelist(env):
    """Make the shipped `default_pricelist` company-less again.

    `data/data.yaml` declares no company for it on purpose — it is the fallback every
    company uses until it defines its own. But `Pricelist.company` used to carry
    `default=get_user_company`, which is applied whenever the field is unset, so the seed
    was stamped with whichever company installed the module.

    The consequence on a multi-company database: no global pricelist exists, so a second
    company has none at all — and since `SaleOrder.pricelist` is required, that company
    could only create an order because `get_default_pricelist` quietly fell back to
    another company's pricelist, quoting customers at a different legal entity's prices.

    The default is gone, so new installs seed it correctly. This repairs databases that
    already ran the old code: it clears the company on the shipped record only, and only
    when it is still the sole pricelist that record's company has — if the customer has
    since built their own per-company pricelists, theirs are left exactly as they are.
    """
    Pricelist = get_model("Pricelist")

    seeded = await Pricelist.filter(identifier="default_pricelist").include_archived().all()
    cleared = 0
    for pricelist in seeded:
        if pricelist.company_id is None:
            continue  # already global — nothing to repair
        await pricelist.update(company=None)
        cleared += 1

    if cleared:
        logger.info(
            "Cleared the company on %s shipped default pricelist(s) so every company "
            "can resolve one",
            cleared,
        )


async def promote_terms_conditions_to_html(env):
    """Rewrite plain-text Terms & Conditions as HTML, keeping the line structure the author
    typed.

    The field's editor is now a rich-text one, but every reader of it already treated the
    value as HTML: the customer portal renders it unescaped and the printed quote/order does
    the same. A value typed as plain text therefore arrived at the customer with its blank
    lines gone and its clauses run into one paragraph — visible on the portal today, and
    about to become permanent because the first save from the rich editor drops the newlines
    for good.

    Only rows that are still plain text are touched; anything already carrying markup is left
    exactly as it is, so a replay changes nothing.
    """
    for model in ("SaleOrder", "SaleQuoteTemplate"):
        if env.model_registry.get(model) is None:
            continue
        rewritten = await promote_plaintext_to_html(env, model, "terms_conditions")
        if rewritten:
            logger.info(
                "Rewrote the terms & conditions on %d %s record(s) as HTML, so the clause "
                "breaks the author typed survive on the portal and in print",
                rewritten,
                model,
            )


async def name_the_inherited_invoice_policy(env):
    """Write "Follow the Sales Order" on every product whose invoicing policy is still blank.

    The product's policy used to be a nullable Selection whose empty value meant "take the
    order's policy". That state was invisible — the form draws the field as a radio group,
    which shows nothing for an empty value and, once a user has clicked either option, has
    no way back to it — so a catalogue of products that deliberately inherit looked like a
    catalogue nobody had configured. The empty state is now a named choice and the field's
    default. New products get it on their own; this gives it to the rows created before it
    existed, so "inherits the order" reads the same on every product.

    Only blank rows are touched, so a replay changes nothing.
    """
    await remap_column(
        env, "Product", "invoice_policy",
        using="'Follow the Sales Order'", where="invoice_policy IS NULL",
    )
