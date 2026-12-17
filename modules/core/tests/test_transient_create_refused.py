# SPDX-License-Identifier: Apache-2.0
"""A transient model is built in memory with `new()`, never `create()`: it has no table, so
`create()` used to fail at the INSERT with "relation ... does not exist", naming nothing about the
cause, and only once the path finally ran (a journey's probe, run 49521553171). It is refused at
once, naming `new()`.

Run: ./fullfinity-server -c config.yaml test --module core -k transient_create_refused
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import ORMError
from fullfinity.engine.testing import TestCase


class TransientCreateRefused(TestCase):
    async def test_create_on_a_transient_model_names_new(self):
        with self.assertRaises(ORMError) as caught:
            await get_model("ChangePasswordWizard").create({})
        self.assertIn("ChangePasswordWizard is transient", str(caught.exception))
        self.assertIn(".new(", str(caught.exception))

