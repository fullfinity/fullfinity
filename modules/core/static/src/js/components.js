/**
 * Core Module - Frontend Components
 *
 * Registers core components like LoginForm using the fullfinity framework.
 */

const { registry, html, useState } = window.fullfinity;

/**
 * Where to send the user after a successful login. Honors a ?next= param (set when
 * an auth-required page bounced them here — e.g. a Web Push deep link clicked while
 * logged out), but ONLY for same-origin paths inside the app shell. Anything else
 * (cross-origin, protocol-relative //evil, outside /app) falls back to /app, so a
 * crafted ?next= can't be used as an open-redirect / phishing vector.
 */
function safeLoginRedirect() {
  try {
    const raw = new URLSearchParams(window.location.search).get('next');
    if (!raw) return '/app';
    const url = new URL(raw, window.location.origin);
    if (url.origin !== window.location.origin) return '/app';
    // Require a real app path (/app or /app/...), not just a /app prefix (/appfoo).
    if (url.pathname !== '/app' && !url.pathname.startsWith('/app/')) return '/app';
    return url.pathname + url.search + url.hash;
  } catch (e) {
    return '/app';
  }
}

/**
 * Login Form Component
 * Handles user authentication with email/password
 *
 * Styling priority:
 * 1. Website theme (if installed) - uses --theme-* CSS variables
 * 2. App-like styling (fallback) - matches React app's monochrome theme
 */
registry.component('LoginForm', function({ logo, currentDb }) {
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [errorMessage, setErrorMessage] = useState('');
  const [isLoading, setIsLoading] = useState(false);

  async function authenticate(e) {
    e.preventDefault();
    setIsLoading(true);
    setErrorMessage('');

    try {
      const response = await fetch('/auth/authenticate', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ email, password }),
      });

      if (!response.ok) {
        const error = await response.json();
        setErrorMessage(error.detail || 'Invalid credentials');
        return;
      }

      // Redirect on success — to ?next= if it's a safe in-app path, else /app.
      window.location.href = safeLoginRedirect();
    } catch (error) {
      setErrorMessage('An error occurred while logging in.');
      console.error('Login error:', error);
    } finally {
      setIsLoading(false);
    }
  }

  // Inline styles that match the React app theme
  // These get overridden by website themes when installed
  const styles = {
    container: `
      display: flex;
      align-items: center;
      justify-content: center;
      width: 420px;
      min-height: 70vh;
      padding: 2rem;
      font-family: Geist, Inter, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    `,
    card: `
      width: 100%;
      max-width: 480px;
      background: var(--theme-surface, #fff);
      border: 1px solid var(--theme-border, #dee2e6);
      border-radius: 8px;
      padding: 2.5rem 3rem;
      box-shadow: 0 1px 3px 0 rgba(0, 0, 0, 0.1), 0 1px 2px -1px rgba(0, 0, 0, 0.1);
    `,
    logo: `
      max-height: 20px;
      width: auto;
      filter: var(--theme-login-logo-filter, none);
    `,
    label: `
      display: block;
      font-size: 13px;
      font-weight: 500;
      margin-bottom: 4px;
      color: var(--theme-text, #212529);
    `,
    input: `
      width: 100%;
      height: 36px;
      padding: 0 12px;
      font-size: 14px;
      border: 1px solid var(--theme-border, #dee2e6);
      border-radius: 4px;
      background: var(--theme-surface, #fff);
      color: var(--theme-text, #212529);
      outline: none;
      transition: border-color 0.15s ease, box-shadow 0.15s ease;
    `,
    inputFocus: `
      border-color: var(--theme-primary, #1a1a1a);
      box-shadow: 0 0 0 3px rgba(26, 26, 26, 0.1);
    `,
    button: `
      width: 100%;
      height: 36px;
      padding: 0 16px;
      font-size: 14px;
      font-weight: 500;
      color: var(--theme-primary-foreground, #fff);
      background: var(--theme-primary, #1a1a1a);
      border: none;
      border-radius: 8px;
      cursor: pointer;
      transition: background 0.15s ease;
    `,
    buttonDisabled: `
      opacity: 0.7;
      cursor: not-allowed;
    `,
    error: `
      margin-top: 1rem;
      padding: 0.75rem 1rem;
      font-size: 14px;
      color: #842029;
      background: #f8d7da;
      border: 1px solid #f5c2c7;
      border-radius: 4px;
    `,
    link: `
      color: var(--theme-text_muted, #6c757d);
      text-decoration: none;
      font-size: 13px;
    `,
    dbBadge: `
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 6px 12px;
      font-size: 12px;
      color: #fff;
      background: #6c757d;
      border-radius: 4px;
      text-decoration: none;
    `,
  };

  return html`
    <div style=${styles.container}>
      <div style=${styles.card}>
        <!-- Logo -->
        <div style="text-align: center; margin-bottom: 2rem;">
          <img src="${logo}" alt="Logo" style=${styles.logo} />
        </div>

        ${currentDb && html`
          <!-- Current Database -->
          <div style="text-align: center; margin-bottom: 1.5rem;">
            <a href="/web/database-selector" style=${styles.dbBadge}>
              <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <ellipse cx="12" cy="5" rx="9" ry="3"/>
                <path d="M3 5V19A9 3 0 0 0 21 19V5"/>
                <path d="M3 12A9 3 0 0 0 21 12"/>
              </svg>
              ${currentDb}
            </a>
          </div>
        `}

        <!-- Login Form -->
        <form onSubmit=${authenticate}>
          <div style="margin-bottom: 1rem;">
            <label for="username" style=${styles.label}>Username or Email</label>
            <input
              type="text"
              id="username"
              name="username"
              style=${styles.input}
              placeholder="Enter your username or email"
              required
              value=${email}
              onInput=${(e) => setEmail(e.target.value)}
              onFocus=${(e) => {
                e.target.style.borderColor = 'var(--theme-primary, #1a1a1a)';
                e.target.style.boxShadow = '0 0 0 3px rgba(26, 26, 26, 0.1)';
              }}
              onBlur=${(e) => {
                e.target.style.borderColor = 'var(--theme-border, #dee2e6)';
                e.target.style.boxShadow = 'none';
              }}
            />
          </div>

          <div style="margin-bottom: 1.5rem;">
            <label for="password" style=${styles.label}>Password</label>
            <input
              type="password"
              id="password"
              name="password"
              style=${styles.input}
              placeholder="Enter your password"
              required
              value=${password}
              onInput=${(e) => setPassword(e.target.value)}
              onFocus=${(e) => {
                e.target.style.borderColor = 'var(--theme-primary, #1a1a1a)';
                e.target.style.boxShadow = '0 0 0 3px rgba(26, 26, 26, 0.1)';
              }}
              onBlur=${(e) => {
                e.target.style.borderColor = 'var(--theme-border, #dee2e6)';
                e.target.style.boxShadow = 'none';
              }}
            />
          </div>

          <button
            type="submit"
            style=${styles.button + (isLoading ? styles.buttonDisabled : '')}
            disabled=${isLoading}
            onMouseOver=${(e) => !isLoading && (e.target.style.background = 'var(--theme-primary-hover, var(--theme-primary, #333))')}
            onMouseOut=${(e) => e.target.style.background = 'var(--theme-primary, #1a1a1a)'}
          >
            ${!isLoading
              ? 'Sign in'
              : html`
                  <span style="display: flex; align-items: center; justify-content: center; gap: 8px;">
                    <span class="spinner-border spinner-border-sm" role="status" aria-hidden="true"></span>
                    Signing in...
                  </span>
                `
            }
          </button>
        </form>

        <!-- Error Message -->
        ${errorMessage && html`
          <div style=${styles.error} role="alert">
            ${errorMessage}
          </div>
        `}

        <!-- Forgot Password Link -->
        <p style="text-align: center; margin: 1.5rem 0 0;">
          <a href="/forgot-password" style=${styles.link}>Forgot your password?</a>
        </p>
      </div>
    </div>
  `;
});
