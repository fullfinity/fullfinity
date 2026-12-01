# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Guardrail: bank-feed providers must not collide on private helper names.

Every provider model uses `__inherit__ = "Integration"`, so when several are installed
their methods compose into ONE class. Cooperative PUBLIC hooks are written to guard on
`await self._is_<provider>()` and delegate to `super()`, so sharing those names is correct.
But a BARE-NAMED private helper (`_client`, `_to_account`, `_to_txn`, `_base_url`, …) shared
across providers silently resolves via MRO to the wrong provider's implementation — a real
production bug (a Basiq sync calling GoCardless's parser). The convention (mirrored from the
payment providers: `_stripe_request`, `_adyen_build_return_url`) is to prefix every private
helper with the provider name.

This test statically scans the provider sources and fails if any method name is defined by
two providers unless it is one of the guarded cooperative hooks. It needs no DB — the model
files are parsed with `ast`.
"""

import ast
import glob
import os

from fullfinity.engine.testing import TestCase

# Cooperative hooks that are DESIGNED to be overridden by every provider (guarded + super()).
# Sharing these names across providers is correct; anything else shared is a collision.
_COOPERATIVE = {
    "supports_bank_feed",
    "bank_feed_requires_institution",
    "bank_feed_min_interval",
    "enable_integration",
    "create_bank_link",
    "finalize_bank_link",
    "fetch_bank_transactions",
    "revoke_bank_link",
    "list_bank_institutions",
}


def _provider_methods() -> dict:
    """{provider_file: {method_name, ...}} for every bank_feed_* provider model."""
    here = os.path.dirname(__file__)
    root = os.path.abspath(os.path.join(here, "..", "..", ".."))  # fullfinity/enterprise
    pattern = os.path.join(root, "enterprise", "bank_feed_*", "models", "*_provider.py")
    out = {}
    for path in sorted(glob.glob(pattern)):
        tree = ast.parse(open(path).read(), filename=path)
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        names.add(item.name)
        out[os.path.basename(os.path.dirname(os.path.dirname(path)))] = names
    return out


class TestProviderHelperIsolation(TestCase):
    async def test_no_bare_helper_name_collisions_across_providers(self):
        methods = _provider_methods()
        self.assertGreaterEqual(len(methods), 2, "expected multiple bank_feed providers to scan")

        # Map each method name to the set of providers that define it.
        by_name = {}
        for provider, names in methods.items():
            for name in names:
                by_name.setdefault(name, set()).add(provider)

        collisions = {
            name: sorted(providers)
            for name, providers in by_name.items()
            if len(providers) > 1 and name not in _COOPERATIVE and not name.startswith("_is_")
        }
        self.assertEqual(
            collisions,
            {},
            "bank-feed providers share a non-cooperative method name — these collide in the "
            "composed Integration class and dispatch to the wrong provider. Prefix each with its "
            f"provider name (e.g. _basiq_client). Collisions: {collisions}",
        )


class TestBankingCategoryIsNotABankFeed(TestCase):
    """Being filed under Banking does not make an integration a bank feed — exchange-rate
    sync shares the category. Reading the category let this module's `sync_now` take over
    another Banking integration's, and offered it in the bank-connection provider picker."""

    async def test_a_banking_integration_without_the_hooks_is_not_a_bank_feed(self):
        from fullfinity.engine.base import get_model

        Integration = get_model("Integration")
        other = (await Integration.create(
            name="Rates (probe)", identifier="probe_rates", integration_category="Banking",
            enabled=True,
        ))[0]
        self.assertFalse(await other._is_bank_feed())
        self.assertNotIn(other.id, [i.id for i in await Integration.available_bank_feed_integrations()])
