// Appointments public islands: BookingWidget (service booking flow) and
// ManageBooking (guest reschedule/cancel). Auto-discovered by the framework
// (every module's static/src/js/components.js loads on public pages) and hydrated
// where the templates emit <div data-component="…" data-props='{...}'>.
//
// Flow is Calendly-style: pick staff (if customer-chosen) → pick a day on a month
// calendar → pick a time → enter details. The server is always the authority: it
// re-derives real open slots and re-checks availability on reserve/reschedule.
//
// All user-visible text goes through t() (window.fullfinity.t) — English-as-key,
// translated from the page's window.__ffTranslations dict; falls back to English.

const { registry, useState, useEffect, html, Skeleton } = window.fullfinity;
const t = window.fullfinity.t;

const STYLES = `
.bkw { color: var(--theme-text,#1a1a1a); }
.bkw-card { background: var(--theme-surface,#fff); border:1px solid var(--theme-border,#e5e7eb);
  border-radius: var(--theme-border_radius,12px); padding: 20px; }
.bkw-h { font-size:15px; font-weight:700; margin:0 0 14px; }
.bkw-staff { display:flex; flex-wrap:wrap; gap:10px; margin-bottom:16px; }
.bkw-chip { padding:8px 14px; border:1px solid var(--theme-border,#e5e7eb); border-radius:999px;
  cursor:pointer; font-size:14px; background:var(--theme-surface,#fff); }
.bkw-chip.sel { border-color:var(--theme-primary,#111); box-shadow:0 0 0 1px var(--theme-primary,#111) inset; font-weight:600; }
.bkw-split { display:flex; gap:24px; align-items:flex-start; flex-wrap:wrap; }
.bkw-tz { display:flex; align-items:center; gap:8px; font-size:13px; opacity:.8; margin:-6px 0 14px; flex-wrap:wrap; }
.bkw-tz select { font:inherit; font-size:13px; padding:4px 8px; border:1px solid var(--theme-border,#e5e7eb); border-radius:8px;
  background:var(--theme-surface,#fff); color:inherit; max-width:100%; }
.bkw-cal { flex:1 1 300px; min-width:280px; }
.bkw-cal-nav { display:flex; align-items:center; justify-content:space-between; margin-bottom:10px; }
.bkw-cal-title { font-weight:600; font-size:15px; }
.bkw-cal-grid { display:grid; grid-template-columns:repeat(7,1fr); gap:4px; }
.bkw-cal-dow { text-align:center; font-size:11px; font-weight:600; opacity:.5; padding:4px 0; text-transform:uppercase; }
.bkw-cal-cell { position:relative; aspect-ratio:1/1; border:1px solid transparent; border-radius:10px;
  background:none; font:inherit; font-size:14px; color:inherit; display:flex; align-items:center; justify-content:center; }
.bkw-cal-cell.on { cursor:pointer; border-color:var(--theme-border,#e5e7eb); font-weight:600; }
.bkw-cal-cell.on:hover { border-color:var(--theme-primary,#111); }
.bkw-cal-cell.off { opacity:.3; }
.bkw-cal-cell.out { opacity:0; pointer-events:none; }
.bkw-cal-cell.wait > .ff-skeleton { position:absolute; inset:3px; height:auto; border-radius:8px; }
.bkw-cal-cell.wait > span { position:relative; opacity:.6; }
.bkw-cal-cell.sel { background:var(--theme-primary,#111); color:var(--theme-primary-foreground,#fff); border-color:var(--theme-primary,#111); }
.bkw-cal-cell .dot { position:absolute; bottom:6px; width:4px; height:4px; border-radius:50%; background:var(--theme-primary,#111); }
.bkw-cal-cell.sel .dot { background:var(--theme-primary-foreground,#fff); }
.bkw-timecol { flex:1 1 220px; min-width:200px; }
.bkw-timecol .lbl { font-size:13px; font-weight:600; opacity:.7; margin-bottom:10px; }
.bkw-times { display:grid; grid-template-columns:repeat(auto-fill,minmax(88px,1fr)); gap:8px; }
.bkw-time { padding:10px 6px; border:1px solid var(--theme-border,#e5e7eb); border-radius:8px; cursor:pointer;
  text-align:center; font-size:14px; background:var(--theme-surface,#fff); }
.bkw-time:hover { border-color:var(--theme-primary,#111); }
.bkw-link { background:none; border:none; color:var(--theme-primary,#111); cursor:pointer; font:inherit; font-weight:600; padding:6px 8px; }
.bkw-link[disabled] { opacity:.3; cursor:not-allowed; }
.bkw-form { display:flex; flex-direction:column; gap:10px; margin-top:6px; }
.bkw-in { width:100%; padding:10px 12px; font:inherit; box-sizing:border-box; color:inherit;
  border:1px solid var(--theme-border,#d1d5db); border-radius:8px; background:var(--theme-surface,#fff); }
.bkw-btn { padding:11px 16px; font:inherit; font-weight:600; border:none; border-radius:8px; cursor:pointer;
  background:var(--theme-primary,#111); color:var(--theme-primary-foreground,#fff); }
.bkw-btn[disabled] { opacity:.5; cursor:not-allowed; }
.bkw-sum { font-size:14px; opacity:.75; margin:0 0 12px; }
.bkw-empty { opacity:.55; font-size:14px; padding:16px 2px; }
.bkw-done { text-align:center; padding:8px 0; }
.bkw-done .ok { font-size:40px; }
.bkw-done h3 { font-size:19px; margin:10px 0 4px; }
.bkw-done p { opacity:.72; margin:0 0 10px; }
.bkw-done a { color:var(--theme-primary,#111); font-weight:600; text-decoration:none; }
.bkw-done .bkw-note { opacity:1; white-space:pre-line; padding:10px 12px; border-radius:8px; background:color-mix(in srgb, var(--theme-primary,#111) 6%, transparent); text-align:start; }
.bkw-closed { opacity:.7; font-size:14px; }
`;

let _styled = false;
function injectStyles() {
  if (_styled || typeof document === "undefined") return;
  const el = document.createElement("style");
  el.textContent = STYLES;
  document.head.appendChild(el);
  _styled = true;
}

// Short weekday headers, translated (Mon/Tue/… → localized).
const DOW = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

// The visitor's language, resolved server-side per request and injected as window.__ffLang
// (normalized to a BCP-47 tag). Passed to Intl so month/date labels render in that language
// rather than the browser's locale. Undefined → Intl falls back to the runtime default.
// Formatting prefers the reader's regional locale (window.__ffLocale, "en-AU") over the bare
// page language, which reads as US English.
const _lang = () => {
  if (typeof window === "undefined") return undefined;
  const tag = window.__ffLocale || window.__ffLang;
  return tag ? String(tag).replace(/_/g, "-") : undefined;
};

function ymdLocal(d) {
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${d.getFullYear()}-${m}-${day}`;
}
function todayISO() {
  return ymdLocal(new Date());
}

// The zone the customer reads times in. Their browser's is the default — a customer in
// Singapore booking a London consultant wants 17:00, not "09:00 (Europe/London)" and a
// sum — and they can change it. `Intl.supportedValuesOf` lists every zone the browser
// knows; an older browser gets the few zones that matter for this page.
function browserZone() {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || null; } catch (e) { return null; }
}
function zoneOptions(...preferred) {
  let all = [];
  try { all = typeof Intl.supportedValuesOf === "function" ? Intl.supportedValuesOf("timeZone") : []; } catch (e) { all = []; }
  const seen = new Set();
  return [...preferred, ...all, "UTC"].filter((z) => z && !seen.has(z) && seen.add(z));
}
function zonePicker(zone, setZone, serviceZone) {
  const options = zoneOptions(zone, browserZone(), serviceZone);
  return html`<label class="bkw-tz">
    <span>${t("Times shown in")}</span>
    <select value=${zone} onChange=${(e) => setZone(e.target.value)}>
      ${options.map((z) => html`<option value=${z} selected=${z === zone}>${z.replace(/_/g, " ")}</option>`)}
    </select>
  </label>`;
}

// Loads a month of availability and owns month navigation. Fetches whenever the
// staff selection, the viewed month or the customer's zone changes.
function useMonthSlots(slotsUrl, slug, staffId, zone, locale) {
  const now = new Date();
  const [vy, setVy] = useState(now.getFullYear());
  const [vm, setVm] = useState(now.getMonth());
  const [days, setDays] = useState(null);
  const [loading, setLoading] = useState(false);
  // Late on a month's last day (or when it is fully booked) the current month has nothing
  // left to pick. Opening on it showed a calendar of grey days, so the FIRST open moves on to
  // the next month that has a free day (never more than a year ahead). After that the
  // customer moves through months themselves.
  const [settled, setSettled] = useState(false);

  async function load(y, m) {
    setLoading(true);
    try {
      const first = new Date(y, m, 1);
      const last = new Date(y, m + 1, 0);
      const today = new Date();
      const from = first < today ? today : first;
      const res = await window.fullfinity.api.request(slotsUrl, {
        method: "POST",
        body: { slug, staff_id: staffId || null, date_from: ymdLocal(from), date_to: ymdLocal(last), timezone: zone || null, locale: locale || null },
      });
      const loaded = res.days || [];
      setDays(loaded);
      if (!settled) {
        const open = loaded.some((d) => d.slots.length);
        const ahead = (y - now.getFullYear()) * 12 + (m - now.getMonth());
        if (!open && ahead < 12) {
          const d = new Date(y, m + 1, 1);
          setVy(d.getFullYear()); setVm(d.getMonth());
        } else {
          setSettled(true);
        }
      }
    } catch (err) {
      window.fullfinity?.toast?.error(err.message || t("Could not load availability."));
      setDays([]);
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => { load(vy, vm); }, [staffId, vy, vm, zone]);

  function prev() {
    const d = new Date(vy, vm - 1, 1);
    const cur = new Date();
    if (d < new Date(cur.getFullYear(), cur.getMonth(), 1)) return;
    setVy(d.getFullYear()); setVm(d.getMonth());
  }
  function next() {
    const d = new Date(vy, vm + 1, 1);
    setVy(d.getFullYear()); setVm(d.getMonth());
  }
  const now2 = new Date();
  const canPrev = new Date(vy, vm, 1) > new Date(now2.getFullYear(), now2.getMonth(), 1);
  return { vy, vm, days, loading, prev, next, canPrev };
}

function calendarView(cal, selected, onSelect) {
  const available = new Set((cal.days || []).filter((d) => d.slots.length).map((d) => d.date));
  const startDow = new Date(cal.vy, cal.vm, 1).getDay();
  const gridStart = new Date(cal.vy, cal.vm, 1 - startDow);
  const today = todayISO();
  const cells = [];
  for (let i = 0; i < 42; i++) {
    const d = new Date(gridStart.getFullYear(), gridStart.getMonth(), gridStart.getDate() + i);
    const iso = ymdLocal(d);
    cells.push({
      iso, day: d.getDate(),
      inMonth: d.getMonth() === cal.vm,
      past: iso < today,
      avail: available.has(iso),
    });
  }
  const title = new Date(cal.vy, cal.vm, 1).toLocaleDateString(_lang(), { month: "long", year: "numeric" });
  return html`<div class="bkw-cal" aria-busy=${cal.loading ? "true" : "false"}>
    <div class="bkw-cal-nav">
      <button class="bkw-link" onClick=${cal.prev} disabled=${!cal.canPrev}>${t("← Prev")}</button>
      <div class="bkw-cal-title">${title}</div>
      <button class="bkw-link" onClick=${cal.next}>${t("Next →")}</button>
    </div>
    <div class="bkw-cal-grid">
      ${DOW.map((d) => html`<div class="bkw-cal-dow">${t(d)}</div>`)}
      ${cells.map((c) => {
        // While the month's availability loads, its open days shimmer in place instead of
        // showing every day greyed out with a "Loading" line under the grid.
        const waiting = cal.loading && c.inMonth && !c.past;
        const enabled = !waiting && c.inMonth && c.avail && !c.past;
        const cls = "bkw-cal-cell"
          + (!c.inMonth ? " out" : waiting ? " wait" : enabled ? " on" : " off")
          + (c.iso === selected ? " sel" : "");
        return html`<button class=${cls} disabled=${!enabled}
          onClick=${() => enabled && onSelect(c.iso)}>
          ${waiting ? html`<${Skeleton} />` : null}<span>${c.day}</span>${enabled ? html`<i class="dot"></i>` : null}
        </button>`;
      })}
    </div>
  </div>`;
}

function timesColumn(cal, selectedDate, onPick) {
  const dayObj = (cal.days || []).find((d) => d.date === selectedDate);
  return html`<div class="bkw-timecol">
    ${!selectedDate
      ? html`<div class="bkw-empty">${t("Select a day to see available times.")}</div>`
      : !dayObj || !dayObj.slots.length
      ? html`<div class="bkw-empty">${t("No times available on this day.")}</div>`
      : html`<div>
          <div class="lbl">${dayObj.label}</div>
          <div class="bkw-times">
            ${dayObj.slots.map((sl) => html`
              <div class="bkw-time" onClick=${() => onPick({ ...sl, dayLabel: dayObj.label })}>${sl.label}</div>`)}
          </div>
        </div>`}
  </div>`;
}

registry.component("BookingWidget", function (config) {
  injectStyles();
  const chooseStaff = config.assignment === "Chosen by Customer" && (config.staff || []).length > 0;
  const [staffId, setStaffId] = useState(
    chooseStaff && config.staff.length === 1 ? config.staff[0].id : null
  );
  const [selectedDate, setSelectedDate] = useState(null);
  const [picked, setPicked] = useState(null);
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [phone, setPhone] = useState("");
  const [message, setMessage] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [done, setDone] = useState(null);
  // Single-use proof of work the reserve endpoint requires; `altchaNonce` re-solves it
  // after every attempt, since the server spends the proof whether or not it succeeds.
  const [altcha, setAltcha] = useState("");
  const [altchaNonce, setAltchaNonce] = useState(0);

  const [zone, setZone] = useState(browserZone() || config.timezone || "UTC");

  const needStaff = chooseStaff && !staffId;
  const cal = useMonthSlots(config.slots_url, config.slug, staffId, zone, config.locale);

  if (config.allow_public === false) {
    return html`<div class="bkw"><div class="bkw-card">
      <div class="bkw-closed">${t("Online booking is currently closed. Please contact us to book.")}</div>
    </div></div>`;
  }

  if (done) {
    if (done.pay_url) { window.location = done.pay_url; return html`<div class="bkw"><div class="bkw-card"><div class="bkw-empty">${t("Redirecting to payment…")}</div></div></div>`; }
    return html`<div class="bkw"><div class="bkw-card"><div class="bkw-done">
      <div class="ok">✓</div>
      <h3>${done.needs_confirmation ? t("Booking received") : t("You're booked")}</h3>
      <p>${done.needs_confirmation
        ? t("We'll confirm your appointment shortly by email.")
        : t("A confirmation is on its way to your inbox.")}</p>
      ${done.confirmation_message ? html`<p class="bkw-note">${done.confirmation_message}</p>` : null}
      ${done.video_url ? html`<p><a href=${done.video_url}>${t("Join link")}</a></p>` : null}
      ${done.manage_url ? html`<a href=${done.manage_url}>${t("Reschedule or cancel →")}</a>` : null}
    </div></div></div>`;
  }

  if (needStaff) {
    return html`<div class="bkw"><div class="bkw-card">
      <div class="bkw-h">${t("Choose who you'd like to see")}</div>
      <div class="bkw-staff">
        ${config.staff.map((s) => html`
          <div class="bkw-chip" onClick=${() => setStaffId(s.id)}>${s.name}</div>`)}
      </div>
    </div></div>`;
  }

  if (picked) {
    async function submit(e) {
      e.preventDefault();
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
        const res = await window.fullfinity.api.request(config.reserve_url, {
          method: "POST",
          body: {
            slug: config.slug, start: picked.start, staff_id: picked.staff_id || staffId || null,
            name, email, phone, message, timezone: zone, altcha,
          },
        });
        setDone(res);
        window.scrollTo({ top: 0, behavior: "smooth" });
      } catch (err) {
        window.fullfinity?.toast?.error(err.message || t("Could not complete your booking."));
      } finally {
        setSubmitting(false);
        setAltcha("");
        setAltchaNonce((n) => n + 1);
      }
    }
    return html`<div class="bkw"><form class="bkw-card" onSubmit=${submit}>
      <div class="bkw-h">${t("Your details")}</div>
      <div class="bkw-sum">${picked.dayLabel} · ${picked.label} (${zone.replace(/_/g, " ")})${picked.staff_name ? " · " + picked.staff_name : ""}</div>
      <div class="bkw-form">
        <input class="bkw-in" placeholder=${t("Full name")} value=${name} onInput=${(e) => setName(e.target.value)} />
        <input class="bkw-in" type="email" placeholder=${t("Email")} value=${email} onInput=${(e) => setEmail(e.target.value)} />
        <input class="bkw-in" placeholder=${t("Phone (optional)")} value=${phone} onInput=${(e) => setPhone(e.target.value)} />
        <textarea class="bkw-in" placeholder=${t("Anything we should know? (optional)")} rows="3"
          value=${message} onInput=${(e) => setMessage(e.target.value)}></textarea>
        <${registry.component("Altcha")} onVerified=${setAltcha} nonce=${altchaNonce} />
        <button class="bkw-btn" type="submit" disabled=${submitting} aria-busy=${submitting}>
          ${submitting ? t("Booking…") : config.price > 0 ? t("Continue to payment") : t("Confirm booking")}
        </button>
        <button class="bkw-link" type="button" onClick=${() => setPicked(null)}>${t("← Back to times")}</button>
      </div>
    </form></div>`;
  }

  const multiStaff = chooseStaff && config.staff.length > 1;
  return html`<div class="bkw"><div class="bkw-card">
    <div class="bkw-h">${t("Pick a date & time")}</div>
    ${zonePicker(zone, (z) => { setZone(z); setSelectedDate(null); }, config.timezone)}
    ${multiStaff
      ? html`<div class="bkw-staff">
          ${config.staff.map((s) => html`
            <div class=${"bkw-chip" + (s.id === staffId ? " sel" : "")}
              onClick=${() => { setStaffId(s.id); setSelectedDate(null); }}>${s.name}</div>`)}
        </div>`
      : null}
    <div class="bkw-split">
      ${calendarView(cal, selectedDate, setSelectedDate)}
      ${timesColumn(cal, selectedDate, setPicked)}
    </div>
  </div></div>`;
});

registry.component("ManageBooking", function (config) {
  injectStyles();
  const [state, setState] = useState(config.state);
  const [when, setWhen] = useState(config.when);
  const [mode, setMode] = useState("view"); // view | reschedule
  const [busy, setBusy] = useState(false);
  const [selectedDate, setSelectedDate] = useState(null);
  const [zone, setZone] = useState(config.timezone || browserZone() || "UTC");
  const cal = useMonthSlots(config.slots_url, config.slug, null, zone, config.locale);

  async function doCancel() {
    if (!(await window.fullfinity.confirm({
      title: t("Cancel this appointment?"),
      message: t("The time is released and can be booked by someone else."),
      confirmLabel: t("Cancel Appointment"),
      cancelLabel: t("Keep It"),
      danger: true,
    }))) return;
    setBusy(true);
    try {
      await window.fullfinity.api.request(config.cancel_url, { method: "POST", body: {} });
      setState("Cancelled");
      setMode("view");
      window.fullfinity?.toast?.success(t("Your appointment was cancelled."));
    } catch (err) {
      window.fullfinity?.toast?.error(err.message || t("Could not cancel."));
    } finally { setBusy(false); }
  }

  async function pick(sl) {
    setBusy(true);
    try {
      const res = await window.fullfinity.api.request(config.reschedule_url, { method: "POST", body: { start: sl.start, timezone: zone } });
      setWhen(res.when);
      setMode("view");
      window.fullfinity?.toast?.success(t("Your appointment was rescheduled."));
    } catch (err) {
      window.fullfinity?.toast?.error(err.message || t("Could not reschedule."));
    } finally { setBusy(false); }
  }

  if (state === "Cancelled") {
    return html`<div class="bkw"><div class="bkw-card">
      <div class="bkw-h">${config.service}</div>
      <p class="bkw-closed">${t("This appointment is cancelled.")} <a href="/book/${config.slug}">${t("Book again →")}</a></p>
    </div></div>`;
  }

  if (mode === "reschedule") {
    return html`<div class="bkw"><div class="bkw-card">
      <div class="bkw-h">${t("Pick a new date & time")}</div>
      ${zonePicker(zone, (z) => { setZone(z); setSelectedDate(null); }, config.timezone)}
      <div class="bkw-split">
        ${calendarView(cal, selectedDate, setSelectedDate)}
        ${timesColumn(cal, selectedDate, (sl) => !busy && pick(sl))}
      </div>
      <div class="bkw-cal-nav" style="margin-top:12px"><button class="bkw-link" onClick=${() => setMode("view")}>${t("← Back")}</button></div>
    </div></div>`;
  }

  return html`<div class="bkw"><div class="bkw-card">
    <div class="bkw-h">${config.service}</div>
    <div class="bkw-sum">
      <div><strong>${t("When")}:</strong> ${when}</div>
      ${config.staff ? html`<div><strong>${t("With")}:</strong> ${config.staff}</div>` : null}
      ${config.location ? html`<div><strong>${config.location_type === "Video Call" ? t("Join") : t("Where")}:</strong> ${config.location}</div>` : null}
      <div><strong>${t("Status")}:</strong> ${state}</div>
    </div>
    ${config.can_change
      ? html`<div class="bkw-form">
          <button class="bkw-btn" onClick=${() => setMode("reschedule")} disabled=${busy}>${t("Reschedule")}</button>
          <button class="bkw-link" onClick=${doCancel} disabled=${busy}>${t("Cancel appointment")}</button>
        </div>`
      : html`<p class="bkw-closed">${t("This appointment can no longer be changed online.")}</p>`}
  </div></div>`;
});
