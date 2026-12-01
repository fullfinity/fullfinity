# SPDX-License-Identifier: Apache-2.0
"""Storefront access rules shared by the shop, cart, wishlist and checkout controllers.

Two merchant switches decide what an anonymous visitor may see and do, and BOTH are
per-storefront (they live on the ``Website`` record, edited on its Shop tab):

* ``guest_checkout`` — may someone buy without an account?
* ``prices_require_login`` — may someone see prices without an account?

They are resolved here, in one place, because each is enforced at several points: a
page render, the JSON API behind it, and the action that completes the purchase. A
switch honoured only by the page that draws the button is not enforced at all — the
route behind it is a plain HTTP endpoint anyone can call directly.
"""

from urllib.parse import quote

from fullfinity.engine.context import env_ctx


async def apply_website_company(website):
    """Pin the render to the storefront's own company when the visitor selected none.

    Prices are `company_scoped`, and an anonymous visitor carries no company selection —
    so a read that isn't pinned resolves against whichever company answers first, which on
    a multi-company database is not necessarily the one this storefront sells for. Every
    page that PRICES something calls this right after resolving its website; a visitor who
    already has a selection (a signed-in staff member browsing the shop) keeps it.
    """
    env = env_ctx.get()
    if env.active_company_ids:
        return
    await website.fetch_related("company")
    if website.company:
        env.active_company_ids = [website.company.id]


def sign_in_url(next_path: str = "/shop") -> str:
    """Where a visitor is sent to sign in, returning to where they were."""
    return "/login?next=" + quote(next_path, safe="/")


def prices_visible(website, signed_in: bool) -> bool:
    """May THIS visitor be shown prices on this storefront?

    Signing in always reveals them — the switch gates anonymous visitors only, and a
    staff member browsing the shop is signed in like any customer.
    """
    if signed_in:
        return True
    return not bool(website and website.prices_require_login)


def guest_checkout_allowed(website) -> bool:
    """May someone place an order on this storefront without signing in?

    Hiding prices from anonymous visitors necessarily closes guest checkout too: a
    buyer who may not see a price may not be walked to a total either. So the price
    switch implies this one rather than leaving a way around it.
    """
    if website is None:
        return True
    if website.prices_require_login:
        return False
    return bool(website.guest_checkout)


async def line_thumbnails(lines) -> dict:
    """`{line id: image attachment id}` for the product lines of a cart or order.

    The buying flow shows the shopper the same picture they clicked in the shop —
    cart, checkout summary and order confirmation all render from this map, keyed by
    line so a template can stay synchronous (`get_display_image` is async, and the
    variant's own image falls back to the product's). Lines whose variant has no
    picture at all are simply absent, and each surface draws its own placeholder.
    """
    images = {}
    for line in lines or []:
        if (line.display_type or "Product") != "Product":
            continue
        variant = line.product_variant
        if not variant:
            continue
        attachment_id = await variant.get_display_image()
        if attachment_id:
            images[line.id] = attachment_id
    return images
