# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():

    default_guest_user = await get_model("User").filter(identifier="core_guest_user").include_archived().first()
    default_portal_user = await get_model("User").filter(identifier="core_portal_user").include_archived().first()
    default_user_template = await get_model("User").filter(identifier="core_default_user").include_archived().first()
    await get_model("Params").create(name="default_portal_user_id", value=default_portal_user.id)
    await get_model("Params").create(name="default_guest_user_id", value=default_guest_user.id)
    await get_model("Params").create(name="default_user_template_id", value=default_user_template.id)


async def post_update():
    # Countries are generated after core's data files load, so the shipped country groups
    # get their members here (and at database creation) rather than in data/.
    from fullfinity.modules.core.country_groups import fill_seeded_country_groups

    await fill_seeded_country_groups()
