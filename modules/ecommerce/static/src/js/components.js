/**
 * Ecommerce Module - Preact Components
 *
 * Interactive storefront components:
 * - CartWidget: Header mini-cart badge + dropdown
 * - AddToCart: Variant selector + quantity + add button
 * - ProductGallery: Image gallery with zoom
 * - CartPage: Full cart management
 * - CheckoutForm: Checkout with address + payment
 * - PriceRangeSlider: Dual-handle price range slider
 * - QuantitySelector: Reusable +/- input
 * - WishlistButton: Heart icon toggle
 * - StarRating: Display/input stars
 * - ReviewForm: Submit review form
 * - ProductComparison: Side-by-side comparison
 * - FeaturedProducts: Dynamic product grid
 * - PricelistSelector: Header currency/pricelist picker
 */

import {
  registry,
  bottomChrome,
  useState,
  useEffect,
  useRef,
  html,
  toast,
  bus,
  t,
  tPlural,
  api as coreApi,
  imageUrl,
  formatMoney,
  Skeleton
} from '/core/static/src/js/framework.js';


// =========================================================================
// Helper: Format price with currency symbol
// =========================================================================
function formatPrice(amount, currency = '$') {
  // The server's money filter, client-side (`formatMoney`): decimals and symbol from the
  // currency, punctuation from the page's reader — so a cart line the customer edited in
  // place reads exactly like the server-rendered total beside it. Accepts the descriptor the
  // routes send, or a bare symbol string (older callers).
  return formatMoney(amount, currency);
}

// =========================================================================
// Helper: print a quantity at its unit's precision.
// Mirrors the server's `|number(rounding=…)` filter: the UoM's rounding step decides the
// decimals (1 → "5", 0.01 → "5.00"), so a hydrated row reads exactly like the
// server-rendered one instead of "5" next to "5.00" on the same page.
// =========================================================================
function formatQuantity(value, rounding) {
  const num = parseFloat(value) || 0;
  if (!rounding) return String(num);
  const decimals = rounding >= 1 ? 0 : Math.max(0, Math.round(-Math.log10(rounding)));
  return num.toFixed(decimals);
}

// =========================================================================
// Helper: the line's product picture, or a placeholder frame in its place.
// The cart API sends `image` (an attachment id) per line; markup and classes match
// the server-rendered rows exactly, so a hydrated cart looks identical to the Jinja
// fallback it replaces. A section/note line has no product and gets no frame.
// =========================================================================
function lineThumb(line, small = false) {
  if ((line.display_type || 'Product') !== 'Product') return null;
  const cls = small ? 'line-thumb line-thumb-sm' : 'line-thumb';
  if (line.image) {
    // `.line-thumb` is 64px and `.line-thumb-sm` 44px, so one 128px rendition covers both
    // at 2x density and the two sizes share a single derived file.
    return html`<span class=${cls}><img src=${imageUrl(line.image, 128)} alt=${line.description || ''}
                                        width="64" height="64" loading="lazy" decoding="async" /></span>`;
  }
  return html`
    <span class=${cls}>
      <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5">
        <rect width="18" height="18" x="3" y="3" rx="2" ry="2" /><circle cx="9" cy="9" r="2" /><path d="m21 15-3.086-3.086a2 2 0 0 0-2.828 0L6 21" />
      </svg>
    </span>
  `;
}

// What stands in for a price on a storefront that reveals prices only to signed-in
// visitors. Server-side templates render the same markup (.price-locked), so a card looks
// identical whether it was drawn by Jinja or hydrated by an island.
function priceLocked(signInUrl = '/login?next=/shop', large = false) {
  return html`
    <a class="price-locked${large ? ' price-locked-lg' : ''}" href=${signInUrl}>
      <i class="bi bi-lock-fill"></i>${t('Sign in to see price')}
    </a>
  `;
}


// =========================================================================
// Helper: JSON request via the framework primitive (window.fullfinity.api).
// Shop routes signal business errors as {error} in a 4xx body and the storefront
// shows them inline, so this adapter returns {error} instead of throwing —
// callers check `result.error`. The primitive owns headers/serialization and the
// error-envelope unwrap, so we no longer hand-roll fetch here.
// =========================================================================
async function api(url, options = {}) {
  try {
    return await coreApi.request(url, options);
  } catch (e) {
    // Never silently. Returning {error} instead of throwing means a failure is a VALUE, so
    // at any call site that does not check it, a refused request is indistinguishable from a
    // successful one — which is how "Added to cart" appeared for an add the server had
    // rejected ("The sport lid has no flat face, so it cannot be engraved"), leaving the
    // shopper with an empty cart and no explanation.
    // The server's message is written for the shopper, so it is shown. A caller that
    // presents the failure itself passes `quiet: true`.
    const message = e.message || 'Something went wrong. Please try again.';
    if (options.quiet !== true) toast.error(message);
    return { error: message };
  }
}


// =========================================================================
// QuantitySelector Component
// Reusable +/- quantity input
// =========================================================================
registry.component('QuantitySelector', function QuantitySelector({ value = 1, min = 1, max = null, onChange, size = 'md' }) {
  // The storefront's own small variant. `btn-sm` did nothing here — .qty-selector sets
  // its own height, so a cart row got the same 44px control as a product page and it
  // became the tallest thing in the line, louder than the price.
  const sizeClass = size === 'sm' ? 'qty-selector-sm' : '';

  function decrement() {
    if (value > min && onChange) onChange(value - 1);
  }

  function increment() {
    if (onChange) onChange(value + 1);
  }

  function handleInput(e) {
    const v = parseInt(e.target.value) || min;
    if (onChange) onChange(max !== null ? Math.max(min, Math.min(max, v)) : Math.max(min, v));
  }

  // Classes, not a wall of inline style. `.qty-selector` has existed in the stylesheet the
  // whole time and this control never used it, so every theme change and every size variant
  // stopped at the door: the size prop had nothing to act on and a cart row rendered the same
  // 44px control as a product page.
  return html`
    <div class=${`qty-selector ${sizeClass}`.trim()}>
      <button type="button" onClick=${decrement} disabled=${value <= min}
              aria-label=${t('Decrease quantity')}>
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><path d="M5 12h14"/></svg>
      </button>
      <input type="text" inputmode="numeric" pattern="[0-9]*"
             value=${value} onInput=${handleInput} aria-label=${t('Quantity')} />
      <button type="button" onClick=${increment} disabled=${max !== null && value >= max}
              aria-label=${t('Increase quantity')}>
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><path d="M12 5v14"/><path d="M5 12h14"/></svg>
      </button>
    </div>
  `;
});


// =========================================================================
// StarRating Component
// Display or input star rating
// =========================================================================
registry.component('StarRating', function StarRating({ rating = 0, count, readonly = false, size = 'md', onChange, labelledBy }) {
  const [hoverRating, setHoverRating] = useState(0);
  const displayRating = hoverRating || rating;
  const fontSize = size === 'sm' ? '0.875rem' : size === 'lg' ? '1.5rem' : '1.125rem';

  function handleClick(star) {
    if (!readonly && onChange) onChange(star);
  }

  const glyph = (i) => html`
    <i class="bi ${i <= Math.round(displayRating) ? 'bi-star-fill text-warning' : 'bi-star text-muted'}"
       style="font-size: ${fontSize};" aria-hidden="true"></i>`;

  // Read-only: one image with the rating in words (1.1.1) — five glyphs say nothing to a
  // screen reader. Interactive: a radio group of real buttons, so the rating can be given
  // with a keyboard (2.1.1) and each choice is announced (4.1.2). It used to be five <i>
  // elements with click handlers: no focus, no role, no name.
  if (readonly || !onChange) {
    return html`
      <span class="d-inline-flex align-items-center gap-1">
        <span role="img" aria-label=${t('Rated {rating} out of 5', { rating: Math.round(rating * 10) / 10 })}
              class="d-inline-flex align-items-center gap-1">
          ${[1, 2, 3, 4, 5].map(glyph)}
        </span>
        ${count !== undefined && html`<span class="text-muted small ms-1">(${count})</span>`}
      </span>
    `;
  }
  return html`
    <span class="d-inline-flex align-items-center gap-1" role="radiogroup" aria-labelledby=${labelledBy}>
      ${[1, 2, 3, 4, 5].map((i) => html`
        <button type="button" role="radio" aria-checked=${i === rating ? 'true' : 'false'}
                aria-label=${t('{value} out of 5', { value: i })}
                class="btn btn-link p-0 border-0 lh-1"
                style="min-width: 24px; min-height: 24px;"
                onClick=${() => handleClick(i)}
                onMouseEnter=${() => setHoverRating(i)}
                onMouseLeave=${() => setHoverRating(0)}
                onFocus=${() => setHoverRating(i)}
                onBlur=${() => setHoverRating(0)}>
          ${glyph(i)}
        </button>
      `)}
    </span>
  `;
});


// =========================================================================
// Wishlist membership: ONE fetch for the whole page.
//
// Which products are saved is a property of the SESSION, not of a card — but every
// product card mounts its own WishlistButton, and each one asked the server for the
// entire wishlist on mount, so opening a 24-product grid fired 24 identical
// `GET /shop/api/wishlist` calls in the same tick. They share one promise instead;
// the first button to mount starts the request and the rest await it.
//
// The cache is dropped whenever something changes the list, and each change is
// announced on the bus so the OTHER buttons for that same product (a grid card and
// the detail page's own button) follow the toggle without re-asking the server.
// =========================================================================
let wishlistVariantsPromise = null;

function wishlistVariantIds() {
  if (!wishlistVariantsPromise) {
    wishlistVariantsPromise = api('/shop/api/wishlist', { quiet: true }).then(data =>
      new Set(((data && data.items) || []).map(item => item.variant_id))
    );
  }
  return wishlistVariantsPromise;
}

// Record a local change and tell every mounted button about it. Kept in the cached set
// so a later mount (a lazily-rendered card) sees the toggle without another round trip.
function wishlistChanged(variantId, inWishlist) {
  if (wishlistVariantsPromise) {
    wishlistVariantsPromise = wishlistVariantsPromise.then(ids => {
      if (inWishlist) ids.add(variantId);
      else ids.delete(variantId);
      return ids;
    });
  }
  bus.emit('wishlist:updated', { variantId, inWishlist });
}

// Something changed the list by ITEM id (the wishlist page's own rows), so which variants
// are saved is no longer known — drop the cache and let the next mount re-read it.
function wishlistInvalidate() {
  wishlistVariantsPromise = null;
}


// =========================================================================
// Shop browsing — filter in place, and load more instead of paging.
//
// Progressive enhancement over markup that already works. Every facet is a real link and the
// numbered pager is a real pager, so with no JS the catalogue is fully navigable; this makes
// the same URLs resolve without a full page load. That ordering matters: the previous grid
// reloaded the entire page — chrome, sidebar and all — for every checkbox tick, which is the
// single most dated thing about browsing it.
//
// Not a registry component: it enhances server-rendered regions wherever they appear rather
// than mounting into one placeholder, and it must also survive its own DOM swaps.
// =========================================================================
(function shopBrowse() {
  if (typeof document === 'undefined') return;

  const SCOPE = '[data-shop-browse]';
  let inflight = null;

  function region() { return document.querySelector(SCOPE); }

  async function fetchInto(url, { append = false } = {}) {
    const host = region();
    if (!host) return;
    // A shopper clicking three facets quickly must land on the third, not on whichever
    // response happens back last.
    if (inflight) inflight.abort();
    const controller = new AbortController();
    inflight = controller;

    host.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(url, {
        signal: controller.signal,
        headers: { 'X-Requested-With': 'fetch' },
      });
      if (!response.ok) throw new Error(String(response.status));
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');

      const nextResults = doc.querySelector('[data-shop-results]');
      const results = host.querySelector('[data-shop-results]');
      if (!nextResults || !results) { window.location.href = url; return; }

      if (append) {
        results.append(...Array.from(nextResults.children));
      } else {
        results.replaceWith(nextResults);
      }

      // Everything that DESCRIBES the result set moves with it: the facets, the pager, and the
      // topbar's left half — which carries the count and the active-filter chips. Swapping only
      // the count left a shopper who had just ticked a facet with no chip and no "Clear all",
      // i.e. no way to see or undo the filter they had applied.
      //
      // The topbar's RIGHT half is deliberately left alone: it holds the search box and the
      // sort select, and replacing those would discard half-typed text and steal focus.
      //
      // The MOBILE DRAWER is swapped with them, and that one is not cosmetic. Its facet links
      // encode the query they were RENDERED against, so a drawer left standing after the first
      // tick built its next link from a URL in which that first filter did not exist — ticking
      // two attributes silently kept only the last one. It stays OPEN across the swap; only its
      // contents change.
      //
      // Two pieces of state belong to the shopper rather than the server, so they are carried
      // over by hand: which facet sections they expanded (<details> ids are stable across the
      // swap) and how far they had scrolled the drawer. Re-rendering resets both to the server's
      // defaults otherwise, which on the desktop sidebar meant a panel that collapsed itself
      // every time a box was ticked.
      const expanded = new Set(
        Array.from(document.querySelectorAll('.shop-facet[open]')).map(el => el.id).filter(Boolean)
      );
      const collapsed = new Set(
        Array.from(document.querySelectorAll('.shop-facet:not([open])')).map(el => el.id).filter(Boolean)
      );
      const drawerBody = document.querySelector('.shop-mobile-sidebar-body');
      const drawerScroll = drawerBody ? drawerBody.scrollTop : 0;

      for (const selector of ['.shop-sidebar', '.shop-mobile-sidebar', '.shop-topbar-left', '[data-shop-pagination]']) {
        const from = doc.querySelector(selector);
        const to = document.querySelector(selector);
        if (from && to) to.replaceWith(from);
        else if (!from && to) to.remove();
      }

      for (const facet of document.querySelectorAll('.shop-facet')) {
        if (expanded.has(facet.id)) facet.open = true;
        else if (collapsed.has(facet.id)) facet.open = false;
      }
      const nextDrawerBody = document.querySelector('.shop-mobile-sidebar-body');
      if (nextDrawerBody) nextDrawerBody.scrollTop = drawerScroll;

      const nextHost = region();
      const source = doc.querySelector(SCOPE);
      if (nextHost && source) {
        nextHost.dataset.page = source.dataset.page || '1';
        nextHost.dataset.totalPages = source.dataset.totalPages || '1';
      }

      // Islands inside the replaced markup (wishlist buttons, quick-add, the price slider)
      // are hydrated by the framework's MutationObserver, so nothing is re-registered here.
      // Not while the drawer is open: the shopper is looking at the filter panel, and scrolling
      // the page behind it is motion they did not ask for and cannot see the point of.
      const drawerOpen = document.querySelector('[data-shop-filters-overlay].open');
      if (!append && !drawerOpen) window.scrollTo({ top: 0, behavior: 'smooth' });
    } catch (error) {
      if (error.name === 'AbortError') return;
      // Never strand the shopper on a half-updated page: fall back to the navigation the
      // link would have done anyway.
      window.location.href = url;
    } finally {
      if (inflight === controller) inflight = null;
      const current = region();
      if (current) current.removeAttribute('aria-busy');
    }
  }

  function isFacetLink(el) {
    return el.closest('.shop-sidebar, .shop-active-filters, .shop-category-tree, .shop-facet');
  }

  document.addEventListener('click', event => {
    const link = event.target.closest('a[href]');
    if (!link || !region()) return;
    // Let the browser handle anything that isn't a plain left-click navigation to our own shop.
    if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0) return;
    if (link.target && link.target !== '_self') return;
    const url = new URL(link.href, location.href);
    if (url.origin !== location.origin || !url.pathname.startsWith('/shop')) return;

    const pager = link.closest('[data-shop-pagination]');
    if (pager) {
      event.preventDefault();
      history.pushState({}, '', url);
      fetchInto(url.href);
      return;
    }
    if (isFacetLink(link)) {
      event.preventDefault();
      history.pushState({}, '', url);
      fetchInto(url.href);
    }
  });

  // Back/forward must undo a filter, not leave the previous results on screen.
  window.addEventListener('popstate', () => {
    if (region()) fetchInto(location.href);
  });
})();


// =========================================================================
// Storefront DOM enhancements
//
// Small behaviours attached to markup the SERVER renders: the mobile filter drawer, the sort
// control, and the sticky buy bar. They used to live in `onclick=`/`onchange=` attributes and
// an inline <script> in the Jinja templates, which put JS in the one layer a theme is expected
// to override — retitle a button and you silently take its behaviour with it.
//
// They are enhancements rather than islands on purpose: each one toggles a class or follows a
// URL on markup a theme owns and restyles. Mounting an island there would replace that markup
// with markup from this file (the registry clears the node before rendering), taking it out of
// the theme's hands for no gain.
//
// Everything binds on `document` so it survives shopBrowse replacing the grid, the facets and
// the pager on every filter click — a listener bound to those nodes directly would be thrown
// away with the first swap.
// =========================================================================
(function shopControls() {
  if (typeof document === 'undefined') return;

  const OVERLAY = '[data-shop-filters-overlay]';

  function overlay() { return document.querySelector(OVERLAY); }

  function setFiltersOpen(open) {
    const el = overlay();
    if (!el) return;
    el.classList.toggle('open', open);
    for (const button of document.querySelectorAll('[data-shop-filters-open]')) {
      button.setAttribute('aria-expanded', open ? 'true' : 'false');
    }
  }

  document.addEventListener('click', event => {
    if (event.target.closest('[data-shop-filters-open]')) { setFiltersOpen(true); return; }
    if (event.target.closest('[data-shop-filters-close]')) { setFiltersOpen(false); return; }
    // The backdrop is the overlay element ITSELF; a click that landed on the drawer sitting
    // inside it is a click on the filters, not a dismissal.
    if (event.target.matches(OVERLAY)) setFiltersOpen(false);
  });

  // The drawer is a modal dialog, so Escape has to close it — otherwise a keyboard user who
  // opens the filters has no way back out to the results.
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    const el = overlay();
    if (el && el.classList.contains('open')) setFiltersOpen(false);
  });

  // Sort: every option's value IS the URL for that ordering, so choosing one navigates.
  // A full navigation rather than a soft one, because the sort control lives in the half of
  // the topbar shopBrowse deliberately leaves alone (it also holds the search box).
  document.addEventListener('change', event => {
    const select = event.target.closest('[data-shop-sort]');
    if (select && select.value) window.location.href = select.value;
  });
})();


// =========================================================================
// Sticky buy bar (product page, phones)
//
// Revealed only once the real picker has been scrolled PAST. CSS keeps the bar off desktop;
// this keeps it out of the way until the shopper has lost sight of the way to buy.
// =========================================================================
(function productBuyBar() {
  if (typeof document === 'undefined') return;
  const bar = document.getElementById('productBuyBar');
  const picker = document.getElementById('productBuyAnchor');
  if (!bar || !picker || !('IntersectionObserver' in window)) return;

  const cta = bar.querySelector('.btn-add-cart');
  const footer = document.querySelector('footer');
  let pastPicker = false, atFooter = false, release = null;

  // The bar takes the bottom edge, so it claims that space while it is on screen — the
  // live-chat launcher floats above it instead of landing on the CTA, and the claim is
  // given back the moment the bar hides so nothing else keeps clearing a bar that is gone.
  function apply() {
    const show = pastPicker && !atFooter;
    bar.classList.toggle('is-visible', show);
    bar.setAttribute('aria-hidden', show ? 'false' : 'true');
    if (show && !release) release = bottomChrome.claim(bar, { order: 0 });
    else if (!show && release) { release(); release = null; }
  }

  new IntersectionObserver(entries => {
    // "Not intersecting" ALONE is also true of a picker the shopper simply has not reached
    // yet, which put the bar on screen the instant the page loaded, covering the product
    // before anyone had scrolled anywhere. So it must have gone past the TOP of the viewport.
    const entry = entries[0];
    pastPicker = !entry.isIntersecting && entry.boundingClientRect.bottom <= 0;
    apply();
  }).observe(picker);

  // The footer is the end of the page, and a bar still hovering over the address and the
  // copyright is just covering content. But it steps aside only once the footer has actually
  // reached IT — not the moment the first footer pixel appears, which on a page with a tall
  // footer took the bar away while there was still half a screen of content above it. Hence a
  // measured comparison rather than a plain "is the footer visible": the threshold is the
  // bar's own height, which the safe-area inset makes device-dependent.
  let lastHeight = 64;
  function footerReached() {
    if (!footer) return false;
    if (bar.offsetHeight) lastHeight = bar.offsetHeight;   // 0 while hidden — remember the last real one
    return footer.getBoundingClientRect().top <= window.innerHeight - lastHeight;
  }
  let queued = false;
  function onScroll() {
    if (queued) return;
    queued = true;
    requestAnimationFrame(() => { queued = false; atFooter = footerReached(); apply(); });
  }
  window.addEventListener('scroll', onScroll, { passive: true });
  window.addEventListener('resize', onScroll, { passive: true });

  // The CTA is a link to the picker for a product that has options to choose. When there is
  // nothing to choose it becomes a real add-to-cart, driven through the AddToCart island so
  // stock limits, quantity and variant resolution stay in ONE place — the bar never posts to
  // the cart itself. Until that island reports in, the link behaviour is what is on screen,
  // so a page whose JS is still loading degrades to scrolling rather than to a dead button.
  if (cta) {
    let buyable = false;
    const scrollLabel = cta.textContent.trim();
    const addLabel = cta.dataset.labelAdd || scrollLabel;

    bus.on('product:buyable', state => {
      buyable = !!state.canAdd;
      cta.textContent = state.added ? (cta.dataset.labelAdded || addLabel) : (buyable ? addLabel : scrollLabel);
      cta.classList.toggle('is-busy', !!state.loading);
    });
    // The href STAYS on either path — it keeps the control a real, focusable link, and it is
    // what runs if the click lands before the island has reported (or if its JS never does).
    // An out-of-stock product simply never becomes buyable: the picker is where the shopper
    // finds out why, and where a pre-order or notify-me option would live.

    cta.addEventListener('click', e => {
      if (!buyable) return;          // plain anchor — let the browser jump to the picker
      e.preventDefault();
      bus.emit('product:add');
    });
  }
})();


// =========================================================================
// ProductPrice Component
//
// The product page's ONE price. It used to be printed twice — once by the template under the
// title, and again by AddToCart under the variant picker — which on a product whose variants
// are priced differently showed two different numbers at once and read as a mistake.
//
// The template renders the default variant's price inside this island as server markup, so it
// is correct before any JS runs and search engines see a real figure. Once AddToCart hydrates
// it broadcasts the selected variant's pair on the bus and this takes over, so choosing a
// variant updates the price where the shopper is already looking.
// =========================================================================
registry.component('ProductPrice', function ProductPrice({
  price = 0, listPrice = 0, currency = null, currencySymbol = '$', varies = false,
}) {
  const [pair, setPair] = useState({ price, listPrice, varies });

  useEffect(() => {
    // A concrete selection is never a range, so "From" drops away the moment one is made.
    return bus.on('product:price', p => setPair({ ...p, varies: false }));
  }, []);

  const cur = currency || currencySymbol;
  // Decided the same way the server decides it: strictly lower, and only once both figures
  // round to something different at the currency's own precision.
  const discounted = pair.listPrice > 0
    && formatPrice(pair.price, cur) !== formatPrice(pair.listPrice, cur)
    && pair.price < pair.listPrice;

  return html`
    <span class="product-price product-price-lg">
      ${pair.varies ? html`<span class="product-price-from">${t('From')}</span> ` : ''}
      ${formatPrice(pair.price, cur)}
    </span>
    ${discounted
      ? html`<span class="product-price-original">${formatPrice(pair.listPrice, cur)}</span>`
      : ''}
  `;
});


// =========================================================================
// QuickAdd Component
// Add-to-basket straight from a product card.
//
// `variantId` is the server's judgement that this product offers the shopper no choice —
// exactly one sellable variant and no configurator. When it is null the product needs a
// decision (a size, a colour, options), and this renders a link to the page rather than
// picking one on the shopper's behalf. The cart endpoint refuses a bare product id for the
// same reason, so there is no shape of this component that could add the wrong thing.
// =========================================================================
registry.component('QuickAdd', function QuickAdd({ variantId = null, url = '/shop' }) {
  const [state, setState] = useState('idle'); // idle | loading | added

  // An ICON, not a labelled bar. The bar covered a third of every product photo and was too
  // large to keep on touch at all, so phones had no quick-add whatever. The icon sits in the
  // corner opposite the wishlist heart and survives at any width.
  //
  // The two states keep different icons because they mean different things: a cart adds, a
  // sliders icon opens the product to choose a size or colour. Collapsing both into one cart
  // icon would promise an add that cannot happen. The wording lives in the label and tooltip,
  // where a screen reader and a hovering pointer both get it.
  if (!variantId) {
    return html`
      <a class="product-card-action" href=${url} title=${t('Choose options')}
         aria-label=${t('Choose options')} onClick=${e => e.stopPropagation()}>
        <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="4" x2="4" y1="21" y2="14"/><line x1="4" x2="4" y1="10" y2="3"/><line x1="12" x2="12" y1="21" y2="12"/><line x1="12" x2="12" y1="8" y2="3"/><line x1="20" x2="20" y1="21" y2="16"/><line x1="20" x2="20" y1="12" y2="3"/><line x1="2" x2="6" y1="14" y2="14"/><line x1="10" x2="14" y1="8" y2="8"/><line x1="18" x2="22" y1="16" y2="16"/></svg>
      </a>
    `;
  }

  async function add(e) {
    // The whole card is a link to the product page; adding must not navigate.
    e.preventDefault();
    e.stopPropagation();
    if (state !== 'idle') return;
    setState('loading');
    // `quiet` because the failure is presented below with a title ("Could not add to
    // cart"). Without it `api` shows the bare message first and the shopper gets the
    // same sentence twice, stacked.
    const result = await api('/shop/api/cart/add', {
      method: 'POST',
      body: { variant_id: variantId, quantity: 1 },
      quiet: true,
    });
    // `api` resolves on failure, so success has to be checked, not assumed.
    if (result && result.error) {
      setState('idle');
      toast.error(result.error, t('Could not add to cart'));
      return;
    }
    setState('added');
    bus.emit('cart:updated');
    setTimeout(() => setState('idle'), 2000);
  }

  const label = state === 'added' ? t('Added') : state === 'loading' ? t('Adding…') : t('Add to cart');
  return html`
    <button type="button" class=${`product-card-action${state === 'added' ? ' is-done' : ''}`}
            onClick=${add} disabled=${state !== 'idle'} title=${label} aria-label=${label}>
      ${state === 'added'
        ? html`<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"><path d="M20 6 9 17l-5-5"/></svg>`
        : html`<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="21" r="1"/><circle cx="19" cy="21" r="1"/><path d="M2.05 2.05h2l2.66 12.42a2 2 0 0 0 2 1.58h9.78a2 2 0 0 0 1.95-1.57l1.65-7.43H5.12"/></svg>`}
    </button>
  `;
});


// =========================================================================
// WishlistButton Component
// Heart icon toggle for adding/removing from wishlist
// =========================================================================
registry.component('WishlistButton', function WishlistButton({ productId, variantId, showLabel = false }) {
  const [inWishlist, setInWishlist] = useState(false);
  const [loading, setLoading] = useState(false);

  const id = variantId || productId;

  useEffect(() => {
    let mounted = true;
    // Shared across every button on the page — see wishlistVariantIds above.
    wishlistVariantIds().then(ids => {
      if (mounted) setInWishlist(ids.has(id));
    });
    const unsubscribe = bus.on('wishlist:updated', change => {
      if (mounted && change && change.variantId === id) setInWishlist(change.inWishlist);
    });
    return () => {
      mounted = false;
      unsubscribe();
    };
  }, [id]);

  async function toggle() {
    setLoading(true);
    const next = !inWishlist;
    const result = await api(next ? '/shop/api/wishlist/add' : '/shop/api/wishlist/remove', {
      method: 'POST',
      body: { variant_id: id },
    });
    if (!(result && result.error)) {
      setInWishlist(next);
      wishlistChanged(id, next);
    }
    setLoading(false);
  }

  return html`
    <button class="btn-wishlist ${inWishlist ? 'active' : ''} ${showLabel ? '' : 'btn-wishlist-icon'}"
            onClick=${toggle} disabled=${loading} aria-busy=${loading}
            title=${inWishlist ? t('Remove from wishlist') : t('Add to wishlist')}>
      <i class="bi ${inWishlist ? 'bi-heart-fill' : 'bi-heart'}"></i>
      ${showLabel && html`<span>${inWishlist ? t('In Wishlist') : t('Wishlist')}</span>`}
    </button>
  `;
});


// =========================================================================
// WishlistActions Component
// Per-row footer for the wishlist page: "Add to Cart" (move to cart) + "Remove".
// Replaces the old inline onclick+fetch+location.reload(): posts through the
// framework `api`, reports via `toast`, notifies the header cart over the
// framework `bus` (`cart:updated`, which CartWidget/CartPage subscribe to), and
// removes just this card in place (revealing the server-rendered empty state
// when the last item goes) instead of a full page reload.
// =========================================================================
registry.component('WishlistActions', function WishlistActions({ itemId, addLabel = null, removeLabel = null }) {
  const rootRef = useRef(null);
  const [busy, setBusy] = useState(false);

  // Drop this item's card; if it was the last one, swap the grid for the
  // (already server-rendered, translated) empty state.
  function removeCard() {
    const card = rootRef.current && rootRef.current.closest('.wishlist-col');
    if (card) card.remove();
    const grid = document.getElementById('wishlist-grid');
    if (grid && grid.querySelectorAll('.wishlist-col').length === 0) {
      grid.style.display = 'none';
      const empty = document.getElementById('wishlist-empty');
      if (empty) empty.style.display = '';
    }
  }

  async function moveToCart() {
    if (busy) return;
    setBusy(true);
    const result = await api('/shop/api/wishlist/move-to-cart', { method: 'POST', body: { item_id: itemId }, quiet: true });
    if (result && result.error) {
      toast.error(result.error);
      setBusy(false);
      return;
    }
    toast.success(t('Added to cart'));
    bus.emit('cart:updated');
    wishlistInvalidate();
    removeCard();
  }

  async function remove() {
    if (busy) return;
    setBusy(true);
    const result = await api('/shop/api/wishlist/remove', { method: 'POST', body: { item_id: itemId }, quiet: true });
    if (result && result.error) {
      toast.error(result.error);
      setBusy(false);
      return;
    }
    wishlistInvalidate();
    removeCard();
  }

  return html`
    <div ref=${rootRef} class="product-card-footer" style="display: flex; flex-direction: column; gap: 0.5rem;">
      <button class="btn btn-primary btn-sm w-100" onClick=${moveToCart} disabled=${busy} aria-busy=${busy}>
        <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="margin-right: 4px;"><circle cx="8" cy="21" r="1"/><circle cx="19" cy="21" r="1"/><path d="M2.05 2.05h2l2.66 12.42a2 2 0 0 0 2 1.58h9.78a2 2 0 0 0 1.95-1.57l1.65-7.43H5.12"/></svg>
        ${addLabel || t('Add to Cart')}
      </button>
      <button class="btn btn-outline-danger btn-sm w-100" onClick=${remove} disabled=${busy} aria-busy=${busy}>
        ${removeLabel || t('Remove')}
      </button>
    </div>
  `;
});


// =========================================================================
// AddToCart Component
// Variant selector + quantity + add to cart button
// =========================================================================
registry.component('AddToCart', function AddToCart({ productId, variants = [], attributes = [], configurationRules = [], basePrice = 0, compact = false, currencySymbol = '$', currency = null, showPrices = true, signInUrl = '/login?next=/shop' }) {
  const configurable = attributes.length > 0;
  // Non-configurable: pre-select a real variant (the first available, else the first) so a
  // price and a valid selection always show — never an empty/ambiguous state.
  const [selectedVariant, setSelectedVariant] = useState(
    () => configurable ? null : (variants.find(v => v.available) || variants[0] || null)
  );
  // Configurable state: attributeId -> valueId, and valueId -> custom text.
  // Seed a default selection from a real variant so the page opens on a complete, correctly
  // priced combination instead of "nothing chosen" (which would show the bare base price).
  // Only seed when a single existing variant covers EVERY attribute — a partial default
  // (e.g. a made-to-order product whose Never/custom options aren't part of any variant)
  // could imply a combination that doesn't exist, so those are left for the shopper.
  const [selectedValues, setSelectedValues] = useState(() => {
    if (!configurable) return {};
    const valToAttr = {};
    attributes.forEach(a => (a.values || []).forEach(v => { valToAttr[v.id] = a.id; }));
    const withValues = variants.filter(v => Array.isArray(v.valueIds) && v.valueIds.length);
    const def = withValues.find(v => v.available) || withValues[0];
    if (!def) return {};
    const sel = {};
    def.valueIds.forEach(vid => { const aid = valToAttr[vid]; if (aid != null) sel[aid] = vid; });
    return attributes.every(a => sel[a.id] != null) ? sel : {};
  });
  const [customTexts, setCustomTexts] = useState({});
  const [quantity, setQuantity] = useState(1);
  const [loading, setLoading] = useState(false);
  const [added, setAdded] = useState(false);

  // The active variant for stock/availability checks (non-configurable path).
  const activeVariant = selectedVariant || (variants.length === 1 ? variants[0] : null);
  const maxQty = activeVariant && activeVariant.maxQty != null ? activeVariant.maxQty : null;
  const outOfStock = !configurable && activeVariant && !activeVariant.available && !activeVariant.allowPreorder;

  // Flatten value lookup and compute the live configured price + selection completeness.
  const valueById = {};
  attributes.forEach(a => (a.values || []).forEach(v => { valueById[v.id] = { ...v, attributeId: a.id }; }));
  const chosenValueIds = attributes.map(a => selectedValues[a.id]).filter(Boolean);
  const allChosen = configurable && attributes.every(a => selectedValues[a.id]);
  // Any chosen custom value must have non-empty text.
  const customComplete = chosenValueIds.every(vid => {
    const v = valueById[vid];
    return !v || !v.isCustom || (customTexts[vid] || '').trim();
  });

  // Resolve a complete selection to a concrete, already-generated variant (when the chosen
  // values ARE its full value set). This is the eagerly-generated case: pricing, stock and
  // the add-to-cart id come straight from that variant. Products where the combination isn't
  // materialised (Dynamic/Never/custom) find no match and fall back to server resolution.
  function matchVariant(valueIds) {
    const want = valueIds.map(Number);
    return variants.find(v =>
      Array.isArray(v.valueIds) && v.valueIds.length === want.length &&
      v.valueIds.every(id => want.includes(Number(id)))
    ) || null;
  }
  const matchedVariant = allChosen && customComplete ? matchVariant(chosenValueIds) : null;
  const configuredOutOfStock = matchedVariant && !matchedVariant.available && !matchedVariant.allowPreorder;
  const configuredPrice = configurable
    ? (matchedVariant
        ? matchedVariant.price
        : basePrice + chosenValueIds.reduce((sum, vid) => sum + (valueById[vid] ? valueById[vid].priceExtra : 0), 0))
    : 0;

  // The price the shopper is currently looking at, and what it was reduced from. Published to
  // the ProductPrice island in the page header rather than drawn here: the page showed this
  // figure twice — once under the title and again under the picker — and on a product whose
  // variants are priced differently the two disagreed on screen.
  //
  // A configured combination with no materialised variant has no list price of its own (the
  // server prices it at add-to-cart), so it reports its payable figure as both and simply
  // renders without a strikethrough rather than inventing one.
  const shownPrice = configurable ? configuredPrice : (activeVariant ? activeVariant.price : 0);
  const shownListPrice = configurable
    ? (matchedVariant ? matchedVariant.listPrice : configuredPrice)
    : (activeVariant ? activeVariant.listPrice : 0);

  useEffect(() => {
    if (!showPrices) return;
    bus.emit('product:price', { price: shownPrice, listPrice: shownListPrice });
  }, [shownPrice, shownListPrice, showPrices]);

  // The sticky buy bar on phones mirrors this island rather than duplicating it. It is told
  // whether the current selection can be added outright — a product with attributes has to be
  // configured first, so there the bar stays a link back up to the picker — and it adds by
  // asking US to, so stock limits, quantity and variant resolution have exactly one owner.
  // `compact` cards are grid tiles, and there is no sticky bar on a grid.
  const canAddDirect = !compact && !configurable && !!activeVariant && !outOfStock;
  useEffect(() => {
    if (compact) return;
    bus.emit('product:buyable', { canAdd: canAddDirect, loading, added });
    if (!canAddDirect) return;
    return bus.on('product:add', () => { if (!loading) addToCart(); });
  }, [canAddDirect, loading, added, quantity, activeVariant]);

  // Tell the ProductGallery which image to show for the current selection. Fires on mount
  // (the default variant) and whenever the resolved variant changes — the gallery swaps to
  // the variant image, or reverts to the product image when the variant has none.
  const imageVariant = configurable ? matchedVariant : activeVariant;
  const imageVariantKey = imageVariant ? imageVariant.id : null;
  useEffect(() => {
    if (compact) return;  // grid cards have no gallery to drive
    bus.emit('variant:image', {
      image: imageVariant && imageVariant.image ? imageVariant.image : null,
      variantId: imageVariantKey,
    });
  }, [imageVariantKey]);

  // Why a value cannot be picked right now, or '' if it can.
  //
  // Only `Forbids` rules reach the browser, and only the half that a PARTIAL selection can
  // settle: once every value in `when` is chosen, nothing in `then` can become choosable
  // again. `Requires` ("you must also pick one of these") is not a reason to grey anything
  // out — an unfinished selection is not a wrong one — so it and reachability stay on the
  // server and are enforced when the line is added.
  //
  // The rule's own `name` is the reason shown, because it was written for a shopper: "The
  // sport lid has no flat face, so it cannot be engraved."
  function blockedReason(attributeId, valueId) {
    // What the selection WOULD be — this attribute's current pick is replaced, not added to.
    const would = Object.keys(selectedValues)
      .filter(key => String(key) !== String(attributeId))
      .map(key => selectedValues[key])
      .concat([valueId]);
    for (const rule of configurationRules) {
      if (!rule.then.includes(valueId)) continue;
      if (rule.when.every(id => would.includes(id))) return rule.name || '';
    }
    return '';
  }

  function pickValue(attributeId, valueId) {
    if (blockedReason(attributeId, valueId)) return;
    setSelectedValues(prev => ({ ...prev, [attributeId]: valueId }));
  }

  // A choice made BEFORE the rule's condition was met has to give way, or the shopper is
  // left holding a combination the server will refuse with no control to undo it: pick the
  // engraving first, then the sport lid, and the engraving is silently still there.
  useEffect(() => {
    const conflicted = Object.keys(selectedValues).find(
      key => blockedReason(key, selectedValues[key])
    );
    if (conflicted !== undefined) {
      setSelectedValues(prev => {
        const next = { ...prev };
        delete next[conflicted];
        return next;
      });
    }
  }, [selectedValues, configurationRules]);

  // Buy now = add, then go straight to checkout. It belongs HERE and not on a grid card,
  // because it commits the shopper to a specific variant and quantity — which only this
  // screen knows. `checkout` is threaded through the same add so there is one code path and
  // no chance of the two disagreeing about what "add" means.
  // Straight to checkout with what is on screen. Rendered only while the item can actually
  // be bought — out of stock or an incomplete choice disables it for the same reason it
  // disables Add to Cart, because it IS Add to Cart plus a redirect.
  //
  // Note for anyone editing the markup below: these templates are `htm`, not JSX. `{/* … */}`
  // is not a comment there, it is text, and it renders to the shopper — this very note did,
  // in a paragraph between the two buttons.
  async function buyNow() {
    await addToCart({ checkout: true });
  }

  async function addToCart({ checkout = false } = {}) {
    setLoading(true);
    try {
      let body;
      if (configurable) {
        if (!allChosen || !customComplete || configuredOutOfStock) { setLoading(false); return; }
        // A resolved concrete variant adds straight by id; otherwise the server resolves
        // (or creates) the variant from the chosen values.
        body = matchedVariant
          ? { variant_id: matchedVariant.id, quantity }
          : {
              product_id: productId,
              value_ids: chosenValueIds,
              custom_values: customTexts,
              quantity,
            };
      } else {
        const variantId = activeVariant ? activeVariant.id : null;
        if (!variantId) { setLoading(false); return; }
        body = { variant_id: variantId, quantity };
      }
      const result = await api('/shop/api/cart/add', { method: 'POST', body });
      // `api` resolves on failure, so success has to be checked, not assumed.
      if (result && result.error) { setLoading(false); return; }
      bus.emit('cart:updated');
      if (checkout) {
        // Stay in the loading state through the navigation — flipping to "Added!" for a
        // frame before the page changes reads as a second, separate thing happening.
        window.location.href = '/shop/checkout';
        return;
      }
      setAdded(true);
      setTimeout(() => setAdded(false), 2000);
    } catch (e) {
      // Error handling
    }
    setLoading(false);
  }

  if (compact) {
    // Compact card button can't configure — link through to the product page.
    if (configurable) {
      return html`<a class="btn btn-primary btn-sm" href="/shop/product/${productId}" aria-label=${t('Choose options')}><i class="bi bi-sliders" aria-hidden="true"></i></a>`;
    }
    return html`
      <button class="btn btn-primary btn-sm" onClick=${addToCart} disabled=${loading || added || outOfStock} aria-busy=${loading}
        aria-label=${added ? t('Added to cart') : t('Add to cart')}>
        ${/* While adding, aria-busy swaps this icon for the shared spinner. */
          added ? html`<i class="bi bi-check-lg"></i>` : html`<i class="bi bi-cart-plus"></i>`}
      </button>
    `;
  }

  // --- Configurable: attribute selector (swatches / pills / select / radio) ---
  function renderValue(attr, v) {
    const selected = selectedValues[attr.id] === v.id;
    // Unavailable because of a configuration rule, with the rule's own sentence as the
    // reason. Disabled rather than hidden: a shopper who cannot see the option cannot tell
    // whether it does not exist or their other choices ruled it out, and the second is
    // something they can act on by changing them.
    const blocked = blockedReason(attr.id, v.id);
    // De-emphasised by OPACITY, not by colour. This sits inside a button that changes its
    // fill and its foreground on hover and when selected, and `text-muted` is an absolute
    // grey (Bootstrap sets it !important, and themes override it to --theme-text_muted, also
    // !important) — so it kept its own colour while the button turned grey underneath it and
    // the price vanished. Opacity is relative to whatever the button's text colour currently
    // is, so the delta stays legible in every state.
    const priceTag = v.priceExtra ? html` <span class="small" style="opacity:.75;">+${formatPrice(v.priceExtra, currency || currencySymbol)}</span>` : '';
    if (attr.displayType === 'Color') {
      return html`
        <button key=${v.id} type="button" title=${blocked || v.name}
                onClick=${() => pickValue(attr.id, v.id)} disabled=${!!blocked}
                class="config-swatch ${selected ? 'selected' : ''} ${blocked ? 'is-unavailable' : ''}"
                style="width:34px;height:34px;border-radius:50%;border:2px solid ${selected ? 'var(--theme-primary, #111)' : 'var(--theme-surface, #ccc)'};background:${v.htmlColor || '#eee'};cursor:${blocked ? 'not-allowed' : 'pointer'};padding:0;outline-offset:2px;opacity:${blocked ? 0.35 : 1};"></button>
      `;
    }
    if (attr.displayType === 'Pills') {
      // Its own class, NOT the button utilities. An option chip is a segmented control, and
      // `btn-primary` is every theme's hero call-to-action — business paints it with
      // `var(--theme-gradient) !important`, so a three-word toggle came out wearing the full
      // gradient-and-glow treatment. `btn-outline-secondary` is the opposite problem: no
      // theme styles it at all, so the unselected chip fell through to Bootstrap's defaults
      // and rendered as bare text with no chip around it.
      return html`
        <button key=${v.id} type="button" onClick=${() => pickValue(attr.id, v.id)}
                disabled=${!!blocked} title=${blocked || ''}
                class="ec-option ${selected ? 'is-selected' : ''} ${blocked ? 'is-unavailable' : ''}">
          ${v.name}${priceTag}
        </button>
      `;
    }
    // Radio (default)
    return html`
      <label key=${v.id} class="d-flex align-items-center gap-2 ${blocked ? 'ec-option-unavailable' : ''}"
             title=${blocked || ''} style="cursor:${blocked ? 'not-allowed' : 'pointer'};">
        <input type="radio" name="attr-${attr.id}" value=${v.id} disabled=${!!blocked}
               checked=${selected} onChange=${() => pickValue(attr.id, v.id)} />
        <span>${v.name}${priceTag}</span>
        ${blocked && html`<span class="small ec-option-reason">${blocked}</span>`}
      </label>
    `;
  }

  // Prices withheld until sign-in: the whole buy block is replaced, not just the figure.
  // Every branch below prices something — variant labels, per-option "+ extra" tags, the
  // configured total — and adding to a cart is how a shopper would reach a price anyway,
  // so one prompt stands in for all of it. Placed after every hook, never between them.
  if (!showPrices) {
    return html`
      <div class="d-flex flex-column align-items-start gap-2">
        ${priceLocked(signInUrl, true)}
        <a class="btn btn-primary" href=${signInUrl}>
          <i class="bi bi-box-arrow-in-right me-2"></i>${t('Sign in to buy')}
        </a>
      </div>
    `;
  }

  if (configurable) {
    return html`
      <div>
        ${attributes.map(attr => html`
          <div class="mb-3" key=${attr.id}>
            <div class="fw-bold mb-2">${attr.name}</div>
            ${attr.displayType === 'Select'
              ? html`
                <select class="form-select shop-form-input" value=${selectedValues[attr.id] || ''}
                        onChange=${e => pickValue(attr.id, Number(e.target.value))}>
                  <option value="" disabled>${t('Choose {name}…', { name: attr.name })}</option>
                  ${attr.values.map(v => {
                    // A native <option> carries no tooltip, so the reason goes in the label.
                    const why = blockedReason(attr.id, v.id);
                    return html`<option value=${v.id} disabled=${!!why}>${v.name}${v.priceExtra ? ` (+${formatPrice(v.priceExtra, currency || currencySymbol)})` : ''}${why ? ` — ${why}` : ''}</option>`;
                  })}
                </select>`
              : html`<div class="d-flex flex-wrap gap-2 ${attr.displayType === 'Radio' ? 'flex-column' : ''}">${attr.values.map(v => renderValue(attr, v))}</div>`
            }
            ${attr.values.map(v => (
              selectedValues[attr.id] === v.id && v.isCustom
                ? html`<input key=${'c' + v.id} type="text" class="form-control mt-2" placeholder=${t('Enter your {name}…', { name: attr.name })}
                              value=${customTexts[v.id] || ''}
                              onInput=${e => setCustomTexts(prev => ({ ...prev, [v.id]: e.target.value }))} />`
                : ''
            ))}
          </div>
        `)}

<div class="product-actions">
          <${registry.component('QuantitySelector')} value=${quantity} onChange=${setQuantity}
             max=${matchedVariant && matchedVariant.maxQty != null ? matchedVariant.maxQty : null} />
          <button type="button" class="btn-add-cart" onClick=${addToCart}
                  disabled=${loading || added || !allChosen || !customComplete || configuredOutOfStock} aria-busy=${loading}>
            ${configuredOutOfStock
              ? t('Out of Stock')
              : added
                ? html`<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"><path d="M20 6 9 17l-5-5"/></svg>${t('Added')}`
                : loading
                  ? t('Adding…')
                  : html`<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="21" r="1"/><circle cx="19" cy="21" r="1"/><path d="M2.05 2.05h2l2.66 12.42a2 2 0 0 0 2 1.58h9.78a2 2 0 0 0 1.95-1.57l1.65-7.43H5.12"/></svg>${t('Add to Cart')}`
            }
          </button>
          ${!(configuredOutOfStock) && html`
            <button type="button" class="btn-shop-secondary" onClick=${buyNow}
                    disabled=${loading || added || !allChosen || !customComplete || configuredOutOfStock} aria-busy=${loading}>
              ${t('Buy now')}
            </button>
          `}
        </div>
        ${!allChosen && html`<p class="text-muted small mt-2">${t('Select an option for each attribute.')}</p>`}
        ${matchedVariant && matchedVariant.allowPreorder && configuredOutOfStock === false && !matchedVariant.available && html`
          <p class="text-muted small mt-2"><i class="bi bi-clock me-1"></i>${t('This item is available for pre-order.')}</p>
        `}
      </div>
    `;
  }

  // --- Non-configurable: existing whole-variant radio ---
  return html`
    <div>
      ${variants.length > 1 && html`
        <div class="mb-3">
          <div class="fw-bold mb-2">${t('Variant')}</div>
          <div class="d-flex flex-column gap-2">
            ${variants.map(v => html`
              <label key=${v.id} class="d-flex align-items-center gap-2" style="cursor: ${v.available ? 'pointer' : 'default'}; opacity: ${v.available ? '1' : '0.45'};">
                <input type="radio" name="variant-${productId}" value=${v.id}
                       checked=${selectedVariant && selectedVariant.id === v.id}
                       disabled=${!v.available}
                       onChange=${() => v.available && setSelectedVariant(v)} />
                <span>
                  ${v.name}${v.price ? html` <span class="text-muted">— ${formatPrice(v.price, currency || currencySymbol)}</span>` : ''}
                  ${!v.available ? html` <span class="text-muted small">(${t('Out of stock')})</span>` : ''}
                </span>
              </label>
            `)}
          </div>
        </div>
      `}

<div class="product-actions">
          ${!outOfStock && activeVariant && html`<${registry.component('QuantitySelector')} value=${quantity} onChange=${setQuantity} max=${maxQty} />`}
          <button type="button" class="btn-add-cart" onClick=${addToCart}
                  disabled=${loading || added || outOfStock || (!selectedVariant && variants.length > 1)} aria-busy=${loading}>
            ${outOfStock
              ? t('Out of Stock')
              : added
                ? html`<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"><path d="M20 6 9 17l-5-5"/></svg>${t('Added')}`
                : loading
                  ? t('Adding…')
                  : html`<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="21" r="1"/><circle cx="19" cy="21" r="1"/><path d="M2.05 2.05h2l2.66 12.42a2 2 0 0 0 2 1.58h9.78a2 2 0 0 0 1.95-1.57l1.65-7.43H5.12"/></svg>${t('Add to Cart')}`
            }
          </button>
          ${!(outOfStock) && html`
            <button type="button" class="btn-shop-secondary" onClick=${buyNow}
                    disabled=${loading || added || outOfStock || (!selectedVariant && variants.length > 1)} aria-busy=${loading}>
              ${t('Buy now')}
            </button>
          `}
        </div>

      ${activeVariant && activeVariant.allowPreorder && !outOfStock && html`
        <p class="text-muted small mt-2">
          <i class="bi bi-clock me-1"></i>${t('This item is available for pre-order.')}
        </p>
      `}
    </div>
  `;
});


// =========================================================================
// ProductGallery Component
// Thumbnails, zoom and the variant's picture — around a main picture the SERVER draws.
//
// The main <img> is the page's LCP element and lives outside this island (`mainId`), so it is
// never wiped and redrawn: that redraw was a blank frame and a jump to a different box on every
// product page. This island changes that same <img> in place, and only once the next picture
// has loaded — a thumbnail click or a variant pick never shows an empty frame either.
// =========================================================================
registry.component('ProductGallery', function ProductGallery({ mainId, images = [], productName = '' }) {
  // Each entry carries the renditions the gallery shows: `thumb` (filmstrip), `src`/`srcset`
  // (main slot), `full` (zoom overlay). Entry 0 is the picture the server drew.
  const [activeIndex, setActiveIndex] = useState(0);
  const [zoomed, setZoomed] = useState(false);
  // Image pushed by the variant selector (AddToCart). Overrides the gallery selection until
  // the shopper clicks a thumbnail. Null → show the normal gallery image.
  const [variantSrc, setVariantSrc] = useState(null);
  const shownRef = useRef(images[0] ? images[0].src : null);

  useEffect(() => bus.on('variant:image', payload => {
    const src = payload && payload.image ? payload.image : null;
    setVariantSrc(src);
    if (src) setActiveIndex(0);  // a variant image takes over the main slot
  }), []);

  function selectThumb(i) {
    setVariantSrc(null);  // an explicit thumbnail pick wins over the variant image
    setActiveIndex(i);
  }

  const activeImage = variantSrc
    ? { src: variantSrc, srcset: '', full: variantSrc, alt: productName }
    : (images[activeIndex] || null);

  // Swap the server's <img> to the active picture — after it has loaded, so the old one stays
  // on screen meanwhile. A variant whose picture IS the product's (a product's only variant
  // mirrors its image) is the same address, and nothing happens.
  useEffect(() => {
    const box = mainId ? document.getElementById(mainId) : null;
    const img = box ? box.querySelector('img') : null;
    if (!img || !activeImage || activeImage.src === shownRef.current) return;
    shownRef.current = activeImage.src;
    const next = new Image();
    if (activeImage.srcset) { next.sizes = img.sizes; next.srcset = activeImage.srcset; }
    next.src = activeImage.src;
    const show = () => {
      if (shownRef.current !== activeImage.src) return;  // a later pick overtook this one
      img.srcset = activeImage.srcset || '';
      img.src = activeImage.src;
      img.alt = activeImage.alt || productName;
    };
    (next.decode ? next.decode() : Promise.resolve()).then(show, show);
  }, [activeImage && activeImage.src]);

  // The main picture opens the zoom, by click or by keyboard.
  useEffect(() => {
    const box = mainId ? document.getElementById(mainId) : null;
    if (!box) return;
    box.setAttribute('role', 'button');
    box.setAttribute('tabindex', '0');
    box.setAttribute('aria-label', t('Enlarge image'));
    const open = () => setZoomed(true);
    const onKey = (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); } };
    box.addEventListener('click', open);
    box.addEventListener('keydown', onKey);
    return () => { box.removeEventListener('click', open); box.removeEventListener('keydown', onKey); };
  }, [mainId]);

  // Mount overlay directly on document.body to escape any ancestor stacking context
  useEffect(() => {
    if (!zoomed || !activeImage) return;
    const close = () => setZoomed(false);

    const overlay = document.createElement('div');
    overlay.style.cssText = 'position:fixed;inset:0;z-index:2147483647;background:rgba(0,0,0,0.92);display:flex;align-items:center;justify-content:center;cursor:zoom-out;';

    const img = document.createElement('img');
    // The one place the source image is genuinely warranted — and it is fetched only once
    // someone has clicked to zoom, never as part of the page load.
    img.src = activeImage.full || activeImage.src;
    img.alt = activeImage.alt || productName;
    img.style.cssText = 'width:90vw;height:90vh;object-fit:contain;cursor:default;';
    img.onclick = (e) => e.stopPropagation();

    const closeBtn = document.createElement('button');
    closeBtn.style.cssText = 'position:absolute;top:1rem;right:1rem;background:rgba(255,255,255,0.15);border:1px solid rgba(255,255,255,0.3);color:#fff;width:2.5rem;height:2.5rem;border-radius:50%;font-size:1.5rem;line-height:1;cursor:pointer;display:flex;align-items:center;justify-content:center;';
    closeBtn.textContent = '×';
    closeBtn.setAttribute('aria-label', t('Close'));
    closeBtn.onclick = (e) => { e.stopPropagation(); close(); };

    overlay.appendChild(img);
    overlay.appendChild(closeBtn);
    overlay.onclick = close;
    document.body.appendChild(overlay);
    document.body.style.overflow = 'hidden';

    const onKey = (e) => { if (e.key === 'Escape') close(); };
    document.addEventListener('keydown', onKey);

    return () => {
      document.body.removeChild(overlay);
      document.body.style.overflow = '';
      document.removeEventListener('keydown', onKey);
    };
  }, [zoomed]);

  if (images.length < 2) return null;

  // Each thumbnail shimmers in its own square until its picture has loaded.
  return html`
    <div class="product-gallery-thumbs">
      ${images.map((img, i) => {
        const active = !variantSrc && i === activeIndex;
        return html`
          <button key=${i} type="button"
                  class=${`product-gallery-thumb ff-skeleton-media${active ? ' is-active' : ''}`}
                  aria-label=${img.alt || productName} aria-pressed=${active ? 'true' : 'false'}
                  onClick=${() => selectThumb(i)}>
            <img src=${img.thumb || img.src} alt="" loading="lazy" decoding="async" />
          </button>`;
      })}
    </div>
  `;
});


// =========================================================================
// CartWidget Component
// Header mini-cart: badge + dropdown preview
// =========================================================================
registry.component('CartWidget', function CartWidget() {
  const [count, setCount] = useState(0);
  const [items, setItems] = useState([]);
  const [open, setOpen] = useState(false);
  const dropdownRef = useRef(null);

  // How many things are in the cart, defined ONCE.
  //
  // The badge used to be written by two requests with two different definitions —
  // `/shop/api/cart/count` returns the number of product LINES, while this function summed
  // the line QUANTITIES — and whichever landed last won. A cart holding two products and
  // three units therefore showed "2" on one page and "3" on the next, with nothing to click
  // that would make them agree.
  //
  // Lines is the definition that survives: it is a whole number for a cart priced by weight
  // or length, where a quantity sum reads "3.5", and it is what the server already answers.
  function productLineCount(lines) {
    return (lines || []).filter(l => (l.display_type || 'Product') === 'Product').length;
  }

  async function fetchCart() {
    try {
      // The header badge refreshes itself on every page. A failure here is nothing the
      // shopper asked for and nothing they can act on, so it must not raise a toast on
      // page load — the same reason `/shop/api/cart/count` answers 0 instead of refusing.
      const data = await api('/shop/api/cart', { quiet: true });
      setItems(data.lines || []);
      setCount(productLineCount(data.lines));
    } catch (e) {}
  }

  useEffect(() => {
    fetchCart();
    // The cheap endpoint answers first and paints the badge without waiting for the lines;
    // it counts the same thing, so the two agree whichever order they arrive in.
    api('/shop/api/cart/count')
      .then(d => setCount(d.count || 0))
      .catch(() => {});

    // Listen for cart updates
    const handler = () => fetchCart();
    const off = bus.on('cart:updated', handler);
    return () => off();
  }, []);

  // Close on outside click
  useEffect(() => {
    function handleClick(e) {
      if (dropdownRef.current && !dropdownRef.current.contains(e.target)) {
        setOpen(false);
      }
    }
    document.addEventListener('click', handleClick);
    return () => document.removeEventListener('click', handleClick);
  }, []);

  return html`
    <div class="cart-widget position-relative" ref=${dropdownRef}>
      <button class="cart-widget-toggle"
         onClick=${() => { if (items.length > 0) { setOpen(!open); } else { location.href = '/shop/cart'; } }}
         aria-label=${t('Shopping Cart')}
         title=${t('Shopping Cart')}>
        <svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="21" r="1"/><circle cx="19" cy="21" r="1"/><path d="M2.05 2.05h2l2.66 12.42a2 2 0 0 0 2 1.58h9.78a2 2 0 0 0 1.95-1.57l1.65-7.43H5.12"/></svg>
        ${count > 0 && html`
          <span class="cart-widget-badge">${count}</span>
        `}
      </button>

      ${open && items.length > 0 && html`
        <div class="cart-widget-dropdown">
          <div class="cart-widget-dropdown-header">
            <strong>${t('Cart')}</strong>
            <span class="text-muted">${tPlural('{count} item', '{count} items', count)}</span>
          </div>
          <div class="cart-widget-dropdown-items">
            ${items.slice(0, 5).map(item => html`
              <div key=${item.id} class="cart-widget-dropdown-item">
                ${lineThumb(item, true)}
                <div class="cart-widget-item-info">
                  <span class="cart-widget-item-name">${item.description || ''}</span>
                  <span class="cart-widget-item-qty">Qty: ${formatQuantity(item.quantity, item.uom_rounding)}${item.uom ? ` ${item.uom}` : ''}</span>
                </div>
                <span class="cart-widget-item-price">${formatPrice(item.subtotal, item.currency || item.currency_symbol || '$')}</span>
              </div>
            `)}
            ${items.length > 5 && html`
              <div class="cart-widget-dropdown-more">${tPlural('+{count} more item', '+{count} more items', items.length - 5)}</div>
            `}
          </div>
          <div class="cart-widget-dropdown-actions">
            <a href="/shop/cart" class="btn btn-primary btn-sm w-100">${t('Checkout')}</a>
          </div>
        </div>
      `}
    </div>
  `;
});


// =========================================================================
// CartPage Component
// Full cart with editable quantities, coupon, shipping
// =========================================================================
registry.component('CartPage', function CartPage({ websiteId, currencySymbol = '$', currency = null }) {
  const [cart, setCart] = useState(null);
  const [loading, setLoading] = useState(true);
  const [updatingLines, setUpdatingLines] = useState(new Set());
  const [couponCode, setCouponCode] = useState('');
  const [couponMessage, setCouponMessage] = useState('');

  async function fetchCart(silent = false) {
    if (!silent) setLoading(true);
    try {
      const data = await api('/shop/api/cart');
      setCart(data);
    } catch (e) {}
    if (!silent) setLoading(false);
  }

  useEffect(() => { fetchCart(); }, []);

  async function updateQuantity(lineId, quantity) {
    setUpdatingLines(prev => new Set([...prev, lineId]));
    await api('/shop/api/cart/update', {
      method: 'POST',
      body: { line_id: lineId, quantity },
    });
    await fetchCart(true);
    setUpdatingLines(prev => { const s = new Set(prev); s.delete(lineId); return s; });
    bus.emit('cart:updated');
  }

  async function removeLine(lineId) {
    setUpdatingLines(prev => new Set([...prev, lineId]));
    await api('/shop/api/cart/remove', {
      method: 'POST',
      body: { line_id: lineId },
    });
    await fetchCart(true);
    setUpdatingLines(prev => { const s = new Set(prev); s.delete(lineId); return s; });
    bus.emit('cart:updated');
  }

  async function applyCoupon() {
    if (!couponCode.trim()) return;
    // Presented inline next to the field as `couponMessage`, so no toast on top of it.
    const result = await api('/shop/api/cart/coupon', {
      method: 'POST',
      body: { code: couponCode },
      quiet: true,
    });
    if (result.error) {
      setCouponMessage(result.error);
    } else {
      setCouponMessage(t('Coupon applied!'));
      setCouponCode('');
      fetchCart();
    }
  }

  if (loading) {
    return html`<div class="text-center py-5"><div class="spinner-border text-primary"></div></div>`;
  }

  const lines = cart && cart.lines ? cart.lines : [];

  // This island IS the cart page — the server-rendered markup behind it is only a first
  // paint. So the design lives here, in the storefront's own classes, not in Bootstrap
  // utilities: `card border-0 shadow-sm` and `table-responsive` produced a four-column grid
  // that needed a horizontal scroller on a phone and looked nothing like the rest of the shop.
  if (lines.length === 0) {
    return html`
      <div class="shop-empty">
        <div class="shop-empty-icon">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="8" cy="21" r="1"/><circle cx="19" cy="21" r="1"/><path d="M2.05 2.05h2l2.66 12.42a2 2 0 0 0 2 1.58h9.78a2 2 0 0 0 1.95-1.57l1.65-7.43H5.12"/></svg>
        </div>
        <h3>${t('Your cart is empty')}</h3>
        <p>${t('Browse our products and add items to your cart.')}</p>
        <a href="/shop" class="btn-add-cart">${t('Start Shopping')}</a>
      </div>
    `;
  }

  const cur = currency || cart?.currency || currencySymbol;
  const busy = updatingLines.size > 0;
  const amount = (width = '3.5rem') => html`<${Skeleton} inline width=${width} />`;

  return html`
    <div class="checkout-layout">
      <div class="cart-lines">
        ${lines.map(line => {
          const lineUpdating = updatingLines.has(line.id);
          return html`
          <div class="cart-line" key=${line.id}>
            ${line.url
              ? html`<a href=${line.url} class="cart-line-thumb-link">${lineThumb(line)}</a>`
              : lineThumb(line)}
            <div class="cart-line-info">
              ${line.url
                ? html`<a href=${line.url} class="cart-line-name">${line.description || ''}</a>`
                : html`<span class="cart-line-name">${line.description || ''}</span>`}
              ${line.variant_label
                ? html`<span class="cart-line-variant">${line.variant_label}</span>`
                : ''}
              <span class="cart-line-meta">
                ${formatPrice(line.unit_price, cur)}${line.uom ? ` · ${line.uom}` : ''}
              </span>
              <div class="cart-line-controls">
                <${registry.component('QuantitySelector')}
                  value=${line.quantity || 1}
                  size="sm"
                  disabled=${lineUpdating}
                  onChange=${(qty) => updateQuantity(line.id, qty)}
                />
                <button type="button" class="cart-line-remove" disabled=${lineUpdating}
                        aria-label=${t('Remove')} onClick=${() => removeLine(line.id)}>
                  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>
                  ${t('Remove')}
                </button>
              </div>
            </div>
            <span class="cart-line-amount">
              ${lineUpdating ? amount() : formatPrice(line.subtotal, cur)}
            </span>
          </div>
        `})}
      </div>

      <div class="order-summary ff-sticky">
        <div class="order-summary-title">${t('Order Summary')}</div>

        <div class="order-summary-row">
          <span class="order-summary-label">${t('Subtotal')}</span>
          ${busy ? amount() : html`<span>${formatPrice(cart.untaxed_total, cur)}</span>`}
        </div>
        ${cart.delivery_label ? html`
          <div class="order-summary-row">
            <span class="order-summary-label">${cart.delivery_label}</span>
            <span>${cart.delivery_total ? formatPrice(cart.delivery_total, cur) : t('Free')}</span>
          </div>
        ` : null}
        ${cart.discount_total ? html`
          <div class="order-summary-row" style="color: var(--theme-success)">
            <span>${t('Discount')}</span>
            <span>-${formatPrice(cart.discount_total, cur)}</span>
          </div>
        ` : null}
        ${cart.tax_total ? html`
          <div class="order-summary-row">
            <span class="order-summary-label">${t('Tax')}</span>
            <span>${formatPrice(cart.tax_total, cur)}</span>
          </div>
        ` : null}

        <div class="order-summary-row order-summary-total">
          <span>${t('Total')}</span>
          ${busy ? amount('5rem') : html`<span>${formatPrice(cart.total, cur)}</span>`}
        </div>

        <div class="cart-coupon">
          <input type="text" class="form-control shop-form-input" placeholder=${t('Coupon code')} aria-label=${t('Coupon code')}
                 value=${couponCode} onInput=${(e) => setCouponCode(e.target.value)}
                 onKeyDown=${(e) => e.key === 'Enter' && applyCoupon()} />
          <button type="button" class="btn-shop-secondary" onClick=${applyCoupon}>${t('Apply')}</button>
        </div>
        ${couponMessage && html`
          <p class="cart-coupon-message" style=${`color: var(--theme-${couponMessage.includes('applied') ? 'success' : 'danger'})`}>
            ${couponMessage}
          </p>
        `}

        <div class="order-summary-actions">
          <a href="/shop/checkout" class="btn-add-cart">${t('Proceed to Checkout')}</a>
          <a href="/shop" class="btn-shop-secondary">${t('Continue Shopping')}</a>
        </div>
      </div>
    </div>
  `;
});


// =========================================================================
// CheckoutForm Component
// Address forms + shipping method + order summary
// =========================================================================

// Module-level cache so all AddressForm instances share one country fetch
let _countriesCache = null;

function AddressForm({ value, onChange, showSaveCheckbox = false, saveChecked = true, onSaveChange, invalid = [] }) {
  const [countries, setCountries] = useState([]);
  const [states, setStates] = useState([]);
  const [loadingStates, setLoadingStates] = useState(false);

  const upd = (f) => (e) => onChange({ ...value, [f]: e.target.value });

  // A toast says WHAT is missing; the field itself has to say WHERE. `checkout-invalid`
  // is what the form scrolls to and focuses, so the marker survives even if Bootstrap's
  // `is-invalid` styling is themed away.
  const bad = (f) => (invalid.includes(f) ? ' is-invalid checkout-invalid' : '');
  // Each label names its control (WCAG 1.3.1 / 4.1.2) — the form is drawn twice on a page
  // (billing and shipping), so ids carry a per-instance prefix. `autocomplete` lets the
  // browser fill the address (1.3.5 Identify Input Purpose, 3.3.7 Redundant Entry).
  const uid = useRef(`addr-${Math.random().toString(36).slice(2, 8)}`).current;
  const fid = (f) => `${uid}-${f}`;

  useEffect(() => {
    const load = async () => {
      if (!_countriesCache) {
        const data = await api('/shop/api/countries');
        _countriesCache = data.countries || [];
      }
      setCountries(_countriesCache);
    };
    load();
  }, []);

  async function handleCountryChange(e) {
    const name = e.target.value;
    const found = countries.find(c => c.name === name);
    const countryId = found ? found.id : null;
    onChange({ ...value, country: name, _country_id: countryId, state: '' });
    if (countryId) {
      setLoadingStates(true);
      const d = await api(`/shop/api/countries/${countryId}/states`);
      setStates(d.states || []);
      setLoadingStates(false);
    } else {
      setStates([]);
    }
  }

  return html`
    <div class="row g-3">
      <div class="col-sm-6">
        <label class="shop-form-label" for=${fid('name')}>${t('Full Name')}<span class="shop-form-required" aria-hidden="true">*</span></label>
        <input id=${fid('name')} autocomplete="name" aria-required="true" aria-invalid=${invalid.includes('name') ? 'true' : undefined} type="text" class="form-control${bad('name')}" placeholder=${t('John Doe')}
               value=${value.name} onInput=${upd('name')} />
      </div>
      <div class="col-sm-6">
        <label class="shop-form-label" for=${fid('phone')}>${t('Phone')}<span class="shop-form-optional">${t('(optional)')}</span></label>
        <input id=${fid('phone')} autocomplete="tel" type="tel" class="form-control shop-form-input" placeholder="+1 (555) 000-0000"
               value=${value.phone} onInput=${upd('phone')} />
      </div>
      <div class="col-12">
        <label class="shop-form-label" for=${fid('street')}>${t('Street Address')}<span class="shop-form-required" aria-hidden="true">*</span></label>
        <input id=${fid('street')} autocomplete="address-line1" aria-required="true" aria-invalid=${invalid.includes('street') ? 'true' : undefined} type="text" class="form-control${bad('street')}" placeholder=${t('123 Main St')}
               value=${value.street} onInput=${upd('street')} />
      </div>
      <div class="col-12">
        <label class="shop-form-label" for=${fid('street2')}>${t('Apartment, suite, etc.')}<span class="shop-form-optional">${t('(optional)')}</span></label>
        <input id=${fid('street2')} autocomplete="address-line2" type="text" class="form-control shop-form-input" placeholder=${t('Apt 4B')}
               value=${value.street2} onInput=${upd('street2')} />
      </div>
      <div class="col-12">
        <label class="shop-form-label" for=${fid('country')}>${t('Country')}</label>
        <select id=${fid('country')} autocomplete="country-name" class="form-select shop-form-input" value=${value.country} onChange=${handleCountryChange}>
          <option value="">${t('Select country...')}</option>
          ${countries.map(c => html`<option key=${c.id} value=${c.name}>${c.name}</option>`)}
        </select>
      </div>
      <div class="col-md-5">
        <label class="shop-form-label" for=${fid('city')}>${t('City')}<span class="shop-form-required" aria-hidden="true">*</span></label>
        <input id=${fid('city')} autocomplete="address-level2" aria-required="true" aria-invalid=${invalid.includes('city') ? 'true' : undefined} type="text" class="form-control${bad('city')}"
               value=${value.city} onInput=${upd('city')} />
      </div>
      <div class="col-md-4">
        <label class="shop-form-label" for=${fid('state')}>${t('State / Province')}</label>
        ${(!value.country || loadingStates) ? html`
          <select id=${fid('state')} class="form-select shop-form-input" disabled>
            <option>${loadingStates ? t('Loading...') : t('Select country first')}</option>
          </select>
        ` : states.length > 0 ? html`
          <select id=${fid('state')} autocomplete="address-level1" class="form-select shop-form-input" value=${value.state} onChange=${upd('state')}>
            <option value="">${t('Select state...')}</option>
            ${states.map(s => html`<option key=${s.id} value=${s.name}>${s.name}</option>`)}
          </select>
        ` : html`
          <input id=${fid('state')} autocomplete="address-level1" type="text" class="form-control shop-form-input" placeholder=${t('State / Province')}
                 value=${value.state} onInput=${upd('state')} />
        `}
      </div>
      <div class="col-md-3">
        <label class="shop-form-label" for=${fid('zip')}>${t('ZIP / Postal Code')}</label>
        <input id=${fid('zip')} autocomplete="postal-code" type="text" class="form-control shop-form-input" placeholder="90210"
               value=${value.zip} onInput=${upd('zip')} />
      </div>
      ${showSaveCheckbox && html`
        <div class="col-12">
          <div class="form-check mt-1">
            <input class="form-check-input" type="checkbox" id="save-addr-cb"
                   checked=${saveChecked} onChange=${(e) => onSaveChange && onSaveChange(e.target.checked)} />
            <label class="form-check-label small" for="save-addr-cb">
              ${t('Save this address for future orders')}
            </label>
          </div>
        </div>
      `}
    </div>
  `;
}

function SavedAddressList({ addresses, selectedId, onSelect }) {
  return html`
    <div class="mb-3">
      ${addresses.map(addr => html`
        <div key=${addr.id}
             class="d-flex align-items-start gap-3 p-3 mb-2 rounded"
             style="cursor:pointer; border: 1px solid ${selectedId === addr.id ? 'var(--theme-primary, #1a1a1a)' : 'var(--bs-border-color, #dee2e6)'}; background: ${selectedId === addr.id ? 'color-mix(in srgb, var(--theme-primary, #1a1a1a) 5%, transparent)' : ''}; transition: border-color 0.15s;"
             onClick=${() => onSelect(addr.id)}>
          <input type="radio" class="form-check-input mt-1 flex-shrink-0"
                 checked=${selectedId === addr.id} onChange=${() => onSelect(addr.id)} />
          <div>
            <div class="fw-semibold">${addr.name}</div>
            <div class="text-muted small lh-sm">
              ${addr.street}${addr.street2 ? `, ${addr.street2}` : ''}<br/>
              ${[addr.city, addr.state, addr.zip].filter(Boolean).join(', ')}${addr.country ? `, ${addr.country}` : ''}
            </div>
          </div>
        </div>
      `)}
      <div class="d-flex align-items-center gap-3 p-3 rounded"
           style="cursor:pointer; border: 1px solid ${selectedId === 'new' ? 'var(--theme-primary, #1a1a1a)' : 'var(--bs-border-color, #dee2e6)'}; background: ${selectedId === 'new' ? 'color-mix(in srgb, var(--theme-primary, #1a1a1a) 5%, transparent)' : ''}; transition: border-color 0.15s;"
           onClick=${() => onSelect('new')}>
        <input type="radio" class="form-check-input flex-shrink-0"
               checked=${selectedId === 'new'} onChange=${() => onSelect('new')} />
        <span class="fw-semibold">${t('Use a new address')}</span>
      </div>
    </div>
  `;
}

registry.component('CheckoutForm', function CheckoutForm({
  websiteId, currencySymbol = '$', currency = null, isAuthenticated, guestCheckout,
  signInUrl = '/login?next=/shop/checkout',
  contactName = '', contactEmail = '', contactPhone = '',
  savedAddresses = [], shippingMethods = [], selectedShippingMethodId = null
}) {
  const [cart, setCart] = useState(null);
  const [loading, setLoading] = useState(true);
  const [processing, setProcessing] = useState(false);

  // A "Processing…" button must never outlive the attempt that set it.
  //
  // `handleConfirm` sets it, then hands the browser to the gateway with
  // `window.location.href`. Every way that navigation fails to complete — a URL that hangs
  // or 404s, a gateway that opens elsewhere, the buyer returning from an external payment
  // page — leaves the button disabled with no retry and no explanation.
  //
  // Two independent releases, because they cover different failures and neither covers both:
  //
  //   `pageshow`  — a restore that runs no other code (the back/forward cache). Cheap, and
  //                 the only thing that fires on that path. NOTE: a same-origin back in this
  //                 app re-fetches rather than restoring, so this is NOT the common case —
  //                 it is here for the external-gateway return, which is.
  //   the timeout — the case that has nothing to do with returning at all: the navigation
  //                 simply never happens. Nothing else can detect that, and a button frozen
  //                 on a page the buyer never left is the worst version of this bug.
  //
  // 8s is comfortably longer than a redirect that is going to work, and far shorter than a
  // shopper's patience with a dead button.
  useEffect(() => {
    const revive = () => setProcessing(false);
    window.addEventListener('pageshow', revive);
    return () => window.removeEventListener('pageshow', revive);
  }, []);

  useEffect(() => {
    if (!processing) return;
    const timer = setTimeout(() => {
      setProcessing(false);
      toast.error(t('We could not reach the payment page. Please try again.'),
                  t('Checkout did not start'));
    }, 8000);
    return () => clearTimeout(timer);
  }, [processing]);

  // Transient failures are TOASTED, not written into a banner: this page is taller than
  // the viewport, and an alert pinned above the address card is off-screen by the time the
  // buyer is at Place Order — the message it carries goes unread. `loadError` is the one
  // exception, because a cart that would not load is a STATE of the page, not an event:
  // there is nothing to check out, so it replaces the form instead of floating over it.
  const [loadError, setLoadError] = useState(null);
  const [invalidShipping, setInvalidShipping] = useState([]);
  const [invalidBilling, setInvalidBilling] = useState([]);

  // Contact info (guests only)
  const [email, setEmail] = useState(contactEmail);
  const [fullName, setFullName] = useState(contactName);
  const [phone, setPhone] = useState(contactPhone);

  // Shipping address
  const deliveryAddresses = savedAddresses.filter(a => a.is_shipping);
  const defaultShippingId = deliveryAddresses.length > 0 ? deliveryAddresses[0].id : 'new';
  const [shippingAddressId, setShippingAddressId] = useState(defaultShippingId);
  const [shippingForm, setShippingForm] = useState({
    name: contactName, phone: contactPhone,
    street: '', street2: '', city: '', state: '', zip: '', country: ''
  });

  // Billing address
  const invoiceAddresses = savedAddresses.filter(a => a.is_billing);
  const [billingSame, setBillingSame] = useState(true);
  const defaultBillingId = invoiceAddresses.length > 0 ? invoiceAddresses[0].id : 'new';
  const [billingAddressId, setBillingAddressId] = useState(defaultBillingId);
  const [billingForm, setBillingForm] = useState({
    name: contactName, phone: contactPhone,
    street: '', street2: '', city: '', state: '', zip: '', country: ''
  });

  // Shipping method. Seeded from what the CART actually carries, not from the top of
  // the list: the radio used to show the first option to everyone, so a buyer who had
  // chosen Standard Shipping came back to a page claiming Store Pickup while the summary
  // beside it still charged for Standard.
  const [selectedShipping, setSelectedShipping] = useState(selectedShippingMethodId || null);

  // Preselect the first method when the shop offers any and the buyer has not chosen. An
  // unselected radio group is not a neutral default — it is a required field the shopper has
  // to notice, and the order could be placed without one at all, arriving with no delivery
  // method and no shipping charged.
  useEffect(() => {
    if (!shippingMethods.length) return;
    const stillOffered = shippingMethods.some(m => m.id === selectedShipping);
    if (!stillOffered) chooseShipping(shippingMethods[0].id);
  }, [shippingMethods.map(m => m.id).join(','), selectedShipping]);
  const [shippingBusy, setShippingBusy] = useState(false);

  // Save address preferences (auth users only)
  const [saveShipping, setSaveShipping] = useState(true);
  const [saveBilling, setSaveBilling] = useState(true);

  useEffect(() => {
    // `api()` REPORTS a failure and returns `{error}`; it does not throw. So a `.catch()`
    // here could never run, and the resolved envelope was being assigned straight to
    // `cart` — a checkout page quoting a $0.00 total with a live Place Order button.
    api('/shop/api/cart', { quiet: true })
      .then(data => {
        if (!data || data.error) {
          setLoadError(data?.error || t('We could not load your cart. Please refresh the page.'));
        } else {
          setCart(data);
        }
        setLoading(false);
      });
  }, []);

  // Take the buyer to whatever the form is complaining about. A toast names the problem;
  // only the field can point at it, and on a page this tall the field is usually off-screen.
  useEffect(() => {
    if (!invalidShipping.length && !invalidBilling.length) return;
    const el = document.querySelector('.checkout-invalid');
    if (!el) return;
    el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    el.focus({ preventScroll: true });
  }, [invalidShipping, invalidBilling]);

  // Apply the chosen method to the cart straight away and show the repriced totals.
  // Selecting used to change this component's state only, so the summary kept quoting the
  // previous method's price right up to Place Order.
  async function chooseShipping(methodId) {
    const previous = selectedShipping;
    setSelectedShipping(methodId);
    setShippingBusy(true);
    // Same envelope trap as the initial load: on failure this used to `setCart({error})`,
    // which emptied the order summary the buyer was reading.
    const data = await api('/shop/api/cart/shipping', {
      method: 'POST',
      body: { method_id: methodId },
    });
    if (!data || data.error) {
      setSelectedShipping(previous);   // api() has already toasted the server's reason
    } else {
      setCart(data);
    }
    setShippingBusy(false);
  }

  const ADDRESS_LABELS = { name: t('Full Name'), street: t('Street Address'), city: t('City') };

  function missingAddressFields(addr) {
    return ['name', 'street', 'city'].filter(f => !String(addr[f] || '').trim());
  }

  async function handleConfirm() {
    const shipMissing = shippingAddressId === 'new' ? missingAddressFields(shippingForm) : [];
    // Billing was never checked here, so a buyer who unticked "same as shipping" and left
    // the form blank got an order carrying a nameless billing address instead of a message.
    const billingIsNew = !billingSame && (billingAddressId === 'new' || invoiceAddresses.length === 0);
    const billMissing = billingIsNew ? missingAddressFields(billingForm) : [];

    setInvalidShipping(shipMissing);
    setInvalidBilling(billMissing);

    if (shipMissing.length || billMissing.length) {
      const fields = (shipMissing.length ? shipMissing : billMissing).map(f => ADDRESS_LABELS[f]);
      toast.error(t('Please fill in {fields}.', { fields: fields.join(', ') }),
                  shipMissing.length ? t('Shipping address incomplete') : t('Billing address incomplete'));
      return;
    }
    if (!isAuthenticated && guestCheckout && !email) {
      toast.error(t('Please enter the email address your order confirmation should go to.'),
                  t('Email address is required'));
      return;
    }

    // Offered methods but none chosen: the order would be placed with no delivery method and
    // nothing charged for carriage.
    if (shippingMethods.length && !selectedShipping) {
      toast.error(t('Please choose how you would like this delivered.'),
                  t('Delivery method is required'));
      return;
    }

    setProcessing(true);

    const body = {};

    if (!isAuthenticated) {
      body.email = email;
      body.name = fullName;
      body.phone = phone;
    }

    if (isAuthenticated && shippingAddressId !== 'new') {
      body.shipping_address_id = shippingAddressId;
    } else {
      body.shipping = shippingForm;
      body.save_shipping = saveShipping;
    }

    body.billing_same_as_shipping = billingSame;
    if (!billingSame) {
      if (isAuthenticated && billingAddressId !== 'new') {
        body.billing_address_id = billingAddressId;
      } else {
        body.billing = billingForm;
        body.save_billing = saveBilling;
      }
    }

    if (selectedShipping) {
      body.shipping_method_id = selectedShipping;
    }

    // `api()` toasts the server's own sentence and returns `{error}` — reporting it again
    // in a banner showed the buyer the same refusal twice, in two different places.
    const result = await api('/shop/checkout/confirm', { method: 'POST', body });

    // The server can refuse in a way the buyer can ACT on — guest checkout is off, or that
    // email already has an account. It says so and names where to go; `api()` has already
    // toasted the sentence, so all that is left is to take them there.
    if (result && result.error && result.sign_in_url) {
      window.location.href = result.sign_in_url;
      return;
    }

    // The server answers with ONE thing: where to send the buyer. That page presents
    // whichever methods are enabled and then whatever the chosen gateway needs — a
    // hosted hand-off, an embedded card form, a QR code. The shop deliberately does no
    // gateway work of its own: when it did, it understood only hosted redirects, so an
    // embedded gateway ended here as "Unable to start payment", and it silently took
    // the first method whenever more than one was enabled.
    if (result && !result.error) {
      const url = result.url || result.redirect_url || result.checkout_url
        || (result.order_id ? `/shop/checkout/thankyou/${result.order_id}` : null);
      if (url) {
        window.location.href = url;
        return;
      }
      // Neither a destination nor a refusal: the button used to just un-press itself and
      // the buyer was left staring at a checkout that had silently done nothing.
      toast.error(t('We could not start your order. Please try again.'), t('Checkout failed'));
    }

    setProcessing(false);
  }

  if (loading) {
    return html`<div class="text-center py-5"><div class="spinner-border text-primary"></div></div>`;
  }

  if (loadError || !cart) {
    return html`
      <div class="checkout-section">
        <div class="shop-empty">
          <i class="bi bi-exclamation-triangle d-block mb-3 text-muted" style="font-size:2rem;"></i>
          <h5 class="fw-bold mb-2">${t('We could not load your cart')}</h2>
          <p class="text-muted mb-4">${loadError || t('Please try again in a moment.')}</p>
          <button class="btn-add-cart" onClick=${() => window.location.reload()}>${t('Try again')}</button>
          <a class="btn-shop-secondary" href="/shop/cart">${t('Back to cart')}</a>
        </div>
      </div>
    `;
  }

  const lines = cart?.lines || [];
  const canCheckout = isAuthenticated || guestCheckout;

  return html`
    <div class="checkout-layout">

      <!-- Left column: forms -->
      <div>

        <!-- Contact Information (guests only) -->
        ${!isAuthenticated && html`
          <div class="checkout-section">
            <div class="">
              <h2 class="checkout-section-title">${t('Contact Information')}</h2>
              <!-- Signing in leads, as a button. A returning customer who lands on a blank
                   address form has no other route back to their saved addresses, and the
                   cart follows them across sign-in — so this is the shortest path for
                   them, not an afterthought under the guest fields. -->
              <div class="checkout-signin">
                <div>
                  <strong>${t('Already have an account?')}</strong>
                  <p>${t('Sign in for your saved addresses and order history.')}</p>
                </div>
                <a class="btn-shop-secondary" href=${signInUrl}>${t('Sign in')}</a>
              </div>
              ${guestCheckout ? html`
                <div class="checkout-guest-divider"><span>${t('or continue as a guest')}</span></div>
                <div class="row g-3">
                  <div class="col-12">
                    <label class="shop-form-label" for="checkout-guest-email">${t('Email')}<span class="shop-form-required" aria-hidden="true">*</span></label>
                    <input id="checkout-guest-email" autocomplete="email" aria-required="true" type="email" class="form-control shop-form-input" placeholder=${t('you@example.com')}
                           value=${email} onInput=${(e) => setEmail(e.target.value)} />
                  </div>
                  <div class="col-sm-6">
                    <label class="shop-form-label" for="checkout-guest-name">${t('Full Name')}</label>
                    <input id="checkout-guest-name" autocomplete="name" type="text" class="form-control shop-form-input" placeholder=${t('John Doe')}
                           value=${fullName} onInput=${(e) => setFullName(e.target.value)} />
                  </div>
                  <div class="col-sm-6">
                    <label class="shop-form-label" for="checkout-guest-phone">${t('Phone')}<span class="shop-form-optional">${t('(optional)')}</span></label>
                    <input id="checkout-guest-phone" autocomplete="tel" type="tel" class="form-control shop-form-input" placeholder="+1 (555) 000-0000"
                           value=${phone} onInput=${(e) => setPhone(e.target.value)} />
                  </div>
                </div>
              ` : html`
                <p class="text-muted small mt-3 mb-0">
                  ${t('This store requires an account to place an order.')}
                </p>
              `}
            </div>
          </div>
        `}

        <!-- Shipping Address. Withheld while the visitor cannot complete this order at
             all (guest checkout is off and nobody is signed in): asking someone to type
             an address the server will refuse to use is worse than asking them to sign
             in first. -->
        ${canCheckout && html`
        <div class="checkout-section">
          <div>
            <h2 class="checkout-section-title">${t('Shipping Address')}</h2>
            ${deliveryAddresses.length > 0 && html`
              <${SavedAddressList}
                addresses=${deliveryAddresses}
                selectedId=${shippingAddressId}
                onSelect=${setShippingAddressId}
              />
            `}
            ${shippingAddressId === 'new' && html`
              <${AddressForm}
                value=${shippingForm}
                onChange=${(v) => { setShippingForm(v); if (invalidShipping.length) setInvalidShipping([]); }}
                invalid=${invalidShipping}
                showSaveCheckbox=${isAuthenticated}
                saveChecked=${saveShipping}
                onSaveChange=${setSaveShipping}
              />
            `}
          </div>
        </div>
        `}

        <!-- Billing Address -->
        ${canCheckout && html`
        <div class="checkout-section">
          <div>
            <h2 class="checkout-section-title">${t('Billing Address')}</h2>
            <div class="form-check mb-3">
              <input class="form-check-input" type="checkbox" id="billing-same"
                     checked=${billingSame} onChange=${(e) => setBillingSame(e.target.checked)} />
              <label class="form-check-label" for="billing-same">${t('Same as shipping address')}</label>
            </div>
            ${!billingSame && html`
              ${invoiceAddresses.length > 0 && html`
                <${SavedAddressList}
                  addresses=${invoiceAddresses}
                  selectedId=${billingAddressId}
                  onSelect=${setBillingAddressId}
                />
              `}
              ${(billingAddressId === 'new' || invoiceAddresses.length === 0) && html`
                <${AddressForm}
                  value=${billingForm}
                  onChange=${(v) => { setBillingForm(v); if (invalidBilling.length) setInvalidBilling([]); }}
                  invalid=${invalidBilling}
                  showSaveCheckbox=${isAuthenticated}
                  saveChecked=${saveBilling}
                  onSaveChange=${setSaveBilling}
                />
              `}
            `}
          </div>
        </div>
        `}

        <!-- Shipping Method -->
        ${canCheckout && shippingMethods.length > 0 && html`
          <div class="checkout-section">
            <div class="">
              <h2 class="checkout-section-title">${t('Shipping Method')}</h2>
              ${shippingMethods.map(method => html`
                <label key=${method.id} class="checkout-option">
                  <span class="d-flex align-items-center gap-3">
                    <input class="form-check-input" type="radio" name="shipping_method"
                           checked=${selectedShipping === method.id}
                           disabled=${shippingBusy}
                           onChange=${() => chooseShipping(method.id)} />
                    <span style="font-weight: 500;">${method.name}</span>
                  </span>
                  <span style="font-weight: 600;">${method.price == null ? '' : method.price ? formatPrice(method.price, currency || cart?.currency || currencySymbol) : t('Free')}</span>
                </label>
              `)}
            </div>
          </div>
        `}

      </div>

      <!-- Right column: order summary -->
      <div>
        <div class="order-summary ff-sticky">
          <div class="">
            <h2 class="checkout-section-title">${t('Order Summary')}</h2>
            <div class="order-summary-lines">
              ${lines.map(line => html`
                <div key=${line.id} class="order-summary-row">
                  <span class="line-media" style="font-size: var(--ec-text-sm);">
                    ${lineThumb(line, true)}
                    <span>${line.description || ''} × ${formatQuantity(line.quantity, line.uom_rounding)}${line.uom ? ` ${line.uom}` : ''}</span>
                  </span>
                  <span style="font-size: var(--ec-text-sm); white-space: nowrap;">${formatPrice(line.subtotal, currency || cart?.currency || currencySymbol)}</span>
                </div>
              `)}
            </div>

            <div class="order-summary-row">
              <span class="order-summary-label">${t('Subtotal')}</span>
              <span>${formatPrice(cart.untaxed_total, currency || cart?.currency || currencySymbol)}</span>
            </div>
            ${cart.delivery_label ? html`
              <div class="order-summary-row">
                <span class="order-summary-label">${cart.delivery_label}</span>
                <span>${cart.delivery_total ? formatPrice(cart.delivery_total, currency || cart?.currency || currencySymbol) : t('Free')}</span>
              </div>
            ` : null}
            ${cart.discount_total ? html`
              <div class="order-summary-row" style="color: var(--theme-success)">
                <span>${t('Discount')}</span>
                <span>-${formatPrice(cart.discount_total, currency || cart?.currency || currencySymbol)}</span>
              </div>
            ` : null}
            ${cart.tax_total ? html`
              <div class="order-summary-row">
                <span class="order-summary-label">${t('Tax')}</span>
                <span>${formatPrice(cart.tax_total, currency || cart?.currency || currencySymbol)}</span>
              </div>
            ` : null}
            <div class="order-summary-row order-summary-total">
              <span>${t('Total')}</span>
              <span>${formatPrice(cart.total, currency || cart?.currency || currencySymbol)}</span>
            </div>

            ${canCheckout ? html`
              <button class="btn-add-cart" style="width:100%" onClick=${handleConfirm}
                      disabled=${processing} aria-busy=${processing}>
                ${processing
                  ? t('Processing…')
                  : html`<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect width="18" height="11" x="3" y="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>${t('Place Order')}`
                }
              </button>
            ` : html`
              <!-- Guest checkout is off. A dead disabled button says nothing about why or
                   what to do next, so the summary offers the one action that works. -->
              <a class="btn-add-cart" style="width:100%" href=${signInUrl}>
${t('Sign in to place your order')}
              </a>
            `}
          </div>
        </div>
      </div>

    </div>
  `;
});


// =========================================================================
// PriceRangeSlider Component
// Dual-handle range slider for price filtering
// =========================================================================
registry.component('PriceRangeSlider', function PriceRangeSlider({
  min = 0, max = 1000, currentMin, currentMax,
  currencySymbol = '$', baseUrl = '/shop', queryString = ''
}) {
  const [localMin, setLocalMin] = useState(currentMin != null ? currentMin : min);
  const [localMax, setLocalMax] = useState(currentMax != null ? currentMax : max);
  const step = Math.max(1, Math.floor((max - min) / 100));

  function handleMinChange(e) {
    const val = Math.min(Number(e.target.value), localMax - step);
    setLocalMin(val);
  }

  function handleMaxChange(e) {
    const val = Math.max(Number(e.target.value), localMin + step);
    setLocalMax(val);
  }

  function apply() {
    const params = new URLSearchParams(queryString.replace(/^\?/, ''));
    params.set('min_price', Math.round(localMin));
    params.set('max_price', Math.round(localMax));
    params.delete('page');
    window.location.href = `${baseUrl}?${params.toString()}`;
  }

  function reset() {
    const params = new URLSearchParams(queryString.replace(/^\?/, ''));
    params.delete('min_price');
    params.delete('max_price');
    params.delete('page');
    const qs = params.toString();
    window.location.href = qs ? `${baseUrl}?${qs}` : baseUrl;
  }

  const range = max - min || 1;
  const minPct = ((localMin - min) / range) * 100;
  const maxPct = ((localMax - min) / range) * 100;

  return html`
    <div class="shop-price-slider">
      <div class="shop-price-display">
        <span>${currencySymbol}${Math.round(localMin)}</span>
        <span>${currencySymbol}${Math.round(localMax)}</span>
      </div>
      <div class="shop-range-track">
        <div class="shop-range-fill" style="left:${minPct}%;width:${maxPct - minPct}%"></div>
        <input type="range" class="shop-range-input" min=${min} max=${max}
               step=${step} value=${localMin} onInput=${handleMinChange} />
        <input type="range" class="shop-range-input" min=${min} max=${max}
               step=${step} value=${localMax} onInput=${handleMaxChange} />
      </div>
      <div class="shop-price-actions">
        <button class="shop-price-apply" onClick=${apply}>${t('Apply')}</button>
        ${(currentMin != null || currentMax != null) && html`
          <button class="shop-price-reset" onClick=${reset}>${t('Reset')}</button>
        `}
      </div>
    </div>
  `;
});


// =========================================================================
// ReviewHelpful Component
//
// The "was this helpful" vote on a published review. An island rather than markup with a
// handler on it, because casting the vote is a request that can FAIL: the previous inline
// version swallowed every failure into a bare `.catch` that only re-enabled the button, so
// a refused vote and a counted one looked identical to the shopper.
//
// The count comes back from the server rather than being incremented here — votes are
// deduplicated per signed-in customer, so a second click legitimately returns the SAME
// number, and arithmetic on the client would disagree with the figure the next page load
// prints. An anonymous visitor is refused with a "please sign in" message, which the api()
// adapter shows.
// =========================================================================
registry.component('ReviewHelpful', function ReviewHelpful({ reviewId, count = 0, voted = false }) {
  const [helpfulCount, setHelpfulCount] = useState(count);
  const [spent, setSpent] = useState(voted);
  const [sending, setSending] = useState(false);

  async function vote() {
    if (spent || sending) return;
    setSending(true);
    const result = await api(`/shop/api/reviews/${reviewId}/helpful`, { method: 'POST' });
    setSending(false);
    // A failure has already been shown to the shopper by the api() adapter; leave the
    // button live so the vote can be retried.
    if (result.error) return;
    setHelpfulCount(result.count);
    setSpent(true);
  }

  return html`
    <button type="button" class="btn btn-outline-secondary btn-sm" style="font-size: 0.8rem;"
            disabled=${spent || sending} aria-busy=${sending}
            title=${spent ? t('You already found this helpful') : null}
            onClick=${vote}>
      <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none"
           stroke="currentColor" stroke-width="2" style="margin-right: 4px; vertical-align: -2px;">
        <path d="M7 10v12" />
        <path d="M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2h0a3.13 3.13 0 0 1 3 3.88Z" />
      </svg>
      ${t('Helpful')} (<span class="review-helpful-count">${helpfulCount}</span>)
    </button>
  `;
});


// =========================================================================
// ReviewForm Component
// Submit a product review
// =========================================================================
registry.component('ReviewForm', function ReviewForm({ productId }) {
  const [rating, setRating] = useState(0);
  const [title, setTitle] = useState('');
  const [body, setBody] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const [error, setError] = useState(null);
  const [message, setMessage] = useState('');

  async function handleSubmit(e) {
    e.preventDefault();
    if (!rating || !body.trim()) {
      setError(t('Please provide a rating and review text.'));
      return;
    }

    setSubmitting(true);
    setError(null);

    try {
      // Shown inline in the form's error slot, so no toast on top of it.
      const result = await api('/shop/api/reviews', {
        method: 'POST',
        body: { product_id: productId, rating, title, body },
        quiet: true,
      });

      if (result.error) {
        setError(result.error);
      } else {
        setSubmitted(true);
        setMessage(result.message || t('Review submitted!'));
      }
    } catch (e) {
      setError(t('Failed to submit review.'));
    }
    setSubmitting(false);
  }

  if (submitted) {
    return html`
      <div class="card border-0 shadow-sm">
        <div class="card-body text-center py-4">
          <i class="bi bi-check-circle text-success" style="font-size: 2rem;"></i>
          <p class="mt-2 mb-0">${message}</p>
        </div>
      </div>
    `;
  }

  return html`
    <div class="card border-0 shadow-sm">
      <div class="card-body">
        <h5 class="fw-bold mb-3">${t('Write a Review')}</h5>
        ${error && html`<div class="alert alert-danger py-2">${error}</div>`}
        <form onSubmit=${handleSubmit}>
          <div class="mb-3">
            <span class="shop-form-label d-block" id="review-rating-label">${t('Rating')}</span>
            <div>
              <${registry.component('StarRating')} rating=${rating} onChange=${setRating} labelledBy="review-rating-label" />
            </div>
          </div>
          <div class="mb-3">
            <label class="shop-form-label" for="review-title">${t('Title (optional)')}</label>
            <input id="review-title" type="text" class="form-control shop-form-input" placeholder=${t('Summary of your review')}
                   value=${title} onInput=${(e) => setTitle(e.target.value)} />
          </div>
          <div class="mb-3">
            <label class="shop-form-label" for="review-body">${t('Review')}</label>
            <textarea id="review-body" class="form-control shop-form-input" rows="4" placeholder=${t('Share your experience...')}
                      value=${body} onInput=${(e) => setBody(e.target.value)} required></textarea>
          </div>
          <button type="submit" class="btn btn-primary" disabled=${submitting} aria-busy=${submitting}>
            ${submitting ? t('Submitting...') : t('Submit Review')}
          </button>
        </form>
      </div>
    </div>
  `;
});


// =========================================================================
// ProductComparison Component
// Side-by-side product comparison table
// =========================================================================
registry.component('ProductComparison', function ProductComparison() {
  const [products, setProducts] = useState([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const stored = JSON.parse(localStorage.getItem('ecommerce_compare') || '[]');
    if (stored.length === 0) {
      setLoading(false);
      return;
    }

    // Fetch product details
    Promise.all(
      stored.map(id =>
        api(`/shop/api/featured?limit=100`)
          .then(data => (data.products || []).find(p => p.id === id))
      )
    ).then(results => {
      setProducts(results.filter(Boolean));
      setLoading(false);
    });
  }, []);

  function removeProduct(id) {
    const stored = JSON.parse(localStorage.getItem('ecommerce_compare') || '[]');
    const updated = stored.filter(pid => pid !== id);
    localStorage.setItem('ecommerce_compare', JSON.stringify(updated));
    setProducts(products.filter(p => p.id !== id));
  }

  function clearAll() {
    localStorage.removeItem('ecommerce_compare');
    setProducts([]);
  }

  if (loading) {
    return html`<div class="text-center py-5"><div class="spinner-border text-primary"></div></div>`;
  }

  if (products.length === 0) {
    return html`
      <div class="text-center py-5">
        <i class="bi bi-arrow-left-right display-1 text-muted d-block mb-3"></i>
        <h3 class="text-muted">${t('No products to compare')}</h3>
        <p class="text-muted">${t('Add products to compare from the product detail pages.')}</p>
        <a href="/shop" class="btn btn-primary">${t('Browse Products')}</a>
      </div>
    `;
  }

  return html`
    <div>
      <div class="d-flex justify-content-end mb-3">
        <button class="btn btn-outline-secondary btn-sm" onClick=${clearAll}>${t('Clear All')}</button>
      </div>
      <div class="table-responsive">
        <table class="table table-bordered">
          <thead>
            <tr>
              <th></th>
              ${products.map(p => html`
                <th key=${p.id} class="text-center" style="min-width: 200px;">
                  <button class="btn btn-sm btn-outline-danger float-end" onClick=${() => removeProduct(p.id)}>
                    <i class="bi bi-x"></i>
                  </button>
                  ${p.image && html`
                    <img src=${p.image} alt=${p.name} class="img-fluid rounded mb-2"
                         loading="lazy" decoding="async" style="max-height: 120px;" />
                  `}
                  <h6 class="mb-0">
                    <a href="/shop/product/${p.slug}" class="text-decoration-none text-dark">${p.name}</a>
                  </h6>
                </th>
              `)}
            </tr>
          </thead>
          <tbody>
            <tr>
              <td class="fw-bold">${t('Price')}</td>
              ${products.map(p => html`
                <td key=${p.id} class="text-center fw-bold">
                  ${p.show_price === false
                    ? priceLocked(p.sign_in_url)
                    : formatPrice(p.price)}
                </td>
              `)}
            </tr>
            <tr>
              <td class="fw-bold">${t('Rating')}</td>
              ${products.map(p => html`
                <td key=${p.id} class="text-center">
                  <${registry.component('StarRating')} rating=${p.avg_rating || 0} count=${p.review_count || 0} readonly=${true} size="sm" />
                </td>
              `)}
            </tr>
            <tr>
              <td class="fw-bold">${t('Description')}</td>
              ${products.map(p => html`
                <td key=${p.id} class="small">${p.short_description || '-'}</td>
              `)}
            </tr>
            <tr>
              <td></td>
              ${products.map(p => html`
                <td key=${p.id} class="text-center">
                  <a href="/shop/product/${p.slug}" class="btn btn-primary btn-sm">${t('View Product')}</a>
                </td>
              `)}
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  `;
});

// Global compare helper
window.ecommerceCompare = {
  add(productId) {
    const stored = JSON.parse(localStorage.getItem('ecommerce_compare') || '[]');
    if (!stored.includes(productId) && stored.length < 4) {
      stored.push(productId);
      localStorage.setItem('ecommerce_compare', JSON.stringify(stored));
    }
  },
  remove(productId) {
    const stored = JSON.parse(localStorage.getItem('ecommerce_compare') || '[]');
    localStorage.setItem('ecommerce_compare', JSON.stringify(stored.filter(id => id !== productId)));
  },
};


// =========================================================================
// FeaturedProducts Component
// Dynamic product grid fetched from API (for section templates)
// =========================================================================
registry.component('FeaturedProducts', function FeaturedProducts({ limit = 4, columns = 4, showRating = false, currencySymbol = '$', currency = null }) {
  const [products, setProducts] = useState([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    api(`/shop/api/featured?limit=${limit}`)
      .then(data => {
        setProducts(data.products || []);
        setLoading(false);
      })
      .catch(() => setLoading(false));
  }, [limit]);

  // Renders THE product card — the same `.product-card` markup the shop grid and the
  // merchandising strips draw from `card.jinja`. This block used to be a third, independent
  // implementation built out of raw Bootstrap utilities: a different shape, a name that was an
  // underlined link, a "View" button no other card had, and — because it hardcoded
  // `background: #f8f9fa` and `.bg-light` — a white plate behind every image on every dark
  // theme, which no theme could override.
  if (loading) {
    return html`
      <div class="shop-grid" style=${`--shop-cols: ${columns}`}>
        ${Array.from({ length: columns }).map((_, i) => html`
          <div key=${i} class="product-card">
            <${Skeleton} class="product-card-image-skeleton" />
            <div class="product-card-body">
              <${Skeleton} class="ff-skeleton-text" width="70%" />
              <${Skeleton} class="ff-skeleton-text" width="40%" />
            </div>
          </div>
        `)}
      </div>
    `;
  }

  if (products.length === 0) return null;

  return html`
    <div class="shop-grid" style=${`--shop-cols: ${columns}`}>
      ${products.map(product => {
        const url = `/shop/product/${product.slug || product.id}`;
        const cur = currency || currencySymbol;
        return html`
          <a key=${product.id} href=${url} class="product-card">
            <div class=${product.image ? 'product-card-image ff-skeleton-media' : 'product-card-image'}>
              ${product.image
                ? html`<img src=${product.image} srcset=${product.image_srcset || ''}
                            sizes="(max-width: 767px) 50vw, (max-width: 1023px) 33vw, 25vw"
                            alt=${product.name} loading="lazy" decoding="async" />`
                : html`
                  <div class="product-card-placeholder">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><rect width="18" height="18" x="3" y="3" rx="2" ry="2"/><circle cx="9" cy="9" r="2"/><path d="m21 15-3.086-3.086a2 2 0 0 0-2.828 0L6 21"/></svg>
                  </div>`
              }
              ${product.discounted && product.show_price !== false
                ? html`<div class="product-badges">
                    <span class="product-badge product-badge-sale">
                      ${t('Save {percent}%', { percent: Math.round(((product.list_price - product.price) / product.list_price) * 100) })}
                    </span>
                  </div>`
                : ''}
            </div>
            <div class="product-card-body">
              <h3 class="product-card-name">${product.name}</h3>
              ${showRating && product.avg_rating > 0
                ? html`<div class="product-card-rating">
                    <${registry.component('StarRating')} rating=${product.avg_rating} count=${product.review_count} readonly=${true} size="sm" />
                  </div>`
                : ''}
              <div class="product-card-price-row">
                ${product.show_price === false
                  ? priceLocked(product.sign_in_url)
                  : html`
                    <span class="product-price">${formatPrice(product.price, cur)}</span>
                    ${product.discounted
                      ? html`<span class="product-price-original">${formatPrice(product.list_price, cur)}</span>`
                      : ''}
                  `}
              </div>
            </div>
          </a>
        `;
      })}
    </div>
  `;
});


// =========================================================================
// CategoryGrid Component
// Dynamic category grid fetched from API (for section templates)
// =========================================================================
registry.component('CategoryGrid', function CategoryGrid({ columns = 3, featuredOnly = false }) {
  const [categories, setCategories] = useState([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const params = new URLSearchParams();
    if (featuredOnly) params.set('featured', 'true');
    api(`/shop/api/categories?${params}`)
      .then(data => {
        setCategories(data.categories || []);
        setLoading(false);
      })
      .catch(() => setLoading(false));
  }, [featuredOnly]);

  if (loading) {
    return html`
      <div class="row g-4">
        ${Array.from({ length: columns }).map((_, i) => html`
          <div key=${i} class="col-md-6 col-lg-${12 / columns}">
            <div class="card h-100 border-0 shadow-sm placeholder-glow">
              <div class="card-img-top bg-light" style="height: 200px;"></div>
              <div class="card-body text-center">
                <h6 class="card-title placeholder col-8 mx-auto"></h6>
              </div>
            </div>
          </div>
        `)}
      </div>
    `;
  }

  if (categories.length === 0) return null;

  return html`
    <div class="row g-4">
      ${categories.map(cat => html`
        <div key=${cat.id} class="col-md-6 col-lg-${12 / columns}">
          <a href="/shop/category/${cat.slug}" class="text-decoration-none">
            <div class="card h-100 border-0 shadow-sm overflow-hidden">
              ${cat.image
                ? html`<img src=${cat.image} srcset=${cat.image_srcset || ''}
                             sizes="(max-width: 767px) 100vw, (max-width: 991px) 50vw, 33vw"
                             class="card-img-top" alt=${cat.name}
                             loading="lazy" decoding="async"
                             style="height: 200px; object-fit: cover;" />`
                : html`<div class="card-img-top bg-light d-flex align-items-center justify-content-center"
                             style="height: 200px;">
                    <i class=${`bi ${cat.icon || 'bi-grid'} text-muted`} style="font-size: 3rem;"></i>
                  </div>`
              }
              <div class="card-body text-center">
                <h5 class="card-title fw-bold text-dark mb-1">${cat.name}</h5>
                ${cat.description && html`<p class="card-text text-muted small">${cat.description}</p>`}
              </div>
            </div>
          </a>
        </div>
      `)}
    </div>
  `;
});

// ============================================================================
// PricelistSelector - header currency / pricelist picker
// ============================================================================

/**
 * Lets a shopper choose which pricelist — and so which currency — they browse and buy in.
 *
 * The entries are real links, not click handlers: the choice is written by the server, which
 * validates that this visitor may have that pricelist, sets the cookie, and re-prices the
 * open cart into the new currency before redirecting back. Setting a cookie here and
 * reloading (the way the language picker does) would leave the basket denominated in the
 * currency the shopper just left, and would trust a value the browser wrote.
 */
registry.component('PricelistSelector', function PricelistSelector({ options = [], currentId = null, next = '/shop' }) {
  const [isOpen, setIsOpen] = useState(false);
  const ref = useRef(null);

  useEffect(() => {
    function onClickOutside(e) {
      if (ref.current && !ref.current.contains(e.target)) setIsOpen(false);
    }
    document.addEventListener('click', onClickOutside);
    return () => document.removeEventListener('click', onClickOutside);
  }, []);

  useEffect(() => {
    function onKeyDown(e) { if (e.key === 'Escape') setIsOpen(false); }
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, []);

  // One entry is a label, not a choice — the server already withholds the props in that
  // case, so this only catches a storefront edited between render and hydration.
  if (!options || options.length < 2) return null;

  const current = options.find(o => o.id === currentId) || options[0];
  const label = current.currency || current.name;

  function switchUrl(id) {
    return `/shop/pricelist?id=${encodeURIComponent(id)}&next=${encodeURIComponent(next)}`;
  }

  return html`
    <div class="chrome-picker" ref=${ref} style="position: relative;">
      <button
        class="chrome-picker-toggle"
        onclick=${() => setIsOpen(!isOpen)}
        aria-expanded=${isOpen}
        aria-haspopup="true"
        title=${t('Select currency')}
      >
        <svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M14.5 9a2.5 2.5 0 0 0-2.5-2h-.5a2.5 2.5 0 0 0 0 5h1a2.5 2.5 0 0 1 0 5h-.5a2.5 2.5 0 0 1-2.5-2"/><path d="M12 6v12"/></svg>
        <span class="chrome-picker-code">${label}</span>
        <svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>
      </button>
      ${isOpen && html`
        <ul class="chrome-picker-dropdown" role="menu">
          ${options.map(option => html`
            <li key=${option.id}>
              <a
                class="chrome-picker-option ${option.id === current.id ? 'active' : ''}"
                href=${switchUrl(option.id)}
                role="menuitem"
              >
                ${option.currency ? `${option.symbol || ''} ${option.currency}`.trim() : option.name}
                ${option.currency && html`<span class="chrome-picker-option-note">${option.name}</span>`}
              </a>
            </li>
          `)}
        </ul>
      `}
    </div>
  `;
});
