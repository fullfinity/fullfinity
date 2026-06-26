from datetime import datetime

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ProductReview(Model):
    """Customer product reviews and ratings."""

    _verbose_name = "Product Review"
    _order_by = ["created_date DESC"]

    product = ManyToOne(
        "Product",
        related_name="reviews",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )
    contact = ManyToOne(
        "Contact",
        related_name="product_reviews",
        description="Reviewer",
        on_delete="SET NULL",
    )
    author_name = Char(
        max_length=255,
        required=True,
        description="Author Name",
    )
    author_email = Char(
        max_length=255,
        description="Author Email",
    )

    # Review content
    rating = Integer(
        description="Rating",
        required=True,
        hint="Rating from 1 to 5",
    )
    title = Char(
        max_length=255,
        description="Review Title",
    )
    body = Text(
        description="Review Text",
        required=True,
    )

    # Moderation
    state = Selection(
        choices=["Pending", "Published", "Rejected"],
        default="Pending",
        description="Status",
    )

    # Admin reply
    admin_reply = Text(
        description="Admin Reply",
    )
    admin_reply_date = Datetime(
        description="Reply Date",
    )

    # Helpfulness
    helpful_count = Integer(
        default=0,
        description="Helpful Votes",
    )

    # Verified purchase
    verified_purchase = Boolean(
        default=False,
        description="Verified Purchase",
    )

    # Timestamps
    published_date = Datetime(
        description="Published On",
    )

    # Website scope
    website = ManyToOne(
        "Website",
        related_name="product_reviews",
        description="Website",
        on_delete="CASCADE",
    )

    company = ManyToOne(
        "Company",
        related_name="product_reviews",
        description="Company",
        on_delete="CASCADE",
    )

    @Model.validate("rating")
    def validate_rating(self):
        if not self.rating or self.rating < 1 or self.rating > 5:
            raise ValidationError("Rating must be between 1 and 5.")

    async def action_publish(self):
        """Publish a pending review."""
        if self.state != "Pending":
            raise UserError("Only pending reviews can be published.")
        await self.update(state="Published", published_date=datetime.now())

    async def action_reject(self):
        """Reject a pending review."""
        if self.state != "Pending":
            raise UserError("Only pending reviews can be rejected.")
        await self.update(state="Rejected")
