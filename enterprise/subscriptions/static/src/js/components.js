/**
 * Subscriptions — client-side islands.
 *
 * ChangePlanPreview: the self-service change-plan form with a live preview of what it bills.
 * As the customer picks a plan, when it happens (now, or at the end of the period) and — for a
 * plan sold by the unit — a quantity, it calls the subscription's own access-controlled preview
 * route (no generic data endpoint), which takes the same steps as the change itself. The form
 * submits natively to the change-plan POST route.
 *
 * ChangeLineForm: Change on one line of the subscription — another product (a tier, a server
 * size) and/or a quantity, where the line offers them. It shows what the change bills now and
 * each period from the line's own preview route, asks before committing, and says how it went:
 * done, being delivered first (billed once it is done), or declined (nothing changed — update the
 * card).
 */

const { registry, html, useState, useEffect, formatMoney, t, tPlural, toast, confirm } = window.fullfinity;

function money(p, n) {
  // The server's money filter, client-side — so the proration preview agrees with the plan
  // price printed beside it.
  const c = p.currency || {};
  return formatMoney(n, { ...c, symbol: c.symbol ?? p.currency_symbol ?? '' });
}

// What a change made now bills, in two clauses, each one template: what happens now, then what
// recurs. The billing period ("every month") and the date come from the server in the reader's words.
function previewText(p) {
  if (!p) return '';
  const now = !p.prorated
    ? t('No charge now')
    : p.is_credit
      ? t("You'll be credited {amount} now", { amount: money(p, p.amount_now) })
      : p.days_remaining
        ? tPlural("You'll pay {amount} now (prorated for {count} day)",
                  "You'll pay {amount} now (prorated for {count} days)",
                  p.days_remaining, { amount: money(p, p.amount_now) })
        : t("You'll pay {amount} now", { amount: money(p, p.amount_now) });
  const amount = money(p, p.new_recurring_amount);
  return p.next_billing_label
    ? t('{now}, then {amount} {interval} from {date}.', { now, amount, interval: p.interval, date: p.next_billing_label })
    : t('{now}, then {amount} {interval}.', { now, amount, interval: p.interval });
}

function ChangePlanPreview({ subId, plans, currentQuantity, trial }) {
  const [planId, setPlanId] = useState(null);
  const [timing, setTiming] = useState('Now');
  const [qty, setQty] = useState(currentQuantity || 1);
  const [preview, setPreview] = useState(null);
  const picked = (plans || []).find((p) => p.id === planId);
  const asksQuantity = !!(picked && picked.asksQuantity);

  useEffect(() => {
    if (!planId) {
      setPreview(null);
      return undefined;
    }
    let alive = true;
    const body = new FormData();
    body.append('plan', planId);
    body.append('timing', timing);
    if (asksQuantity) body.append('quantity', qty || 1);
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
  }, [planId, qty, timing]);

  function line(p) {
    if (!p) return '';
    if (timing === 'At Period End') {
      return t('Nothing is charged now. Your plan changes on {date}, then {amount} {interval}.',
               { date: p.takes_effect_label, amount: money(p, p.new_recurring_amount), interval: p.interval });
    }
    return previewText(p);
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
      ${asksQuantity && html`
        <div class="qty">
          <label for="quantity">${t('Quantity')}</label>
          <input id="quantity" name="quantity" type="number" min="1" step="1" value=${qty}
                 onInput=${(e) => setQty(e.currentTarget.value)} />
        </div>`}
      <fieldset class="when">
        <legend>${t('When')}</legend>
        <label class="opt">
          <input type="radio" name="timing" value="Now" checked=${timing === 'Now'} onChange=${() => setTiming('Now')} />
          <span class="opt-name">${t('Now')}</span>
        </label>
        <label class="opt">
          <input type="radio" name="timing" value="At Period End" checked=${timing === 'At Period End'} onChange=${() => setTiming('At Period End')} />
          <span class="opt-name">${trial ? t('When the trial ends') : t('At the end of the current period')}</span>
        </label>
      </fieldset>
      ${preview ? html`<div class="preview">${line(preview)}</div>` : ''}
      <button type="submit">${timing === 'Now' ? t('Switch plan') : t('Schedule the change')}</button>
      <p class="note">${timing === 'Now'
        ? t('The change takes effect now — the amount above is charged or credited immediately.')
        : t('You can keep your current plan until then from your subscription page.')}</p>
    </form>`;
}

registry.component('ChangePlanPreview', ChangePlanPreview);

function ChangeLineForm({ subId, lineId, period, products, quantity, quantityEditable, note, detailUrl }) {
  const current = (products || []).find((p) => p.current);
  const [productId, setProductId] = useState(current ? current.id : null);
  const [qty, setQty] = useState(quantity);
  const [preview, setPreview] = useState(null);
  const [busy, setBusy] = useState(false);
  const [declined, setDeclined] = useState(null);
  const base = `/portal/subscriptions/${subId}/lines/${lineId}/change`;
  const changed = (current && productId !== current.id) || Number(qty) !== Number(quantity);

  function body() {
    const data = new FormData();
    if (productId) data.append('product', productId);
    if (quantityEditable) data.append('quantity', qty || 1);
    return data;
  }

  async function failure(res) {
    // Framework error responses use {error, details}; tolerate detail/message too.
    try {
      const e = await res.json();
      return e.details || e.detail || e.message || t('Something went wrong. Please try again.');
    } catch (e) {
      return t('Something went wrong. Please try again.');
    }
  }

  useEffect(() => {
    if (!changed) {
      setPreview(null);
      return undefined;
    }
    let alive = true;
    fetch(`${base}/preview`, { method: 'POST', body: body(), credentials: 'same-origin' })
      .then(async (r) => (r.ok ? r.json() : { error: await failure(r) }))
      .then((p) => { if (alive) setPreview(p); })
      .catch(() => {});
    return () => { alive = false; };
  }, [productId, qty]);

  async function submit(e) {
    e.preventDefault();
    if (busy || !changed || !preview || preview.error) return;
    const message = preview.note
      ? t('{charge} {note}', { charge: previewText(preview), note: preview.note })
      : previewText(preview);
    if (!(await confirm({ title: t('Change line'), message, confirmLabel: t('Change') }))) return;
    setBusy(true);
    setDeclined(null);
    try {
      const res = await fetch(base, { method: 'POST', body: body(), credentials: 'same-origin' });
      if (!res.ok) {
        toast.error(await failure(res));
        return;
      }
      const answer = await res.json();
      if (answer.status === 'declined') {
        setDeclined(answer);
        return;
      }
      if (answer.status === 'pending') toast.show({ type: 'info', message: answer.message });
      else toast.success(answer.message);
      setTimeout(() => { window.location.href = answer.redirect || detailUrl; }, 1800);
    } catch (err) {
      toast.error(t('Something went wrong. Please try again.'));
    } finally {
      setBusy(false);
    }
  }

  return html`
    <form onSubmit=${submit}>
      ${(products || []).map(
        (p) => html`
          <label class="opt" key=${p.id} aria-disabled=${p.unavailable ? 'true' : 'false'}>
            <input type="radio" name="product" value=${p.id} checked=${productId === p.id}
                   disabled=${!!p.unavailable} onChange=${() => setProductId(p.id)} />
            <span class="opt-body">
              <span class="opt-name">${p.current ? t('{name} (current)', { name: p.name }) : p.name}</span>
              ${p.unavailable && html`<div class="opt-why">${p.unavailable}</div>`}
            </span>
            ${p.price && html`<span class="opt-price">${period ? t('{amount} {interval}', { amount: p.price, interval: period }) : p.price}</span>`}
          </label>`
      )}
      ${quantityEditable && html`
        <div class="qty">
          <label for="quantity">${t('Quantity')}</label>
          <input id="quantity" name="quantity" type="number" min="1" step="1" value=${qty}
                 onInput=${(e) => setQty(e.currentTarget.value)} />
        </div>`}
      ${preview && (preview.error
        ? html`<div class="declined" role="alert">${preview.error}</div>`
        : html`<div class="preview">${previewText(preview)}${preview.note ? html`<p class="note">${preview.note}</p>` : ''}</div>`)}
      ${declined && html`
        <div class="declined" role="alert">${declined.message} <a href=${declined.card_url}>${t('Update Payment Method')}</a></div>`}
      <button type="submit" disabled=${busy || !changed || !preview || !!preview.error} aria-busy=${busy ? 'true' : 'false'}>${t('Change')}</button>
    </form>`;
}

registry.component('ChangeLineForm', ChangeLineForm);
