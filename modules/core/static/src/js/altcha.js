/**
 * ALTCHA client — self-hosted, privacy-friendly proof-of-work solver.
 *
 * Fetches a signed challenge from the server, brute-forces the number whose
 * SHA-256 (salted) matches the challenge, and returns the base64 solution the
 * server verifies. No third-party service, no cookies, no tracking.
 *
 * Exposed as a plain global `window.FullfinityAltcha` so it works both inside
 * the Preact islands framework (see the `Altcha` component in components.js) and
 * on the self-contained portal auth pages that don't load the framework.
 *
 *   window.FullfinityAltcha.solve('/altcha/challenge')  -> Promise<payloadBase64>
 *   window.FullfinityAltcha.attach(formEl, { onState })  -> injects widget + hidden input
 */
(function () {
  'use strict';

  // The page's translator when the islands framework is loaded; the auth pages that run
  // without it read the English text. Resolved per call, since either script may load first.
  function t(text) {
    const ff = window.fullfinity;
    return ff && typeof ff.t === 'function' ? ff.t(text) : text;
  }

  // Compact synchronous SHA-256 (hex) — ASCII input only, which is all our
  // challenge material ever is (hex salt + "?expires=" + digits). A sync hash
  // lets the solver loop run without an await per candidate, so ~50k iterations
  // finish in a few milliseconds instead of stalling on the microtask queue.
  function sha256hex(ascii) {
    function rightRotate(value, amount) {
      return (value >>> amount) | (value << (32 - amount));
    }
    var mathPow = Math.pow;
    var maxWord = mathPow(2, 32);
    var i, j;
    var result = '';
    var words = [];
    var asciiBitLength = ascii.length * 8;

    var hash = sha256hex.h = sha256hex.h || [];
    var k = sha256hex.k = sha256hex.k || [];
    var primeCounter = k.length;
    var isComposite = {};
    for (var candidate = 2; primeCounter < 64; candidate++) {
      if (!isComposite[candidate]) {
        for (i = 0; i < 313; i += candidate) {
          isComposite[i] = candidate;
        }
        hash[primeCounter] = (mathPow(candidate, 0.5) * maxWord) | 0;
        k[primeCounter++] = (mathPow(candidate, 1 / 3) * maxWord) | 0;
      }
    }

    ascii += '\x80';
    while (ascii.length % 64 - 56) ascii += '\x00';
    for (i = 0; i < ascii.length; i++) {
      j = ascii.charCodeAt(i);
      if (j >> 8) return null; // non-ASCII — not expected
      words[i >> 2] |= j << ((3 - i) % 4) * 8;
    }
    words[words.length] = (asciiBitLength / maxWord) | 0;
    words[words.length] = asciiBitLength;

    for (j = 0; j < words.length;) {
      var w = words.slice(j, j += 16);
      var oldHash = hash;
      hash = hash.slice(0, 8);

      for (i = 0; i < 64; i++) {
        var w15 = w[i - 15], w2 = w[i - 2];
        var a = hash[0], e = hash[4];
        var temp1 = hash[7]
          + (rightRotate(e, 6) ^ rightRotate(e, 11) ^ rightRotate(e, 25))
          + ((e & hash[5]) ^ (~e & hash[6]))
          + k[i]
          + (w[i] = i < 16 ? w[i] : (
              w[i - 16]
              + (rightRotate(w15, 7) ^ rightRotate(w15, 18) ^ (w15 >>> 3))
              + w[i - 7]
              + (rightRotate(w2, 17) ^ rightRotate(w2, 19) ^ (w2 >>> 10))
            ) | 0
          );
        var temp2 = (rightRotate(a, 2) ^ rightRotate(a, 13) ^ rightRotate(a, 22))
          + ((a & hash[1]) ^ (a & hash[2]) ^ (hash[1] & hash[2]));
        hash = [(temp1 + temp2) | 0].concat(hash);
        hash[4] = (hash[4] + temp1) | 0;
      }

      for (i = 0; i < 8; i++) {
        hash[i] = (hash[i] + oldHash[i]) | 0;
      }
    }

    for (i = 0; i < 8; i++) {
      for (j = 3; j + 1; j--) {
        var b = (hash[i] >> (j * 8)) & 255;
        result += (b < 16 ? '0' : '') + b.toString(16);
      }
    }
    return result;
  }

  /** Fetch a challenge and return the base64 solution payload the server verifies. */
  async function solve(challengeUrl) {
    const url = challengeUrl || '/altcha/challenge';
    const res = await fetch(url, { headers: { Accept: 'application/json' } });
    if (!res.ok) throw new Error('ALTCHA: could not fetch challenge'); // i18n: diagnostic
    const c = await res.json(); // { algorithm, challenge, maxnumber, salt, signature }

    const max = c.maxnumber || 1000000;
    for (let n = 0; n <= max; n++) {
      if (sha256hex(c.salt + n) === c.challenge) {
        const payload = {
          algorithm: c.algorithm,
          challenge: c.challenge,
          number: n,
          salt: c.salt,
          signature: c.signature,
        };
        return btoa(JSON.stringify(payload));
      }
    }
    throw new Error('ALTCHA: no solution found'); // i18n: diagnostic
  }

  /**
   * Attach a minimal verification widget + hidden `<input name="altcha">` to a
   * form and auto-solve on load. Used by the plain (non-island) auth pages.
   * Returns the hidden input element.
   */
  function attach(form, options) {
    options = options || {};
    const name = options.name || 'altcha';
    const challengeUrl = options.challengeUrl || '/altcha/challenge';

    const hidden = document.createElement('input');
    hidden.type = 'hidden';
    hidden.name = name;
    form.appendChild(hidden);

    const status = document.createElement('div');
    status.className = 'ff-altcha-status';
    status.setAttribute('role', 'status');
    status.style.cssText =
      'display:flex;align-items:center;gap:8px;margin-top:14px;font-size:13px;color:var(--muted,#6b7280);';
    // Insert the status line just before the submit button when present.
    const submitBtn = form.querySelector('button[type="submit"], button:not([type])');
    if (submitBtn) {
      form.insertBefore(status, submitBtn);
    } else {
      form.appendChild(status);
    }

    function setState(state) {
      hidden.dataset.state = state;
      if (options.onState) options.onState(state);
      if (state === 'verifying') {
        status.textContent = '⏳ ' + t('Verifying you are human…');
      } else if (state === 'verified') {
        status.textContent = '✓ ' + t('Verified');
        status.style.color = 'var(--ok,#047857)';
      } else if (state === 'error') {
        status.innerHTML = '';
        const msg = document.createElement('span');
        msg.textContent = t('Verification failed.') + ' ';
        const retry = document.createElement('a');
        retry.href = '#';
        retry.textContent = t('Retry');
        retry.addEventListener('click', function (e) { e.preventDefault(); run(); });
        status.appendChild(msg);
        status.appendChild(retry);
        status.style.color = 'var(--err,#b91c1c)';
      }
    }

    async function run() {
      setState('verifying');
      try {
        hidden.value = await solve(challengeUrl);
        setState('verified');
      } catch (err) {
        hidden.value = '';
        setState('error');
      }
    }

    run();
    return hidden;
  }

  window.FullfinityAltcha = { sha256hex, solve, attach };
})();
