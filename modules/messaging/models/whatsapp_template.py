# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WhatsAppTemplate(Model):
    """A WhatsApp message template registered with the provider (Meta).

    Business-initiated WhatsApp messages outside the 24-hour customer-service window may
    only use a pre-approved template, so we keep a local registry — synced from the
    provider — with each template's body, variables, and approval status. `name` is the
    provider's template token (an external Meta identifier, kept verbatim), while
    `display_name` is what staff see in the composer.
    """

    _verbose_name = "WhatsApp Template"
    _name_field = "display_name"
    # Nothing locks: the status mirrors the provider's approval, and the provider is the
    # source of truth — each sync rewrites the row (body, variables, status) from what it
    # holds, approved templates included.
    _controlled_edits = []

    display_name = Char(max_length=200, required=True, description="Name")
    name = Char(max_length=200, required=True, description="Template Key", hint="The provider/Meta template name, e.g. order_receipt")
    language = Char(max_length=12, default="en_US", description="Language")
    category = Selection(
        choices=["Utility", "Marketing", "Authentication"],
        default="Utility",
        description="Category",
    )
    body = Text(description="Body", hint="Template text with positional placeholders, e.g. 'Hi {{1}}, your order {{2}} is ready.'")
    variable_count = Integer(default=0, description="Variables", hint="Number of {{n}} placeholders the template expects.")
    status = Selection(
        choices=["Draft", "Pending", "Approved", "Rejected"],
        default="Draft",
        description="Approval Status",
    )
    integration = ManyToOne("Integration", related_name="whatsapp_templates", on_delete="CASCADE", description="Provider")
    provider_content_sid = Char(max_length=64, description="Provider Content ID", hint="The provider's content/template id (e.g. Twilio Content SID).")
    company = ManyToOne(
        "Company",
        related_name="whatsapp_templates",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    active = Boolean(default=True, description="Active")

    def render(self, variables):
        """Fill the template body with positional variables (a dict or list) for preview."""
        text = self.body or ""
        values = variables or {}
        if isinstance(values, list):
            values = {str(i + 1): v for i, v in enumerate(values)}
        for key, val in values.items():
            text = text.replace("{{" + str(key) + "}}", str(val))
        return text

    async def approved_for(cls, integration_id):
        """Approved templates for a provider, for the composer's template picker."""
        rows = await cls.filter(integration=integration_id, status="Approved", active=True).all()
        return [
            {
                "id": t.id,
                "display_name": t.display_name,
                "name": t.name,
                "language": t.language,
                "body": t.body,
                "variable_count": t.variable_count,
            }
            for t in rows
        ]
