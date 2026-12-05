// Sign — the drag-and-drop field editor (sender) and the signing surface (signer).
// One island, four modes: prepare | sign | done | closed. Field coordinates are
// page fractions (top-left origin) so they line up with the server-side stamp.
import { registry, useState, useEffect, useRef, html, t } from '/core/static/src/js/framework.js';

const toast = window.fullfinity && window.fullfinity.toast;

// Functional per-role field colours (so each party's fields are distinguishable,
// like DocuSign). Roles store a hex colour directly (chosen from a swatch picker
// in the backend, or auto-assigned from this default palette in the editor).
const PALETTE = ['#4f46e5', '#2563eb', '#7c3aed', '#b45309', '#e11d48', '#475569', '#c026d3', '#0284c7'];
const FALLBACK_COLOR = '#4f46e5';
function isHex(c) { return typeof c === 'string' && /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.test(c); }

const DEFAULT_SIZE = {
  Signature: { w: 0.22, h: 0.05 }, Initials: { w: 0.10, h: 0.045 },
  Text: { w: 0.26, h: 0.032 }, Date: { w: 0.16, h: 0.032 }, Checkbox: { w: 0.03, h: 0.022 },
};

function colorOf(c) { return isHex(c) ? c : FALLBACK_COLOR; }
function roleColor(roles, roleId) {
  const r = roles.find((x) => x.id === roleId);
  return r ? colorOf(r.color) : FALLBACK_COLOR;
}
function post(url, body) {
  return fetch(url, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  }).then(async (res) => {
    if (!res.ok) {
      let msg = t('Something went wrong.');
      try { const e = await res.json(); msg = e.details || e.detail || e.message || msg; } catch (e) {}
      throw new Error(msg);
    }
    return res.json();
  });
}

// ---------------------------------------------------------------- signature pad
function SignaturePad({ signerName, onDone, onCancel }) {
  const canvasRef = useRef(null);
  const drawing = useRef(false);
  const dirty = useRef(false);
  const [tab, setTab] = useState('draw');
  const [typed, setTyped] = useState(signerName || '');

  useEffect(() => {
    const c = canvasRef.current; if (!c) return;
    const ctx = c.getContext('2d');
    ctx.lineWidth = 2.2; ctx.lineCap = 'round'; ctx.strokeStyle = '#0b1e6b';
    const pos = (e) => {
      const r = c.getBoundingClientRect();
      const p = e.touches ? e.touches[0] : e;
      return { x: (p.clientX - r.left) * (c.width / r.width), y: (p.clientY - r.top) * (c.height / r.height) };
    };
    const down = (e) => { drawing.current = true; dirty.current = true; const { x, y } = pos(e); ctx.beginPath(); ctx.moveTo(x, y); e.preventDefault(); };
    const move = (e) => { if (!drawing.current) return; const { x, y } = pos(e); ctx.lineTo(x, y); ctx.stroke(); e.preventDefault(); };
    const up = () => { drawing.current = false; };
    c.addEventListener('pointerdown', down); c.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
    return () => { c.removeEventListener('pointerdown', down); c.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up); };
  }, [tab]);

  function clear() {
    const c = canvasRef.current; c.getContext('2d').clearRect(0, 0, c.width, c.height); dirty.current = false;
  }
  function apply() {
    let dataUrl;
    if (tab === 'type') {
      if (!typed.trim()) { toast && toast.error(t('Type your name first.')); return; }
      const c = document.createElement('canvas'); c.width = 620; c.height = 170;
      const ctx = c.getContext('2d');
      ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
      let fs = 64;                                    // shrink to fit long names
      do { ctx.font = `italic ${fs}px Georgia, serif`; fs -= 3; }
      while (fs > 14 && ctx.measureText(typed).width > c.width - 28);
      ctx.fillStyle = '#0b1e6b';
      ctx.fillText(typed, c.width / 2, c.height / 2);
      dataUrl = c.toDataURL('image/png');
    } else {
      if (!dirty.current) { toast && toast.error(t('Draw your signature first.')); return; }
      dataUrl = canvasRef.current.toDataURL('image/png');
    }
    onDone(dataUrl);
  }

  const overlay = { position: 'fixed', inset: 0, background: 'rgba(0,0,0,.5)', display: 'flex',
    alignItems: 'center', justifyContent: 'center', zIndex: 50 };
  const card = { background: 'var(--surface)', borderRadius: '12px', padding: '18px', width: 'min(560px, 92vw)',
    boxShadow: 'var(--shadow)' };
  const tabBtn = (active) => ({ flex: 1, padding: '8px', borderRadius: '8px', cursor: 'pointer',
    border: '1px solid var(--border)', fontWeight: 600,
    background: active ? 'var(--accent)' : 'transparent', color: active ? 'var(--accent-ink)' : 'var(--ink)' });

  return html`
    <div style=${overlay} onClick=${(e) => { if (e.target === e.currentTarget) onCancel(); }}>
      <div style=${card}>
        <div style=${{ display: 'flex', gap: '8px', marginBottom: '14px' }}>
          <button style=${tabBtn(tab === 'draw')} onClick=${() => setTab('draw')}>${t('Draw')}</button>
          <button style=${tabBtn(tab === 'type')} onClick=${() => setTab('type')}>${t('Type')}</button>
        </div>
        ${tab === 'draw' ? html`
          <canvas ref=${canvasRef} width="520" height="170"
            style=${{ width: '100%', height: '170px', background: '#fff', border: '1px dashed var(--border)', borderRadius: '8px', touchAction: 'none' }}></canvas>
        ` : html`
          <input value=${typed} onInput=${(e) => setTyped(e.target.value)} placeholder=${t('Type your full name')}
            style=${{ width: '100%', padding: '14px', fontSize: '30px', fontStyle: 'italic', fontFamily: 'Georgia, serif',
              textAlign: 'center', border: '1px dashed var(--border)', borderRadius: '8px', background: '#fff', color: '#0b1e6b' }} />
        `}
        <div style=${{ display: 'flex', justifyContent: 'space-between', marginTop: '14px' }}>
          <button class="sg-btn" onClick=${clear} style=${{ visibility: tab === 'draw' ? 'visible' : 'hidden' }}>${t('Clear')}</button>
          <div style=${{ display: 'flex', gap: '8px' }}>
            <button class="sg-btn" onClick=${onCancel}>${t('Cancel')}</button>
            <button class="sg-btn primary" onClick=${apply}>${t('Apply')}</button>
          </div>
        </div>
      </div>
    </div>`;
}

// ---------------------------------------------------------------- input modal
// A themed replacement for window.prompt — the native dialog can't be branded and
// looks foreign. kind: 'text' | 'date' | 'textarea'.
function InputModal({ title, initial, kind, placeholder, okLabel, onSubmit, onCancel }) {
  const [val, setVal] = useState(initial || '');
  const inputRef = useRef(null);
  useEffect(() => { if (inputRef.current) inputRef.current.focus(); }, []);
  function submit() { onSubmit(val); }
  function onKey(e) {
    if (e.key === 'Escape') onCancel();
    else if (e.key === 'Enter' && kind !== 'textarea') submit();
  }
  const overlay = { position: 'fixed', inset: 0, background: 'rgba(0,0,0,.5)', display: 'flex',
    alignItems: 'center', justifyContent: 'center', zIndex: 60 };
  const card = { background: 'var(--surface)', borderRadius: '10px', padding: '20px',
    width: 'min(460px, 92vw)', boxShadow: 'var(--shadow)' };
  return html`
    <div style=${overlay} onClick=${(e) => { if (e.target === e.currentTarget) onCancel(); }}>
      <div style=${card}>
        <div style=${{ fontWeight: 650, marginBottom: '10px', color: 'var(--ink)' }}>${title}</div>
        ${kind === 'textarea'
          ? html`<textarea class="sg-input" ref=${inputRef} rows="3" placeholder=${placeholder || ''} value=${val}
              onKeyDown=${onKey} onInput=${(e) => setVal(e.target.value)} style=${{ resize: 'vertical' }}></textarea>`
          : html`<input class="sg-input" ref=${inputRef} type=${kind === 'date' ? 'date' : 'text'} placeholder=${placeholder || ''}
              value=${val} onKeyDown=${onKey} onInput=${(e) => setVal(e.target.value)} />`}
        <div style=${{ display: 'flex', justifyContent: 'flex-end', gap: '8px', marginTop: '16px' }}>
          <button class="sg-btn" onClick=${onCancel}>${t('Cancel')}</button>
          <button class="sg-btn primary" onClick=${submit}>${okLabel || t('OK')}</button>
        </div>
      </div>
    </div>`;
}

// ---------------------------------------------------------------- one field box
function FieldBox({ f, roles, mode, active, editable, value, onClick, onPointerDown, onResize, onDelete }) {
  const color = roleColor(roles, f.role_id);
  const style = {
    position: 'absolute', left: `${f.x * 100}%`, top: `${f.y * 100}%`,
    width: `${f.w * 100}%`, height: `${f.h * 100}%`,
    border: `1.5px solid ${color}`, borderRadius: '3px',
    background: active ? `${color}22` : `${color}14`,
    boxSizing: 'border-box',
    cursor: mode === 'prepare' ? 'move' : (editable ? 'pointer' : 'default'),
    // overflow visible so the delete/resize handles (negative offsets) aren't clipped;
    // the field's own content is clipped by the inner wrapper instead.
    overflow: 'visible', userSelect: 'none',
  };
  const clip = { position: 'absolute', inset: 0, overflow: 'hidden', display: 'flex',
    alignItems: 'center', justifyContent: 'center', fontSize: '11px', color, borderRadius: '3px' };
  const label = f.label || f.type;
  let inner;
  if (value && value.image) {
    inner = html`<img src=${value.image} style=${{ maxWidth: '100%', maxHeight: '100%' }} />`;
  } else if (f.value_signature_url) {
    inner = html`<img src=${f.value_signature_url} style=${{ maxWidth: '100%', maxHeight: '100%' }} />`;
  } else if (value && value.text != null && value.text !== '') {
    inner = html`<span style=${{ color: 'var(--ink)' }}>${value.text}</span>`;
  } else if (f.value_text) {
    inner = html`<span style=${{ color: 'var(--ink)' }}>${f.value_text}</span>`;
  } else if (f.type === 'Checkbox' && (value && value.checked)) {
    inner = html`<span style=${{ color: 'var(--ink)', fontWeight: 700 }}>✕</span>`;
  } else {
    inner = html`<span style=${{ opacity: .8 }}>${label}${f.required ? ' *' : ''}</span>`;
  }
  return html`
    <div style=${style} onPointerDown=${onPointerDown} onClick=${onClick}>
      <div style=${clip}>${inner}</div>
      ${mode === 'prepare' && editable ? html`
        <div onClick=${(e) => { e.stopPropagation(); onDelete(); }}
          style=${{ position: 'absolute', top: '-9px', right: '-9px', width: '18px', height: '18px', borderRadius: '50%',
            background: '#dc2626', color: '#fff', fontSize: '12px', lineHeight: '18px', textAlign: 'center', cursor: 'pointer' }}>×</div>
        <div onPointerDown=${onResize}
          style=${{ position: 'absolute', bottom: '-4px', right: '-4px', width: '12px', height: '12px',
            background: color, borderRadius: '2px', cursor: 'nwse-resize' }}></div>
      ` : null}
    </div>`;
}

// ---------------------------------------------------------------- OTP gate
// Shown before signing when the sender requires email verification. Auto-sends a
// code on mount; the signer enters it to unlock the document.
function OtpGate({ email, requestUrl, verifyUrl, onVerified }) {
  const [code, setCode] = useState('');
  const [busy, setBusy] = useState(false);
  const sentRef = useRef(false);

  useEffect(() => {
    if (sentRef.current) return;
    sentRef.current = true;
    post(requestUrl, {}).catch(() => {});
  }, []);

  async function resend() {
    setBusy(true);
    try { await post(requestUrl, {}); toast && toast.success(t('A new code is on its way.')); }
    catch (e) { toast && toast.error(e.message); } finally { setBusy(false); }
  }
  async function verify() {
    if (!code.trim()) { toast && toast.error(t('Enter the code from your email.')); return; }
    setBusy(true);
    try { await post(verifyUrl, { code: code.trim() }); onVerified(); }
    catch (e) { toast && toast.error(e.message); setBusy(false); }
  }

  const card = { maxWidth: 420, margin: '60px auto 0', background: 'var(--surface)', border: '1px solid var(--border)',
    borderRadius: '12px', padding: '28px', boxShadow: 'var(--shadow)', textAlign: 'center' };
  return html`
    <div style=${card}>
      <div style=${{ fontSize: '18px', fontWeight: 650, marginBottom: '8px' }}>${t('Verify your email')}</div>
      <p style=${{ color: 'var(--muted)', fontSize: '14px', marginTop: 0 }}>
        ${t('We sent a 6-digit code to {email}. Enter it to continue.', { email })}</p>
      <input class="sg-input" inputMode="numeric" maxlength="6" placeholder="000000"
        value=${code} onKeyDown=${(e) => e.key === 'Enter' && verify()}
        onInput=${(e) => setCode(e.target.value.replace(/[^0-9]/g, ''))}
        style=${{ textAlign: 'center', letterSpacing: '6px', fontSize: '20px', margin: '8px 0 16px' }} />
      <button class="sg-btn primary" style=${{ width: '100%' }} disabled=${busy} onClick=${verify}>
        ${busy ? t('Verifying…') : t('Verify & Continue')}</button>
      <div style=${{ marginTop: '12px' }}>
        <button class="sg-btn" style=${{ border: 'none', color: 'var(--muted)' }} disabled=${busy} onClick=${resend}>
          ${t('Resend Code')}</button>
      </div>
    </div>`;
}

// ---------------------------------------------------------------- main island
registry.component('SignEditor', function (props) {
  const mode = props.mode;

  if (mode === 'done') {
    return html`<div class="sg-empty" style=${{ paddingTop: '80px' }}>
      <h2 style=${{ marginBottom: '8px' }}>${t('All done — thank you!')}</h2>
      <p>${t('This document has been fully signed.')}</p>
      ${props.signedUrl ? html`<p style=${{ marginTop: '20px' }}>
        <a class="sg-btn primary" href=${props.signedUrl} style=${{ textDecoration: 'none' }} target="_blank">${t('Download signed document')}</a></p>` : null}
    </div>`;
  }
  if (mode === 'closed') {
    return html`<div class="sg-empty" style=${{ paddingTop: '80px' }}>
      <h2>${props.state}</h2>
      <p>${t('This document is no longer available for signature.')}</p></div>`;
  }

  const [pages] = useState(props.pages || []);
  const [roles, setRoles] = useState(props.roles || []);
  const [fields, setFields] = useState((props.fields || []).map((f) => ({ ...f })));
  const [selType, setSelType] = useState((props.fieldTypes || ['Signature'])[0]);
  const [selRole, setSelRole] = useState((props.roles && props.roles[0] && props.roles[0].id) || null);
  const [selField, setSelField] = useState(null);
  const [values, setValues] = useState({});     // sign mode: {fieldId: {image|text|checked}}
  const [consent, setConsent] = useState(false);
  const [padField, setPadField] = useState(null);
  const [modal, setModal] = useState(null);     // {title, initial, kind, onSubmit}
  const [busy, setBusy] = useState(false);
  const [otpOk, setOtpOk] = useState(!props.otpRequired || props.otpVerified);
  const drag = useRef(null);
  const dragType = useRef(null);                 // field type being dragged from the toolbar
  const [dropPage, setDropPage] = useState(null); // page index currently hovered while dragging
  let tempId = useRef(-1);

  // ------------------------------------------------------- prepare interactions
  function addRole() {
    setModal({
      title: t('Add a role'), kind: 'text', placeholder: t('e.g. Customer, Employee'), okLabel: t('Add Role'),
      onSubmit: (name) => {
        setModal(null);
        if (!name || !name.trim()) return;
        const id = tempId.current--;
        const color = PALETTE[roles.length % PALETTE.length];
        setRoles([...roles, { id, name: name.trim(), color, sequence: roles.length + 1 }]);
        setSelRole(id);
      },
    });
  }
  // Drop / click a field of `type` centred on (clientX, clientY) within page `rect`.
  function addFieldAt(clientX, clientY, pageIndex, type, rect) {
    if (mode !== 'prepare') return;
    if (selRole == null) { toast && toast.error(t('Add a role first.')); return; }
    const sz = DEFAULT_SIZE[type] || DEFAULT_SIZE.Signature;
    const x = Math.min(Math.max((clientX - rect.left) / rect.width - sz.w / 2, 0), 1 - sz.w);
    const y = Math.min(Math.max((clientY - rect.top) / rect.height - sz.h / 2, 0), 1 - sz.h);
    const nf = { id: tempId.current--, page: pageIndex, type, x, y, w: sz.w, h: sz.h,
      role_id: selRole, required: true, label: '' };
    setFields((prev) => [...prev, nf]); setSelField(nf.id);
  }
  // Click-to-place fallback (touch / no-drag): uses the currently selected type.
  function placeField(e, pageIndex) {
    if (drag.current) return;            // ignore clicks that end a field drag
    addFieldAt(e.clientX, e.clientY, pageIndex, selType, e.currentTarget.getBoundingClientRect());
  }
  // Drop a toolbar field type onto a page.
  function onPageDrop(e, pageIndex) {
    e.preventDefault();
    setDropPage(null);
    const type = dragType.current; dragType.current = null;
    if (!type) return;
    addFieldAt(e.clientX, e.clientY, pageIndex, type, e.currentTarget.getBoundingClientRect());
  }
  function startMove(e, f, pageEl) {
    if (mode !== 'prepare') return;
    e.stopPropagation();
    const r = pageEl.getBoundingClientRect();
    const ox = (e.clientX - r.left) / r.width - f.x;
    const oy = (e.clientY - r.top) / r.height - f.y;
    drag.current = { id: f.id, kind: 'move', ox, oy, rect: r };
    setSelField(f.id);
  }
  function startResize(e, f, pageEl) {
    e.stopPropagation();
    const r = pageEl.getBoundingClientRect();
    drag.current = { id: f.id, kind: 'resize', rect: r };
  }
  useEffect(() => {
    function moveHandler(e) {
      const d = drag.current; if (!d) return;
      const r = d.rect;
      setFields((prev) => prev.map((f) => {
        if (f.id !== d.id) return f;
        if (d.kind === 'move') {
          const x = Math.min(Math.max((e.clientX - r.left) / r.width - d.ox, 0), 1 - f.w);
          const y = Math.min(Math.max((e.clientY - r.top) / r.height - d.oy, 0), 1 - f.h);
          return { ...f, x, y };
        }
        const w = Math.min(Math.max((e.clientX - r.left) / r.width - f.x, 0.02), 1 - f.x);
        const h = Math.min(Math.max((e.clientY - r.top) / r.height - f.y, 0.015), 1 - f.y);
        return { ...f, w, h };
      }));
    }
    function upHandler() { if (drag.current) setTimeout(() => { drag.current = null; }, 0); }
    window.addEventListener('pointermove', moveHandler);
    window.addEventListener('pointerup', upHandler);
    return () => { window.removeEventListener('pointermove', moveHandler); window.removeEventListener('pointerup', upHandler); };
  }, []);

  function deleteField(id) { setFields(fields.filter((f) => f.id !== id)); }

  async function save() {
    setBusy(true);
    try {
      await post(props.saveUrl, {
        roles: roles.map((r) => ({ id: r.id, name: r.name, color: r.color, sequence: r.sequence })),
        fields: fields.map((f) => ({ page: f.page, type: f.type, x: f.x, y: f.y, w: f.w, h: f.h,
          role_id: f.role_id, required: f.required, label: f.label })),
      });
      toast && toast.success(t('Saved.'));
      if (props.backUrl) window.location.href = props.backUrl;
    } catch (e) { toast && toast.error(e.message); } finally { setBusy(false); }
  }

  // ------------------------------------------------------- sign interactions
  const myFields = fields.filter((f) => f.role_id === props.signerRoleId);
  function fieldFilled(f) {
    const v = values[f.id];
    if (f.type === 'Signature' || f.type === 'Initials') return !!(v && v.image);
    if (f.type === 'Checkbox') return !f.required || (v && v.checked);
    return !!(v && v.text && v.text.trim());
  }
  const allRequiredDone = myFields.filter((f) => f.required).every(fieldFilled);

  function onFieldClick(f) {
    if (mode !== 'sign') return;
    if (f.role_id !== props.signerRoleId) return;
    if (f.type === 'Signature' || f.type === 'Initials') { setPadField(f); return; }
    if (f.type === 'Checkbox') {
      setValues({ ...values, [f.id]: { checked: !(values[f.id] && values[f.id].checked) } }); return;
    }
    const cur = (values[f.id] && values[f.id].text) || '';
    const def = f.type === 'Date' ? (cur || new Date().toISOString().slice(0, 10)) : cur;
    setModal({
      title: f.label || f.type, kind: f.type === 'Date' ? 'date' : 'text', initial: def, okLabel: t('Apply'),
      onSubmit: (text) => { setModal(null); if (text != null) setValues({ ...values, [f.id]: { text } }); },
    });
  }
  async function submit() {
    if (!consent) { toast && toast.error(t('Please accept the consent statement.')); return; }
    if (!allRequiredDone) { toast && toast.error(t('Please complete all required fields.')); return; }
    setBusy(true);
    const payload = { consent: true, consent_text: props.consent || '', fields: {} };
    myFields.forEach((f) => {
      const v = values[f.id]; if (!v) return;
      if (v.image) payload.fields[f.id] = v.image;
      else if (v.checked != null) payload.fields[f.id] = v.checked;
      else if (v.text != null) payload.fields[f.id] = v.text;
    });
    try {
      const res = await post(props.submitUrl, payload);
      if (res.completed && res.signedUrl) window.location.href = res.signedUrl;
      else window.location.reload();
    } catch (e) { toast && toast.error(e.message); setBusy(false); }
  }
  function decline() {
    setModal({
      title: t('Decline to sign'), kind: 'textarea', placeholder: t('Reason (optional)'), okLabel: t('Decline'),
      onSubmit: async (reason) => {
        setModal(null); setBusy(true);
        try { await post(props.declineUrl, { reason: reason || '' }); window.location.reload(); }
        catch (e) { toast && toast.error(e.message); setBusy(false); }
      },
    });
  }

  // ------------------------------------------------------------------- render
  const pageEls = pages.map((pg, i) => {
    const ref = useRef(null);
    const pageFields = fields.filter((f) => f.page === i);
    const dropStyle = dropPage === i
      ? { outline: '2px dashed var(--accent)', outlineOffset: '2px' } : {};
    return html`
      <div class="sg-page-wrap" ref=${ref} style=${dropStyle}
        onClick=${(e) => { if (e.target.tagName === 'IMG') placeField(e, i); }}
        onDragOver=${(e) => { if (mode === 'prepare' && dragType.current) { e.preventDefault(); if (dropPage !== i) setDropPage(i); } }}
        onDragLeave=${(e) => { if (dropPage === i && !e.currentTarget.contains(e.relatedTarget)) setDropPage(null); }}
        onDrop=${(e) => onPageDrop(e, i)}>
        <img class="sg-page-img" src=${pg.image} draggable="false"
          alt=${t('Page {page} of {total}', { page: i + 1, total: pages.length })} />
        ${pageFields.map((f) => html`
          <${FieldBox} key=${f.id} f=${f} roles=${roles} mode=${mode}
            active=${selField === f.id || (mode === 'sign' && f.role_id === props.signerRoleId && !fieldFilled(f))}
            editable=${mode === 'prepare' || (mode === 'sign' && f.role_id === props.signerRoleId)}
            value=${values[f.id]}
            onPointerDown=${(e) => mode === 'prepare' ? startMove(e, f, ref.current) : null}
            onClick=${(e) => { e.stopPropagation(); mode === 'prepare' ? setSelField(f.id) : onFieldClick(f); }}
            onResize=${(e) => startResize(e, f, ref.current)}
            onDelete=${() => deleteField(f.id)} />`)}
      </div>`;
  });

  const bar = { position: 'fixed', left: 0, right: 0, bottom: 0, zIndex: 30, background: 'var(--surface)',
    borderTop: '1px solid var(--border)', padding: '12px 18px', display: 'flex', alignItems: 'center',
    gap: '12px', flexWrap: 'wrap', boxShadow: '0 -4px 16px rgba(0,0,0,.05)' };

  const prepareBar = mode === 'prepare' ? html`
    <div style=${bar}>
      <strong style=${{ marginRight: '4px' }}>${t('Drag a field onto the page:')}</strong>
      ${(props.fieldTypes || []).map((tp) => html`
        <button class="sg-btn ${selType === tp ? 'primary' : ''}" draggable=${true}
          style=${{ cursor: 'grab' }}
          onDragStart=${(e) => { dragType.current = tp; setSelType(tp); e.dataTransfer.effectAllowed = 'copy'; e.dataTransfer.setData('text/plain', tp); }}
          onDragEnd=${() => { dragType.current = null; setDropPage(null); }}
          onClick=${() => setSelType(tp)}>${tp}</button>`)}
      <span style=${{ width: '1px', height: '24px', background: 'var(--border)' }}></span>
      <strong>${t('Role:')}</strong>
      ${roles.map((r) => html`
        <button class="sg-btn" onClick=${() => setSelRole(r.id)}
          style=${{ borderColor: colorOf(r.color), color: selRole === r.id ? '#fff' : colorOf(r.color),
            background: selRole === r.id ? colorOf(r.color) : 'transparent', fontWeight: 600 }}>${r.name}</button>`)}
      <button class="sg-btn" onClick=${addRole}>${t('+ Role')}</button>
      <div style=${{ marginLeft: 'auto', display: 'flex', gap: '8px' }}>
        ${props.backUrl ? html`<a class="sg-btn" href=${props.backUrl} style=${{ textDecoration: 'none' }}>${t('Back')}</a>` : null}
        <button class="sg-btn primary" disabled=${busy} aria-busy=${busy} onClick=${save}>${busy ? t('Saving…') : t('Save Layout')}</button>
      </div>
    </div>` : null;

  const remaining = myFields.filter((f) => f.required && !fieldFilled(f)).length;
  const signBar = mode === 'sign' ? html`
    <div style=${bar}>
      <label style=${{ display: 'flex', alignItems: 'center', gap: '8px', cursor: 'pointer', maxWidth: '55%' }}>
        <input type="checkbox" checked=${consent} onChange=${(e) => setConsent(e.target.checked)} />
        <span style=${{ fontSize: '13px', color: 'var(--muted)' }}>${props.consent || t('I agree to sign electronically.')}</span>
      </label>
      <div style=${{ marginLeft: 'auto', display: 'flex', gap: '8px', alignItems: 'center' }}>
        <span style=${{ color: 'var(--muted)', fontSize: '13px' }}>
          ${remaining ? t('Required fields left: {count}', { count: remaining }) : t('All fields complete')}</span>
        <button class="sg-btn" disabled=${busy} onClick=${decline}>${t('Decline')}</button>
        <button class="sg-btn primary" disabled=${busy || !consent || !allRequiredDone} onClick=${submit}>
          ${busy ? t('Signing…') : t('Sign & Finish')}</button>
      </div>
    </div>` : null;

  // Email-verification gate — block the document until the signer enters the OTP.
  // Placed after all hooks so hook order stays stable across renders.
  if (mode === 'sign' && !otpOk) {
    return html`<${OtpGate} email=${props.signerEmail} requestUrl=${props.requestOtpUrl}
      verifyUrl=${props.verifyOtpUrl} onVerified=${() => setOtpOk(true)} />`;
  }

  return html`
    <div>
      ${mode === 'sign' && props.signerName ? html`<p style=${{ color: 'var(--muted)', marginTop: 0 }}>
        ${t('Signing as {name} — click the highlighted fields to fill them.', { name: props.signerName })}</p>` : null}
      ${pages.length ? pageEls : html`<div class="sg-empty">${t('No document pages to show.')}</div>`}
      ${prepareBar}
      ${signBar}
      ${padField ? html`<${SignaturePad} signerName=${props.signerName}
        onCancel=${() => setPadField(null)}
        onDone=${(img) => { setValues({ ...values, [padField.id]: { image: img } }); setPadField(null); }} />` : null}
      ${modal ? html`<${InputModal} ...${modal} onCancel=${() => setModal(null)} />` : null}
    </div>`;
});
