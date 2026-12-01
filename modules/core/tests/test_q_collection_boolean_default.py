# SPDX-License-Identifier: Apache-2.0
"""A Boolean condition through a collection means "some related row has it" — a record with
no related rows does not match, even when the value tested is the field's default.

A Boolean equal to its default also matches NULL (NULL reads back as the default). Through a
OneToMany/ManyToMany LEFT JOIN, though, NULL is the row a childless parent gets, so
`Q(product__boms__active=True)` matched every product with no bill at all — the
manufacturing order's product picker offered the whole catalogue.
"""

import uuid

from fullfinity.engine.base import Q, get_model
from fullfinity.engine.testing import TestCase


class TestCollectionBooleanDefault(TestCase):
    async def test_a_record_with_no_children_does_not_match(self):
        Contact = get_model("Contact")
        sfx = uuid.uuid4().hex[:6]
        with_child = await Contact.create(name=f"Parent With {sfx}")
        await Contact.create(name=f"Child {sfx}", parent=with_child.id)
        childless = await Contact.create(name=f"Parent Without {sfx}")

        found = await Contact.filter(
            Q(id__in=[with_child.id, childless.id]) & Q(contacts__active=True)
        ).all()
        self.assertEqual([c.id for c in found], [with_child.id])
