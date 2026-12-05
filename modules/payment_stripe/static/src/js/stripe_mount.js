/**
 * Stripe embedded (Elements) mount — registered with the core payment island's
 * provider registry, so the online_payment island never hardcodes Stripe.
 *
 * Contract: window.fullfinity.payments.register('<id>', { async mount(container, config, ctx) })
 *   config: { publishable_key, client_secret, js_url }  (from create_payment_session embedded_js)
 *   ctx:    { returnUrl, onError, ... }
 * Returns a handle { submit } — the island's "Complete Payment" button calls submit(),
 * which runs Stripe's confirmPayment (redirects to returnUrl on success, throws on error).
 *
 * mount() RESOLVES ONLY WHEN THE GATEWAY'S UI IS READY TO SUBMIT — not when the DOM node
 * exists. The host keeps its pay button hidden until then, so a payer cannot confirm
 * against an Element that is still initialising.
 */
(function () {
  // Idempotent, order-independent registry init (may load before/after payment_form.js).
  if (window.fullfinity) {
    window.fullfinity.payments = window.fullfinity.payments || {
      _providers: {},
      register(id, impl) { this._providers[id] = impl; },
      get(id) { return this._providers[id]; },
    };
  }
  const registry = window.fullfinity && window.fullfinity.payments;
  if (!registry) return;
  const { t } = window.fullfinity;

  function loadScript(src) {
    return new Promise(function (resolve, reject) {
      if (document.querySelector('script[src="' + src + '"]')) return resolve();
      const s = document.createElement('script');
      s.src = src;
      s.onload = resolve;
      s.onerror = function () { reject(new Error(t('Failed to load {url}', { url: src }))); };
      document.head.appendChild(s);
    });
  }

  // Elements renders inside Stripe's own iframe, so the page's CSS cannot reach it — the
  // form has to be TOLD the site's look or it stays Stripe-default next to themed chrome.
  // Read the same variables the public shell and every theme publish, and pass only the
  // ones actually set, so an install with no theme keeps Stripe's defaults.
  function appearanceFromTheme(container) {
    const styles = getComputedStyle(container || document.documentElement);
    const read = (name) => (styles.getPropertyValue(name) || '').trim();
    const variables = {};
    const map = {
      colorPrimary: '--theme-primary',
      colorBackground: '--theme-surface',
      colorText: '--theme-text',
      fontFamily: '--theme-body_font',
      borderRadius: '--theme-border_radius',
    };
    for (const [key, cssVar] of Object.entries(map)) {
      const value = read(cssVar);
      if (value) variables[key] = value;
    }
    const dark = document.documentElement.getAttribute('data-theme') === 'dark';
    return { theme: dark ? 'night' : 'stripe', variables };
  }

  registry.register('stripe', {
    async mount(container, config, ctx) {
      if (!window.Stripe) {
        await loadScript(config.js_url || 'https://js.stripe.com/v3/');
      }
      const stripe = window.Stripe(config.publishable_key);
      const elements = stripe.elements({
        clientSecret: config.client_secret,
        appearance: appearanceFromTheme(container),
      });
      const paymentElement = elements.create('payment');

      // Mounting is not the same as being usable. `mount()` returns straight away while
      // the Element is still initialising, and confirming against it before its `ready`
      // event fails with "We could not retrieve data from the specified Element" — which
      // is exactly what a payer who clicks Pay the moment the card fields appear gets.
      // Resolving only when the Element is ready keeps the host's button disabled until
      // then, so the race cannot be lost.
      const ready = new Promise((resolve, reject) => {
        paymentElement.on('ready', () => resolve());
        paymentElement.on('loaderror', (event) => {
          reject(new Error((event && event.error && event.error.message) || t('The payment form could not be loaded.')));
        });
        // A `ready` that never arrives must not leave the payer on a loading message for
        // ever — say so, and let them start again.
        setTimeout(
          () => reject(new Error(t('The payment form is taking too long to load. Please try again.'))),
          20000,
        );
      });

      if (container) {
        paymentElement.mount(container);
      }
      await ready;

      return {
        async submit() {
          const result = await stripe.confirmPayment({
            elements,
            confirmParams: { return_url: ctx.returnUrl },
          });
          // confirmPayment only returns here on error; success redirects to return_url.
          if (result && result.error) {
            throw new Error(result.error.message || t('Payment failed.'));
          }
        },
      };
    },
  });
})();
