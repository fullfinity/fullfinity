# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationWebsiteCrm(Model):
    """Who picks up the leads the website raises.

    A visitor filling in the contact form is nobody's salesperson, so a website lead
    can't fall to "whoever created it" the way a lead typed into the back office does.
    These name the desk it lands on instead; both resolve when left blank (see
    `WebsiteCrm._resolve_lead_owner`), so an install that never opens this screen still
    gets its enquiries onto a real person.
    """

    __inherit__ = "Configuration"

    website_crm_default_user = ManyToOne(
        "User",
        related_name="config_website_lead_owner",
        description="Website Lead Salesperson",
        hint="Salesperson given the leads raised by the website contact form",
        on_delete="SET NULL",
        company_scoped=True,
        groups=["sales_manager_group"],
        filter="Q(groups__identifier='sales_user_group')",
    )
    website_crm_default_team = ManyToOne(
        "SalesTeam",
        related_name="config_website_lead_team",
        description="Website Lead Team",
        hint="Team credited with the leads raised by the website contact form",
        on_delete="SET NULL",
        company_scoped=True,
        groups=["sales_manager_group"],
    )
