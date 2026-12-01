# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
# DATEV export for German companies.
import os

import yaml

from fullfinity.engine.base import *

_TAX_KEYS = os.path.join(os.path.dirname(__file__), "datev_tax_keys.yaml")


async def _apply_shipped_tax_keys():
    """Give each shipped German tax its DATEV tax key where it has none yet.

    The taxes belong to the German localization; their DATEV key is this module's answer
    and stays the user's to change. So it is written only onto a tax still without one —
    never over a key (or a "without a key" choice) somebody made. Runs on install and on
    every update, so a tax added to the file later reaches databases that already have
    the module.
    """
    with open(_TAX_KEYS) as f:
        entries = yaml.safe_load(f) or []
    Tax = get_model("Tax")
    with elevate():
        for entry in entries:
            if entry.get("no_key"):
                continue  # DATEV's standard table has no answer: left for the adviser's key
            tax = await Tax.filter(identifier=entry["tax"]).include_archived().first()
            if tax is None or tax.datev_tax_key or tax.datev_untaxed:
                continue
            if entry.get("untaxed"):
                await tax.update(datev_untaxed=True)
            else:
                await tax.update(datev_tax_key=str(entry["key"]))


async def post_install():
    await _apply_shipped_tax_keys()


async def post_update():
    await _apply_shipped_tax_keys()
