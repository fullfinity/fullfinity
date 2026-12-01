# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Data migrations for the marketing module (replayed once per database by `-u all`)."""

import logging

from fullfinity.engine.base import Char, Text, get_model

logger = logging.getLogger("fullfinity")


async def settle_automation_targets(env):
    """Give every automation the Target Model it ran on, and a Dedup Field that model has.

    Target Model is now required. Before, an automation with none walked Leads without saying
    so, so Leads is what each such automation is given: it keeps doing what it did. And the
    Dedup Field was typed by hand (defaulting to `email`, which Leads do not have), so a value
    that is not a stored text field of the target model is cleared. Such an automation could
    not be started anyway ("not a stored field"), and saving it would now be refused.
    Idempotent: a second run finds nothing to change.
    """
    Automation = get_model("Automation")
    ModelRegistry = get_model("ModelRegistry")
    leads = await ModelRegistry.filter(model="CrmLead").first()
    settled = 0
    for automation in await Automation.filter().bypass_cache().all():
        vals = {}
        if not automation.target_model_id:
            vals["target_model"] = leads.id
            model_name = "CrmLead"
        else:
            await automation.fetch_related("target_model")
            model_name = automation.target_model.model
        if automation.unique_field:
            field = get_model(model_name).get_fields().get(automation.unique_field)
            if not isinstance(field, (Char, Text)) or not field.store:
                vals["unique_field"] = None
        if vals:
            await Automation.update([automation], **vals)
            settled += 1
    if settled:
        logger.info("marketing: settled the target model / dedup field of %s automation(s).", settled)
