# SPDX-License-Identifier: Apache-2.0
"""Pin the island i18n gate: what it must catch, what it must never flag, and that the tree
is clean.

Island text (website, shop, portal) went untranslated for as long as islands existed because
no check read it — the template gate drops `<script>` and the React gate reads only `app/src`.
The gate is only worth having if it never flags code, so the "must not flag" cases matter as
much as the catches: a gate that cries wolf gets an allowlist, and then it catches nothing.
"""

import os

import fullfinity
from fullfinity.engine.i18n_island_gate import scan_islands, scan_source
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _texts(src):
    return [text for _, _, text in scan_source(src)]


class IslandI18nGateTest(TestCase):
    async def test_catches_what_an_island_draws(self):
        cases = {
            "html`<h1>How would you like to pay?</h1>`": "How would you like to pay?",
            "html`<button>${busy ? 'Processing…' : t('Pay')}</button>`": "Processing…",
            "html`<button>${label || 'Pay Now'}</button>`": "Pay Now",
            'html`<input placeholder="Search apps…" />`': "Search apps…",
            "html`<p>Page ${n} of ${total}</p>`": "Page {x} of {x}",
            "html`<${Modal} title=${open ? 'Complete Payment' : t('Payment')} />`": "Complete Payment",
            "setError('Payment amount must be greater than zero.');": "Payment amount must be greater than zero.",
            "window.fullfinity?.toast?.success('Document signed successfully');": "Document signed successfully",
            "toast.error(e.message || 'Payment failed');": "Payment failed",
            "toast.show({ type: 'error', title: 'Error', message });": "Error",
            "throw new Error(`Payment amount cannot exceed ${max}`);": "Payment amount cannot exceed {x}",
            "btn.innerHTML = '<i class=\"bi bi-send\"></i> Send';": '<i class="bi bi-send"></i> Send',
        }
        missed = [f"{src!r} -> {_texts(src)}" for src, expected in cases.items() if expected not in _texts(src)]
        self.assertEqual(missed, [], "the gate no longer catches:\n  " + "\n  ".join(missed))

    async def test_catches_a_hand_rolled_plural(self):
        found = scan_source("html`<span>${n} ${n === 1 ? 'item' : 'items'}</span>`")
        self.assertIn("plural", [kind for _, kind, _ in found])

    async def test_never_flags_code(self):
        clean = [
            "html`<button>${t('Pay Now')}</button>`",
            "html`<p>${t('Pay {amount}', { amount: total })}</p>`",
            "html`<div class=${open ? 'shop-open panel' : 'shop-closed'}>x</div>`",
            "html`<a href=${'/shop/' + slug}>${t('Shop')}</a>`",
            "html`<span>${state === 'Draft' ? t('Draft') : t('Live')}</span>`",
            "html`<span>${status.state !== 'Captured Payment' && t('Pending')}</span>`",
            "setPeriod('Previous Year'); setPricing('Per Seat');",
            "if (result.integration_type === 'Embedded JS') { go(); }",
            "throw new Error('ALTCHA: could not fetch challenge');  // i18n: diagnostic",
            'html`<input placeholder="ssh-ed25519 AAAA…" />`',
            "// toast.error('A commented-out toast');",
            "const re = /'(Draft)'/; toast.error(t('Saved'));",
            "toast.error(t('Could not save {name}.', { name }));",
        ]
        flagged = [f"{src!r} -> {scan_source(src)}" for src in clean if scan_source(src)]
        self.assertEqual(flagged, [], "the gate flags code as copy:\n  " + "\n  ".join(flagged))

    async def test_the_tree_is_clean(self):
        violations = scan_islands(REPO_ROOT)
        self.assertEqual(
            violations,
            {},
            "Island text a visitor reads is not wrapped in t(), so it is English in every "
            "language. Wrap it with window.fullfinity's t() (tPlural for a count), or "
            "{{ t('…')|tojson }} in a template's <script>: "
            + "; ".join(f"{path}:{line} {text!r}" for path, hits in sorted(violations.items()) for line, _, text in hits[:5]),
        )
