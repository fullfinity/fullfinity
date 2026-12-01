# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Documents — central document hub / DMS."""
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


async def post_install():
    from ._demo import seed_demo
    await seed_demo(env_ctx.get())


async def post_update():
    from ._demo import seed_demo
    await seed_demo(env_ctx.get())
