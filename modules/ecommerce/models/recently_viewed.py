from fullfinity.engine.base import *


class RecentlyViewedProduct(Model):
    """Tracks products viewed by visitors for 'recently viewed' sections."""

    _verbose_name = "Recently Viewed Product"
    _order_by = ["viewed_at DESC"]

    session_id = Char(
        max_length=100,
        description="Session ID",
        index=True,
    )
    contact = ManyToOne(
        "Contact",
        related_name="recently_viewed_products",
        description="Customer",
        on_delete="CASCADE",
    )
    product = ManyToOne(
        "Product",
        related_name="recent_views",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )
    viewed_at = Datetime(
        description="Viewed At",
        default=lambda self: __import__("datetime").datetime.now(),
    )
    website = ManyToOne(
        "Website",
        related_name="recently_viewed_products",
        description="Website",
        on_delete="CASCADE",
    )

    async def record_view(cls, product_id, session_id=None, contact=None, website=None):
        """Record a product view, updating existing or creating new."""
        filters = {"product": product_id}
        if contact:
            filters["contact"] = contact.id
        elif session_id:
            filters["session_id"] = session_id
        else:
            return

        existing = await cls.filter(**filters).first()
        if existing:
            await existing.update(viewed_at=__import__("datetime").datetime.now())
            return existing

        vals = {
            "product": product_id,
            "viewed_at": __import__("datetime").datetime.now(),
        }
        if session_id:
            vals["session_id"] = session_id
        if contact:
            vals["contact"] = contact.id
        if website:
            vals["website"] = website.id

        result = await cls.create(**vals)
        return result[0]
