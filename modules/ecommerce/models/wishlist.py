# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class Wishlist(Model):
    """Customer wishlist for saved products."""

    _verbose_name = "Wishlist"
    _name_field = "contact"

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
        clone=True,
    )

    async def get_or_create(cls, contact=None, session_id=None, website=None):
        """Get or create a wishlist for a shopper — logged-in OR guest.

        A guest (no real contact) gets a wishlist keyed on their session, owned by the
        shared 'Website Visitor' placeholder contact — mirroring how guest carts work — so
        a wishlist built before signing in persists and can later be merged into the real
        account. When a real contact AND a session are both present (the shopper just
        logged in), any guest wishlist for that session is folded in first.
        """
        # Shopper just authenticated with a lingering guest session → fold guest wishlist in.
        if contact and session_id:
            await cls.merge_guest_wishlist(session_id, contact, website)

        wishlist = None
        if contact:
            # filter(website=None) generates 1=0 for M2O fields; use __isnull instead
            filter_kwargs = {"contact": contact.id}
            if website:
                filter_kwargs["website"] = website.id
            else:
                filter_kwargs["website__isnull"] = True
            wishlist = await cls.filter(**filter_kwargs).first()

        if not wishlist and not contact and session_id:
            filter_kwargs = {"session_id": session_id}
            if website:
                filter_kwargs["website"] = website.id
            else:
                filter_kwargs["website__isnull"] = True
            wishlist = await cls.filter(**filter_kwargs).first()

        if wishlist:
            return wishlist

        # Nothing to key a new wishlist on (neither a contact nor a guest session).
        if not contact and not session_id:
            return None

        # A guest wishlist is owned by the shared placeholder contact + tagged with the
        # session; a logged-in wishlist is owned by the real contact.
        if not contact:
            SaleOrder = get_model("SaleOrder")
            contact = await SaleOrder._get_or_create_guest_contact(website)

        vals = {"contact": contact.id}
        if session_id:
            vals["session_id"] = session_id
        if website:
            vals["website"] = website.id

        wishlist = await cls.create(**vals)
        return wishlist[0]

    async def merge_guest_wishlist(cls, session_id, contact, website=None):
        """Merge a guest session wishlist into a logged-in shopper's wishlist.

        Moves each saved product from the placeholder-owned guest wishlist into the
        shopper's own wishlist (skipping products already saved), then deletes the guest
        wishlist. Idempotent: once the guest wishlist is gone, repeat calls are no-ops.
        """
        SaleOrder = get_model("SaleOrder")
        guest_contact = await SaleOrder._get_or_create_guest_contact(website)

        # A real customer's own session must never merge their wishlist into itself.
        if contact.id == guest_contact.id:
            return None

        filter_kwargs = {"session_id": session_id, "contact": guest_contact.id}
        if website:
            filter_kwargs["website"] = website.id
        else:
            filter_kwargs["website__isnull"] = True
        guest_wl = await cls.filter(**filter_kwargs).first()
        if not guest_wl:
            return None

        WishlistItem = get_model("WishlistItem")

        # Resolve/create the shopper's own wishlist (no session_id → avoids re-entering merge).
        user_wl = await cls.get_or_create(contact=contact, website=website)

        await guest_wl.fetch_related("items")
        await user_wl.fetch_related("items")
        existing_variant_ids = {i.product_variant_id for i in (user_wl.items or [])}

        for item in guest_wl.items or []:
            if item.product_variant_id in existing_variant_ids:
                continue  # already saved — the duplicate is dropped with the guest wishlist
            await item.update(wishlist=user_wl.id)
            existing_variant_ids.add(item.product_variant_id)

        # Deletes the guest wishlist and cascades any remaining duplicate items.
        await guest_wl.delete()
        return user_wl


class WishlistItem(Model):
    """Individual item in a wishlist."""

    _verbose_name = "Wishlist Item"
    _name_field = "product_variant"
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
