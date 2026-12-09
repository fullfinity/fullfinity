# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def _materialize_roles():
    """Bind the Employee Advances role to the account this module ships, for every company,
    so the first advance posts without anyone mapping it first. Re-pointable under Setup →
    Key Accounts like every other role; an existing mapping is never overwritten."""
    AccountRole = get_model("AccountRole")
    for company in await get_model("Company").filter().all():
        await AccountRole.materialize_mappings(company.id)


async def post_install():
    await _materialize_roles()


async def post_update():
    await _materialize_roles()
