# SPDX-License-Identifier: Apache-2.0
"""Data migrations for the purchase module (replayed once per database by `-u all`)."""

import logging

from fullfinity.engine.migration_helpers import (
    promote_config_plaintext_to_html,
    promote_plaintext_to_html,
)

logger = logging.getLogger("fullfinity")


async def promote_terms_conditions_to_html(env):
    """Rewrite plain-text Terms & Conditions as HTML, keeping the line structure the author
    typed.

    Covers both the terms on each order and the company default that seeds them. The field's
    editor is now a rich-text one, but every reader already treated the value as HTML — the
    vendor portal renders it unescaped and so does the printed order — so a value typed as
    plain text reached the vendor with its blank lines gone and its clauses run together.
    Left alone, the first save from the rich editor would drop those newlines permanently.

    Only rows that are still plain text are touched, so a replay changes nothing.
    """
    if env.model_registry.get("PurchaseOrder") is not None:
        rewritten = await promote_plaintext_to_html(env, "PurchaseOrder", "terms_conditions")
        if rewritten:
            logger.info(
                "Rewrote the terms & conditions on %d purchase order(s) as HTML, so the "
                "clause breaks the author typed survive on the portal and in print",
                rewritten,
            )

    # A purchase agreement's `notes` is its Terms — same content, same editor, same promotion.
    if env.model_registry.get("PurchaseAgreement") is not None:
        rewritten = await promote_plaintext_to_html(env, "PurchaseAgreement", "notes")
        if rewritten:
            logger.info("Rewrote the terms on %d purchase agreement(s) as HTML", rewritten)

    settings = await promote_config_plaintext_to_html(env, "purchase_terms_conditions")
    if settings:
        logger.info(
            "Rewrote the default purchase terms & conditions setting for %d company/companies "
            "as HTML",
            settings,
        )
