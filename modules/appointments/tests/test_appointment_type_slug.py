# SPDX-License-Identifier: Apache-2.0
"""A service's booking address (its slug) holds however it was created.

The slug was proposed from the name by a form effect, with a partial copy in `create`; now it
is an editable compute — made from the name, unique, kept once set.

Run with:
    ./fullfinity-server -c config.yaml test --module appointments -k test_appointment_type_slug
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestAppointmentTypeSlug(TestCase):

    async def _type(self, **vals):
        AppointmentType = get_model("AppointmentType")
        created = (await AppointmentType.create(**vals))[0]
        return await AppointmentType.filter(id=created.id).first()

    async def test_an_api_service_gets_a_slug_from_its_name(self):
        tag = uuid.uuid4().hex[:6]
        service = await self._type(name=f"Initial Consultation {tag}")
        self.assertEqual(service.slug, f"initial-consultation-{tag}")

    async def test_derived_slugs_stay_unique(self):
        tag = uuid.uuid4().hex[:6]
        first = await self._type(name=f"Haircut {tag}")
        second = await self._type(name=f"Haircut {tag}")
        self.assertEqual(first.slug, f"haircut-{tag}")
        self.assertEqual(second.slug, f"haircut-{tag}-2")

        AppointmentType = get_model("AppointmentType")
        page = await AppointmentType.create([{"name": f"Trim {tag}"}, {"name": f"Trim {tag}"}])
        slugs = sorted(
            t.slug for t in await AppointmentType.filter(id__in=[p.id for p in page]).all()
        )
        self.assertEqual(slugs, [f"trim-{tag}", f"trim-{tag}-2"], "one page, still distinct")

    async def test_a_given_slug_is_cleaned_and_stands_through_a_rename(self):
        tag = uuid.uuid4().hex[:6]
        service = await self._type(name=f"Demo {tag}", slug=f"Product Demo {tag}")
        self.assertEqual(service.slug, f"product-demo-{tag}")
        await service.update(name=f"Renamed {tag}")
        service = await get_model("AppointmentType").filter(id=service.id).first()
        self.assertEqual(service.slug, f"product-demo-{tag}", "links already sent keep working")

    async def test_the_form_proposes_the_slug(self):
        tag = uuid.uuid4().hex[:6]
        on_form = await get_model("AppointmentType").new({"name": f"Massage {tag}"}, False)
        on_form, changed = await on_form.trigger_ui_effects("name")
        self.assertEqual(on_form.slug, f"massage-{tag}")
        self.assertIn("slug", changed)
