# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    await _drive_demo_campaigns()


async def _drive_demo_campaigns():
    """Move two demo campaigns on through their own buttons, so a demo shows a campaign
    waiting for its send time and an A/B test sampling its audience — states YAML cannot
    reach, since only Schedule and Send Now produce them."""
    from fullfinity.engine.middleware import get_param

    if await get_param("demo") != "true":
        return
    Campaign = get_model("Campaign")
    scheduled = await Campaign.filter(identifier="demo_campaign_autumn").first()
    if scheduled and scheduled.state == "Draft":
        await scheduled.action_schedule()
    ab_test = await Campaign.filter(identifier="demo_campaign_subject_test").first()
    if ab_test and ab_test.state == "Draft":
        await ab_test.action_send_now()
