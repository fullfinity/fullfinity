# SPDX-License-Identifier: Apache-2.0
"""`/api/execute` dispatches only DECLARED methods.

Before, the only gate was a leading underscore: every public method on every model — class-level
helpers that run elevated included — was a remote procedure any logged-in user (portal contacts
too) could call with arguments of their choosing. A method is now callable only when it is
`@Model.client_callable` in code or named by a view the caller can see
(`engine/client_callable.py`); a portal contact reaches only the portal's `allowed_actions`.

The two gates at the bottom are what keep that true without anyone remembering it: a view that
names a method its model does not have is a dead button, and a client that calls an undeclared
method is a 403 at runtime — both fail here instead.
"""
import os

from fastapi import HTTPException

from fullfinity.engine.api.api import execute_method
from fullfinity.engine.base import AccessError, UserError, get_model
from fullfinity.engine.client_call_scan import scan_client_calls
from fullfinity.engine.client_callable import (
    caller_is_internal,
    is_declared_client_callable,
    view_method_index,
)
from fullfinity.engine.context import elevate
from fullfinity.engine.testing import TestCase



def _methods_defined_in_tree():
    """Every `async def` / `def` name in the product's Python — cached; used to tell a
    method of an uninstalled module from one that exists nowhere."""
    global _TREE_METHODS
    if _TREE_METHODS is None:
        import pathlib
        import re
        pattern = re.compile(r"^\s+(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", re.M)
        names = set()
        for root in ("fullfinity", "custom"):
            for path in pathlib.Path(_REPO_ROOT, root).rglob("*.py"):
                try:
                    names.update(pattern.findall(path.read_text(errors="ignore")))
                except OSError:
                    continue
        _TREE_METHODS = names
    return _TREE_METHODS


_TREE_METHODS = None

class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def _req(ids=None, **request_body):
    return _Req({"ids": ids, "request_body": request_body})


_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))


async def _named_anywhere(model, method):
    return method in (await view_method_index()).get(model, {})


class TestClientCallableDispatch(TestCase):
    async def _refused(self, model, method, request):
        with self.assertRaises(HTTPException) as ctx:
            await execute_method(model, method, request=request)
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_portal_user_cannot_write_company_settings(self):
        """`CompanyConfig.set_value` is a class helper that writes any company's settings
        (fiscal signing keys, require_2fa) elevated. It was one POST away from a portal login."""
        async with self.act_as_role("core_portal"):
            self.assertFalse(caller_is_internal(), "the portal role must not also be staff")
            await self._refused(
                "CompanyConfig", "set_value", _req(key="require_2fa", value=False, company_id=1)
            )
            await self._refused("CompanyConfig", "get_value", _req(key="require_2fa", company_id=1))

    async def test_internal_user_cannot_call_undeclared_class_helpers(self):
        """Being staff is not a declaration either — a class helper nobody exposed stays shut."""
        async with self.act_as_role("core_internal"):
            await self._refused("CompanyConfig", "set_value", _req(key="require_2fa", value=False))
            await self._refused("CompanyConfig", "get_value", _req(key="require_2fa"))

    async def test_portal_user_cannot_reset_another_users_password(self):
        admin = await self.ensure_admin_user()
        async with self.act_as_role("core_portal"):
            await self._refused("User", "reset_password", _req(ids=[admin.id]))
            await self._refused("User", "send_invite", _req(ids=[admin.id]))

    async def test_internal_user_cannot_reset_a_user_they_cannot_edit(self):
        """The button is on the User form, but only for the groups that may edit users — issuing
        a credential email about someone is an edit of their account, and every internal user
        can READ every user."""
        admin = await self.ensure_admin_user()
        async with self.act_as_role("core_internal"):
            await self._refused("User", "reset_password", _req(ids=[admin.id]))
            await self._refused("User", "send_invite", _req(ids=[admin.id]))

    async def test_internal_user_cannot_mint_service_account_keys(self):
        """The key register is administrator-only; the transient wizard that issues keys carries
        no ACL of its own, so it asks the register's."""
        async with self.act_as_role("core_internal"):
            with self.assertRaises(AccessError):
                await execute_method(
                    "ApiKeyNewWizard", "action_create", request=_Req({"request_body": {"inputs": {"name": "x"}}})
                )

    async def test_declared_method_still_dispatches(self):
        # Reached the dispatcher's own "nothing selected" answer — not refused at the door.
        async with self.act_as_role("core_internal"):
            with self.assertRaises(UserError):
                await execute_method("Activity", "action_done", request=_req(ids=[]))

    async def test_view_button_groups_gate_the_method(self):
        """A button only some groups can see is a method only they can run."""
        self.assertFalse(await _named_anywhere("Language", "name_search"))
        await self._refused("Language", "name_search", _req())  # named nowhere: shut for everyone
        with elevate():
            await get_model("UiView").create(
                name="client_callable_gate_probe",
                identifier="client_callable_gate_probe",
                model="Language",
                type="List",
                arch=[{"content": [{"type": "field", "name": "name"}]},
                      {"type": "actionButton", "anchor": "probe",
                       "properties": {"method": "name_search", "groups": ["core_admin"]}}],
            )
        async with self.act_as_role("core_internal"):
            await self._refused("Language", "name_search", _req())
        async with self.act_as_role("core_admin"):
            result = await execute_method("Language", "name_search", request=_req())
        self.assertIn("result", result)


class TestClientCallableGates(TestCase):
    async def test_every_method_a_view_names_exists_on_its_model(self):
        """A view naming a method its model lacks renders a button that can only ever fail —
        silently until someone clicks it. Fixed by correcting the name or the model it lands on
        (an inline sub-list's buttons run on the RELATED model)."""
        env = type(self).env
        index = await view_method_index()
        missing = []
        for model_name, methods in sorted(index.items()):
            if model_name not in env.model_registry:
                continue
            model_class = get_model(model_name)
            for method in sorted(methods):
                if not callable(getattr(model_class, method, None)):
                    missing.append(f"{model_name}.{method}")
        self.assertEqual(missing, [], "views name methods their model does not define")

    async def test_every_method_a_shipped_client_calls_is_declared(self):
        """The React app and the portal/website islands call methods by name; an undeclared one
        is a 403 the first time a user opens that screen. Declare it with
        `@Model.client_callable` (or name it in the view that drives the screen)."""
        env = type(self).env
        index = await view_method_index()
        undeclared = []
        for (model_name, method), files in sorted(scan_client_calls(_REPO_ROOT).items()):
            if model_name not in env.model_registry:
                continue  # its module is not installed in this run
            model_class = get_model(model_name)
            if method not in dir(model_class):
                # Defined by a module not installed in this run (Builder's flow methods on
                # AutomationRule, invoicing's Company.report_periods under `--module core`):
                # the full suite checks it where it exists. A method defined NOWHERE in the
                # tree (a typo in the client) is still reported.
                if method in _methods_defined_in_tree():
                    continue
            if is_declared_client_callable(model_class, method) or method in index.get(model_name, {}):
                continue
            undeclared.append(f"{model_name}.{method} ({files[0]})")
        self.assertEqual(undeclared, [], "client calls to methods that are not client-callable")

    async def test_the_scan_sees_the_clients(self):
        # A scan that silently found nothing would pass the gate above vacuously.
        self.assertGreater(len(scan_client_calls(_REPO_ROOT)), 50)
