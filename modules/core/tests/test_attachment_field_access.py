# SPDX-License-Identifier: Apache-2.0
"""A file in a field the user may not read is not served to them.

The filestore route authorised on the parent record alone, so a File field gated by `groups`
(withheld by `serialize()`) was still downloadable by anyone who could open the record.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k AttachmentFieldAccess
"""
from unittest import mock

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.routes import attachment as route


class TestAttachmentFieldAccess(TestCase):
    async def test_a_gated_field_is_refused_and_an_open_one_served(self):
        User = get_model("User")
        image = User._fields["image"]
        async with self.act_as_role("core_internal"):
            self.assertTrue(route._field_readable(User, "image"))
            self.assertTrue(route._field_readable(User, None), "a record-level attachment")
            with mock.patch.object(image, "groups", ["core_admin"]):
                self.assertFalse(route._field_readable(User, "image"))
            self.assertFalse(route._field_readable(User, "hashed_password"))
