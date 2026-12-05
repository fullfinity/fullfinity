/**
 * Payment island — the single portal/web payment UI.
 *
 * Exposes `window.fullfinity.payments` (a provider-mount registry), the `PaymentButton`
 * component, and `PaymentCheckout` — the standalone checkout page's surface, which
 * completes an attempt whose session the server already created (see the checkout route).
 * PaymentButton drives the whole flow: it calls action_pay_online, renders the
 * per-(gateway × method) quote picker (each with its own total incl. surcharge/discount),
 * and on selection either redirects (hosted checkout) or mounts the gateway's embedded
 * form via the registry — so core never hardcodes an SDK. Each gateway module ships its
 * own mount (e.g. payment_stripe/static/src/js/stripe_mount.js) that registers here.
 *
 *   <div data-component="PaymentButton"
 *        data-props='{"documentId": 123, "documentType": "invoices", "amount": 500.0, "currency": "USD"}'></div>
 *
 * The picker itself is `PaymentModal`, and `window.fullfinity.payments.open(selection, …)`
 * opens it imperatively for a flow that already holds a `payment_selection` payload — the
 * portal's Accept & Pay, which gets one back from the signature endpoint. That entry point
 * exists so no page ever hand-rolls a second picker: the portal had one, it had no
 * "Embedded JS" branch, and choosing Stripe Elements silently closed the modal and did
 * nothing.
 */

// Import from framework - this ensures proper ES module loading order
import {
  registry,
  useState,
  useEffect,
  useRef,
  html,
  render,
  api,
  formatMoney,
  Modal,
  t
} from '/core/static/src/js/framework.js';

(function() {

  // Payment provider registry — gateway modules register their embedded mount here so
  // the core island never hardcodes an SDK. Idempotent + order-independent: either this
  // file or a provider file may load first.
  if (window.fullfinity) {
    window.fullfinity.payments = window.fullfinity.payments || {
      _providers: {},
      register(id, impl) { this._providers[id] = impl; },
      get(id) { return this._providers[id]; },
    };
  }

  // Look up a gateway's registered embedded mount by module identifier ("payment_stripe"
  // or "stripe") and mount it into `containerId`. Returns the provider handle (with an
  // optional submit()). Shared by both islands so neither hardcodes an SDK. Throws if the
  // provider shipped no mount — the caller surfaces that as an error.
  async function mountEmbedded(moduleIdentifier, config, ctx) {
    const id = (moduleIdentifier || '').replace('payment_', '').toLowerCase();
    const registry = window.fullfinity && window.fullfinity.payments;
    const impl = registry && registry.get(id);
    if (!impl || typeof impl.mount !== 'function') {
      throw new Error(t('No embedded payment UI registered for “{id}”.', { id }));
    }
    const container = document.getElementById(ctx.containerId || 'payment-element-container');
    const handle = await impl.mount(container, config, ctx);
    window._paymentHandle = handle || null;
    return handle;
  }


  // Format an amount the way the server's money filter does — the shared `formatMoney`:
  // symbol, side and decimals from the currency, punctuation from the page's reader. Without
  // the descriptor (an older mount point) the bare currency code trails the figure, as this
  // island always did.
  function formatAmount(value, currency, currencyFormat) {
    if (!currencyFormat) return `${currency || ''} ${formatMoney(value, null)}`.trim();
    return formatMoney(value, currencyFormat);
  }


  // =========================================================================
  // PaymentModal — the picker AND the embedded form
  // =========================================================================

  /**
   * The one payment surface: per-(gateway × method) quotes with their own totals, an
   * optional editable amount, and — when the chosen gateway is "Embedded JS" — the
   * provider's inline form mounted through the registry.
   *
   * Rendered by PaymentButton, and by `payments.open()` for a caller that already holds a
   * `payment_selection` (the portal's Accept & Pay). Both get the identical flow; that is
   * the point of it being one component.
   *
   * `onClose` backs the ✕/backdrop (abandon). `footerLabel`/`onFooter` let a host give the
   * footer button a meaning of its own — the portal makes it "Accept & Pay Later", which
   * accepts the signed quote instead of throwing the signature away.
   */
  function PaymentModal(props) {
    const {
      documentId,
      documentModel = 'FinancialDocument',
      currency = '',
      currencyFormat = null,
      methods = [],
      amount: initialAmount = 0,
      maxAmount: initialMaxAmount,
      editableAmount = false,
      footerLabel = t('Cancel'),
      onFooter,
      onClose,
      // Where a chosen method is started. A signed-in payer uses the API; a customer who
      // opened the emailed document link has no session, and the page hands the
      // token-authorised endpoint for that one document instead.
      initiateUrl = '/api/online_payment/initiate',
    } = props;

    const money = (value) => formatAmount(value, currency, currencyFormat);

    const [loading, setLoading] = useState(false);
    const [error, setError] = useState(null);
    const [paymentAmount, setPaymentAmount] = useState(initialAmount);
    // Embedded (Elements) state: set after a method is chosen whose gateway is Embedded JS.
    const [embedded, setEmbedded] = useState(null);   // { module_identifier, config, reference }
    const [embeddedReady, setEmbeddedReady] = useState(false);

    const maxAmount = initialMaxAmount != null ? initialMaxAmount : initialAmount;

    // Mount the embedded provider form after its container has rendered (avoids the
    // getElementById-before-render race).
    useEffect(() => {
      if (embedded && !embeddedReady) {
        mountEmbedded(embedded.module_identifier, embedded.config, {
          amount: paymentAmount,
          currency,
          reference: embedded.reference,
          // The server's return URL for this attempt: it carries the attempt's secret, which
          // the return endpoint requires and this page has no other way to know.
          returnUrl: embedded.returnUrl,
          onError: (m) => setError(m),
          // A gateway that draws its own modal (Razorpay Checkout) reports a dismissal
          // here — without it this modal sat over an empty container after the payer
          // closed the gateway's, with no way back to the method list.
          onCancel: () => { setEmbedded(null); setEmbeddedReady(false); setLoading(false); },
        })
          .then(() => { setEmbeddedReady(true); setLoading(false); })
          .catch((e) => { setError(e.message); setLoading(false); });
      }
    }, [embedded]);

    function handleAmountChange(e) {
      const value = parseFloat(e.target.value) || 0;
      // Cap at max amount
      setPaymentAmount(Math.min(value, maxAmount));
    }

    async function selectMethod(method) {
      // Validate amount (the base; the backend folds this method's surcharge/discount).
      if (paymentAmount <= 0) {
        setError(t('Payment amount must be greater than zero.'));
        return;
      }
      if (paymentAmount > maxAmount) {
        setError(t('Payment amount cannot exceed {amount}', { amount: money(maxAmount) }));
        return;
      }

      setLoading(true);
      setError(null);

      try {
        // Initiate with the chosen (gateway, method) — the backend applies the surcharge.
        const result = await api.request(initiateUrl, {
          method: 'POST',
          body: {
            integration_id: method.integration_id,
            method_type: method.method_type,
            document_id: documentId,
            model: documentModel,
            amount: paymentAmount,
            return_path: window.location.pathname,
          },
        });

        // Redirect (hosted checkout).
        const redirectUrl = result.redirect_url || result.checkout_url;
        if (redirectUrl) {
          window.location.href = redirectUrl;
          return;
        }

        // Embedded (Elements): swap the modal to the provider form; the effect mounts it.
        if (result.integration_type === 'Embedded JS' && result.client_config) {
          setEmbedded({
            module_identifier: method.module_identifier,
            config: result.client_config,
            reference: result.reference,
            returnUrl: result.return_url,
          });
          return;  // stays loading until the mount effect completes
        }

        // Anything this modal cannot draw — a QR code to scan, a presentation added by a
        // gateway shipped after it — is finished on the checkout page, which owns every
        // presentation. Telling the customer their method "could not be started" was never
        // true: the session existed, this surface just had no way to show it.
        if (result.checkout_page_url) {
          window.location.href = result.checkout_page_url;
          return;
        }

        throw new Error(t('This payment method could not be started. Please choose another.'));
      } catch (e) {
        setError(e.message);
        setLoading(false);
        window.fullfinity?.toast?.error(e.message || t('Payment failed'));
      }
    }

    async function submitEmbedded() {
      const handle = window._paymentHandle;
      if (!handle || typeof handle.submit !== 'function') return;
      setLoading(true);
      try {
        await handle.submit();  // provider redirects to the return URL on success
      } catch (e) {
        setError(e.message || t('Payment could not be completed.'));
        setLoading(false);
      }
    }

    // One sentence whose amount is bold: translate it whole, then split around the value.
    const [amountBefore, amountAfter = ''] = t('Amount: {amount}').split('{amount}');

    function dismiss() {
      window._paymentHandle = null;
      onClose && onClose();
    }

    function footerAction() {
      window._paymentHandle = null;
      (onFooter || onClose || function() {})();
    }

    // The framework's Modal: the same dialog as every other on the site, and a fixed overlay
    // rather than the browser's top layer, so a gateway that draws its own checkout over the
    // page (Razorpay) still sits above this picker.
    return html`
      <${Modal} opened onClose=${dismiss} size=${400}
                title=${embedded ? t('Complete Payment') : (methods.length > 0 ? t('Select Payment Method') : t('Payment'))}
                footer=${html`
                  <button type="button" class="portal-btn portal-btn-secondary" onClick=${footerAction} disabled=${loading}>
                    ${footerLabel}
                  </button>`}>
            ${error && html`
              <div class="portal-sign-error" style="display: flex; margin-bottom: 1rem;">
                ${error}
              </div>
            `}

            ${embedded ? html`
              <!-- Embedded provider form (Stripe Elements etc.), mounted post-render -->
              <div id="payment-element-container" class="payment-element" style="min-height: 40px;"></div>
              ${embeddedReady && window._paymentHandle && window._paymentHandle.submit && html`
                <button
                  class="portal-btn portal-btn-primary portal-btn-block"
                  style="margin-top: 1rem;"
                  onClick=${submitEmbedded}
                  disabled=${loading} aria-busy=${loading}
                >
                  ${loading ? t('Processing...') : t('Complete Payment')}
                </button>
              `}
            ` : html`
              ${editableAmount ? html`
                <div style="margin-bottom: 1rem;">
                  <label style="display: block; margin-bottom: 0.5rem; color: var(--portal-text-muted); font-size: 0.875rem;">
                    ${t('Payment Amount')}
                  </label>
                  <div style="display: flex; align-items: center; gap: 0.5rem;">
                    <span style="font-weight: 500;">${currency}</span>
                    <input
                      type="number"
                      class="portal-input"
                      style="flex: 1; padding: 0.625rem; border: 1px solid var(--portal-border); border-radius: 6px; font-size: 1rem;"
                      value=${paymentAmount}
                      min="0.01"
                      max=${maxAmount}
                      step="0.01"
                      onInput=${handleAmountChange}
                    />
                  </div>
                  <p style="margin-top: 0.375rem; font-size: 0.75rem; color: var(--portal-text-muted);">
                    ${t('Maximum: {amount}', { amount: money(maxAmount) })}
                  </p>
                </div>
              ` : html`
                <p style="margin-bottom: 1rem; color: var(--portal-text-muted);">
                  ${amountBefore}<strong>${money(paymentAmount)}</strong>${amountAfter}
                </p>
              `}

              <!-- Per (gateway × method) — each shows its own total (incl. surcharge/discount) -->
              <div class="payment-providers" style="display: flex; flex-direction: column; gap: 0.5rem;">
                ${methods.map(m => html`
                  <button
                    key=${`${m.integration_id}-${m.method_type}`}
                    class="portal-btn portal-btn-secondary"
                    style="justify-content: space-between; align-items: center; text-align: left; padding: 0.875rem 1rem; display: flex;"
                    onClick=${() => selectMethod(m)}
                    disabled=${loading}
                  >
                    <span><i class="bi bi-credit-card" style="margin-right: 0.5rem;"></i>${m.display_name}</span>
                    <strong>${money(Number(m.total != null ? m.total : paymentAmount))}</strong>
                  </button>
                `)}
              </div>
            `}
      <//>
    `;
  }

  // Normalise a backend `payment_selection` payload into PaymentModal props. One place,
  // because both entry points receive the same payload from the same actions.
  function selectionToProps(selection) {
    const s = selection || {};
    return {
      documentId: s.document_id,
      documentModel: s.document_model || 'FinancialDocument',
      currency: s.currency || '',
      currencyFormat: s.currencyFormat || null,
      methods: s.methods && s.methods.length
        ? s.methods
        : (s.integrations || []).map(p => ({
            integration_id: p.id,
            module_identifier: p.module_identifier,
            method_type: '',
            display_name: p.display_name || p.name,
            total: s.amount,
          })),
      amount: s.amount || 0,
      maxAmount: s.max_amount != null ? s.max_amount : s.amount,
      editableAmount: !!s.editable_amount,
    };
  }

  // =========================================================================
  // PaymentCheckout — the checkout page's payment surface
  // =========================================================================

  /**
   * Completes ONE payment attempt whose gateway session the server has already created,
   * on the standalone checkout page (`/online_payment/checkout/<ref>`).
   *
   * There is no picker and no amount here: both were settled before the payer arrived —
   * by the payment link they opened, or by the staff member who ran Collect Payment for
   * them. It draws what the gateway asked for and nothing else:
   *   mode "select"   — the (gateway × method) quotes, each with the total that method
   *                     actually charges, for a payer nobody chose on behalf of. Choosing
   *                     re-points the attempt and reloads into one of the modes below.
   *   mode "embedded" — the provider's inline form, mounted through the same registry the
   *                     portal modal uses, submitted by the pay button.
   *   mode "qr"       — the code to scan, plus a watch on the attempt, because a scanned
   *                     payment is confirmed by the gateway's webhook and no event ever
   *                     reaches this browser.
   * A hosted-checkout gateway never reaches this component — the route redirects to it.
   */
  registry.component('PaymentCheckout', function(props) {
    const {
      mode = 'embedded',
      reference,
      providerName = '',
      documentLabel = '',
      amount = 0,
      currency = '',
      currencyFormat = null,
      moduleIdentifier,
      config,
      qrImageUrl,
      qrData,
      returnUrl,
      cancelUrl,
      statusUrl,
      documentUrl = '',
      methods = [],
      selectUrl,
      editableAmount = false,
      minimumAmount = 0,
      maximumAmount,
    } = props;

    const [error, setError] = useState(null);
    const [handle, setHandle] = useState(null);
    const [ready, setReady] = useState(false);
    const [busy, setBusy] = useState(false);
    const [waiting, setWaiting] = useState(mode === 'qr');
    const [dismissed, setDismissed] = useState(false);
    const [payAmount, setPayAmount] = useState(amount);
    const mountedRef = useRef(false);

    // While the payer is still typing a partial amount, the headline follows what they
    // typed; every method below then shows that amount plus its own surcharge.
    const total = formatAmount(
      mode === 'select' && editableAmount ? payAmount : amount, currency, currencyFormat,
    );

    // Mount the gateway's form once its container exists (the container is rendered by
    // this component, so the mount waits for the first paint rather than racing it).
    // Guarded: mounting a gateway twice leaves two of its instances fighting over one
    // container, and the one the pay button holds is then the one that is NOT on the page.
    useEffect(() => {
      if (mode !== 'embedded' || mountedRef.current) return;
      mountedRef.current = true;
      mountEmbedded(moduleIdentifier, config, {
        amount,
        currency,
        reference,
        returnUrl,
        containerId: 'payment-element-container',
        onError: (m) => setError(m),
        // A gateway whose embedded UI is its OWN modal (Razorpay Checkout) opens on mount
        // and hands back no submit handle, so closing it leaves this page with nothing on
        // it and no way forward. Offer the way forward: reloading starts a fresh attempt.
        onCancel: () => setDismissed(true),
      })
        .then((h) => { setHandle(h || null); setReady(true); })
        .catch((e) => setError(e.message));
    }, []);

    // Watch the attempt while the payer scans. The server answers with the redirect back
    // to wherever the payment started from, so a QR payment lands in the same place a
    // card payment does.
    useEffect(() => {
      if (mode !== 'qr' || !statusUrl) return;
      const timer = setInterval(async () => {
        try {
          const response = await fetch(statusUrl, { headers: { Accept: 'application/json' } });
          if (!response.ok) return;
          const status = await response.json();
          if (!status.settled) return;
          clearInterval(timer);
          setWaiting(false);
          if (status.redirect_url) {
            window.location.href = status.redirect_url;
            return;
          }
          if (status.state !== 'Captured') {
            setError(status.error_message || t('The payment could not be completed.'));
          }
        } catch (e) {
          // A dropped poll is not a failed payment — keep watching.
        }
      }, 3000);
      return () => clearInterval(timer);
    }, []);

    // Record the chosen (gateway × method) and come back to the page to pay by it. The
    // server re-quotes the surcharge and re-checks the amount — this form is a
    // convenience, never the authority on what may be charged.
    async function choose(method) {
      setBusy(true);
      setError(null);
      try {
        const response = await fetch(selectUrl, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            integration_id: method.integration_id,
            method_type: method.method_type,
            amount: editableAmount ? Number(payAmount) : undefined,
          }),
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || t('That payment method could not be started.'));
        window.location.href = result.url;
      } catch (e) {
        setError(e.message);
        setBusy(false);
      }
    }

    async function pay() {
      if (!handle || typeof handle.submit !== 'function') return;
      setBusy(true);
      setError(null);
      try {
        // The provider redirects to returnUrl on success; it only returns here on error.
        await handle.submit();
      } catch (e) {
        setError(e.message || t('The payment could not be completed.'));
        setBusy(false);
      }
    }

    // Bootstrap components + utilities only, no styling of its own: the checkout page runs
    // on the public shell, which ships Bootstrap and the generated theme bridge, so these
    // classes are neutral with no website installed and take the site's palette, radii and
    // fonts when a theme is. (The portal modal above uses `portal-btn` because it renders
    // inside the portal, which brings its own stylesheet — the classes are not swappable
    // between the two surfaces, and neither set styles the other.)
    return html`
      <div class="card shadow-sm">
        <div class="card-body p-4">
          <h1 class="h5 mb-1">${mode === 'select' ? t('How would you like to pay?') : providerName}</h1>
          <p class="small text-body-secondary mb-3">
            ${documentLabel ? `${documentLabel} · ` : ''}${reference}
          </p>
          <div class="display-6 fw-bold mb-4">${total}</div>

          ${error && html`
            <div class="alert alert-danger py-2 px-3 small" role="alert">${error}</div>
          `}

          ${mode === 'select' ? html`
            ${editableAmount && html`
              <div class="mb-3">
                <label class="form-label small text-body-secondary" for="pay-amount">${t('Amount to pay')}</label>
                <input id="pay-amount" type="number" class="form-control" value=${payAmount}
                       min=${minimumAmount || 0.01} max=${maximumAmount} step="0.01"
                       onInput=${(e) => setPayAmount(e.target.value)} />
                <div class="form-text">
                  ${minimumAmount > 0
                    ? t('Pay at least {min}, up to {max}.', {
                        min: formatAmount(minimumAmount, currency, currencyFormat),
                        max: formatAmount(maximumAmount, currency, currencyFormat),
                      })
                    : t('Up to {max}.', { max: formatAmount(maximumAmount, currency, currencyFormat) })}
                </div>
              </div>
            `}
            <p class="small text-body-secondary mb-2">
              ${busy ? t('Starting your payment…') : t('Choose a payment method to continue.')}
            </p>
            <div class="list-group">
              ${methods.map((m) => html`
                <button type="button"
                        class="list-group-item list-group-item-action d-flex justify-content-between align-items-center py-3"
                        key=${`${m.integration_id}-${m.method_type}`}
                        onClick=${() => choose(m)} disabled=${busy}>
                  <span class="d-flex align-items-center gap-2">
                    <i class="bi bi-credit-card text-body-secondary"></i>
                    <span>${m.display_name}</span>
                  </span>
                  <span class="d-flex align-items-center gap-2">
                    <strong>${formatAmount(
                      editableAmount ? Number(payAmount) + Number(m.adjustment || 0) : m.total,
                      currency, currencyFormat,
                    )}</strong>
                    <!-- The rows are buttons; without a chevron they read as a static
                         price list and nobody thinks to click one. -->
                    <i class="bi bi-chevron-right small text-body-secondary"></i>
                  </span>
                </button>
              `)}
            </div>
            ${methods.some((m) => Number(m.adjustment || 0) !== 0) && html`
              <p class="small text-body-secondary mt-2 mb-0">
                ${t('Totals include any fee or discount that applies to the method.')}
              </p>
            `}
          ` : mode === 'qr' ? html`
            <div class="text-center">
              ${qrImageUrl
                ? html`<img class="img-fluid d-block mx-auto" style="max-width: 240px;"
                            src=${qrImageUrl} alt=${t('Payment QR code')} />`
                : html`<code class="d-block text-break small">${qrData}</code>`}
              ${waiting && html`
                <p class="small text-body-secondary mt-3 mb-0">
                  <span class="spinner-border spinner-border-sm me-2" role="status" aria-hidden="true"></span>
                  ${t('Scan this code with your payment app — this page updates itself.')}
                </p>
              `}
            </div>
          ` : html`
            <div id="payment-element-container"></div>
            ${!ready && !error && html`
              <div class="text-center text-body-secondary py-4">
                <span class="spinner-border spinner-border-sm me-2" role="status" aria-hidden="true"></span>
                ${t('Loading payment form…')}
              </div>
            `}
            ${dismissed ? html`
              <div class="text-center py-3">
                <p class="text-body-secondary mb-3">${t('You closed the payment window before paying.')}</p>
                <button class="btn btn-primary w-100" onClick=${() => window.location.reload()}>
                  ${t('Try again')}
                </button>
              </div>
            ` : (ready && handle && handle.submit && html`
              <button class="btn btn-primary btn-lg w-100 mt-4" onClick=${pay} disabled=${busy} aria-busy=${busy}>
                ${busy ? t('Processing…') : t('Pay {amount}', { amount: total })}
              </button>
            `)}
          `}

          <div class="text-center mt-3 small">
            ${documentUrl && html`
              <a class="link-secondary text-decoration-none me-3" href=${documentUrl}>${t('View document')}</a>
            `}
            ${cancelUrl && html`
              <a class="link-secondary text-decoration-none" href=${cancelUrl}>${t('Cancel payment')}</a>
            `}
          </div>
        </div>
      </div>
    `;
  });

  // =========================================================================
  // PaymentButton Component (for Portal)
  // =========================================================================

  /**
   * Pay Now Button Component for Portal
   *
   * A simple button that initiates payment flow for invoices or quotes.
   * Shows provider selection modal if multiple providers are available.
   * Supports editable amount with max limit for quotes.
   *
   * Usage in Jinja2 template:
   *   <div data-component="PaymentButton"
   *        data-props='{"documentId": 123, "documentType": "invoices", "amount": 500.00, "currency": "USD"}'
   *   ></div>
   *
   * For editable amount (quotes):
   *   <div data-component="PaymentButton"
   *        data-props='{"documentId": 123, "documentType": "quotes", "amount": 500.00, "maxAmount": 500.00, "editableAmount": true, "currency": "USD"}'
   *   ></div>
   */
  registry.component('PaymentButton', function(props) {
    const {
      documentId,
      documentType = 'invoices',
      documentModel = 'FinancialDocument',
      amount: initialAmount,
      maxAmount: initialMaxAmount,
      editableAmount = false,
      currency = '',
      label = t('Pay Now'),
      buttonClass = 'portal-btn portal-btn-primary',
      // The page's own action endpoint and picker endpoint. Both are given by the portal
      // page, because they differ between a signed-in customer and one who opened the
      // emailed document link (authorised by its token alone).
      actionUrl,
      initiateUrl,
    } = props;

    const [loading, setLoading] = useState(false);
    const [modalProps, setModalProps] = useState(null);

    async function handleClick() {
      setLoading(true);

      try {
        // Call the action endpoint with amount parameter
        const body = editableAmount ? { amount: initialAmount } : {};
        const response = await fetch(actionUrl || `/portal/${documentType}/${documentId}/action/action_pay_online`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });

        const result = await response.json();

        // Handle redirect response (single provider case)
        if (response.redirected) {
          window.location.href = response.url;
          return;
        }

        // Handle URL redirect
        if (result.type === 'url' && result.url) {
          window.location.href = result.url;
          return;
        }

        // Handle payment selection (per gateway × method, each with its own quote)
        if (result.type === 'payment_selection') {
          setModalProps({
            ...selectionToProps({
              document_id: documentId,
              document_model: documentModel,
              currency,
              amount: initialAmount,
              max_amount: initialMaxAmount,
              editable_amount: editableAmount,
              ...result,
            }),
          });
          setLoading(false);
          return;
        }

        // Handle payment initiated (for embedded JS, etc.)
        if (result.type === 'payment_initiated') {
          // For redirect types
          if (result.redirect_url || result.checkout_url) {
            window.location.href = result.redirect_url || result.checkout_url;
            return;
          }
          // Other types would need additional handling
          setLoading(false);
          return;
        }

        // Handle error
        if (result.detail || result.error) {
          throw new Error(result.detail || result.error);
        }

        setLoading(false);
      } catch (e) {
        setLoading(false);
        window.fullfinity?.toast?.error(e.message || t('Payment failed'));
      }
    }

    return html`
      <button
        class="${buttonClass}"
        onClick=${handleClick}
        disabled=${loading} aria-busy=${loading}
      >
        ${loading ? html`
          <i class="bi bi-hourglass-split"></i> ${t('Processing...')}
        ` : html`
          <i class="bi bi-credit-card"></i> ${label}
        `}
      </button>

      ${modalProps && html`
        <${PaymentModal} ...${modalProps} initiateUrl=${initiateUrl || undefined} onClose=${() => setModalProps(null)} />
      `}
    `;
  });

  // =========================================================================
  // Imperative entry point
  // =========================================================================

  // Open the picker for a `payment_selection` the caller already has. `opts` may carry
  // `footerLabel`/`onFooter` (the footer button's own meaning) and `onClose`. Returns a
  // close() so a host can dismiss it programmatically.
  if (window.fullfinity && window.fullfinity.payments) {
    window.fullfinity.payments.open = function(selection, opts) {
      const options = opts || {};
      const host = document.createElement('div');
      document.body.appendChild(host);

      function destroy() {
        render(null, host);
        host.remove();
        window._paymentHandle = null;
      }

      render(
        html`<${PaymentModal}
          ...${selectionToProps(selection)}
          footerLabel=${options.footerLabel}
          initiateUrl=${options.initiateUrl || undefined}
          onFooter=${options.onFooter && (() => { destroy(); options.onFooter(); })}
          onClose=${() => { destroy(); options.onClose && options.onClose(); }}
        />`,
        host,
      );

      return destroy;
    };
  }

})();
