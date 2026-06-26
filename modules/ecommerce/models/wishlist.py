from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class Wishlist(Model):
    """Customer wishlist for saved products."""

    _verbose_name = "Wishlist"

    contact = ManyToOne(
        "Contact",
        related_name="wishlists",
        required=True,
        description="Customer",
        on_delete="CASCADE",
    )
    session_id = Char(
        max_length=100,
        description="Session ID",
        index=True,
    )
    website = ManyToOne(
        "Website",
        related_name="wishlists",
        description="Website",
        on_delete="CASCADE",
    )
    items = OneToMany(
        "WishlistItem",
        related_name="wishlist",
        description="Items",
    )

    async def get_or_create(cls, contact=None, session_id=None, website=None):
        """Get or create wishlist for a user."""
        wishlist = None
        if contact:
            # filter(website=None) generates 1=0 for M2O fields; use __isnull instead
            filter_kwargs = {"contact": contact.id}
            if website:
                filter_kwargs["website"] = website.id
            else:
                filter_kwargs["website__isnull"] = True
            wishlist = await cls.filter(**filter_kwargs).first()

        if not wishlist and session_id:
            filter_kwargs = {"session_id": session_id}
            if website:
                filter_kwargs["website"] = website.id
            else:
                filter_kwargs["website__isnull"] = True
            wishlist = await cls.filter(**filter_kwargs).first()

        if wishlist:
            return wishlist

        if not contact:
            return None  # Wishlist requires login

        vals = {"contact": contact.id}
        if session_id:
            vals["session_id"] = session_id
        if website:
            vals["website"] = website.id

        wishlist = await cls.create(**vals)
        return wishlist[0]


class WishlistItem(Model):
    """Individual item in a wishlist."""

    _verbose_name = "Wishlist Item"
    _order_by = ["created_date DESC"]

    wishlist = ManyToOne(
        "Wishlist",
        related_name="items",
        required=True,
        description="Wishlist",
        on_delete="CASCADE",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="wishlist_items",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )
