// Portal frontend islands, built on the shared window.fullfinity framework
// (Preact + htm). Two components:
//   - PortalAction: a document action button that posts to the SECURED portal
//     route and renders the result via the framework toast.
//   - PortalNotifications: a headless island that owns the notification
//     WebSocket for authenticated portal pages.
//
// Reuses window.fullfinity.toast for all notifications — the portal does not
// ship its own toast UI.

import {
  registry,
  html,
  useState,
  useEffect,
  api,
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
    // {title, message, label, variant}. The portal has no modal primitive, so the
    // browser's own dialog carries the message.
    if (confirm && !window.confirm(confirm.message || 'Are you sure you want to proceed?')) return;
    setBusy(true);
    try {
      const res = await fetch(url, {
        method: 'POST',
      });
      if (!res.ok) {
        let message = 'Something went wrong. Please try again.';
        // Framework error responses use {error, details}; tolerate detail/message too.
        try { const e = await res.json(); message = e.details || e.detail || e.message || message; } catch (e) {}
        toast.show({ type: 'error', title: 'Error', message });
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
    <button type="button" class=${buttonClass} disabled=${busy} onClick=${onClick}>
      ${icon && html`<i class="bi ${icon}"></i> `}${label}
    </button>
  `;
});

// Headless island: opens the shared /api/ws socket (authenticated via the
// access_token cookie) and routes async, server-initiated notifications into
// the toast. Rendered once, only on authenticated portal pages.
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
      ws.onmessage = (event) => {
        let msg;
        try { msg = JSON.parse(event.data); } catch (e) { return; }
        if (msg && msg.type === 'notification') toastFromNotification(msg);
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
