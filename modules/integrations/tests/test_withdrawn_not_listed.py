# SPDX-License-Identifier: Apache-2.0
"""A Withdrawn integration is not offered in the Integrations catalogue.

The catalogue is generated from manifests, so the only way a half-built connector stays off
the page is for the generator to read its declaration. `check --only integrations` makes the
declaration mandatory; this pins that the runtime honours it — a withdrawn module that is not
installed has no row (and loses a stale one), while one a database already installed keeps
its row so the admin can still see and uninstall it.
"""

import os
import shutil
import tempfile

import yaml

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# A 1x1 transparent PNG: the registry refuses an integration module without its image.
_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
)


class WithdrawnIntegrationIsNotListedTest(TestCase):
    async def _module(self, identifier, release, state="Not Installed"):
        folder = tempfile.mkdtemp(prefix=f"ff_{identifier}_")
        self.addCleanup(shutil.rmtree, folder, True)
        with open(os.path.join(folder, "logo.png"), "wb") as fh:
            fh.write(_PNG)
        manifest = {
            "name": identifier.replace("_", " ").title(),
            "identifier": identifier,
            "category": "module_category_integrations",
            "integration_category": "Online Payment",
            "image": "logo.png",
            "integration_release": release,
        }
        with open(os.path.join(folder, "manifest.yaml"), "w") as fh:
            yaml.safe_dump(manifest, fh)
        category = await get_model("ModuleCategory").filter(
            identifier="module_category_integrations").first()
        return (await get_model("Module").create(
            name=manifest["name"], identifier=identifier, state=state, path=folder,
            category=category.id, icon="Plug", description="probe",
        ))[0]

    async def test_a_withdrawn_module_gets_no_row_and_loses_a_stale_one(self):
        Integration = get_model("Integration")
        module = await self._module(
            "test_withdrawn_gateway", {"status": "Withdrawn", "reason": "No sandbox."})
        stale = (await Integration.create(
            name="Withdrawn Gateway", identifier="test_withdrawn_gateway", module=module.id))[0]

        await get_model("Module").sync_integration_registry()

        self.assertIsNone(await Integration.filter(id=stale.id).first())
        self.assertIsNone(await Integration.filter(identifier="test_withdrawn_gateway").first())

    async def test_a_ready_module_is_listed(self):
        await self._module("test_ready_gateway", {"status": "Ready"})
        await get_model("Module").sync_integration_registry()
        self.assertIsNotNone(
            await get_model("Integration").filter(identifier="test_ready_gateway").first())

    async def test_an_installed_withdrawn_module_keeps_its_row(self):
        Integration = get_model("Integration")
        module = await self._module(
            "test_installed_withdrawn", {"status": "Withdrawn", "reason": "No sandbox."},
            state="Installed")
        row = (await Integration.create(
            name="Installed Withdrawn", identifier="test_installed_withdrawn", module=module.id))[0]
        await get_model("Module").sync_integration_registry()
        self.assertIsNotNone(await Integration.filter(id=row.id).first())

    async def test_the_shipped_withdrawals_are_not_listed(self):
        """The real manifests: what the gate records as Withdrawn is absent from the page."""
        Module = get_model("Module")
        Integration = get_model("Integration")
        await Module.sync_integration_registry()
        for identifier in ("bank_feed_gocardless", "shipping_royal_mail"):
            module = await Module.filter(identifier=identifier).first()
            if module is None or module.state == "Installed":
                continue
            self.assertIsNone(
                await Integration.filter(identifier=identifier).first(),
                f"{identifier} is Withdrawn but still listed in the Integrations catalogue",
            )
