# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    """Adopt the matching payroll localization for EVERY company, by country.

    This used to set up only one company (`env.default_company_id`, else the lowest id),
    so installing payroll into a DB that already had several left all the others with no
    `payroll_localization` at all. The per-company adoption (including the country-set-
    later path) lives on Company — see `Company.adopt_country_payroll_localization`.
    """
    Company = get_model("Company")

    for company in await Company.filter().order_by("id ASC").all():
        # Install path: matching the country MAY install the pack, since installing
        # modules is already what is happening right now.
        await Company.adopt_country_payroll_localization(company, allow_install=True)
