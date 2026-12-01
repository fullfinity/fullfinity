# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    """Make gift cards and loyalty points takeable at the registers that already exist."""
    from fullfinity.modules.pos_promotions.migrations import provision_promotion_tenders

    await provision_promotion_tenders()
