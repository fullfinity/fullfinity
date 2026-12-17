/**
 * Core Module - Frontend Components
 *
 * Registers core components like LoginForm using the fullfinity framework.
 */

const { registry, html, useState, useEffect, useSlot, api, toast, t, PinInput } = window.fullfinity;

/**
 * ALTCHA proof-of-work widget.
 *
 * Auto-solves a server-issued challenge on mount (via window.FullfinityAltcha,
 * loaded on every web page) and exposes the solution two ways so it fits any
 * form: a hidden `<input name=...>` for plain-serialized forms, and an
 * `onVerified(payload)` callback for controlled islands like LoginForm.
 * Usable as an island (`<div data-component="Altcha">`) or embedded in JSX.
 */
function AltchaWidget({ name = 'altcha', challengeurl = '/altcha/challenge', onVerified, nonce = 0 }) {
  const [state, setState] = useState('verifying');
  const [token, setToken] = useState('');

  async function run() {
    setState('verifying');
    // Invalidate any prior solution up front. The server treats each proof as
    // single-use, so once a submit has consumed one, the stale token must not be
    // reusable while a fresh one is being solved (guards against a re-submit with
    // a spent token, which fails as "Human verification failed").
    setToken('');
    if (onVerified) onVerified('');
    try {
      const payload = await window.FullfinityAltcha.solve(challengeurl);
      setToken(payload);
      setState('verified');
      if (onVerified) onVerified(payload);
    } catch (e) {
      setToken('');
      setState('error');
      if (onVerified) onVerified('');
    }
  }

  // Re-solve whenever `nonce` changes — the parent bumps it after any submit that
  // consumed the previous proof (e.g. a failed login), so the next attempt carries
  // a fresh single-use solution instead of the spent one.
  useEffect(() => { run(); }, [nonce]);

  // Island forms (e.g. the website contact form) that submit in-place and don't own a
  // `nonce` prop signal a re-solve by dispatching `ff-altcha-refresh` after each submit —
  // same single-use concern, handled without threading React state through the DOM island.
  useEffect(() => {
    function onRefresh() { run(); }
    window.addEventListener('ff-altcha-refresh', onRefresh);
    return () => window.removeEventListener('ff-altcha-refresh', onRefresh);
  }, []);

  const box = `
    display: flex; align-items: center; gap: 10px;
    padding: 10px 12px; margin-bottom: 1rem;
    border: 1px solid var(--theme-border, #dee2e6); border-radius: 8px;
    background: var(--theme-surface, #fff);
    font-size: 13px; color: var(--theme-text_muted, #6c757d);
  `;

  return html`
    <div style=${box} role="status" aria-live="polite">
      <input type="hidden" name=${name} value=${token} />
      ${state === 'verifying' && html`
        <span class="spinner-border spinner-border-sm" role="status" aria-hidden="true"></span>
        <span>${t("Verifying you're human…")}</span>
      `}
      ${state === 'verified' && html`
        <span style="color: var(--theme-success, #067647); font-weight: 700;" aria-hidden="true">✓</span>
        <span>${t('Verified')}</span>
      `}
      ${state === 'error' && html`
        <span style="color: #e5484d;">
          ${t('Verification failed.')}${' '}
          <a href="#" style="color: inherit;" onClick=${(e) => { e.preventDefault(); run(); }}>${t('Retry')}</a>
        </span>
      `}
      <span style="margin-left: auto; font-size: 10.5px; letter-spacing: .06em;">ALTCHA</span>
    </div>
  `;
}

registry.component('Altcha', AltchaWidget);

/**
 * The page the visitor was on its way to (?next=, set when an auth-required page — an /app deep
 * link, a /portal document, a /shop checkout — bounced them here). It is only passed on: WHERE
 * a user goes after signing in is the server's answer (`redirect` on the sign-in response),
 * because it depends on who signed in — staff go to the app, a customer to the customer home —
 * and this one sign-in page serves both. The server also refuses any `next` that is not a local
 * path, so a crafted link cannot become an open redirect.
 */
function requestedNext() {
  return new URLSearchParams(window.location.search).get('next') || null;
}

/**
 * Follow the server's post-sign-in answer. Only a local path is followed — the server never
 * answers anything else, and this keeps a response from ever sending the browser off-site.
 */
function goAfterLogin(redirect) {
  const local = typeof redirect === 'string' && redirect.startsWith('/') && !redirect.startsWith('//')
    && !redirect.startsWith('/\\');
  window.location.href = local ? redirect : '/';
}

/**
 * Login Form Component
 * Handles user authentication with email/password
 *
 * Styling priority:
 * 1. Website theme (if installed) - uses --theme-* CSS variables
 * 2. App-like styling (fallback) - matches React app's monochrome theme
 */
registry.component('LoginForm', function({ currentDb, siteName = '', siteAddress = '', notice = null, signupUrl = null }) {
  // ?email= fills the address in, for a page that sends someone here to sign in to an account it
  // already knows (a signup confirmed in another browser). Only a starting value: they can change it.
  const [email, setEmail] = useState(() => new URLSearchParams(window.location.search).get('email') || '');
  const [password, setPassword] = useState('');
  const [errorMessage, setErrorMessage] = useState('');
  const [isLoading, setIsLoading] = useState(false);
  const [altchaToken, setAltchaToken] = useState('');
  // Bumped after any submit that consumed the ALTCHA proof, to force a fresh solve
  // (the server treats each proof as single-use — see AltchaWidget).
  const [altchaNonce, setAltchaNonce] = useState(0);
  // Two-factor state. `twofaStep` is '' | 'enroll' | 'verify' | 'backup'.
  const [twofaStep, setTwofaStep] = useState('');
  const [pendingToken, setPendingToken] = useState('');
  const [code, setCode] = useState('');
  const [qr, setQr] = useState('');
  const [secret, setSecret] = useState('');
  const [backupCodes, setBackupCodes] = useState([]);
  // Where the server sent this sign-in, held while first-time backup codes are on screen.
  const [redirectTo, setRedirectTo] = useState('');
  // A backup code is `xxxx-xxxx`, not six digits, so it cannot go in the pin boxes —
  // the challenge step offers a plain field for it instead. (Enrollment has no backup
  // codes yet, so that step is authenticator-only.)
  const [useBackupCode, setUseBackupCode] = useState(false);
  // Generic extension point: other modules register alternate sign-in actions here (e.g. an SSO
  // "Continue with…" button). Core stays agnostic — it just renders whatever's in the slot.
  const altActions = useSlot('LoginForm:altActions');

  async function authenticate(e) {
    e.preventDefault();

    if (!altchaToken) {
      setErrorMessage(t('Please wait for the verification to complete.'));
      return;
    }

    setIsLoading(true);
    setErrorMessage('');

    try {
      const response = await fetch('/auth/authenticate', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ email, password, altcha: altchaToken, next: requestedNext() }),
      });

      const data = await response.json().catch(() => ({}));

      if (!response.ok) {
        setErrorMessage(data.detail || t('Invalid credentials'));
        // The server consumed the single-use ALTCHA proof on this attempt, so a
        // retry needs a new one — re-solve before the user submits again.
        setAltchaNonce((n) => n + 1);
        return;
      }

      // Password OK but a second factor is required — switch to the 2FA step instead of
      // redirecting. `enroll` means the org mandates 2FA and this user must set it up now.
      if (data['2fa_required']) {
        setPendingToken(data.pending_token || '');
        if (data.enroll) {
          await startEnrollment(data.pending_token);
        } else {
          setTwofaStep('verify');
        }
        return;
      }

      // Signed in — go where the server says this account belongs.
      goAfterLogin(data.redirect);
    } catch (error) {
      setErrorMessage(t('An error occurred while logging in.'));
      console.error('Login error:', error);
      // The proof may have been consumed before the failure — re-solve to be safe.
      setAltchaNonce((n) => n + 1);
    } finally {
      setIsLoading(false);
    }
  }

  async function startEnrollment(token) {
    setErrorMessage('');
    try {
      const res = await fetch('/auth/2fa/setup', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pending_token: token }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setErrorMessage(data.detail || t('Could not start two-factor setup.'));
        return;
      }
      setQr(data.qr || '');
      setSecret(data.secret || '');
      setTwofaStep('enroll');
    } catch (e) {
      setErrorMessage(t('Could not start two-factor setup.'));
    }
  }

  // `submitted` is passed by the pin boxes on their last keystroke — the `code` state
  // has not re-rendered yet at that point, so the completed value comes in directly.
  async function verify2fa(e, submitted) {
    if (e) e.preventDefault();
    if (isLoading) return;  // the pin boxes auto-submit; don't race the Verify button
    const entered = (submitted !== undefined ? submitted : code).trim();
    setIsLoading(true);
    setErrorMessage('');
    try {
      const res = await fetch('/auth/2fa/verify', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code: entered, pending_token: pendingToken, next: requestedNext() }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        // The pending sign-in lives five minutes. Past that no code can ever verify, so go
        // back to the password instead of leaving a code screen that refuses every code — the
        // same answer the in-app re-sign-in gives.
        if (res.status === 401 && data.detail === 'Not authenticated') {
          setTwofaStep('');
          setPendingToken('');
          setUseBackupCode(false);
          setCode('');
          setAltchaNonce((n) => n + 1);
          setErrorMessage(t('That took too long. Please enter your password again.'));
          return;
        }
        setErrorMessage(data.detail || t('Invalid verification code'));
        setCode('');  // clear the boxes so the next attempt starts from the first one
        return;
      }
      // First-time enrollment returns one-time backup codes — show them once before entering.
      if (data.backup_codes && data.backup_codes.length) {
        setBackupCodes(data.backup_codes);
        setRedirectTo(data.redirect);
        setTwofaStep('backup');
        return;
      }
      goAfterLogin(data.redirect);
    } catch (err) {
      setErrorMessage(t('An error occurred verifying the code.'));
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
    heading: `
      margin: 0;
      font-size: 20px;
      font-weight: 600;
      color: var(--theme-text, #212529);
    `,
    address: `
      margin: 4px 0 0;
      font-size: 13px;
      color: var(--theme-text_muted, #6c757d);
    `,
    notice: `
      margin: 1.5rem 0 0;
      padding-top: 1.25rem;
      border-top: 1px solid var(--theme-border, #dee2e6);
      text-align: center;
      font-size: 13px;
      line-height: 1.5;
      color: var(--theme-text_muted, #6c757d);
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
        <!-- No logo: every public page draws the site's header, which already carries its
             brand directly above this card. A second copy here repeated it, fell back to the
             platform's own wordmark on a site with no logo uploaded, and was dark artwork on a
             dark card in a dark theme. -->

        ${(siteName || siteAddress) && html`
          <!-- Which sign-in this is: the company and its address. A person may have several
               sign-ins that all look like this page (their own install, a client's, a hosted
               account), and the address is the one their invitation email names. -->
          <div style="text-align: center; margin-bottom: 1.5rem;">
            ${siteName && html`<h1 style=${styles.heading}>${t('Sign in to {name}', { name: siteName })}</h1>`}
            ${siteAddress && html`<p style=${styles.address} dir="ltr">${siteAddress}</p>`}
          </div>
        `}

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

        ${twofaStep && html`
          <div>
            ${twofaStep === 'enroll' && html`
              <p style="font-size:14px;color:var(--theme-text,#212529);margin:0 0 1rem;">${t('Two-factor authentication is required. Scan this QR code with an authenticator app (Google Authenticator, Authy, 1Password), then enter the 6-digit code.')}</p>
              ${qr && html`<div style="text-align:center;margin-bottom:1rem;"><img src=${qr} alt=${t('Two-factor authentication QR code')} style="width:180px;height:180px;" /></div>`}
              ${secret && html`<p style="font-size:12px;color:var(--theme-text_muted,#6c757d);text-align:center;word-break:break-all;margin:0 0 1rem;">${t('Or enter this key manually:')} <code>${secret}</code></p>`}
            `}
            ${twofaStep === 'verify' && html`
              <p style="font-size:14px;color:var(--theme-text,#212529);margin:0 0 1rem;">${useBackupCode ? t('Enter one of the backup codes you saved when you turned on two-factor authentication.') : t('Enter the 6-digit code from your authenticator app.')}</p>
            `}
            ${twofaStep !== 'backup' && html`
              <form onSubmit=${verify2fa}>
                <div style="margin-bottom:1rem;">
                  ${useBackupCode ? html`
                    <label for="twofa-backup-code" style=${styles.label}>${t('Backup code')}</label>
                    <input type="text" id="twofa-backup-code" autocomplete="off" autocapitalize="off" spellcheck="false" style=${styles.input} placeholder="xxxx-xxxx" value=${code} onInput=${(e) => setCode(e.target.value)} />
                  ` : html`
                    <${PinInput}
                      id="twofa-code"
                      label=${t('Verification code')}
                      length=${6}
                      value=${code}
                      disabled=${isLoading}
                      onInput=${setCode}
                      onComplete=${(entered) => verify2fa(null, entered)}
                    />
                  `}
                </div>
                <button type="submit" style=${styles.button + (isLoading ? styles.buttonDisabled : '')} disabled=${isLoading} aria-busy=${isLoading}>
                  ${isLoading ? t('Verifying…') : t('Verify')}
                </button>
                ${twofaStep === 'verify' && html`
                  <div style="text-align:center;margin-top:0.75rem;">
                    <button type="button" style="background:none;border:none;padding:0;cursor:pointer;${styles.link}" onClick=${() => { setUseBackupCode((on) => !on); setCode(''); setErrorMessage(''); }}>
                      ${useBackupCode ? t('Use your authenticator app instead') : t('Use a backup code instead')}
                    </button>
                  </div>
                `}
              </form>
            `}
            ${twofaStep === 'backup' && html`
              <p style="font-size:14px;color:var(--theme-text,#212529);margin:0 0 .5rem;font-weight:600;">${t('Save your backup codes')}</p>
              <p style="font-size:13px;color:var(--theme-text_muted,#6c757d);margin:0 0 1rem;">${t("Each code works once if you lose access to your authenticator. They won't be shown again.")}</p>
              <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-bottom:1rem;font-family:monospace;font-size:14px;">
                ${backupCodes.map((c) => html`<div style="padding:6px 8px;border:1px solid var(--theme-border,#dee2e6);border-radius:4px;text-align:center;">${c}</div>`)}
              </div>
              <button type="button" style=${styles.button} onClick=${() => goAfterLogin(redirectTo)}>
                ${t("I've saved them — continue")}
              </button>
            `}
            ${errorMessage && html`<div style=${styles.error} role="alert">${errorMessage}</div>`}
          </div>
        `}

        ${!twofaStep && html`
        <!-- Login Form -->
        <form onSubmit=${authenticate}>
          <div style="margin-bottom: 1rem;">
            <label for="username" style=${styles.label}>${t('Username or Email')}</label>
            <input
              type="text"
              id="username"
              name="username"
              aria-invalid=${errorMessage ? 'true' : undefined}
              aria-describedby=${errorMessage ? 'login-error' : undefined}
              autocomplete="username"
              dir="auto"
              style=${styles.input}
              placeholder=${t('Enter your username or email')}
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
            <label for="password" style=${styles.label}>${t('Password')}</label>
            <input
              type="password"
              id="password"
              name="password"
              aria-invalid=${errorMessage ? 'true' : undefined}
              aria-describedby=${errorMessage ? 'login-error' : undefined}
              autocomplete="current-password"
              dir="auto"
              style=${styles.input}
              placeholder=${t('Enter your password')}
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

          <${AltchaWidget} onVerified=${setAltchaToken} nonce=${altchaNonce} />

          <button
            type="submit"
            style=${styles.button + (isLoading ? styles.buttonDisabled : '')}
            disabled=${isLoading} aria-busy=${isLoading}
            onMouseOver=${(e) => !isLoading && (e.target.style.background = 'var(--theme-primary-hover, var(--theme-primary, #333))')}
            onMouseOut=${(e) => e.target.style.background = 'var(--theme-primary, #1a1a1a)'}
          >
            ${/* aria-busy draws the spinner (the shared busy-button rule in the web base
                 template); a spinner of its own here would be a second one. */
              isLoading ? t('Signing in…') : t('Sign in')}
          </button>
        </form>

        <!-- Error Message -->
        ${errorMessage && html`
          <div id="login-error" style=${styles.error} role="alert">
            ${errorMessage}
          </div>
        `}

        <!-- Forgot Password Link -->
        <p style="text-align: center; margin: 1.5rem 0 0;">
          <a href="/forgot-password" style=${styles.link}>${t('Forgot your password?')}</a>
        </p>

        <!-- Only when self-registration is on (Settings → Allow User Signup). -->
        ${signupUrl && html`
          <p style="text-align: center; margin: 0.75rem 0 0;">
            <a href=${signupUrl} style=${styles.link}>${t('New here? Create an account')}</a>
          </p>
        `}

        <!-- Extension slot: alternate sign-in actions (SSO, etc.) contributed by other modules -->
        ${altActions.length > 0 && html`
          <div style="margin-top: 1.25rem;">
            ${altActions.map((Comp) => html`<${Comp} />`)}
          </div>
        `}

        <!-- A line the server adds under the form (WebController._login_notice): already
             translated there, so it is printed as given. -->
        ${notice && notice.text && html`
          <p style=${styles.notice}>
            ${notice.text}
            ${notice.linkUrl && html`${' '}<a href=${notice.linkUrl} style="color: var(--theme-primary, #1a1a1a);">${notice.linkLabel}</a>`}
          </p>
        `}
        `}
      </div>
    </div>
  `;
});

// =============================================================================
// Password recovery islands (moved from the portal module — these are core auth
// pages so they work on any instance, incl. without portal installed).
// =============================================================================

// Pre-login "request a password-reset link" form. Posts to /auth/request-password-reset
// through the framework `api`; always reports the same generic outcome so the response
// can't reveal whether an email is registered.
registry.component('PasswordReset', function () {
  const [email, setEmail] = useState('');
  const [busy, setBusy] = useState(false);
  const [sent, setSent] = useState(false);

  async function onSubmit(e) {
    e.preventDefault();
    setBusy(true);
    try {
      await api.request('/auth/request-password-reset', { method: 'POST', body: { email } });
    } catch (err) {
      // Deliberately swallowed — the outcome is intentionally indistinguishable.
    }
    setBusy(false);
    setSent(true);
    toast.success(t('If that email is registered, a reset link has been sent.'));
  }

  if (sent) {
    return html`<div class="msg ok">${t('If that email is registered, a reset link has been sent.')}</div>`;
  }

  return html`
    <form onSubmit=${onSubmit}>
      <label for="email">${t('Email')}</label>
      <input id="email" type="email" autocomplete="username" required
             value=${email} onInput=${(e) => setEmail(e.target.value)} />
      <button type="submit" disabled=${busy} aria-busy=${busy}>${busy ? t('Sending…') : t('Send reset link')}</button>
    </form>
  `;
});

// Pre-login "set a new password" form (from an invite/reset link). Reads the token from the
// URL (?token=…) so the page needs no server-injected props; posts to /auth/reset-password.
registry.component('SetPassword', function () {
  const token = new URLSearchParams(window.location.search).get('token') || '';
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [busy, setBusy] = useState(false);

  async function onSubmit(e) {
    e.preventDefault();
    if (password !== confirm) {
      toast.error(t('Passwords do not match.'));
      return;
    }
    setBusy(true);
    try {
      await api.request('/auth/reset-password', {
        method: 'POST',
        body: { token, password },
      });
      toast.success(t('Your password has been set. Redirecting to sign in…'));
      setTimeout(() => { window.location.href = '/login'; }, 1500);
    } catch (err) {
      toast.error(err.message || t('Could not set password.'));
      setBusy(false);
    }
  }

  return html`
    <form onSubmit=${onSubmit}>
      <label for="password">${t('New password')}</label>
      <input id="password" type="password" autocomplete="new-password" minlength="8" required
             value=${password} onInput=${(e) => setPassword(e.target.value)} />
      <label for="confirm">${t('Confirm password')}</label>
      <input id="confirm" type="password" autocomplete="new-password" minlength="8" required
             value=${confirm} onInput=${(e) => setConfirm(e.target.value)} />
      <button type="submit" disabled=${busy} aria-busy=${busy}>${busy ? t('Setting…') : t('Set password')}</button>
    </form>
  `;
});

// Self-registration (Settings → Allow User Signup). Posting creates nothing: the server emails a
// single-use link and the account is made only when it is followed (SignupConfirm), so the form
// ends on "check your inbox" with a way to have the link sent again. `open` is false when
// signup is switched off, and the page says so instead of offering a form that would refuse.
registry.component('SignupForm', function ({ open = false }) {
  const [name, setName] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  // The server's "check your inbox" sentence, once a link has been sent.
  const [sent, setSent] = useState('');
  const [altchaToken, setAltchaToken] = useState('');
  // Bumped after every post: each proof is single-use (see AltchaWidget).
  const [altchaNonce, setAltchaNonce] = useState(0);

  if (!open) {
    return html`<div class="msg error">${t('Signing up is not available here. Ask the company for an account.')}</div>`;
  }

  async function submit(e) {
    if (e) e.preventDefault();
    if (!altchaToken) {
      setError(t('Please wait for the verification to complete.'));
      return;
    }
    setBusy(true);
    setError('');
    try {
      const data = await api.request('/auth/signup', {
        method: 'POST',
        body: { name, email, password, altcha: altchaToken },
      });
      setSent((data && data.message) || '');
    } catch (err) {
      setError(err.message || t('Could not sign you up.'));
    } finally {
      setBusy(false);
      setAltchaNonce((n) => n + 1);
    }
  }

  if (sent) {
    return html`
      <div>
        <div class="msg ok" role="status">${sent}</div>
        <p class="sub" style="margin-top:14px;">${t("No email? Check your spam folder, or send the link again. Each new link replaces the one before.")}</p>
        <${AltchaWidget} onVerified=${setAltchaToken} nonce=${altchaNonce} />
        <button type="button" disabled=${busy} aria-busy=${busy} onClick=${submit}>
          ${busy ? t('Sending…') : t('Send the link again')}
        </button>
        ${error && html`<div class="msg error" role="alert">${error}</div>`}
      </div>
    `;
  }

  return html`
    <form onSubmit=${submit}>
      <label for="signup-name">${t('Name')}</label>
      <input id="signup-name" type="text" autocomplete="name" dir="auto"
             value=${name} onInput=${(e) => setName(e.target.value)} />
      <label for="signup-email">${t('Email')}</label>
      <input id="signup-email" type="email" autocomplete="email" required dir="auto"
             value=${email} onInput=${(e) => setEmail(e.target.value)} />
      <label for="signup-password">${t('Password')}</label>
      <input id="signup-password" type="password" autocomplete="new-password" minlength="8" required
             value=${password} onInput=${(e) => setPassword(e.target.value)} />
      <div style="margin-top:14px;"><${AltchaWidget} onVerified=${setAltchaToken} nonce=${altchaNonce} /></div>
      <button type="submit" disabled=${busy} aria-busy=${busy}>${busy ? t('Sending…') : t('Sign up')}</button>
      ${error && html`<div class="msg error" role="alert">${error}</div>`}
    </form>
  `;
});

// The page the confirmation email links to (/confirm-signup?token=…). Opening it spends nothing
// — mail scanners open links before the person does — so the account is created only when the
// button is pressed, which posts the token to /auth/signup/confirm.
registry.component('SignupConfirm', function () {
  const token = new URLSearchParams(window.location.search).get('token') || '';
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function confirm() {
    setBusy(true);
    setError('');
    try {
      const data = await api.request('/auth/signup/confirm', { method: 'POST', body: { token } });
      goAfterLogin(data && data.redirect);
    } catch (err) {
      setError(err.message || t('This confirmation link is invalid or has expired. Please sign up again.'));
      setBusy(false);
    }
  }

  if (error) {
    return html`
      <div>
        <div class="msg error" role="alert">${error}</div>
        <div class="links"><a href="/signup">${t('Sign up again')}</a></div>
      </div>
    `;
  }

  return html`
    <button type="button" disabled=${busy || !token} aria-busy=${busy} onClick=${confirm}>
      ${busy ? t('Confirming…') : t('Confirm my email')}
    </button>
  `;
});


/**
 * PageToast — shows the message a form's redirect queued for this page, through the
 * framework's toast. Headless: the server mounts it last in <body> (engine/page_toast.py)
 * and it draws nothing itself.
 */
registry.component('PageToast', function ({ type = 'info', message = '' }) {
  useEffect(() => {
    if (message) toast.show({ type, message });
  }, []);
  return null;
});
