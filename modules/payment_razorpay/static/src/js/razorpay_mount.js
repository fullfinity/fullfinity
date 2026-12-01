/**
 * Razorpay Checkout mount — registered with the core payment island's provider registry.
 *
 * Unlike an inline form (Stripe Elements), Razorpay Checkout is a MODAL: mount opens it
 * immediately via rzp.open() and returns no submit handle (the modal has its own Pay
 * button). On success the payment is captured — the payment.captured webhook confirms it —
 * and we return the buyer to the transaction's return URL; on dismiss we cancel.
 *
 *   config: { key_id, order_id, amount, currency, js_url }  (from create_payment_session Embedded JS)
 *   ctx:    { returnUrl, onCancel }
 */
(function () {
  if (window.fullfinity) {
    window.fullfinity.payments = window.fullfinity.payments || {
      _providers: {},
      register(id, impl) { this._providers[id] = impl; },
      get(id) { return this._providers[id]; },
    };
  }
  const registry = window.fullfinity && window.fullfinity.payments;
  if (!registry) return;

  function loadScript(src) {
    return new Promise(function (resolve, reject) {
      if (document.querySelector('script[src="' + src + '"]')) return resolve();
      const s = document.createElement('script');
      s.src = src;
      s.onload = resolve;
      s.onerror = function () { reject(new Error('Failed to load ' + src)); };
      document.head.appendChild(s);
    });
  }

  registry.register('razorpay', {
    async mount(container, config, ctx) {
      if (!window.Razorpay) {
        await loadScript(config.js_url || 'https://checkout.razorpay.com/v1/checkout.js');
      }
      const rzp = new window.Razorpay({
        key: config.key_id,
        order_id: config.order_id,
        amount: config.amount,
        currency: config.currency,
        handler: function () {
          // Paid in the modal; the payment.captured webhook records it. Return to finalize.
          window.location.href = ctx.returnUrl;
        },
        modal: {
          ondismiss: function () { if (ctx.onCancel) ctx.onCancel(); },
        },
      });
      rzp.open();
      // Modal-based — no inline element to mount, no separate submit button.
      return null;
    },
  });
})();
