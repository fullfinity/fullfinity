# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.template_compiler import currency_display_dict
from datetime import datetime, timedelta
import secrets


def generate_link_code():
    """Generate a unique, URL-safe payment link code."""
    return secrets.token_urlsafe(16)


def generate_access_token():
    """Generate a secure access token for the payment link."""
    return secrets.token_urlsafe(32)


class PaymentLink(Model):
    """
    Secure, shareable payment links for invoices and other documents.
    Allows customers to pay via a direct URL without logging in.
    """

    _verbose_name = "Payment Link"
    _name_field = "code"
    _track = True
    # A used link has been paid through; a cancelled one is withdrawn. Their terms (amount,
    # document, gateway) are what the customer was sent, so they stay as sent. Expired is NOT
    # closed: Extend reopens it. Still written afterwards: the open stamp (the customer can
    # still open the link to read the document), the use counter (a second payment finishing
    # on a link that just ran out), and Regenerate's new token.
    _controlled_edits = [{
        "id": "payment_link_closed",
        "condition": "Q(state__in=['Used', 'Cancelled'])",
        "exclusions": ["state", "last_accessed_at", "use_count", "access_token"],
        "message": "This payment link is closed. Create a new link to ask for a different payment.",
    }]

    code = Char(
        max_length=50,
        required=True,
        description="Link Code",
        default=generate_link_code,
        clone=False,
    )
    access_token = Char(
        max_length=100,
        required=True,
        description="Access Token",
        default=generate_access_token,
        clone=False,
    )
    state = Selection(
        choices=["Active", "Expired", "Used", "Cancelled"],
        default="Active",
        required=True,
        description="Status",
    )

    # Document reference
    financial_document = ManyToOne(
        "FinancialDocument",
        related_name="payment_links",
        description="Invoice/Bill",
        on_delete="CASCADE",
    )
    # Generic document reference for extensibility
    document_model = Char(
        max_length=100,
        description="Document Model",
        hint="Model name of the source record (e.g., SaleOrder)",
    )
    document_id = Integer(
        nullable=True,
        description="Document ID",
        hint="ID of the source record",
    )

    # Optional preferred integration (customer can choose if None)
    integration = ManyToOne(
        "Integration",
        related_name="payment_links",
        description="Preferred Payment Method",
        on_delete="SET NULL",
        hint="If set, customer will use this payment method; otherwise they can choose",
    )

    # Amount configuration
    amount = Monetary(
        required=True,
        description="Amount",
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="payment_links",
        description="Currency",
        on_delete="RESTRICT",
        # Defaults to the company's own base currency — the amounts on this record are
        # held in it, and a blank leaves every Monetary here with no currency to render
        # or convert against. A caller that means another currency simply passes one.
        default=lambda self: get_user_company_currency(self),
    )
    allow_partial = Boolean(
        default=False,
        description="Allow Partial Payment",
        hint="Allow customer to pay a different amount than specified",
    )
    minimum_amount = Monetary(
        description="Minimum Amount",
        currency_field="currency",
        hint="Minimum payment amount if partial payments are allowed",
    )

    # Expiration and usage limits
    expires_at = Datetime(
        description="Expires At",
        hint="Link will be invalid after this date/time",
    )
    max_uses = Integer(
        description="Maximum Uses",
        default=1,
        hint="Maximum number of successful payments (0 = unlimited)",
    )
    use_count = Integer(
        default=0,
        description="Use Count",
        clone=False,
    )

    # Contact and company
    contact = ManyToOne(
        "Contact",
        related_name="payment_links",
        description="Customer",
        on_delete="SET NULL",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
    )
    company = ManyToOne(
        "Company",
        related_name="payment_links",
        required=True,
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )

    # Tracking
    created_by = ManyToOne(
        "User",
        related_name="created_payment_links",
        description="Created By",
        on_delete="SET NULL",
    )
    last_accessed_at = Datetime(
        description="Last Accessed",
        clone=False,
    )

    # Custom message
    message = Text(
        description="Custom Message",
        hint="Message displayed to customer on the payment page",
    )

    async def get_display_name(self):
        """Display name showing code and amount."""
        number_format = await ambient_number_locale()
        for record in self:
            currency_code = ""
            if record.currency:
                await record.fetch_related("currency")
                currency_code = record.currency.name if record.currency else ""
            doc_ref = ""
            if record.financial_document:
                await record.fetch_related("financial_document")
                doc_ref = f" - {record.financial_document.number}" if record.financial_document else ""
            record.display_name = f"{record.code}{doc_ref} ({currency_code} {format_monetary(record.amount, record.currency, show_symbol=False, locale=number_format)})"

    def get_payment_url(self, base_url: str = None) -> str:
        """The address to send a customer to pay this.

        It opens the checkout page: what is owed, the methods with their own totals, an
        amount field when this link allows a partial payment, and then the gateway. It
        used to open the portal's document VIEWER, which shows the invoice and hides
        paying behind a button — and which consults none of this link's own terms, so an
        `allow_partial` link could not be partially paid and a link pinned to one gateway
        offered all of them.

        Args:
            base_url: Base URL of the application (e.g., https://example.com)

        Returns:
            Full payment URL, carrying this link's code and access token
        """
        if not base_url:
            base_url = ""
        return f"{base_url}/online_payment/pay/{self.code}?token={self.access_token}"

    def get_document_url(self, base_url: str = None) -> str:
        """The document behind the link, for a customer who wants to read it before paying
        (the checkout page links to it). Public, on the same access token."""
        if not base_url:
            base_url = ""

        fd_id = self.financial_document_id
        if fd_id:
            return f"{base_url}/portal/invoices/{fd_id}/pay?payment_token={self.access_token}"

        if self.document_model and self.document_id:
            model_to_slug = {
                "SaleOrder": "quotes",
                "PurchaseOrder": "purchase-orders",
            }
            slug = model_to_slug.get(self.document_model, self.document_model.lower())
            return f"{base_url}/portal/{slug}/{self.document_id}/pay?payment_token={self.access_token}"

        return f"{base_url}/portal?payment_token={self.access_token}"

    def verify_token(self, token: str) -> bool:
        """
        Verify that the provided access token matches.

        Args:
            token: Token to verify

        Returns:
            True if token is valid
        """
        if not self.access_token or not isinstance(token, str):
            return False
        return secrets.compare_digest(self.access_token.encode(), token.encode())

    async def is_valid(self) -> tuple[bool, str]:
        """
        Check if the payment link is still valid.

        Returns:
            Tuple of (is_valid, reason_if_invalid)
        """
        if self.state != "Active":
            return False, t("Payment link is {state}", state=self.state.lower())

        if self.expires_at and utc_now() > self.expires_at:
            # Auto-update state
            self.state = "Expired"
            await self.save()
            return False, t("Payment link has expired")

        if self.max_uses and self.max_uses > 0 and self.use_count >= self.max_uses:
            return False, t("Payment link has reached maximum uses")

        return True, ""

    async def opens_document(self) -> tuple[bool, str]:
        """Whether the link still opens its document for READING, and why not.

        Wider than `is_valid`, which answers whether the link can still be PAID. A link whose
        payments are all made is Used, and the payer's return lands on that same document: it
        stays readable so they see the payment confirmed, while paying through it again stays
        refused. Expired and cancelled links open nothing."""
        if self.state == "Used":
            return True, ""
        return await self.is_valid()

    async def mark_used(self):
        """Increment use count and update state if max reached."""
        self.use_count = (self.use_count) + 1

        if self.max_uses and self.max_uses > 0 and self.use_count >= self.max_uses:
            self.state = "Used"

        await self.save()

    async def mark_accessed(self):
        """Update last accessed timestamp."""
        self.last_accessed_at = utc_now()
        await self.save()

    async def action_cancel(self):
        """Cancel the payment link."""
        if self.state != "Active":
            raise UserError("Can only cancel active payment links.")

        self.state = "Cancelled"
        await self.save()

    async def action_regenerate(self):
        """Regenerate the access token (invalidates old links)."""
        self.access_token = generate_access_token()
        await self.save()
        return {
            "type": "notify",
            "color": "orange",
            "message": "Access token regenerated. Previous links are now invalid.",
        }

    async def action_extend(self, days: int = 7):
        """
        Extend the expiration date.

        Args:
            days: Number of days to extend
        """
        if self.expires_at:
            new_expiry = self.expires_at + timedelta(days=days)
        else:
            new_expiry = utc_now() + timedelta(days=days)

        self.expires_at = new_expiry

        # Reactivate if expired
        if self.state == "Expired":
            self.state = "Active"

        await self.save()
        return {
            "type": "notify",
            "color": "green",
            "message": t("Link extended until {when}.", when=readable_datetime(new_expiry)),
        }

    async def build_send_message_action(self, model: str = None, record_id: int = None) -> dict:
        """The `send_message` action that opens the composer with this link's email ready.

        The body is PRE-RENDERED here rather than left to the composer's own render call:
        the payment URL is assembled from the install's base_url and this link's access
        token, so it is not reachable as a field chain from whatever record the message is
        being logged against.

        Args:
            model / record_id: the record the sent message is logged against — the invoice,
                so the customer's copy lands in its messages. Defaults to the link itself.
        """
        await self.fetch_related(
            "financial_document", "financial_document__contact", "contact", "company", "currency"
        )

        EmailTemplate = get_model("EmailTemplate")
        template = (
            await EmailTemplate.filter(identifier="payment_link_send_template")
            .prefetch_related("report")
            .first()
        )
        if not template:
            raise UserError(t("The payment link email template is missing. Reinstall the Online Payments app."))

        base_url = await get_app_config("base_url", self.company.id if self.company else None) or ""
        payment_url = self.get_payment_url(base_url)

        document_number = self.financial_document.number if self.financial_document else ""
        contact = self.contact or (self.financial_document.contact if self.financial_document else None)

        rendered = await template.render_template(
            template,
            "PaymentLink",
            self.id,
            extra_context={
                "payment_url": payment_url,
                "document_number": document_number,
                "contact_name": contact.display_name if contact else "",
                # `|date` localises an ISO string for the recipient; a real datetime would
                # be formatted by whatever str() the filter falls back to.
                "expires_at": str(self.expires_at or ""),
                "currency": currency_display_dict(self.currency) if self.currency else None,
            },
        )

        result = {
            "type": "send_message",
            "model": model or "PaymentLink",
            "record_id": record_id or self.id,
            "template_id": template.id,
            "rendered_subject": rendered["subject"],
            "rendered_body": rendered["content"],
        }
        if contact:
            # A contact that is a company usually keeps no email of its own — the address
            # belongs to the person underneath it — so resolve who can actually be reached.
            result["contacts"] = await contact.send_message_contacts()
        if template.report:
            result["report_id"] = template.report.id
        return result

    async def action_send_link(self):
        """Open the email composer with this payment link's message ready to send."""
        await self.fetch_related("financial_document")
        document = self.financial_document
        return await self.build_send_message_action(
            model="FinancialDocument" if document else None,
            record_id=document.id if document else None,
        )

    async def create_for_document(
        cls,
        document,
        amount: float = None,
        expires_days: int = 30,
        integration_id: int = None,
        allow_partial: bool = False,
        minimum_amount: float = None,
    ):
        """
        Create a payment link for a financial document.

        Args:
            document: FinancialDocument instance
            amount: Payment amount (defaults to document's total_due)
            expires_days: Days until link expires (0 = no expiry)
            integration_id: Optional preferred payment integration
            allow_partial: Allow partial payments
            minimum_amount: Smallest part-payment the link accepts (only meaningful
                with allow_partial; the checkout page enforces it)

        Returns:
            PaymentLink instance
        """
        await document.fetch_related("contact", "company", "currency")

        env = env_ctx.get()
        user = env.user

        link_data = {
            "financial_document": document.id,
            "amount": amount or document.total_due,
            "currency": document.currency.id if document.currency else None,
            "contact": document.contact.id if document.contact else None,
            "company": document.company.id if document.company else None,
            "allow_partial": allow_partial,
            "minimum_amount": minimum_amount or 0.0,
            "created_by": user.id if user else None,
        }

        if expires_days > 0:
            link_data["expires_at"] = utc_now() + timedelta(days=expires_days)

        if integration_id:
            link_data["integration"] = integration_id

        return await cls.create(**link_data)

    async def find_by_code(cls, code: str, token: str):
        """
        Find a payment link by its code AND its access token.

        The token is required: every URL this link is reached by carries it, and a lookup
        that skipped the check when no token was sent made the code alone a key to the
        link — and to the payment endpoints it opens.

        Returns:
            PaymentLink or None
        """
        if not code or not token:
            return None
        link = await cls.filter(code=code).first()
        if not link or not link.verify_token(token):
            return None
        return link
