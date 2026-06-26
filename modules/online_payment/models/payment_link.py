from fullfinity.engine.base import *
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
        hint="Model name of the source document (e.g., SaleOrder)",
    )
    document_id = Integer(
        description="Document ID",
        hint="ID of the source document",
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
        currency_code = ""
        if self.currency:
            await self.fetch_related("currency")
            currency_code = self.currency.name if self.currency else ""
        doc_ref = ""
        if self.financial_document:
            await self.fetch_related("financial_document")
            doc_ref = f" - {self.financial_document.number}" if self.financial_document else ""
        self.display_name = f"{self.code}{doc_ref} ({currency_code} {self.amount or 0:.2f})"

    def get_payment_url(self, base_url: str = None) -> str:
        """
        Generate the full payment URL with access token.

        For FinancialDocuments, generates a portal URL with token for public access.
        Token grants read-only access to the invoice detail page without login.

        Args:
            base_url: Base URL of the application (e.g., https://example.com)

        Returns:
            Full payment URL (portal invoice page with token)
        """
        if not base_url:
            base_url = ""

        # For FinancialDocument, link to portal invoice page with token
        fd = self.financial_document
        fd_id = fd.id
        if fd_id:
            return f"{base_url}/portal/invoices/{fd_id}/pay?payment_token={self.access_token}"

        # For generic documents, use document_model and document_id
        if self.document_model and self.document_id:
            # Map model to portal slug
            model_to_slug = {
                "SaleOrder": "quotes",
                "PurchaseOrder": "purchase-orders",
            }
            slug = model_to_slug.get(self.document_model, self.document_model.lower())
            return f"{base_url}/portal/{slug}/{self.document_id}/pay?payment_token={self.access_token}"

        # Fallback - shouldn't happen in normal use
        return f"{base_url}/portal?payment_token={self.access_token}"

    def verify_token(self, token: str) -> bool:
        """
        Verify that the provided access token matches.

        Args:
            token: Token to verify

        Returns:
            True if token is valid
        """
        return secrets.compare_digest(self.access_token, token)

    async def is_valid(self) -> tuple[bool, str]:
        """
        Check if the payment link is still valid.

        Returns:
            Tuple of (is_valid, reason_if_invalid)
        """
        if self.state != "Active":
            return False, f"Payment link is {self.state.lower()}"

        if self.expires_at and datetime.now() > self.expires_at:
            # Auto-update state
            self.state = "Expired"
            await self.save()
            return False, "Payment link has expired"

        if self.max_uses and self.max_uses > 0 and self.use_count >= self.max_uses:
            return False, "Payment link has reached maximum uses"

        return True, ""

    async def mark_used(self):
        """Increment use count and update state if max reached."""
        self.use_count = (self.use_count or 0) + 1

        if self.max_uses and self.max_uses > 0 and self.use_count >= self.max_uses:
            self.state = "Used"

        await self.save()

    async def mark_accessed(self):
        """Update last accessed timestamp."""
        self.last_accessed_at = datetime.now()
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
        return {"message": "Access token regenerated. Previous links are now invalid."}

    async def action_extend(self, days: int = 7):
        """
        Extend the expiration date.

        Args:
            days: Number of days to extend
        """
        if self.expires_at:
            new_expiry = self.expires_at + timedelta(days=days)
        else:
            new_expiry = datetime.now() + timedelta(days=days)

        self.expires_at = new_expiry

        # Reactivate if expired
        if self.state == "Expired":
            self.state = "Active"

        await self.save()
        return {"message": f"Link extended until {new_expiry.strftime('%Y-%m-%d %H:%M')}"}

    async def action_send_link(self):
        """
        Open email composer to send the payment link.

        Returns:
            Action dict to open email composer
        """
        await self.fetch_related("financial_document", "contact", "company")

        # Get base URL from config
        base_url = await get_app_config("base_url", self.company.id if self.company else None) or ""
        payment_url = self.get_payment_url(base_url)

        return {
            "type": "send_message",
            "model": "PaymentLink",
            "record_id": self.id,
            "template": "payment_link_email",
            "ctx": {
                "payment_url": payment_url,
                "amount": self.amount,
                "currency": self.currency.name if self.currency else "",
                "document_number": self.financial_document.number if self.financial_document else "",
            },
        }

    async def create_for_document(
        cls,
        document,
        amount: float = None,
        expires_days: int = 30,
        integration_id: int = None,
        allow_partial: bool = False,
    ):
        """
        Create a payment link for a financial document.

        Args:
            document: FinancialDocument instance
            amount: Payment amount (defaults to document's total_due)
            expires_days: Days until link expires (0 = no expiry)
            integration_id: Optional preferred payment integration
            allow_partial: Allow partial payments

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
            "created_by": user.id if user else None,
        }

        if expires_days > 0:
            link_data["expires_at"] = datetime.now() + timedelta(days=expires_days)

        if integration_id:
            link_data["integration"] = integration_id

        return await cls.create(**link_data)

    async def find_by_code(cls, code: str, token: str = None):
        """
        Find a payment link by its code and optionally verify token.

        Args:
            code: Payment link code
            token: Optional access token to verify

        Returns:
            PaymentLink or None
        """
        link = await cls.filter(code=code).first()
        if not link:
            return None

        if token and not link.verify_token(token):
            return None

        return link
