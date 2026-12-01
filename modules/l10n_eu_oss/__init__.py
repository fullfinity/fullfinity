# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import elevate, get_model


async def post_update():
    """Give every registered company the taxes for rates shipped since it registered.

    A change in a member state's rate ships as a new dated `EuVatRate` row; a company
    charges it only once it has a tax for it. Runs after the data is loaded (the new rows
    exist only from then on). Idempotent: registering again creates only what is missing.
    """
    CompanyConfig = get_model("CompanyConfig")
    TaxRule = get_model("TaxRule")
    with elevate():
        for company in await get_model("Company").filter().all():
            if await CompanyConfig.get_value("eu_oss_registered", company.id):
                await TaxRule.register_oss_company(company.id)
