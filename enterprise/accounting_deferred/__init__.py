# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


async def post_install():
    """On a demo database, take the withdrawn maintenance bill through its life: post it,
    defer it over twelve months, then cancel it — which cancels the deferral with it, the
    only way a deferred entry is ever cancelled."""
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    FinancialDocument = get_model("FinancialDocument")
    bill = await FinancialDocument.filter(identifier="demo_bill_deferred_withdrawn").first()
    if not bill or bill.state != "Draft":
        return
    await bill.post()
    bill = await FinancialDocument.filter(id=bill.id).first()
    await bill.defer_over(bill.date, 12)
    await bill.cancel()
