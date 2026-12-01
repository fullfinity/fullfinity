// Attendance Terminal — a window.fullfinity (Preact) island for the shared clock-in/out
// tablet. Auth is the device COOKIE (set once at pairing), so no token travels in requests;
// the db is passed as an X-DB-NAME header (read from this page's own URL). The whole flow —
// config → identify (PIN / badge / tap-your-name) → confirm (with a live camera when a photo
// is required) → punch → result — runs client-side; the server owns the credential resolution
// and the punch. Registered as <div data-component="AttendanceTerminal"> in the served shell.

import { registry, useState, useEffect, useRef, html } from '/core/static/src/js/framework.js';

const DB = (new URLSearchParams(location.search)).get('db') || '';

async function api(path, body) {
  try {
    const r = await fetch('/hr_attendance/terminal/' + path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-DB-NAME': DB },
      body: JSON.stringify(body || {}),
    });
    return await r.json();
  } catch (e) {
    return null;
  }
}

// The visitor's language, resolved server-side per request and injected as window.__ffLang.
// Passed to Intl so the clock's time format follows that language (e.g. 12- vs 24-hour) rather
// than the browser's locale. Undefined → Intl falls back to the runtime default.
const _lang = () =>
  (typeof window !== 'undefined' && (window.__ffLocale || window.__ffLang)
    ? String(window.__ffLocale || window.__ffLang).replace(/_/g, '-')
    : undefined);
const clockNow = () => new Date().toLocaleTimeString(_lang(), { hour: '2-digit', minute: '2-digit' });
const fmtTime = (iso) => {
  try { return new Date(iso).toLocaleTimeString(_lang(), { hour: '2-digit', minute: '2-digit' }); }
  catch (e) { return ''; }
};
const firstName = (n) => (n || '').split(' ')[0];

// --- inline icons (stroked, monochrome) ---
const IconBadge = () => html`<svg viewBox="0 0 24 24" fill="none" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="10" r="2.2"/><path d="M6.5 16c.4-1.6 1.6-2.5 2.5-2.5s2.1.9 2.5 2.5"/><path d="M15 9h4M15 12h4M15 15h2.5"/></svg>`;
const IconCheck = () => html`<svg viewBox="0 0 24 24" fill="none" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>`;
const IconWave = () => html`<svg viewBox="0 0 24 24" fill="none" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 8V5a2 2 0 0 0-4 0M14 8V4a2 2 0 0 0-4 0v1M10 8V6a2 2 0 0 0-4 0v6c0 4 2.5 7 7 7s7-3 7-7v-2a2 2 0 0 0-4 0"/></svg>`;

registry.component('AttendanceTerminal', function () {
  // cfg: null = loading, false = unavailable, {mode, require_photo, company} = live
  const [cfg, setCfg] = useState(null);
  const [screen, setScreen] = useState('idle'); // idle | confirm | result
  const [cred, setCred] = useState(null);        // {pin} | {badge} | {employee_id}
  const [current, setCurrent] = useState(null);  // identify result (employee + clock state)
  const [result, setResult] = useState(null);    // punch result
  const [pin, setPin] = useState('');
  const [search, setSearch] = useState('');
  const [employees, setEmployees] = useState([]);
  const [clock, setClock] = useState(clockNow());
  const [toast, setToast] = useState('');
  const [shake, setShake] = useState(0);
  const [busy, setBusy] = useState(false);
  const [camErr, setCamErr] = useState('');

  const videoRef = useRef(null);
  const streamRef = useRef(null);
  const badgeRef = useRef(null);
  const toastTimer = useRef(null);

  // Boot: pull the terminal config (mode / photo / company). A non-ok response (no device
  // cookie, terminal off) → the unavailable screen.
  useEffect(() => {
    api('config').then((r) => setCfg(r && r.ok ? r : false));
  }, []);

  // Header clock.
  useEffect(() => {
    const t = setInterval(() => setClock(clockNow()), 15000);
    return () => clearInterval(t);
  }, []);

  const showToast = (msg) => {
    setToast(msg);
    if (toastTimer.current) clearTimeout(toastTimer.current);
    toastTimer.current = setTimeout(() => setToast(''), 3200);
  };

  const stopCam = () => {
    if (streamRef.current) {
      try { streamRef.current.getTracks().forEach((t) => t.stop()); } catch (e) { /* ignore */ }
      streamRef.current = null;
    }
  };

  // Camera lifecycle — bound to the confirm screen when a photo is required.
  useEffect(() => {
    if (screen !== 'confirm' || !cfg || !cfg.require_photo) return undefined;
    let cancelled = false;
    setCamErr('');
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      setCamErr('Camera not supported on this device.');
      return undefined;
    }
    navigator.mediaDevices
      .getUserMedia({ video: { facingMode: 'user' }, audio: false })
      .then((stream) => {
        if (cancelled) { stream.getTracks().forEach((t) => t.stop()); return; }
        streamRef.current = stream;
        if (videoRef.current) videoRef.current.srcObject = stream;
      })
      .catch(() => { if (!cancelled) setCamErr('Camera blocked. Enable it to clock in.'); });
    return () => { cancelled = true; stopCam(); };
  }, [screen, cfg]);

  // Name-Only roster — loaded when idle in that mode.
  useEffect(() => {
    if (cfg && cfg.mode === 'Name Only' && screen === 'idle') {
      api('employees').then((r) => setEmployees(r && r.ok ? r.employees : []));
    }
  }, [cfg, screen]);

  // Badge mode — keep the hidden capture input focused so a wedge reader's keystrokes land.
  useEffect(() => {
    if (!cfg || cfg.mode !== 'Badge / RFID' || screen !== 'idle') return undefined;
    const focus = () => { try { badgeRef.current && badgeRef.current.focus(); } catch (e) { /* ignore */ } };
    focus();
    document.addEventListener('click', focus);
    return () => document.removeEventListener('click', focus);
  }, [cfg, screen]);

  const goIdle = () => {
    stopCam();
    setPin(''); setSearch(''); setCred(null); setCurrent(null); setResult(null);
    setBusy(false); setCamErr('');
    setScreen('idle');
  };

  const identify = async (credential) => {
    setCred(credential);
    const r = await api('identify', credential);
    if (!r || !r.ok) {
      if (r && r.reason === 'not_recognized') {
        setShake((s) => s + 1);
        showToast(cfg.mode === 'PIN' ? 'PIN not recognized' : 'Not recognized');
        setPin('');
      } else if (r && (r.reason === 'locked' || r.reason === 'rate_limited')) {
        // Too many wrong credentials from this device: it is paused for a while. Say so
        // rather than treating it as the terminal being switched off.
        setShake((s) => s + 1);
        showToast('Too many attempts. This terminal is paused for a few minutes.');
        setPin('');
      } else {
        setCfg(false); // unavailable
      }
      return;
    }
    setCurrent(r);
    setScreen('confirm');
  };

  const grabPhoto = () => {
    const v = videoRef.current;
    if (!v || !streamRef.current || !v.videoWidth) return null;
    const w = 480, h = Math.round(w * (v.videoHeight / v.videoWidth));
    const c = document.createElement('canvas');
    c.width = w; c.height = h;
    c.getContext('2d').drawImage(v, 0, 0, w, h);
    try { return c.toDataURL('image/jpeg', 0.7); } catch (e) { return null; }
  };

  const doPunch = async () => {
    setBusy(true);
    const payload = Object.assign({}, cred);
    if (cfg.require_photo) {
      const photo = grabPhoto();
      if (!photo) { setBusy(false); showToast('Camera required to clock in.'); return; }
      payload.photo = photo;
    }
    const r = await api('punch', payload);
    stopCam();
    setBusy(false);
    if (!r || !r.ok) {
      const reason = r && r.reason;
      if (reason === 'photo_required') showToast('A photo is required to clock in.');
      else if (reason === 'rate_limited' || reason === 'locked') { showToast('Too many attempts. This terminal is paused for a few minutes.'); goIdle(); }
      else if (reason === 'not_recognized') { showToast('Not recognized. Try again.'); goIdle(); }
      else showToast('Could not record. Try again.');
      return;
    }
    setResult(r);
    setScreen('result');
    setTimeout(goIdle, 4000);
  };

  // ---- PIN handlers ----
  const pinKey = (k) => {
    if (k === 'clear') { setPin(''); return; }
    if (k === 'go') { if (pin.length) identify({ pin }); return; }
    if (pin.length < 12) setPin(pin + k);
  };

  // ================= render =================
  const header = html`
    <div class="head">
      <div class="co">${(cfg && cfg.company) || 'Attendance'}</div>
      <div class="clock">${clock}</div>
    </div>
    <div class="rule"></div>`;

  let body;
  if (cfg === null) {
    body = html`<div class="center-msg">Loading…</div>`;
  } else if (cfg === false) {
    body = html`
      <div class="center-msg">
        <div class="big">Terminal unavailable</div>
        <div>This attendance terminal is turned off, or this device isn't paired. Ask your administrator to pair it from Setup.</div>
      </div>`;
  } else if (screen === 'result' && result) {
    const isOut = result.action === 'check_out';
    let meta = isOut ? ('Checked out at ' + fmtTime(result.time)) : ('Checked in at ' + fmtTime(result.time));
    if (isOut && result.today_hours != null) meta += ' · ' + result.today_hours + 'h today';
    body = html`
      <div class="result ${isOut ? 'out' : ''}">
        <div class="ring">${isOut ? IconWave() : IconCheck()}</div>
        <div class="big">${(isOut ? 'Goodbye, ' : 'Welcome, ') + firstName(result.name) + '!'}</div>
        <div class="meta">${meta}</div>
      </div>`;
  } else if (screen === 'confirm' && current) {
    const e = current.employee;
    const st = current.checked_in ? ('Checked in since ' + fmtTime(current.since)) : 'Not currently checked in';
    body = html`
      <div class="confirm">
        <div class="who">
          <div class="av">${e.initials}</div>
          <div class="nm">${e.name}</div>
          <div class="st">${st}</div>
        </div>
        ${cfg.require_photo && html`
          <div class="cam">
            <video ref=${videoRef} autoplay playsinline muted style=${camErr ? 'display:none' : ''}></video>
            ${camErr && html`<div class="camerr">${camErr}</div>`}
          </div>`}
        <div class="actions">
          <button class="btn ghost" onClick=${goIdle}>Cancel</button>
          <button
            class="btn ${current.checked_in ? 'out' : 'in'}"
            disabled=${busy || undefined}
            onClick=${doPunch}
          >${current.checked_in ? 'Check Out' : 'Check In'}</button>
        </div>
      </div>`;
  } else if (cfg.mode === 'PIN') {
    const layout = ['1', '2', '3', '4', '5', '6', '7', '8', '9', 'clear', '0', 'go'];
    body = html`
      <div class="prompt">Enter your PIN</div>
      <div class="sub">Then press ✓ to clock in or out</div>
      <div class="pin ${shake ? 'shake' : ''}" key=${'pin-' + shake}>
        <div class="dots">
          ${[0, 1, 2, 3, 4, 5].map((i) => html`<div class="dot ${i < pin.length ? 'on' : ''}"></div>`)}
        </div>
        <div class="pad">
          ${layout.map((k) => {
            if (k === 'clear') return html`<div class="key wide" onClick=${() => pinKey('clear')}>Clear</div>`;
            if (k === 'go') return html`<div class="key go" onClick=${() => pinKey('go')}>✓</div>`;
            return html`<div class="key" onClick=${() => pinKey(k)}>${k}</div>`;
          })}
        </div>
      </div>`;
  } else if (cfg.mode === 'Badge / RFID') {
    body = html`
      <div class="prompt">Scan your badge</div>
      <div class="sub">Hold your badge to the reader</div>
      <div class="badge-box"><div class="badge-ico wait">${IconBadge()}</div></div>
      <input
        class="badge-in"
        ref=${badgeRef}
        autocomplete="off"
        autocapitalize="off"
        autocorrect="off"
        onKeyDown=${(ev) => {
          if (ev.key === 'Enter') {
            const v = (ev.target.value || '').trim();
            ev.target.value = '';
            if (v) identify({ badge: v });
          }
        }}
      />`;
  } else {
    // Name Only
    const q = (search || '').toLowerCase().trim();
    const list = q ? employees.filter((e) => e.name.toLowerCase().indexOf(q) >= 0) : employees;
    body = html`
      <div class="prompt">Tap your name</div>
      <input
        class="search"
        placeholder="Search…"
        autocomplete="off"
        value=${search}
        onInput=${(ev) => setSearch(ev.target.value)}
      />
      <div class="grid">
        ${!list.length
          ? html`<div class="center-msg">${employees.length ? 'No matching employee.' : 'Loading…'}</div>`
          : list.map((e) => html`
              <div class="tile" onClick=${() => identify({ employee_id: e.id })}>
                <div class="av">${e.initials}</div>
                <div class="nm">${e.name}</div>
                ${e.department && html`<div class="dp">${e.department}</div>`}
              </div>`)}
      </div>`;
  }

  return html`
    <div id="app">
      ${header}
      <div class="body">${body}</div>
      <div class="toast ${toast ? 'show' : ''}">${toast}</div>
    </div>`;
});
