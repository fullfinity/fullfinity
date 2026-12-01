# SPDX-License-Identifier: Apache-2.0
"""Which pricelist — and therefore which currency — is in force for a storefront request.

Every surface that shows a shopper a figure resolves it here: the shop grid, the product
page, the featured/search JSON, the wishlist, the cart and the checkout. It used to be
resolved in one place only — cart creation — so a customer on a negotiated pricelist
browsed the catalogue at list price and discovered their real price only after adding to
the cart. A price a shopper is shown and a price they are charged must come from the same
answer, so there is one answer.

**Currency follows the pricelist, and that is the whole currency story.** A pricelist
declares the currency its rules are written in, so choosing a pricelist chooses a
currency. There is deliberately no separate currency switch converting authored prices
through an FX rate: a converted price is a price nobody set — it lands on ugly figures,
ignores per-market rounding, and drifts every time the rate moves. A merchant who sells
in three currencies authors three pricelists, and the selector offers them.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.currency_convert import convert_currency
from fullfinity.engine.utils import compare, money_step

# Read on every storefront request, written by the selector route. A visitor's choice, so
# it is not httponly — the island reads it back to draw its own current state.
PRICELIST_COOKIE = "website_pricelist"


class StorefrontPricing:
    """The pricing answer for one request: what prices are computed against, what the
    shopper may switch to, and the currency both are expressed in.

    Built once per render and passed down, because the alternative — each surface
    resolving for itself — is how the catalogue and the cart came to disagree.
    """

    __slots__ = ("pricelist", "currency", "options", "selectable", "company_id")

    def __init__(self, pricelist, currency, options, company_id=None):
        self.pricelist = pricelist
        self.currency = currency
        # Every pricelist this visitor may switch to, resolved order preserved.
        self.options = options
        # A selector with one entry is not a choice — it is a label. Drawn only above two.
        self.selectable = len(options) > 1
        # The company this storefront sells as. Carried explicitly because neither ambient
        # answer is right here: an anonymous visitor has no user, so `env.company_id` (their
        # default company) is meaningless, and `active_company_ids[0]` is a selection whose
        # order is arbitrary. Exchange rates are keyed per company, so getting this wrong
        # silently resolves no rate and leaves an amount unconverted.
        self.company_id = company_id

    async def price(self, variant, quantity: float = 1.0, list_price: float = None) -> float:
        """The price this visitor pays for one variant, at this quantity.

        Falls back to the variant's own sale price when nothing resolved a pricelist —
        a storefront with no pricelist at all still shows prices rather than zeroes.
        """
        return (await self.priced(variant, quantity, list_price=list_price))[0]

    async def priced(
        self, variant, quantity: float = 1.0, list_price: float = None
    ) -> tuple[float, float]:
        """`(payable, list)` — what this visitor pays, and the undiscounted figure it came
        from.

        Both, from one call, because a discount is only expressible as a PAIR. Every
        Discount/Formula rule already derives its answer from the list price; this returns
        the input alongside the output instead of dropping it, which is what left the
        storefront unable to say a price *was* reduced — a customer on a 20%-off pricelist
        saw the reduced figure with nothing to compare it against, so the discount they
        negotiated was invisible on every surface that showed it.

        The two are EQUAL when nothing discounted the variant, which is the normal case;
        callers test with `is_discounted` rather than comparing raw floats, so sub-cent
        noise never draws a strikethrough over an identical number.
        """
        if list_price is None:
            list_price = float(await variant.get_sale_price() or 0)
        else:
            list_price = float(list_price)

        if self.pricelist is None:
            # No pricelist resolved: the list price IS the payable price, so the pair is
            # equal and nothing renders as discounted.
            return list_price, list_price

        # `required_rate=False`: a shop page renders for the public, and a pricelist whose
        # currency has no rate on file must not take the whole catalogue down with it — the
        # same posture `comparable_list_price` takes just below, and the reason the engine's
        # converter seam defaults to lenient for display surfaces. A quote does the opposite
        # and says so loudly; see Pricelist.convert_from.
        payable = float(
            await self.pricelist.get_product_price(
                variant, quantity, list_price=list_price, required_rate=False
            )
            or 0
        )

        return payable, await self.comparable_list_price(variant, payable, list_price)

    async def comparable_list_price(self, variant, payable: float, list_price: float) -> float:
        """`list_price` expressed in the currency the shopper is being charged in.

        `sale_price` is a Monetary denominated in the PRODUCT's currency; a pricelist is
        denominated in its own. Those differ the moment a storefront offers a second currency,
        and pairing them unconverted printed the dollar list price wearing a euro sign —
        "€450,00" struck through beside €382,50, for a product never sold at €450.

        The rate is applied through the engine's converter seam, which is the same machinery
        the money columns use and which the invoicing module backs with real `CurrencyRate`
        rows. Note what is and is not being converted: the PAYABLE price is never rate-derived
        — it is authored on a pricelist, for the reasons in this module's header. This is the
        struck-through REFERENCE figure, which is a comparison rather than a price anyone is
        charged, and converting it is the only way to state the comparison at all.

        Whether a usable rate EXISTS is the merchant's business, not this function's: rates
        are configuration, and `CurrencyRate` resolves a missing one to 1.0 the same way it
        does for every other converted figure in the product. Second-guessing that here would
        make the storefront behave differently from the rest of the app for no good reason.
        The one case handled is `None` — no converter registered at all, i.e. a database
        without invoicing — where the list price is reported as equal to the payable one and
        the shopper simply sees the price that is actually theirs.
        """
        if self.currency is None:
            return list_price

        await variant.fetch_related("product")
        product = variant.product
        if product is None or product.currency_id is None:
            return list_price
        if product.currency_id == self.currency.id:
            return list_price

        converted = await convert_currency(
            list_price, product.currency_id, self.currency.id, self.company_id
        )
        return payable if converted is None else float(converted)

    def is_discounted(self, payable: float, list_price: float) -> bool:
        """Is this pair worth drawing as a reduction?

        Compared at the CURRENCY's precision, not Python's. A rule that shaves a fraction of
        a cent produces two floats that differ in memory and render as the same string, and
        striking through a figure identical to the one beside it reads as a bug to a shopper.
        A pricelist may also legitimately price ABOVE list (a surcharge list); that is not a
        discount and must not be dressed as one, so this is strictly "payable is lower".
        """
        return compare(payable, list_price, rounding=money_step(self.currency)) < 0


async def card_price_range(product, pricing: StorefrontPricing) -> dict:
    """`{from, to, varies, list_from, discounted}` — everything a product card needs to show
    a price, priced on this visitor's pricelist.

    Module-level and shared, because there were two copies: the shop route's and the page
    builder's preview provider, which computed the same range with its own loop. Two
    implementations of "what price does this card show" is exactly the drift this module
    exists to prevent — the preview is supposed to be a preview.

    A variant product whose variants carry different prices can't be shown as one flat figure
    (that misrepresents, e.g., a $29–$44 range), so the card shows "From <min>".

    `list_from` is the undiscounted price OF THE VARIANT THAT PRODUCED `from` — not the
    cheapest list price across the range. Those differ whenever a discount is uneven: a
    product with A at 10 (was 20) and B at 12 (never discounted) has a range minimum of 10,
    and the figure to strike through beside it is A's 20. Taking the minimum of the list
    prices instead would print "From $10, was $12", which is a number no variant ever cost.
    """
    pairs = [
        await pricing.priced(variant)
        for variant in (product.variants or [])
        if variant.active and variant.website_available is not False
    ]
    if pairs:
        cheapest = min(pairs, key=lambda pair: pair[0])
        low = cheapest[0]
        high = max(payable for payable, _ in pairs)
        list_from = cheapest[1]
    else:
        # Nothing sellable to price against. Pricelist rules are written against variants, so
        # the product's own list price is all there is — and with no rule applied it is both
        # the payable and the list figure, so nothing is discounted.
        low = high = list_from = float(product.sale_price)
    return {
        "from": low,
        "to": high,
        "varies": high > low,
        "list_from": list_from,
        "discounted": pricing.is_discounted(low, list_from),
    }


async def _visitor_country(contact):
    """The country to judge country-group restrictions by, or None when unknown.

    Only a signed-in customer has one — it is read off their contact. An anonymous
    visitor's country is genuinely not known here (no geolocation is performed), and
    guessing one would silently price a shopper on a market they may not be in, so an
    unknown country simply does not restrict anything.
    """
    if contact is None:
        return None
    await contact.fetch_related("country")
    return contact.country


async def _allowed_for_visitor(pricelist, website_company_id, country) -> bool:
    """May this pricelist be offered to this visitor?

    Two restrictions, both already declared on the record and neither previously honoured
    by the storefront: the company it belongs to, and the country groups it is limited to.
    A pricelist with no company is every company's; one with no country groups is every
    country's.
    """
    if not pricelist.active:
        return False
    if pricelist.company_id and website_company_id and pricelist.company_id != website_company_id:
        return False

    # The same answer a quote's default pricelist uses: a restricted list is withheld from
    # a visitor whose market is unknown, and the unrestricted lists still resolve.
    return await pricelist.allows_country(country)


async def offerable_pricelists(website, contact=None, include=None):
    """The pricelists this visitor may choose between, in the merchant's own order.

    `include` is the pricelist already in force; it is always present in the result even
    when it is not one the merchant offers (a negotiated customer list, or the storefront
    default), because a selector that omits what is currently selected shows the shopper
    the wrong answer.
    """
    await website.fetch_related("shop_selectable_pricelists", "company")
    website_company_id = website.company_id
    country = await _visitor_country(contact)

    options = []
    for pricelist in website.shop_selectable_pricelists or []:
        if await _allowed_for_visitor(pricelist, website_company_id, country):
            options.append(pricelist)

    if include is not None and not any(p.id == include.id for p in options):
        options.insert(0, include)
    return options


async def resolve_storefront_pricing(request, website, contact=None) -> StorefrontPricing:
    """Resolve the pricelist in force, its currency, and the switchable set.

    Order, most specific first:

    1. **The shopper's own choice** — the selector's cookie, honoured only when it names a
       pricelist this visitor is actually allowed (the cookie is visitor-writable, so an
       unvalidated read is a way to buy on a pricelist the merchant never offered).
    2. **A negotiated pricelist** — the customer's commercial entity's, then their own.
       Their starting point, not a cage: it is added to the options so a B2B buyer who
       also wants to check the EUR list still can.
    3. **The storefront default** (`shop_pricelist`), then the company default.

    Country groups filter step 1's candidates and the offered set; they never *pick* a
    pricelist on their own. A market restriction says which lists a shopper may be sold
    on — turning it into an automatic switch would silently move a customer off the
    price they were quoted the moment they added a shipping address.

    **Currency follows the pricelist only when somebody CHOSE that pricelist.** Steps 1–3
    are all deliberate — a shopper's pick, a customer's negotiated list, the merchant's
    storefront default — so their currency is the answer. The last resort is not: it is
    whatever global pricelist the install shipped with, and letting its currency win would
    make `shop_currency` unreadable on exactly the storefronts that set it and nothing
    else, which is a setting that silently does nothing.
    """
    if website is None:
        return StorefrontPricing(None, None, [])

    SaleOrder = get_model("SaleOrder")

    # 2/3 first: the default this visitor lands on with no choice made — the one
    # storefront rule the cart uses too. Resolved before the cookie because it is also
    # what an invalid cookie falls back to.
    resolved, chosen_deliberately = await SaleOrder.storefront_pricelist(website, contact)

    options = await offerable_pricelists(website, contact=contact, include=resolved)

    # 1: the shopper's own choice wins, if it is one they may have.
    chosen_id = request.cookies.get(PRICELIST_COOKIE) if request is not None else None
    if chosen_id:
        try:
            chosen_id = int(chosen_id)
        except (TypeError, ValueError):
            chosen_id = None
    if chosen_id:
        # ONLY from the offered set. The set already contains this visitor's own negotiated
        # list (added as `include` above), so nothing legitimate is lost by refusing
        # everything else — and every alternative was a hole: a cookie is written by the
        # browser, so "any pricelist that isn't explicitly restricted" would let anyone type
        # their way onto a merchant's trade list. An id that has fallen out of the offered
        # set (the merchant edited it mid-session) simply falls back to the default.
        chosen = next((p for p in options if p.id == chosen_id), None)
        if chosen is not None:
            resolved = chosen
            chosen_deliberately = True

    # Every option's currency, not just the resolved one's — the picker labels each entry by
    # the currency it buys in, and an unfetched relation would label them all blank.
    for option in options:
        await option.fetch_related("currency")

    if resolved is not None:
        await resolved.fetch_related("currency")
    await website.fetch_related("shop_currency")

    currency = None
    if chosen_deliberately and resolved is not None:
        currency = resolved.currency
    if currency is None:
        currency = website.shop_currency
    if currency is None and resolved is not None:
        currency = resolved.currency
    if currency is None:
        Currency = get_model("Currency")
        currency = await Currency.filter().first()

    # The company this storefront sells as — what exchange rates are keyed by.
    return StorefrontPricing(resolved, currency, options, company_id=website.company_id)


async def request_pricing(request, website, contact=None) -> StorefrontPricing:
    """`resolve_storefront_pricing`, resolved once per request and reused.

    One page prices the grid, the header picker and the mini-cart, across three different
    storefront controllers; resolving separately for each was both wasteful and a way for
    them to disagree after a switch. Cached on the request, which is exactly the lifetime
    of one answer.

    A module-level function rather than a controller method on purpose: the storefront is
    four controllers (shop, cart, wishlist, checkout) that are only merged into one class
    at dispatch, so a method defined on one of them is genuinely absent from the others
    anywhere else — which is how the wishlist came to call a method it did not have.

    The cache is an optimisation, not a contract: anything request-shaped enough to carry
    cookies gets a correct answer, with or without somewhere to store it.
    """
    try:
        cached = request.state.shop_pricing
    except AttributeError:
        cached = None
    if cached is not None:
        return cached

    pricing = await resolve_storefront_pricing(request, website, contact=contact)
    try:
        request.state.shop_pricing = pricing
    except AttributeError:
        pass
    return pricing


def pricing_options_props(pricing: StorefrontPricing, next_path: str = "/shop") -> dict:
    """The selector island's props: what to draw and where switching goes."""
    return {
        "options": [
            {
                "id": p.id,
                "name": p.name,
                "currency": (p.currency.name if p.currency else ""),
                "symbol": (p.currency.symbol if p.currency else ""),
            }
            for p in pricing.options
        ],
        "currentId": pricing.pricelist.id if pricing.pricelist else None,
        "next": next_path,
    }


async def repriced_cart_lines(cart, pricing: StorefrontPricing):
    """Move an open cart — its pricelist, its currency and its lines — onto `pricing`.

    Switching pricelist mid-shop has to carry the basket across or the shopper is left
    holding a cart denominated in the currency they just left.

    The lines follow from the write itself: `SaleOrder.update` reprices them whenever the
    pricelist actually moves, which is the same seam the back-office form and the API go
    through. This used to walk the lines here instead, and being a second implementation it
    drifted — it repriced the shipping line too, replacing a carrier's quoted charge with
    the delivery product's list price, and never refreshed `price_unit_original`, so the
    struck-through "was" figure stayed in the currency the shopper had left.
    """
    if pricing.pricelist is None:
        return
    vals = {"pricelist": pricing.pricelist.id}
    if pricing.currency is not None:
        vals["currency"] = pricing.currency.id
    # `storefront_pricing`: this write happens on a public page, so its reprice degrades on a
    # missing exchange rate rather than failing the request — the same posture the catalogue
    # and product pages take. A back-office order switching pricelist still fails loudly.
    await cart.with_ctx(storefront_pricing=True).update(**vals)
