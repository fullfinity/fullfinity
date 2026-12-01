/*
 * Copyright (C) 2026 Fullfinity Inc. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 *
 * SSO sign-in buttons. Core's LoginForm exposes a `LoginForm:altActions` slot for alternate sign-in
 * actions and stays agnostic about them; this fills it with one "Continue with …" button per ENABLED
 * IdentityProvider (fetched from /auth/sso/providers). Renders nothing when no provider is configured,
 * so an ordinary install's login page is unchanged.
 */
const { registry, html, useState, useEffect } = window.fullfinity;

const styles = {
  divider: `
    display: flex; align-items: center; gap: 12px;
    margin: 0 0 1rem; font-size: 12px;
    color: var(--theme-text-muted, #6b7280);
  `,
  rule: `flex: 1; height: 1px; background: var(--theme-border, #e5e7eb);`,
  button: `
    display: flex; align-items: center; justify-content: center; gap: 8px;
    width: 100%; height: 36px; margin-bottom: 8px; padding: 0 16px;
    font-size: 14px; font-weight: 500; text-decoration: none;
    color: var(--theme-text, #1a1a1a);
    background: var(--theme-surface, #fff);
    border: 1px solid var(--theme-border, #d1d5db);
    border-radius: 8px; cursor: pointer;
    transition: background 0.15s ease, border-color 0.15s ease;
  `,
};

function SsoButtons() {
  const [providers, setProviders] = useState([]);

  useEffect(() => {
    let cancelled = false;
    fetch('/auth/sso/providers', { headers: { Accept: 'application/json' } })
      .then((r) => (r.ok ? r.json() : { providers: [] }))
      .then((d) => { if (!cancelled) setProviders(d.providers || []); })
      .catch(() => { /* SSO is optional — a failed probe just leaves password login alone */ });
    return () => { cancelled = true; };
  }, []);

  if (!providers.length) return null;

  // Carry the post-login target through the provider round-trip; the server re-validates it
  // (_safe_next) so a crafted value can never become an open redirect.
  const next = new URLSearchParams(window.location.search).get('next');
  const href = (slug) =>
    `/auth/sso/${encodeURIComponent(slug)}/login${next ? `?next=${encodeURIComponent(next)}` : ''}`;

  return html`
    <div>
      <div style=${styles.divider}>
        <span style=${styles.rule}></span><span>or</span><span style=${styles.rule}></span>
      </div>
      ${providers.map((p) => html`
        <a key=${p.slug} href=${href(p.slug)} style=${styles.button}>${p.label}</a>
      `)}
    </div>
  `;
}

registry.slot('LoginForm:altActions', SsoButtons, { priority: 10, id: 'sso-buttons' });
