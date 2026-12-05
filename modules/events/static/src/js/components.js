// EventRegistration — the public event-registration island.
//
// Auto-discovered by the framework (every module's static/src/js/components.js
// is loaded on public pages) and hydrated where the event-detail template emits
// <div data-component="EventRegistration" data-props='{...}'>.
//
// Free tickets register inline via POST {register_url}; the server (Registration
// .create) re-checks capacity and the public-registration toggle and is always
// the authority; it also requires a single-use ALTCHA proof per attempt. Paid tickets carry a `buy_url` (attached by the events_ecommerce
// bridge) that routes to the ordinary cart/checkout/payment flow.

const { registry, useState, html } = window.fullfinity;
const t = window.fullfinity.t;

const STYLES = `
.evreg { color: var(--theme-text, #1a1a1a); }
.evreg-card { background: var(--theme-surface,#fff); border:1px solid var(--theme-border,#e5e7eb);
  border-radius: var(--theme-border_radius,12px); padding: 22px 22px 20px; box-shadow: 0 1px 3px rgba(0,0,0,.06); }
.evreg-h { font-size: 19px; font-weight: 700; margin: 0 0 14px; }
.evreg-tk { display:flex; align-items:center; gap:12px; padding:12px 14px; border:1px solid var(--theme-border,#e5e7eb);
  border-radius:10px; margin-bottom:10px; cursor:pointer; transition: border-color .12s ease; }
.evreg-tk:hover { border-color: var(--theme-primary,#111); }
.evreg-tk.sel { border-color: var(--theme-primary,#111); box-shadow: 0 0 0 1px var(--theme-primary,#111) inset; }
.evreg-tk.dis { opacity:.5; cursor:not-allowed; }
.evreg-tk input { accent-color: var(--theme-primary,#111); }
.evreg-tk .nm { font-weight:600; }
.evreg-tk .ds { font-size:13px; opacity:.65; margin-top:2px; }
.evreg-tk .rt { margin-left:auto; text-align:right; white-space:nowrap; }
.evreg-tk .pr { font-weight:700; }
.evreg-tk .av { font-size:12px; opacity:.6; }
.evreg-form { margin-top: 14px; display:flex; flex-direction:column; gap:10px; }
.evreg-in { width:100%; padding:10px 12px; font:inherit; box-sizing:border-box;
  border:1px solid var(--theme-border,#d1d5db); border-radius:8px; background:var(--theme-surface,#fff); color:inherit; }
.evreg-btn { padding:11px 16px; font:inherit; font-weight:600; border:none; border-radius:8px; cursor:pointer;
  background: var(--theme-primary,#111); color:var(--theme-primary-foreground,#fff); }
.evreg-btn[disabled] { opacity:.5; cursor:not-allowed; }
.evreg-done { text-align:center; padding: 8px 0; }
.evreg-done .ok { font-size:40px; line-height:1; }
.evreg-done h3 { font-size:19px; margin:10px 0 4px; }
.evreg-done p { opacity:.7; margin:0 0 12px; }
.evreg-done a { color: var(--theme-primary,#111); font-weight:600; text-decoration:none; }
.evreg-closed { opacity:.7; font-size:14px; }
`;

let _stylesInjected = false;
function injectStyles() {
  if (_stylesInjected || typeof document === "undefined") return;
  const el = document.createElement("style");
  el.textContent = STYLES;
  document.head.appendChild(el);
  _stylesInjected = true;
}

function fmtPrice(ticket) {
  if (ticket.is_free) return t("Free");
  // The shared money formatter: the ticket currency's symbol and decimals, the reader's
  // punctuation — never a hand-joined number.
  return window.fullfinity.formatMoney(ticket.price, ticket.currency);
}

registry.component("EventRegistration", function (config) {
  injectStyles();
  const tickets = config.tickets || [];
  const firstSelectable = tickets.find((t) => t.on_sale && !t.sold_out);
  const [ticketId, setTicketId] = useState(firstSelectable ? firstSelectable.id : null);
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [phone, setPhone] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [done, setDone] = useState(null);
  // Single-use proof of work the register endpoint requires; `altchaNonce` re-solves it
  // after every attempt, since the server spends the proof whether or not it succeeds.
  const [altcha, setAltcha] = useState("");
  const [altchaNonce, setAltchaNonce] = useState(0);

  if (config.allow_public_registration === false) {
    return html`<div class="evreg"><div class="evreg-card">
      <div class="evreg-h">${t("Registration")}</div>
      <div class="evreg-closed">${t("Online registration is closed for this event.")}</div>
    </div></div>`;
  }

  if (done) {
    return html`<div class="evreg"><div class="evreg-card"><div class="evreg-done">
      <div class="ok">✓</div>
      <h3>${done.state === "Confirmed" ? t("You're registered") : t("Registration received")}</h3>
      <p>${done.state === "Confirmed"
        ? t("We've saved your spot. See you there.")
        : t("We'll confirm your spot shortly.")}</p>
      ${done.badge_url ? html`<a href=${done.badge_url}>${t("View your badge →")}</a>` : null}
    </div></div></div>`;
  }

  const selected = tickets.find((t) => t.id === ticketId);
  const isPaid = selected && !selected.is_free;

  async function submit(e) {
    e.preventDefault();
    if (!selected) {
      window.fullfinity?.toast?.error(t("Please choose a ticket."));
      return;
    }
    // Paid ticket → hand off to the cart/checkout flow (bridge-provided URL).
    if (isPaid) {
      if (selected.buy_url) {
        window.location = selected.buy_url;
      } else {
        window.fullfinity?.toast?.error(t("This ticket isn't available for online purchase."));
      }
      return;
    }
    if (!name.trim() || !email.trim()) {
      window.fullfinity?.toast?.error(t("Please enter your name and email."));
      return;
    }
    if (!altcha) {
      window.fullfinity?.toast?.warning(t("Please wait for the verification to complete."));
      return;
    }
    setSubmitting(true);
    try {
      const res = await window.fullfinity.api.request(config.register_url, {
        method: "POST",
        body: { slug: config.slug, ticket_id: selected.id, name, email, phone, altcha },
      });
      setDone(res);
      window.scrollTo({ top: 0, behavior: "smooth" });
    } catch (err) {
      window.fullfinity?.toast?.error(err.message || t("Could not register."));
    } finally {
      setSubmitting(false);
      setAltcha("");
      setAltchaNonce((n) => n + 1);
    }
  }

  return html`<div class="evreg"><form class="evreg-card" onSubmit=${submit}>
    <div class="evreg-h">${t("Register")}</div>
    ${tickets.length === 0
      ? html`<div class="evreg-closed">${t("No tickets are available for this event.")}</div>`
      : tickets.map((tk) => {
          const disabled = tk.sold_out || !tk.on_sale;
          return html`<label class=${"evreg-tk" + (tk.id === ticketId ? " sel" : "") + (disabled ? " dis" : "")}>
            <input type="radio" name="evticket" disabled=${disabled}
              checked=${tk.id === ticketId} onChange=${() => setTicketId(tk.id)} />
            <div>
              <div class="nm">${tk.name}</div>
              ${tk.description ? html`<div class="ds">${tk.description}</div>` : null}
            </div>
            <div class="rt">
              <div class="pr">${fmtPrice(tk)}</div>
              ${tk.sold_out
                ? html`<div class="av">${t("Sold out")}</div>`
                : tk.seats_available != null
                ? html`<div class="av">${t("{count} left", { count: tk.seats_available })}</div>`
                : !tk.on_sale
                ? html`<div class="av">${t("Not on sale")}</div>`
                : null}
            </div>
          </label>`;
        })}

    ${selected && !isPaid
      ? html`<div class="evreg-form">
          <input class="evreg-in" placeholder=${t("Full name")} value=${name}
            onInput=${(e) => setName(e.target.value)} />
          <input class="evreg-in" type="email" placeholder=${t("Email")} value=${email}
            onInput=${(e) => setEmail(e.target.value)} />
          <input class="evreg-in" placeholder=${t("Phone (optional)")} value=${phone}
            onInput=${(e) => setPhone(e.target.value)} />
          <${registry.component("Altcha")} onVerified=${setAltcha} nonce=${altchaNonce} />
        </div>`
      : null}

    ${tickets.length > 0
      ? html`<div class="evreg-form">
          <button class="evreg-btn" type="submit" disabled=${submitting || !selected} aria-busy=${submitting}>
            ${submitting ? t("Registering…") : isPaid ? t("Buy ticket") : t("Register")}
          </button>
        </div>`
      : null}
  </form></div>`;
});
