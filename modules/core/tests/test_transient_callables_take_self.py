# SPDX-License-Identifier: Apache-2.0
"""A transient model's client-callable method must take `self` — or the app can never call it.

/api/execute runs a transient model's method on an in-memory instance it builds for the call
(`method(instance, **kwargs)`). A method written `cls`-first is promoted to a classmethod, so
that call passes the instance as an extra argument and fails with a TypeError — but only when
a person clicks. Calling the method on the class, as a test naturally does, works. So the
mistake passes every test of the method and ships a screen that cannot load; it did exactly
that with the Support tab (`SupportDesk`). Caught here, for every transient model, at build.
"""

import inspect

from fullfinity.engine.client_callable import declared_client_callable_names
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


def _wrong(model_class):
    """Client-callable methods of `model_class` that the endpoint cannot call on an instance."""
    found = []
    for name in sorted(declared_client_callable_names(model_class)):
        for klass in inspect.getmro(model_class):
            if name in klass.__dict__:
                if isinstance(klass.__dict__[name], (classmethod, staticmethod)):
                    found.append(f"{model_class.__name__}.{name}")
                break
    return found


class TestTransientCallablesTakeSelf(TestCase):
    async def test_every_transient_callable_takes_self(self):
        # The COMPOSED classes: a fragment another module adds to a transient model is part of
        # what the endpoint calls, and only the composed class carries both.
        composed = [get_model(name) for name in self.env.model_registry]
        transient = [m for m in composed if getattr(m, "_transient", False)]
        self.assertTrue(transient, "no transient models found — the check would pass vacuously")
        wrong = sorted({w for m in transient for w in _wrong(m)})
        self.assertEqual(
            wrong, [],
            "These client-callable methods on transient models are written `cls`-first, so "
            "/api/execute (which calls them on an instance) can never reach them. Write them "
            "`self`-first.",
        )

    async def test_the_check_sees_a_cls_first_method(self):
        """The detector itself: a `cls`-first declaration is promoted to a classmethod."""
        from fullfinity.engine.models import Model

        class _Probe:
            _transient = True

            async def ok(self):
                return 1

            async def wrong(cls):
                return 2

        _Probe.ok = Model.client_callable(_Probe.ok)
        _Probe.wrong = classmethod(Model.client_callable(_Probe.__dict__["wrong"]))
        self.assertEqual(_wrong(_Probe), ["_Probe.wrong"])
