/**
 * Campaign Website - Frontend islands (window.fullfinity Preact framework).
 *
 * NewsletterSignup: full island for the builder Newsletter section. Renders the
 * email form and owns the submit — posting through the framework `api` and
 * reporting via `toast` instead of a hand-rolled fetch + message box. Static UI
 * strings are translated client-side with the framework `t` (English-as-key);
 * the heading/description/button/consent are builder content, passed as-is.
 *
 * The signup mails a confirmation to whatever address is typed, so it carries the
 * shared ALTCHA proof-of-work island exactly as the contact form does: the server
 * refuses a submit without a solved, single-use proof.
 */

import {
  registry,
  useState,
  html,
  api,
  toast,
  t,
} from '/core/static/src/js/framework.js';

registry.component('NewsletterSignup', function NewsletterSignup({
  sectionId,
  placeholder = 'you@example.com',
  buttonText = 'Subscribe',
  consentText = '',
}) {
  const [email, setEmail] = useState('');
  const [busy, setBusy] = useState(false);
  const [altcha, setAltcha] = useState('');
  const [nonce, setNonce] = useState(0);   // bump to re-solve the single-use proof

  async function onSubmit(e) {
    e.preventDefault();
    if (!altcha) {
      toast.warning(t('Please wait for the verification to complete.'));
      return;
    }
    setBusy(true);
    try {
      const result = await api.request('/website/newsletter/subscribe', {
        method: 'POST',
        body: { section_id: sectionId, fields: { email }, altcha },
      });
      if (result && result.success) {
        toast.success(result.message || t('Thanks for subscribing!'));
        setEmail('');
      } else {
        toast.error((result && result.message) || t('Could not subscribe. Please try again.'));
      }
    } catch (err) {
      toast.error(err.message || t('Something went wrong. Please try again.'));
    } finally {
      setBusy(false);
      // The server spends the proof on every submit; drop it and solve a fresh one.
      setAltcha('');
      setNonce((n) => n + 1);
    }
  }

  return html`
    <form class="newsletter-form" onSubmit=${onSubmit}>
      <div class="row g-2 justify-content-center">
        <div class="col-sm-7">
          <label for="newsletter-email-${sectionId}" class="visually-hidden">${t('Email address')}</label>
          <input type="email" class="form-control form-control-lg" id="newsletter-email-${sectionId}"
                 name="email" required placeholder=${placeholder}
                 value=${email} onInput=${(e) => setEmail(e.target.value)} />
        </div>
        <div class="col-sm-auto">
          <button type="submit" class="btn btn-primary btn-lg w-100" disabled=${busy} aria-busy=${busy}>
            ${busy ? t('Subscribing...') : t(buttonText)}
          </button>
        </div>
      </div>
      ${consentText ? html`<div class="small text-secondary mt-2">${t(consentText)}</div>` : ''}
      <div class="mt-2">
        <${registry.component('Altcha')} onVerified=${setAltcha} nonce=${nonce} />
      </div>
    </form>
  `;
});
