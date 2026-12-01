# SPDX-License-Identifier: Apache-2.0
"""Inventory-accounting data migrations — hooks referenced by `data` ledger entries."""
import logging

from fullfinity.engine.base import get_model

logger = logging.getLogger(__name__)


async def rename_grni_config_key(env):
    """Rename the company-scoped config key ``default_stock_input_account`` to
    ``default_grni_account`` on existing databases.

    The Configuration override for the GR/IR interim account was stored in CompanyConfig
    under the field name ``default_stock_input_account``; the field is now
    ``default_grni_account``. Without carrying the key, a company that had set the
    override would silently lose it after upgrade (the setting reads blank and falls back
    to live role resolution) — no crash, but a deliberate choice dropped.

    Idempotent: a fresh install has no old-keyed row, and a re-run finds none. A row is
    skipped (not clobbered) if the company already holds a ``default_grni_account`` row,
    so it can never violate the effective one-row-per-(key, company) invariant.
    """
    CompanyConfig = get_model("CompanyConfig")

    old_rows = await CompanyConfig.filter(key="default_stock_input_account").include_archived().all()
    if not old_rows:
        return

    existing = await CompanyConfig.filter(key="default_grni_account").include_archived().all()
    taken = {row.company_id for row in existing}

    carried = 0
    for row in old_rows:
        if row.company_id in taken:
            continue  # a grni-keyed row already exists for this company — leave both, prefer new
        await row.update(key="default_grni_account")
        carried += 1

    if carried:
        logger.info("Renamed %s CompanyConfig row(s): default_stock_input_account -> default_grni_account", carried)
