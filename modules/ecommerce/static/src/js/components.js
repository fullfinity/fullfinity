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
 */

import {
  registry,
  useState,
  useEffect,
  useRef,
  html
} from '/core/static/src/js/framework.js';


// =========================================================================
// Helper: Format price with currency symbol
// =========================================================================
function formatPrice(amount, symbol = '$') {
  const num = parseFloat(amount) || 0;
  return `${symbol}${num.toFixed(2)}`;
}


// =========================================================================
// Helper: API fetch with JSON
// =========================================================================
async function api(url, options = {}) {
  const res = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...options.headers },
    ...options,
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  return res.json();
}


// =========================================================================
// QuantitySelector Component
// Reusable +/- quantity input
// =========================================================================
registry.component('QuantitySelector', function QuantitySelector({ value = 1, min = 1, max = null, onChange, size = 'md' }) {
  const sizeClass = size === 'sm' ? 'btn-sm' : '';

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

  const btnStyle = "background: transparent; border: 1px solid var(--ec-border, var(--bs-border-color)); color: var(--ec-text, inherit); padding: 0.375rem 0.65rem; cursor: pointer; transition: background 0.15s;";
  const inputStyle = "width: 48px; min-width: 0; text-align: center; border-top: 1px solid var(--ec-border, var(--bs-border-color)); border-bottom: 1px solid var(--ec-border, var(--bs-border-color)); border-left: none; border-right: none; outline: none; background: transparent; color: inherit; font-size: inherit;";
  return html`
    <div style="display: flex; flex-wrap: nowrap; align-items: stretch; border-radius: 0.375rem; overflow: hidden; border: 1px solid var(--ec-border, var(--bs-border-color)); width: fit-content;">
      <button style=${btnStyle} type="button" onClick=${decrement} disabled=${value <= min}>
        <i class="bi bi-dash"></i>
      </button>
      <input type="text" inputmode="numeric" pattern="[0-9]*" style=${inputStyle}
             value=${value} onInput=${handleInput} />
      <button style=${btnStyle} type="button" onClick=${increment} disabled=${max !== null && value >= max}>
        <i class="bi bi-plus"></i>
      </button>
    </div>
  `;
});


// =========================================================================
// StarRating Component
// Display or input star rating
// =========================================================================
registry.component('StarRating', function StarRating({ rating = 0, count, readonly = false, size = 'md', onChange }) {
  const [hoverRating, setHoverRating] = useState(0);
  const displayRating = hoverRating || rating;
  const fontSize = size === 'sm' ? '0.875rem' : size === 'lg' ? '1.5rem' : '1.125rem';

  function handleClick(star) {
    if (!readonly && onChange) onChange(star);
  }

  const stars = [];
  for (let i = 1; i <= 5; i++) {
    const filled = i <= Math.round(displayRating);
    stars.push(html`
      <i class="bi ${filled ? 'bi-star-fill text-warning' : 'bi-star text-muted'}"
         style="font-size: ${fontSize}; cursor: ${readonly ? 'default' : 'pointer'};"
         onClick=${() => handleClick(i)}
         onMouseEnter=${() => !readonly && setHoverRating(i)}
         onMouseLeave=${() => !readonly && setHoverRating(0)}
      ></i>
    `);
  }

  return html`
    <span class="d-inline-flex align-items-center gap-1">
      ${stars}
      ${count !== undefined && html`
        <span class="text-muted small ms-1">(${count})</span>
      `}
    </span>
  `;
});


// =========================================================================
// WishlistButton Component
// Heart icon toggle for adding/removing from wishlist
// =========================================================================
registry.component('WishlistButton', function WishlistButton({ productId, variantId, showLabel = false }) {
  const [inWishlist, setInWishlist] = useState(false);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    // Check if product is in wishlist
    fetch('/shop/api/wishlist')
      .then(r => r.json())
      .then(data => {
        const items = data.items || [];
        const found = items.some(item =>
          item.variant_id === (variantId || productId)
        );
        setInWishlist(found);
      })
      .catch(() => {});
  }, [productId, variantId]);

  async function toggle() {
    setLoading(true);
    try {
      if (inWishlist) {
        await api('/shop/api/wishlist/remove', {
          method: 'POST',
          body: { variant_id: variantId || productId },
        });
        setInWishlist(false);
      } else {
        await api('/shop/api/wishlist/add', {
          method: 'POST',
          body: { variant_id: variantId || productId },
        });
        setInWishlist(true);
      }
    } catch (e) {
      // Silently fail
    }
    setLoading(false);
  }

  return html`
    <button class="btn-wishlist ${inWishlist ? 'active' : ''} ${showLabel ? '' : 'btn-wishlist-icon'}"
            onClick=${toggle} disabled=${loading}
            title=${inWishlist ? 'Remove from wishlist' : 'Add to wishlist'}>
      <i class="bi ${inWishlist ? 'bi-heart-fill' : 'bi-heart'}"></i>
      ${showLabel && html`<span>${inWishlist ? 'In Wishlist' : 'Wishlist'}</span>`}
    </button>
  `;
});


// =========================================================================
// AddToCart Component
// Variant selector + quantity + add to cart button
// =========================================================================
registry.component('AddToCart', function AddToCart({ productId, variants = [], compact = false, currencySymbol = '$' }) {
  const [selectedVariant, setSelectedVariant] = useState(
    variants.length === 1 ? variants[0] : null
  );
  const [quantity, setQuantity] = useState(1);
  const [loading, setLoading] = useState(false);
  const [added, setAdded] = useState(false);

  // The active variant for stock/availability checks
  const activeVariant = selectedVariant || (variants.length === 1 ? variants[0] : null);
  const maxQty = activeVariant && activeVariant.maxQty != null ? activeVariant.maxQty : null;
  const outOfStock = activeVariant && !activeVariant.available && !activeVariant.allowPreorder;

  async function addToCart() {
    const variantId = activeVariant ? activeVariant.id : null;
    if (!variantId) return;

    setLoading(true);
    try {
      await api('/shop/api/cart/add', {
        method: 'POST',
        body: { variant_id: variantId, quantity },
      });
      setAdded(true);
      setTimeout(() => setAdded(false), 2000);
      window.dispatchEvent(new CustomEvent('cart:updated'));
    } catch (e) {
      // Error handling
    }
    setLoading(false);
  }

  if (compact) {
    return html`
      <button class="btn btn-primary btn-sm" onClick=${addToCart} disabled=${loading || added || outOfStock}>
        ${added
          ? html`<i class="bi bi-check-lg"></i>`
          : loading
            ? html`<i class="bi bi-hourglass-split"></i>`
            : html`<i class="bi bi-cart-plus"></i>`
        }
      </button>
    `;
  }

  return html`
    <div>
      ${variants.length > 1 && html`
        <div class="mb-3">
          <div class="fw-bold mb-2">Variant</div>
          <div class="d-flex flex-column gap-2">
            ${variants.map(v => html`
              <label key=${v.id} class="d-flex align-items-center gap-2" style="cursor: ${v.available ? 'pointer' : 'default'}; opacity: ${v.available ? '1' : '0.45'};">
                <input type="radio" name="variant-${productId}" value=${v.id}
                       checked=${selectedVariant && selectedVariant.id === v.id}
                       disabled=${!v.available}
                       onChange=${() => v.available && setSelectedVariant(v)} />
                <span>
                  ${v.name}${v.price ? html` <span class="text-muted">— ${formatPrice(v.price, currencySymbol)}</span>` : ''}
                  ${!v.available ? html` <span class="text-muted small">(Out of stock)</span>` : ''}
                </span>
              </label>
            `)}
          </div>
        </div>
      `}

      <div class="d-flex align-items-center gap-3">
        ${!outOfStock && activeVariant && html`<${registry.component('QuantitySelector')} value=${quantity} onChange=${setQuantity} max=${maxQty} />`}
        <button class="btn btn-primary" onClick=${addToCart}
                disabled=${loading || added || outOfStock || (!selectedVariant && variants.length > 1)}>
          ${outOfStock
            ? html`Out of Stock`
            : added
              ? html`<i class="bi bi-check-lg me-2"></i>Added!`
              : loading
                ? html`<i class="bi bi-hourglass-split me-2"></i>Adding...`
                : html`<i class="bi bi-cart-plus me-2"></i>Add to Cart`
          }
        </button>
      </div>

      ${activeVariant && activeVariant.allowPreorder && !outOfStock && html`
        <p class="text-muted small mt-2">
          <i class="bi bi-clock me-1"></i>This item is available for pre-order.
        </p>
      `}
    </div>
  `;
});


// =========================================================================
// ProductGallery Component
// Image gallery with thumbnails and zoom
// =========================================================================
registry.component('ProductGallery', function ProductGallery({ mainImage, images = [], productName = '' }) {
  const allImages = mainImage
    ? [{ src: mainImage, alt: productName }, ...images]
    : images;
  const [activeIndex, setActiveIndex] = useState(0);
  const [zoomed, setZoomed] = useState(false);

  const activeImage = allImages[activeIndex] || null;

  // Mount overlay directly on document.body to escape any ancestor stacking context
  useEffect(() => {
    if (!zoomed || !activeImage) return;
    const close = () => setZoomed(false);

    const overlay = document.createElement('div');
    overlay.style.cssText = 'position:fixed;inset:0;z-index:2147483647;background:rgba(0,0,0,0.92);display:flex;align-items:center;justify-content:center;cursor:zoom-out;';

    const img = document.createElement('img');
    img.src = activeImage.src;
    img.alt = activeImage.alt || productName;
    img.style.cssText = 'width:90vw;height:90vh;object-fit:contain;cursor:default;';
    img.onclick = (e) => e.stopPropagation();

    const closeBtn = document.createElement('button');
    closeBtn.style.cssText = 'position:absolute;top:1rem;right:1rem;background:rgba(255,255,255,0.15);border:1px solid rgba(255,255,255,0.3);color:#fff;width:2.5rem;height:2.5rem;border-radius:50%;font-size:1.5rem;line-height:1;cursor:pointer;display:flex;align-items:center;justify-content:center;';
    closeBtn.textContent = '×';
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
  }, [zoomed, activeImage]);

  if (allImages.length === 0) {
    return html`
      <div class="bg-light rounded d-flex align-items-center justify-content-center" style="height: 400px;">
        <i class="bi bi-image text-muted" style="font-size: 5rem;"></i>
      </div>
    `;
  }

  return html`
    <div>
      <!-- Main Image -->
      <div class="position-relative mb-3" style="cursor: zoom-in;" onClick=${() => setZoomed(true)}>
        <img src=${activeImage.src}
             alt=${activeImage.alt || productName}
             class="img-fluid rounded w-100"
             style="max-height: 500px; object-fit: contain; background: #f8f9fa;" />
      </div>

      <!-- Thumbnails -->
      ${allImages.length > 1 && html`
        <div class="d-flex gap-2 overflow-auto pb-2">
          ${allImages.map((img, i) => html`
            <img key=${i} src=${img.src} alt=${img.alt || ''}
                 class="rounded border ${i === activeIndex ? 'border-primary border-2' : 'border-light'}"
                 style="width: 70px; height: 70px; object-fit: cover; cursor: pointer;"
                 onClick=${() => setActiveIndex(i)} />
          `)}
        </div>
      `}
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

  async function fetchCart() {
    try {
      const data = await api('/shop/api/cart');
      setItems(data.lines || []);
      setCount((data.lines || []).reduce((sum, l) => sum + (l.quantity || 1), 0));
    } catch (e) {}
  }

  useEffect(() => {
    fetchCart();
    // Also fetch count separately for performance
    fetch('/shop/api/cart/count')
      .then(r => r.json())
      .then(d => setCount(d.count || 0))
      .catch(() => {});

    // Listen for cart updates
    const handler = () => fetchCart();
    window.addEventListener('cart:updated', handler);
    return () => window.removeEventListener('cart:updated', handler);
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
         aria-label="Shopping Cart"
         title="Shopping Cart">
        <svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="21" r="1"/><circle cx="19" cy="21" r="1"/><path d="M2.05 2.05h2l2.66 12.42a2 2 0 0 0 2 1.58h9.78a2 2 0 0 0 1.95-1.57l1.65-7.43H5.12"/></svg>
        ${count > 0 && html`
          <span class="cart-widget-badge">${count}</span>
        `}
      </button>

      ${open && items.length > 0 && html`
        <div class="cart-widget-dropdown">
          <div class="cart-widget-dropdown-header">
            <strong>Cart</strong>
            <span class="text-muted">${count} ${count === 1 ? 'item' : 'items'}</span>
          </div>
          <div class="cart-widget-dropdown-items">
            ${items.slice(0, 5).map(item => html`
              <div key=${item.id} class="cart-widget-dropdown-item">
                <div class="cart-widget-item-info">
                  <span class="cart-widget-item-name">${item.description || ''}</span>
                  <span class="cart-widget-item-qty">Qty: ${item.quantity || 1}</span>
                </div>
                <span class="cart-widget-item-price">${item.currency_symbol || '$'}${(item.subtotal || 0).toFixed(2)}</span>
              </div>
            `)}
            ${items.length > 5 && html`
              <div class="cart-widget-dropdown-more">+${items.length - 5} more items</div>
            `}
          </div>
          <div class="cart-widget-dropdown-actions">
            <a href="/shop/cart" class="btn btn-primary btn-sm w-100">Checkout</a>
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
registry.component('CartPage', function CartPage({ websiteId, currencySymbol = '$' }) {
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
    window.dispatchEvent(new CustomEvent('cart:updated'));
  }

  async function removeLine(lineId) {
    setUpdatingLines(prev => new Set([...prev, lineId]));
    await api('/shop/api/cart/remove', {
      method: 'POST',
      body: { line_id: lineId },
    });
    await fetchCart(true);
    setUpdatingLines(prev => { const s = new Set(prev); s.delete(lineId); return s; });
    window.dispatchEvent(new CustomEvent('cart:updated'));
  }

  async function applyCoupon() {
    if (!couponCode.trim()) return;
    const result = await api('/shop/api/cart/coupon', {
      method: 'POST',
      body: { code: couponCode },
    });
    if (result.error) {
      setCouponMessage(result.error);
    } else {
      setCouponMessage('Coupon applied!');
      setCouponCode('');
      fetchCart();
    }
  }

  if (loading) {
    return html`<div class="text-center py-5"><div class="spinner-border text-primary"></div></div>`;
  }

  const lines = cart && cart.lines ? cart.lines : [];

  if (lines.length === 0) {
    return html`
      <div class="text-center py-5">
        <i class="bi bi-cart3 display-1 text-muted d-block mb-3"></i>
        <h3 class="text-muted">Your cart is empty</h3>
        <p class="text-muted">Browse our products and add items to your cart.</p>
        <a href="/shop" class="btn btn-primary">Start Shopping</a>
      </div>
    `;
  }

  return html`
    <div class="row g-4">
      <div class="col-lg-8">
        <div class="card border-0 shadow-sm">
          <div class="card-body p-0">
            <div class="table-responsive">
              <table class="table table-borderless mb-0 align-middle">
                <thead class="bg-light">
                  <tr>
                    <th class="ps-4">Product</th>
                    <th class="text-center">Price</th>
                    <th class="text-center">Quantity</th>
                    <th class="text-end">Subtotal</th>
                    <th class="pe-4"></th>
                  </tr>
                </thead>
                <tbody>
                  ${lines.map(line => {
                    const lineUpdating = updatingLines.has(line.id);
                    return html`
                    <tr key=${line.id}>
                      <td class="ps-4">
                        <h6 class="mb-0">${line.description || ''}</h6>
                      </td>
                      <td class="text-center">${formatPrice(line.unit_price, currencySymbol)}</td>
                      <td class="text-center">
                        <${registry.component('QuantitySelector')}
                          value=${line.quantity || 1}
                          size="sm"
                          disabled=${lineUpdating}
                          onChange=${(qty) => updateQuantity(line.id, qty)}
                        />
                      </td>
                      <td class="text-end fw-bold">
                        ${lineUpdating
                          ? html`<span class="placeholder-glow placeholder-amount"><span class="placeholder col-6 rounded"></span></span>`
                          : formatPrice(line.subtotal, currencySymbol)
                        }
                      </td>
                      <td class="pe-4">
                        <button class="btn btn-outline-danger btn-sm" disabled=${lineUpdating} onClick=${() => removeLine(line.id)}>
                          <i class="bi bi-trash"></i>
                        </button>
                      </td>
                    </tr>
                  `})}
                </tbody>
              </table>
            </div>
          </div>
        </div>

      </div>

      <div class="col-lg-4">
        <div class="card border-0 shadow-sm">
          <div class="card-body">
            <h5 class="fw-bold mb-3">Order Summary</h5>
            <div class="d-flex justify-content-between mb-2">
              <span class="text-muted">Subtotal</span>
              ${updatingLines.size > 0
                ? html`<span class="placeholder-glow placeholder-amount"><span class="placeholder col-4 rounded"></span></span>`
                : html`<span>${formatPrice(cart.untaxed_total, currencySymbol)}</span>`
              }
            </div>
            ${cart.discount_total ? html`
              <div class="d-flex justify-content-between mb-2 text-success">
                <span>Discount</span>
                <span>-${formatPrice(cart.discount_total, currencySymbol)}</span>
              </div>
            ` : null}
            ${cart.tax_total ? html`
              <div class="d-flex justify-content-between mb-2">
                <span class="text-muted">Tax</span>
                <span>${formatPrice(cart.tax_total, currencySymbol)}</span>
              </div>
            ` : null}
            <!-- Coupon -->
            <div class="coupon-input mb-3">
              <div class="input-group input-group-sm">
                <input type="text" class="form-control" placeholder="Coupon code"
                       value=${couponCode} onInput=${(e) => setCouponCode(e.target.value)}
                       onKeyDown=${(e) => e.key === 'Enter' && applyCoupon()} />
                <button class="btn btn-outline-secondary" onClick=${applyCoupon}>Apply</button>
              </div>
              ${couponMessage && html`
                <small class="mt-1 d-block ${couponMessage.includes('applied') ? 'text-success' : 'text-danger'}">
                  ${couponMessage}
                </small>
              `}
            </div>
            <hr />
            <div class="d-flex justify-content-between mb-3">
              <span class="fw-bold">Total</span>
              ${updatingLines.size > 0
                ? html`<span class="placeholder-glow placeholder-amount"><span class="placeholder col-5 rounded fs-5"></span></span>`
                : html`<span class="fw-bold fs-5">${formatPrice(cart.total, currencySymbol)}</span>`
              }
            </div>
            <a href="/shop/checkout" class="btn btn-primary w-100 mb-2">
              Proceed to Checkout
            </a>
            <a href="/shop" class="btn btn-outline-primary w-100">
              Continue Shopping
            </a>
          </div>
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

function AddressForm({ value, onChange, showSaveCheckbox = false, saveChecked = true, onSaveChange }) {
  const [countries, setCountries] = useState([]);
  const [states, setStates] = useState([]);
  const [loadingStates, setLoadingStates] = useState(false);

  const upd = (f) => (e) => onChange({ ...value, [f]: e.target.value });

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
        <label class="form-label">Full Name <span class="text-danger">*</span></label>
        <input type="text" class="form-control" placeholder="John Doe"
               value=${value.name} onInput=${upd('name')} />
      </div>
      <div class="col-sm-6">
        <label class="form-label">Phone <span class="text-muted fw-normal">(optional)</span></label>
        <input type="tel" class="form-control" placeholder="+1 (555) 000-0000"
               value=${value.phone} onInput=${upd('phone')} />
      </div>
      <div class="col-12">
        <label class="form-label">Street Address <span class="text-danger">*</span></label>
        <input type="text" class="form-control" placeholder="123 Main St"
               value=${value.street} onInput=${upd('street')} />
      </div>
      <div class="col-12">
        <label class="form-label">Apartment, suite, etc. <span class="text-muted fw-normal">(optional)</span></label>
        <input type="text" class="form-control" placeholder="Apt 4B"
               value=${value.street2} onInput=${upd('street2')} />
      </div>
      <div class="col-12">
        <label class="form-label">Country</label>
        <select class="form-select" value=${value.country} onChange=${handleCountryChange}>
          <option value="">Select country...</option>
          ${countries.map(c => html`<option key=${c.id} value=${c.name}>${c.name}</option>`)}
        </select>
      </div>
      <div class="col-md-5">
        <label class="form-label">City <span class="text-danger">*</span></label>
        <input type="text" class="form-control"
               value=${value.city} onInput=${upd('city')} />
      </div>
      <div class="col-md-4">
        <label class="form-label">State / Province</label>
        ${(!value.country || loadingStates) ? html`
          <select class="form-select" disabled>
            <option>${loadingStates ? 'Loading...' : 'Select country first'}</option>
          </select>
        ` : states.length > 0 ? html`
          <select class="form-select" value=${value.state} onChange=${upd('state')}>
            <option value="">Select state...</option>
            ${states.map(s => html`<option key=${s.id} value=${s.name}>${s.name}</option>`)}
          </select>
        ` : html`
          <input type="text" class="form-control" placeholder="State / Province"
                 value=${value.state} onInput=${upd('state')} />
        `}
      </div>
      <div class="col-md-3">
        <label class="form-label">ZIP / Postal Code</label>
        <input type="text" class="form-control" placeholder="90210"
               value=${value.zip} onInput=${upd('zip')} />
      </div>
      ${showSaveCheckbox && html`
        <div class="col-12">
          <div class="form-check mt-1">
            <input class="form-check-input" type="checkbox" id="save-addr-cb"
                   checked=${saveChecked} onChange=${(e) => onSaveChange && onSaveChange(e.target.checked)} />
            <label class="form-check-label small" for="save-addr-cb">
              Save this address for future orders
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
             style="cursor:pointer; border: 1px solid ${selectedId === addr.id ? 'var(--theme-primary, #4f46e5)' : 'var(--bs-border-color, #dee2e6)'}; background: ${selectedId === addr.id ? 'color-mix(in srgb, var(--theme-primary, #4f46e5) 5%, transparent)' : ''}; transition: border-color 0.15s;"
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
           style="cursor:pointer; border: 1px solid ${selectedId === 'new' ? 'var(--theme-primary, #4f46e5)' : 'var(--bs-border-color, #dee2e6)'}; background: ${selectedId === 'new' ? 'color-mix(in srgb, var(--theme-primary, #4f46e5) 5%, transparent)' : ''}; transition: border-color 0.15s;"
           onClick=${() => onSelect('new')}>
        <input type="radio" class="form-check-input flex-shrink-0"
               checked=${selectedId === 'new'} onChange=${() => onSelect('new')} />
        <span class="fw-semibold">Use a new address</span>
      </div>
    </div>
  `;
}

registry.component('CheckoutForm', function CheckoutForm({
  websiteId, currencySymbol = '$', isAuthenticated, guestCheckout,
  contactName = '', contactEmail = '', contactPhone = '',
  savedAddresses = [], shippingMethods = []
}) {
  const [cart, setCart] = useState(null);
  const [loading, setLoading] = useState(true);
  const [processing, setProcessing] = useState(false);
  const [error, setError] = useState(null);

  // Contact info (guests only)
  const [email, setEmail] = useState(contactEmail);
  const [fullName, setFullName] = useState(contactName);
  const [phone, setPhone] = useState(contactPhone);

  // Shipping address
  const deliveryAddresses = savedAddresses.filter(a => a.type === 'Delivery Address');
  const defaultShippingId = deliveryAddresses.length > 0 ? deliveryAddresses[0].id : 'new';
  const [shippingAddressId, setShippingAddressId] = useState(defaultShippingId);
  const [shippingForm, setShippingForm] = useState({
    name: contactName, phone: contactPhone,
    street: '', street2: '', city: '', state: '', zip: '', country: ''
  });

  // Billing address
  const invoiceAddresses = savedAddresses.filter(a => a.type === 'Invoice Address');
  const [billingSame, setBillingSame] = useState(true);
  const defaultBillingId = invoiceAddresses.length > 0 ? invoiceAddresses[0].id : 'new';
  const [billingAddressId, setBillingAddressId] = useState(defaultBillingId);
  const [billingForm, setBillingForm] = useState({
    name: contactName, phone: contactPhone,
    street: '', street2: '', city: '', state: '', zip: '', country: ''
  });

  // Shipping method
  const [selectedShipping, setSelectedShipping] = useState(
    shippingMethods.length > 0 ? shippingMethods[0].id : null
  );

  // Save address preferences (auth users only)
  const [saveShipping, setSaveShipping] = useState(true);
  const [saveBilling, setSaveBilling] = useState(true);

  useEffect(() => {
    api('/shop/api/cart').then(data => {
      setCart(data);
      setLoading(false);
    });
  }, []);

  async function handleConfirm() {
    const addr = shippingAddressId === 'new' ? shippingForm : null;
    if (addr && (!addr.name || !addr.street || !addr.city)) {
      setError('Please fill in the required shipping address fields (Name, Street, City).');
      return;
    }
    if (!isAuthenticated && guestCheckout && !email) {
      setError('Email address is required.');
      return;
    }

    setProcessing(true);
    setError(null);

    try {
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

      const result = await api('/shop/checkout/confirm', { method: 'POST', body });

      if (result.error) {
        setError(result.error);
        setProcessing(false);
        return;
      }

      if (result.redirect_url || result.checkout_url) {
        window.location.href = result.redirect_url || result.checkout_url;
        return;
      }

      if (result.order_id) {
        window.location.href = `/shop/checkout/thankyou/${result.order_id}`;
        return;
      }
    } catch (e) {
      setError(e.message || 'Something went wrong. Please try again.');
    }
    setProcessing(false);
  }

  if (loading) {
    return html`<div class="text-center py-5"><div class="spinner-border text-primary"></div></div>`;
  }

  const lines = cart?.lines || [];
  const canCheckout = isAuthenticated || guestCheckout;

  return html`
    <div class="row g-4">

      <!-- Left column: forms -->
      <div class="col-lg-7">
        ${error && html`<div class="alert alert-danger mb-4">${error}</div>`}

        <!-- Contact Information (guests only) -->
        ${!isAuthenticated && html`
          <div class="card border-0 shadow-sm mb-4">
            <div class="card-body">
              <h5 class="fw-bold mb-3">Contact Information</h5>
              ${guestCheckout ? html`
                <p class="text-muted small mb-3">
                  Already have an account? <a href="/portal/login?redirect=/shop/checkout">Sign in</a>
                </p>
                <div class="row g-3">
                  <div class="col-12">
                    <label class="form-label">Email <span class="text-danger">*</span></label>
                    <input type="email" class="form-control" placeholder="you@example.com"
                           value=${email} onInput=${(e) => setEmail(e.target.value)} />
                  </div>
                  <div class="col-sm-6">
                    <label class="form-label">Full Name</label>
                    <input type="text" class="form-control" placeholder="John Doe"
                           value=${fullName} onInput=${(e) => setFullName(e.target.value)} />
                  </div>
                  <div class="col-sm-6">
                    <label class="form-label">Phone <span class="text-muted fw-normal">(optional)</span></label>
                    <input type="tel" class="form-control" placeholder="+1 (555) 000-0000"
                           value=${phone} onInput=${(e) => setPhone(e.target.value)} />
                  </div>
                </div>
              ` : html`
                <p class="text-muted">
                  Please <a href="/portal/login?redirect=/shop/checkout">sign in</a> to continue.
                </p>
              `}
            </div>
          </div>
        `}

        <!-- Shipping Address -->
        <div class="card border-0 shadow-sm mb-4">
          <div class="card-body">
            <h5 class="fw-bold mb-3">Shipping Address</h5>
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
                onChange=${setShippingForm}
                showSaveCheckbox=${isAuthenticated}
                saveChecked=${saveShipping}
                onSaveChange=${setSaveShipping}
              />
            `}
          </div>
        </div>

        <!-- Billing Address -->
        <div class="card border-0 shadow-sm mb-4">
          <div class="card-body">
            <h5 class="fw-bold mb-3">Billing Address</h5>
            <div class="form-check mb-3">
              <input class="form-check-input" type="checkbox" id="billing-same"
                     checked=${billingSame} onChange=${(e) => setBillingSame(e.target.checked)} />
              <label class="form-check-label" for="billing-same">Same as shipping address</label>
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
                  onChange=${setBillingForm}
                  showSaveCheckbox=${isAuthenticated}
                  saveChecked=${saveBilling}
                  onSaveChange=${setSaveBilling}
                />
              `}
            `}
          </div>
        </div>

        <!-- Shipping Method -->
        ${shippingMethods.length > 0 && html`
          <div class="card border-0 shadow-sm mb-4">
            <div class="card-body">
              <h5 class="fw-bold mb-3">Shipping Method</h5>
              ${shippingMethods.map(method => html`
                <label key=${method.id}
                       class="d-flex align-items-center justify-content-between p-3 mb-2 rounded"
                       style="cursor:pointer; border: 1px solid ${selectedShipping === method.id ? 'var(--theme-primary, #4f46e5)' : 'var(--bs-border-color, #dee2e6)'}; background: ${selectedShipping === method.id ? 'color-mix(in srgb, var(--theme-primary, #4f46e5) 5%, transparent)' : ''}; transition: border-color 0.15s;">
                  <div class="d-flex align-items-center gap-3">
                    <input class="form-check-input" type="radio" name="shipping_method"
                           checked=${selectedShipping === method.id}
                           onChange=${() => setSelectedShipping(method.id)} />
                    <span class="fw-semibold">${method.name}</span>
                  </div>
                  <span class="fw-bold">${method.price ? formatPrice(method.price, currencySymbol) : 'Free'}</span>
                </label>
              `)}
            </div>
          </div>
        `}

      </div>

      <!-- Right column: order summary -->
      <div class="col-lg-5">
        <div class="card border-0 shadow-sm" style="position: sticky; top: 1rem;">
          <div class="card-body">
            <h5 class="fw-bold mb-3">Order Summary</h5>
            ${lines.map(line => html`
              <div key=${line.id} class="d-flex justify-content-between align-items-start mb-2 gap-2">
                <span class="text-muted small">${line.description || ''} &times; ${line.quantity || 1}</span>
                <span class="text-nowrap small">${formatPrice(line.subtotal, currencySymbol)}</span>
              </div>
            `)}
            <hr />
            <div class="d-flex justify-content-between mb-2">
              <span class="text-muted">Subtotal</span>
              <span>${formatPrice(cart.untaxed_total, currencySymbol)}</span>
            </div>
            ${cart.tax_total ? html`
              <div class="d-flex justify-content-between mb-2">
                <span class="text-muted">Tax</span>
                <span>${formatPrice(cart.tax_total, currencySymbol)}</span>
              </div>
            ` : null}
            <hr />
            <div class="d-flex justify-content-between mb-4">
              <span class="fw-bold fs-5">Total</span>
              <span class="fw-bold fs-5">${formatPrice(cart.total, currencySymbol)}</span>
            </div>
            <button class="btn btn-primary btn-lg w-100" onClick=${handleConfirm}
                    disabled=${processing || !canCheckout}>
              ${processing
                ? html`<i class="bi bi-hourglass-split me-2"></i>Processing...`
                : html`<i class="bi bi-lock-fill me-2"></i>Place Order`
              }
            </button>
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
        <button class="btn btn-primary shop-price-apply" onClick=${apply}>Apply</button>
        ${(currentMin != null || currentMax != null) && html`
          <button class="shop-price-reset" onClick=${reset}>Reset</button>
        `}
      </div>
    </div>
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
      setError('Please provide a rating and review text.');
      return;
    }

    setSubmitting(true);
    setError(null);

    try {
      const result = await api('/shop/api/reviews', {
        method: 'POST',
        body: { product_id: productId, rating, title, body },
      });

      if (result.error) {
        setError(result.error);
      } else {
        setSubmitted(true);
        setMessage(result.message || 'Review submitted!');
      }
    } catch (e) {
      setError('Failed to submit review.');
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
        <h5 class="fw-bold mb-3">Write a Review</h5>
        ${error && html`<div class="alert alert-danger py-2">${error}</div>`}
        <form onSubmit=${handleSubmit}>
          <div class="mb-3">
            <label class="form-label">Rating</label>
            <div>
              <${registry.component('StarRating')} rating=${rating} onChange=${setRating} />
            </div>
          </div>
          <div class="mb-3">
            <label class="form-label">Title (optional)</label>
            <input type="text" class="form-control" placeholder="Summary of your review"
                   value=${title} onInput=${(e) => setTitle(e.target.value)} />
          </div>
          <div class="mb-3">
            <label class="form-label">Review</label>
            <textarea class="form-control" rows="4" placeholder="Share your experience..."
                      value=${body} onInput=${(e) => setBody(e.target.value)} required></textarea>
          </div>
          <button type="submit" class="btn btn-primary" disabled=${submitting}>
            ${submitting ? 'Submitting...' : 'Submit Review'}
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
        <h3 class="text-muted">No products to compare</h3>
        <p class="text-muted">Add products to compare from the product detail pages.</p>
        <a href="/shop" class="btn btn-primary">Browse Products</a>
      </div>
    `;
  }

  return html`
    <div>
      <div class="d-flex justify-content-end mb-3">
        <button class="btn btn-outline-secondary btn-sm" onClick=${clearAll}>Clear All</button>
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
                    <img src=${p.image} alt=${p.name} class="img-fluid rounded mb-2" style="max-height: 120px;" />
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
              <td class="fw-bold">Price</td>
              ${products.map(p => html`<td key=${p.id} class="text-center fw-bold">${formatPrice(p.price)}</td>`)}
            </tr>
            <tr>
              <td class="fw-bold">Rating</td>
              ${products.map(p => html`
                <td key=${p.id} class="text-center">
                  <${registry.component('StarRating')} rating=${p.avg_rating || 0} count=${p.review_count || 0} readonly=${true} size="sm" />
                </td>
              `)}
            </tr>
            <tr>
              <td class="fw-bold">Description</td>
              ${products.map(p => html`
                <td key=${p.id} class="small">${p.short_description || '-'}</td>
              `)}
            </tr>
            <tr>
              <td></td>
              ${products.map(p => html`
                <td key=${p.id} class="text-center">
                  <a href="/shop/product/${p.slug}" class="btn btn-primary btn-sm">View Product</a>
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
registry.component('FeaturedProducts', function FeaturedProducts({ limit = 4, columns = 4, showRating = false, currencySymbol = '$' }) {
  const [products, setProducts] = useState([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    fetch(`/shop/api/featured?limit=${limit}`)
      .then(r => r.json())
      .then(data => {
        setProducts(data.products || []);
        setLoading(false);
      })
      .catch(() => setLoading(false));
  }, [limit]);

  if (loading) {
    return html`
      <div class="row g-4">
        ${Array.from({ length: columns }).map((_, i) => html`
          <div key=${i} class="col-md-6 col-lg-${12 / columns}">
            <div class="card h-100 border-0 shadow-sm placeholder-glow">
              <div class="card-img-top bg-light" style="height: 220px;"></div>
              <div class="card-body">
                <h6 class="card-title placeholder col-8"></h6>
                <p class="card-text placeholder col-6"></p>
              </div>
            </div>
          </div>
        `)}
      </div>
    `;
  }

  if (products.length === 0) return null;

  return html`
    <div class="row g-4">
      ${products.map(product => html`
        <div key=${product.id} class="col-md-6 col-lg-${12 / columns}">
          <div class="card h-100 border-0 shadow-sm">
            <a href="/shop/product/${product.slug || product.id}">
              ${product.image
                ? html`<img src=${product.image} class="card-img-top" alt=${product.name}
                             style="height: 220px; object-fit: contain; background: #f8f9fa;" />`
                : html`<div class="card-img-top bg-light d-flex align-items-center justify-content-center" style="height: 220px;">
                    <i class="bi bi-image text-muted" style="font-size: 3rem;"></i>
                  </div>`
              }
            </a>
            <div class="card-body">
              <h6 class="card-title">
                <a href="/shop/product/${product.slug || product.id}" class="text-decoration-none text-dark">
                  ${product.name}
                </a>
              </h6>
              ${showRating && product.avg_rating > 0 && html`
                <div class="mb-2">
                  <${registry.component('StarRating')} rating=${product.avg_rating} count=${product.review_count} readonly=${true} size="sm" />
                </div>
              `}
              <div class="d-flex justify-content-between align-items-center">
                <span class="fw-bold">${formatPrice(product.price, currencySymbol)}</span>
                <a href="/shop/product/${product.slug || product.id}" class="btn btn-outline-primary btn-sm">
                  View
                </a>
              </div>
            </div>
          </div>
        </div>
      `)}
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
    fetch(`/shop/api/categories?${params}`)
      .then(r => r.json())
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
                ? html`<img src=${cat.image} class="card-img-top" alt=${cat.name}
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
