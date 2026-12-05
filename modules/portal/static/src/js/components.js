// Portal frontend islands, built on the shared window.fullfinity framework
// (Preact + htm). Three components:
//   - PortalAction: a document action button that posts to the SECURED portal
//     route and renders the result via the framework toast.
//   - PortalNotifications: a headless island that owns the notification
//     WebSocket for authenticated portal pages.
//   - PortalSidebar: a headless island that runs the menu — the icon rail on a
//     wide screen and the drawer on a phone.
//   - PortalAppSearch: a headless island that opens the App header's search box on a
//     phone, where the bar shows only its icon.
//
// Reuses window.fullfinity.toast for all notifications — the portal does not
// ship its own toast UI.

import {
  registry,
  html,
  useState,
  useEffect,
  api,
  t,
  confirm as confirmDialog,
  bus,
} from '/core/static/src/js/framework.js';

const toast = window.fullfinity.toast;

// Render a notification via the framework toast. Prefer an explicit `level`
// (success/error/warning/info); fall back to mapping the legacy `icon` hint.
function toastFromNotification(n) {
  if (!n || (!n.title && !n.message)) return;
  const valid = ['success', 'error', 'warning', 'info'];
  const level = valid.includes(n.level) ? n.level :
    (n.icon === 'success' || n.icon === 'check') ? 'success' :
    (n.icon === 'error' || n.icon === 'danger') ? 'error' :
    (n.icon === 'warning' || n.icon === 'alert') ? 'warning' : 'info';
  toast.show({ type: level, title: n.title, message: n.message || '' });
}

// Document action button. Posts to the portal's own access-controlled route
// (/portal/<type>/<id>/action/<method>) — deliberately NOT the generic
// /api/execute endpoint, which would bypass portal contact-scoping.
registry.component('PortalAction', function (props) {
  const { url, label, icon, buttonClass = 'portal-btn portal-btn-secondary', confirm } = props;
  const [busy, setBusy] = useState(false);

  async function onClick() {
    if (busy) return;
    // `confirm` is the button's authored prompt, normalized by the backend to
    // {title, message, label, variant}, asked in the framework's own dialog.
    if (confirm && !(await confirmDialog({
      title: confirm.title || '',
      message: confirm.message || t('Are you sure you want to proceed?'),
      confirmLabel: confirm.label || undefined,
      danger: confirm.variant === 'danger' || confirm.variant === 'red',
    }))) return;
    setBusy(true);
    try {
      const res = await fetch(url, {
        method: 'POST',
      });
      if (!res.ok) {
        let message = t('Something went wrong. Please try again.');
        // Framework error responses use {error, details}; tolerate detail/message too.
        try { const e = await res.json(); message = e.details || e.detail || e.message || message; } catch (e) {}
        toast.show({ type: 'error', title: t('Error'), message });
        return;
      }
      const contentType = res.headers.get('content-type') || '';
      if (!contentType.includes('application/json')) {
        window.location.reload();
        return;
      }
      const data = await res.json();
      if (data.type === 'url' && data.url) {
        window.location.href = data.url;
      } else if (data.type === 'notification') {
        // Toast is the feedback; refresh only if the action opted into it.
        toastFromNotification(data);
        if (data.reload) setTimeout(() => window.location.reload(), 1800);
      } else {
        window.location.reload();
      }
    } catch (e) {
      window.location.reload();
    } finally {
      setBusy(false);
    }
  }

  return html`
    <button type="button" class=${buttonClass} disabled=${busy} aria-busy=${busy} onClick=${onClick}>
      ${icon && html`<i class="bi ${icon}"></i> `}${label}
    </button>
  `;
});

// Headless island: opens the shared /api/ws socket (authenticated via the
// access_token cookie) and routes async, server-initiated notifications into
// the toast. Rendered once, only on authenticated portal pages.
//
// The one socket of the page: another island that needs live data listens on the bus rather
// than opening a second one — `portal:ws-message` carries every frame (a `realtime_data`
// frame's payload is its `data`), and `portal:ws-open` fires on every (re)connect, so a
// listener can fetch what it missed while the socket was down.
registry.component('PortalNotifications', function () {
  useEffect(() => {
    let ws;
    let stopped = false;
    let retry;

    function connect() {
      if (stopped) return;
      try {
        const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        ws = new WebSocket(proto + '//' + window.location.host + '/api/ws');
      } catch (e) {
        return;
      }
      ws.onopen = () => bus.emit('portal:ws-open');
      ws.onmessage = (event) => {
        let msg;
        try { msg = JSON.parse(event.data); } catch (e) { return; }
        if (msg && msg.type === 'notification') toastFromNotification(msg);
        if (msg) bus.emit('portal:ws-message', msg);
      };
      ws.onclose = (event) => {
        // Reconnect on a transient drop, but not on auth rejection (1008).
        if (!stopped && event.code !== 1008) retry = setTimeout(connect, 5000);
      };
    }

    connect();
    return () => {
      stopped = true;
      if (retry) clearTimeout(retry);
      if (ws) { try { ws.close(); } catch (e) {} }
    };
  }, []);

  return null;
});


// The portal menu. Headless: the layout draws the menu and its buttons, and this wires them.
//
// - The RAIL: the menu folded to its icons. The customer's choice, remembered in this browser,
//   holds on every page. The only exception is a page whose content has no room beside the
//   OPEN menu — a narrow window, or content measured wider than what is left — and then it
//   folds without saving anything, so widening the window gives their choice back. The toggle
//   still works there, for this page only. `window.ffPortalRail` (the layout's
//   `portal_rail_boot`, which settled the first paint) is the one answer to "does it fit".
// - The DRAWER: on a phone the menu slides in from the menu button, over a scrim; a tap on
//   the scrim, a link, or Escape closes it.
registry.component('PortalSidebar', function () {
  useEffect(() => {
    const page = document.querySelector('.portal-page');
    const sidebar = document.getElementById('portal-sidebar');
    const rail = window.ffPortalRail;
    if (!page || !sidebar || !rail) return undefined;
    const layout = page.querySelector('.portal-layout');
    const main = page.querySelector('.portal-main');
    const railToggle = sidebar.querySelector('[data-portal-rail-toggle]');
    const scrim = page.querySelector('[data-portal-menu-close]');
    const menuButtons = Array.from(page.querySelectorAll('[data-portal-menu-toggle]'));

    // The width the content was measured to need while the menu was open, and the
    // customer's choice for THIS page while it does not fit (null: folded). Neither is saved.
    let needed = 0;
    let override = null;
    let fitted = rail.fits(layout);

    function showRail(on) {
      page.classList.toggle('portal-rail', on);
      if (railToggle) {
        const label = on ? railToggle.dataset.labelExpand : railToggle.dataset.labelCollapse;
        railToggle.setAttribute('aria-label', label);
        railToggle.setAttribute('title', label);
        railToggle.setAttribute('aria-expanded', on ? 'false' : 'true');
        const text = railToggle.querySelector('span');
        if (text) text.textContent = label;
      }
    }
    function folded() {
      if (fitted) return rail.preferred();
      return override === null ? true : override;
    }
    // The width the content needs: each block's own width or what overflows it, whichever is
    // wider, with its margins — a NEGATIVE margin counted too. A grid row (`.row`) reaches past the
    // column by half a gutter on each side so its cards line up with the column's edges; the
    // main column's own scrollWidth counts that reach as overflow, and read that way every page
    // with a grid of cards folded the menu at any window size.
    function contentWidth() {
      const style = getComputedStyle(main);
      let widest = 0;
      Array.from(main.children).forEach((child) => {
        const s = getComputedStyle(child);
        if (s.position === 'absolute' || s.position === 'fixed' || s.display === 'none') return;
        const margins = (parseFloat(s.marginLeft) || 0) + (parseFloat(s.marginRight) || 0);
        widest = Math.max(widest, Math.max(child.offsetWidth, child.scrollWidth) + margins);
      });
      return widest + (parseFloat(style.paddingLeft) || 0) + (parseFloat(style.paddingRight) || 0);
    }
    // Re-measured on every size change of the layout or the content. Content wider than the
    // room beside the open menu overflows the main column, and that width is what it needs.
    function refresh() {
      if (!page.classList.contains('portal-rail') && main) {
        const width = contentWidth();
        if (width > main.clientWidth + 1) needed = Math.max(needed, width);
      }
      const fits = rail.fits(layout, needed);
      if (fits !== fitted) override = null;
      fitted = fits;
      const on = folded();
      if (on !== page.classList.contains('portal-rail')) showRail(on);
    }
    function setMenu(open) {
      page.classList.toggle('portal-menu-open', open);
      menuButtons.forEach((b) => b.setAttribute('aria-expanded', open ? 'true' : 'false'));
      if (scrim) scrim.hidden = !open;
      if (open) {
        const first = sidebar.querySelector('a, button');
        if (first) first.focus();
      }
    }

    showRail(folded());
    const onRail = () => {
      const on = !page.classList.contains('portal-rail');
      if (fitted) rail.remember(on);
      else override = on;
      showRail(on);
    };
    const onMenu = () => setMenu(!page.classList.contains('portal-menu-open'));
    const onClose = () => setMenu(false);
    const onKey = (e) => { if (e.key === 'Escape' && page.classList.contains('portal-menu-open')) setMenu(false); };
    const onNav = (e) => { if (e.target.closest('a')) setMenu(false); };

    // The layout's own size follows the window; the content's children follow what an island
    // draws into them (a tab switch, a chart arriving), which can make the content wider.
    const sizes = new ResizeObserver(() => refresh());
    sizes.observe(layout);
    const watchChildren = () => { if (main) Array.from(main.children).forEach((c) => sizes.observe(c)); };
    watchChildren();
    const added = new MutationObserver(watchChildren);
    if (main) added.observe(main, { childList: true });

    if (railToggle) railToggle.addEventListener('click', onRail);
    menuButtons.forEach((b) => b.addEventListener('click', onMenu));
    if (scrim) scrim.addEventListener('click', onClose);
    sidebar.addEventListener('click', onNav);
    document.addEventListener('keydown', onKey);
    return () => {
      sizes.disconnect();
      added.disconnect();
      if (railToggle) railToggle.removeEventListener('click', onRail);
      menuButtons.forEach((b) => b.removeEventListener('click', onMenu));
      if (scrim) scrim.removeEventListener('click', onClose);
      sidebar.removeEventListener('click', onNav);
      document.removeEventListener('keydown', onKey);
    };
  }, []);
  return null;
});


// The App header's search on a phone. The bar has no room for a field beside the logo, so it
// shows an icon; this opens the header's one search box as a full-width row under the bar (the
// stylesheet places it), holding the current query. Escape, or a tap outside it, closes it.
// Above phone width the box is always shown and the icon is hidden, so this does nothing there.
registry.component('PortalAppSearch', function () {
  useEffect(() => {
    const form = document.getElementById('portal-app-search');
    const toggle = document.querySelector('[data-portal-search-toggle]');
    if (!form || !toggle) return undefined;
    const input = form.querySelector('input');
    const isOpen = () => form.classList.contains('is-open');

    function setOpen(open) {
      form.classList.toggle('is-open', open);
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (open && input) {
        input.focus();
        input.select();
      }
    }
    const onToggle = () => setOpen(!isOpen());
    const onKey = (e) => {
      if (e.key === 'Escape' && isOpen()) {
        setOpen(false);
        toggle.focus();
      }
    };
    const onOutside = (e) => {
      if (isOpen() && !form.contains(e.target) && !toggle.contains(e.target)) setOpen(false);
    };

    toggle.addEventListener('click', onToggle);
    document.addEventListener('keydown', onKey);
    document.addEventListener('pointerdown', onOutside);
    return () => {
      toggle.removeEventListener('click', onToggle);
      document.removeEventListener('keydown', onKey);
      document.removeEventListener('pointerdown', onOutside);
    };
  }, []);
  return null;
});
