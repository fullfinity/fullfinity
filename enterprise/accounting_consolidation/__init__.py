# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


async def _materialize_roles():
    """Bind the consolidation account roles (CTA, NCI, IC difference, associate
    investment/profit) to a real account per company, so a fresh run resolves them
    without the analyst hand-mapping first. The mapping is re-pointable in
    Setup -> Key Accounts, exactly like every other role."""
    AccountRole = get_model("AccountRole")
    Company = get_model("Company")
    for company in await Company.filter().all():
        await AccountRole.materialize_mappings(company.id)


async def post_install():
    await _materialize_roles()
    from ._demo import seed_demo
    await seed_demo(env_ctx.get())


async def post_update():
    await _materialize_roles()
    from ._demo import seed_demo
    await seed_demo(env_ctx.get())
