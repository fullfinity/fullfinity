# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SendPaymentLinkWizard(Model):
    """
    Wizard displayed after creating a payment link.
    Allows user to copy the link or send it via email.
    """

    _transient = True
    _verbose_name = "Send Payment Link"

    payment_link = ManyToOne(
        "PaymentLink",
        related_name="send_link_wizards",
        required=True,
        on_delete="CASCADE",
    )
    financial_document = ManyToOne(
        "FinancialDocument",
        related_name="send_link_wizards",
        on_delete="CASCADE",
    )

    # Display fields
    document_number = Char(
        max_length=255,
        description="Document",
        readonly=True,
    )
    contact_name = Char(
        max_length=255,
        description="Customer",
        readonly=True,
    )
    contact_email = Char(
        max_length=255,
        description="Email",
        readonly=True,
    )
    amount = Monetary(
        description="Amount",
        readonly=True,
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="send_link_wizards",
        on_delete="SET NULL",
    )
    payment_url = Char(url=True,
        max_length=500,
        description="Payment Link",
        readonly=True,
    )
    expires_at = Datetime(
        description="Expires",
        readonly=True,
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Load payment link and document details."""
        defaults = await super()._default_get(context)

        if not context:
            return defaults

        env = env_ctx.get()

        link_id = context.get("default_payment_link")
        if link_id:
            PaymentLink = get_model("PaymentLink")
            link = await PaymentLink.filter(id=link_id).first()

            if link:
                await link.fetch_related(
                    "financial_document",
                    "financial_document__contact",
                    "financial_document__company",
                    "currency",
                    "company",
                )

                defaults["payment_link"] = link
                defaults["amount"] = link.amount
                defaults["currency"] = link.currency
                defaults["expires_at"] = link.expires_at

                # Get base URL
                company_id = link.company.id if link.company else None
                base_url = await get_app_config("base_url", company_id) or ""
                defaults["payment_url"] = link.get_payment_url(base_url)

                if link.financial_document:
                    defaults["financial_document"] = link.financial_document.id
                    defaults["document_number"] = link.financial_document.number or ""

                    if link.financial_document.contact:
                        defaults["contact_name"] = link.financial_document.contact.display_name
                        defaults["contact_email"] = link.financial_document.contact.email or ""

        return defaults

    async def action_send_email(self):
        """Open the email composer with the payment link's message ready to send.

        The message is logged against the invoice, so the customer's copy lands in that
        document's messages rather than on the link record nobody looks at.
        """
        await self.fetch_related("payment_link", "financial_document")

        return await self.payment_link.build_send_message_action(
            model="FinancialDocument" if self.financial_document else None,
            record_id=self.financial_document.id if self.financial_document else None,
        )
