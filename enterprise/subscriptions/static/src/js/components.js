/**
 * Subscriptions — client-side islands.
 *
 * ChangePlanPreview: the self-service change-plan form with a Stripe-grade live proration preview.
 * As the customer picks a plan / quantity it calls the subscription's own access-controlled preview
 * route (no generic data endpoint) and shows what they'll pay now (prorated) and each period after,
 * before they commit. The form itself submits natively to the change-plan POST route.
 */

const { registry, html, useState, useEffect, formatMoney } = window.fullfinity;

function ChangePlanPreview({ subId, plans, currentPlan }) {
  const [planId, setPlanId] = useState(null);
  const [qty, setQty] = useState(1);
  const [preview, setPreview] = useState(null);

  useEffect(() => {
    if (!planId) {
      setPreview(null);
      return;
    }
    let alive = true;
    const body = new FormData();
    body.append('plan', planId);
    body.append('quantity', qty || 1);
    fetch(`/portal/subscriptions/${subId}/change-plan/preview`, {
      method: 'POST',
      body,
      credentials: 'same-origin',
    })
      .then((r) => (r.ok ? r.json() : null))
      .then((p) => {
        if (alive) setPreview(p);
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [planId, qty]);

  function money(p, n) {
    // The server's money filter, client-side — so the proration preview agrees with the plan
    // price printed beside it.
    const c = p.currency || {};
    return formatMoney(n, { ...c, symbol: c.symbol ?? p.currency_symbol ?? '' });
  }
  function line(p) {
    if (!p) return '';
    const per = p.interval || 'period';
    const now = !p.prorated
      ? 'No charge now'
      : p.is_credit
        ? `You'll be credited ${money(p, p.amount_now)} now`
        : `You'll pay ${money(p, p.amount_now)} now (prorated for ${p.days_remaining} days)`;
    const after = `, then ${money(p, p.new_recurring_amount)} / ${per}` +
      (p.next_billing_date ? ` from ${p.next_billing_date}` : '') + '.';
    return now + after;
  }

  return html`
    <form method="post">
      ${(plans || []).map(
        (p) => html`
          <label class="opt" key=${p.id}>
            <input type="radio" name="plan" value=${p.id} required onChange=${() => setPlanId(p.id)} />
            <span class="opt-name">${p.name}</span>
            <span class="opt-price">${p.priceLabel}</span>
          </label>`
      )}
      <div class="qty">
        <label for="quantity">Quantity</label>
        <input id="quantity" name="quantity" type="number" min="1" step="1" value=${qty}
               onInput=${(e) => setQty(e.currentTarget.value)} />
      </div>
      ${preview ? html`<div class="preview">${line(preview)}</div>` : ''}
      <button type="submit">Switch plan</button>
      <p class="note">The change takes effect now — the amount above is charged or credited immediately.</p>
    </form>`;
}

registry.component('ChangePlanPreview', ChangePlanPreview);
