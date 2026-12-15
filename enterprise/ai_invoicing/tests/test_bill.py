# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Reading a vendor bill — the parts that don't need the model to answer.

The most valuable test here is the first one: the extraction schema is built from field
names, so renaming a field in `invoicing` would otherwise break bill reading silently
and only at the moment a customer drags in a PDF. Building the schema in a test turns
that into a failing build.

Run with:
    ./fullfinity-server -c config.yaml test --module ai_invoicing
"""

import base64
import inspect

from fullfinity.engine.assistant.extraction import extract
from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.engine.assistant.schema import model_to_json_schema
from fullfinity.enterprise.ai_invoicing.services.bill import (
    HEADER_FIELDS,
    LINE_FIELDS,
    SUPPLIER_FIELDS,
    _create_supplier,
    _line_commands,
    _resolve_currency,
    _resolve_supplier,
)


class TestTheExtractorAcceptsWhatThisModuleAsksOfIt(TestCase):
    """The call and the callee have to agree, and for a while they did not.

    `bill.py` asks for `related={"contact": SUPPLIER_FIELDS}` — the supplier printed on the bill,
    identified so it can be matched to a `Contact`. `model_to_json_schema` had always taken
    `related`; `extract`, sitting between them, had not. So every bill import raised `TypeError:
    unexpected keyword argument` before it ever reached the model.

    It survived because the tests here build the schema DIRECTLY and never call through
    `extract`, so the one seam that was broken was the one seam nothing crossed. This test
    crosses it — without a network call, by asking whether the arguments bind.
    """

    def test_the_arguments_bill_import_passes_are_accepted(self):
        signature = inspect.signature(extract)
        # Exactly the shape bill.py calls with. `bind` raises TypeError on a name `extract`
        # does not take, which is the failure that shipped.
        signature.bind(
            provider=object(),
            attachment=object(),
            model_name="FinancialDocument",
            fields=HEADER_FIELDS,
            children={"lines": LINE_FIELDS},
            related={"contact": SUPPLIER_FIELDS},
            instructions="",
        )

    def test_related_reaches_the_schema(self):
        """Accepting the argument is not the same as using it — the fix has to forward it."""
        without = model_to_json_schema("FinancialDocument", HEADER_FIELDS)
        with_related = model_to_json_schema(
            "FinancialDocument", HEADER_FIELDS, None, {"contact": SUPPLIER_FIELDS}
        )
        self.assertNotEqual(
            without, with_related, "`related` must change the schema, or forwarding it is a no-op"
        )


class TestBillSchema(TestCase):
    async def test_every_extracted_field_still_exists(self):
        """Field drift in `invoicing` fails here, not on a customer's document."""
        schema = model_to_json_schema(
            "FinancialDocument", HEADER_FIELDS, children={"lines": LINE_FIELDS},
            related={"contact": SUPPLIER_FIELDS},
        )
        self.assertEqual(set(schema["required"]), set(HEADER_FIELDS) | {"lines", "contact"})
        self.assertEqual(set(schema["properties"]["lines"]["items"]["required"]), set(LINE_FIELDS))

    async def test_the_supplier_comes_back_with_its_identifiers(self):
        """A name alone cannot tell two suppliers apart, and cannot make a created vendor
        findable next time. The tax number printed on the bill can do both."""
        schema = model_to_json_schema(
            "FinancialDocument", [], related={"contact": SUPPLIER_FIELDS}
        )
        supplier = schema["properties"]["contact"]
        self.assertEqual(set(supplier["required"]), {"name", "tax_number", "email"})

    async def test_totals_are_not_extracted(self):
        """Totals come from our own lines. A total the document claims is a different fact."""
        for computed in ("total_amount", "subtotal", "total_tax"):
            self.assertNotIn(computed, HEADER_FIELDS)


class TestBillResolution(TestCase):
    async def setUp(self):
        Contact = get_model("Contact")
        self.vendor = (await Contact.create(name="Acme Corp Ltd", tax_number="GB123456789",
                                            is_vendor=True))[0]
        self.customer = (await Contact.create(name="Zeta Retail", is_customer=True,
                                              is_vendor=False))[0]

    async def test_supplier_resolves_against_vendors_only(self):
        """A customer with the same printed name must not become the bill's supplier."""
        self.assertEqual(await _resolve_supplier({"name": "Acme Corp Ltd"}), self.vendor.id)
        self.assertIsNone(await _resolve_supplier({"name": "Zeta Retail"}))

    async def test_the_tax_number_wins_over_the_name(self):
        """Two suppliers can share a trading name; a tax number identifies exactly one."""
        Contact = get_model("Contact")
        await Contact.create(name="Acme Corp Ltd", tax_number="GB000000000", is_vendor=True)
        found = await _resolve_supplier(
            {"name": "Acme Corp Ltd", "tax_number": "GB123456789"}
        )
        self.assertEqual(found, self.vendor.id)

    async def test_unknown_supplier_leaves_the_field_blank(self):
        self.assertIsNone(await _resolve_supplier({"name": "Never Heard Of Ltd"}))


class TestCreateSupplier(TestCase):
    async def test_the_vendor_is_created_with_what_the_bill_printed(self):
        """The identifiers are the point — they are what stop the NEXT bill from this
        supplier creating a second vendor."""
        Contact = get_model("Contact")
        created = await _create_supplier(
            {"name": "Intigra Technolab", "tax_number": "GB556677889", "email": "ar@intigra.example"}
        )
        contact = await Contact.filter(id=created).get()
        self.assertEqual(contact.name, "Intigra Technolab")
        self.assertEqual(contact.tax_number, "GB556677889")
        self.assertTrue(contact.is_vendor)

    async def test_a_created_vendor_is_matched_next_time(self):
        """Otherwise every bill from the same supplier makes another vendor."""
        await _create_supplier({"name": "Intigra Technolab", "tax_number": "GB556677889"})
        found = await _resolve_supplier(
            {"name": "Intigra Technolab GmbH", "tax_number": "GB556677889"}
        )
        self.assertIsNotNone(found)

    async def test_a_document_with_no_supplier_name_creates_nothing(self):
        self.assertIsNone(await _create_supplier({"tax_number": "GB1"}))
        self.assertIsNone(await _create_supplier({}))


class TestCurrencyResolution(TestCase):
    async def test_currency_resolves_on_its_code(self):
        """Only against currencies the company has enabled.

        Currencies ship inactive and are switched on deliberately, so an archived one is
        invisible here — which is the behaviour we want: a bill should not be stamped
        with a currency this business doesn't trade in. It falls through to the
        document's default instead.
        """
        Currency = get_model("Currency")
        eur = await Currency.filter(name="EUR").first()
        if eur:
            await eur.update(active=True)
        else:
            eur = (await Currency.create(name="EUR", symbol="€", active=True))[0]
        self.assertEqual(await _resolve_currency("EUR"), eur.id)
        self.assertEqual(await _resolve_currency("eur"), eur.id)

    async def test_a_currency_the_company_has_not_enabled_does_not_match(self):
        Currency = get_model("Currency")
        (await Currency.create(name="XTS", symbol="X", active=False))
        self.assertIsNone(await _resolve_currency("XTS"))

    async def test_blank_currency_falls_through_to_the_default(self):
        self.assertIsNone(await _resolve_currency(None))


class TestLineCommands(TestCase):
    async def test_lines_become_create_commands(self):
        """Relational children are written in command notation or they never reach the table."""
        commands = await _line_commands([
            {"description": "Widget", "quantity": 3, "unit_price": 10.5, "product": None},
        ])
        self.assertEqual(commands[0][0], "create")
        self.assertEqual(commands[0][1]["description"], "Widget")
        self.assertEqual(commands[0][1]["quantity"], 3)

    async def test_missing_quantity_defaults_to_one(self):
        """A service line often prints no quantity; zero would make the line free."""
        commands = await _line_commands([{"description": "Consulting", "unit_price": 900}])
        self.assertEqual(commands[0][1]["quantity"], 1.0)

    async def test_product_resolves_by_code(self):
        variant = await self._a_variant(default_code="WIDGET-40", name="Widget 40mm")
        commands = await _line_commands([
            {"description": "Widget 40mm", "quantity": 1, "unit_price": 5, "product": "WIDGET-40"},
        ])
        self.assertEqual(commands[0][1]["product"], variant.id)

    async def test_unrecognised_product_leaves_the_line_unlinked(self):
        """The line still carries its description — the reviewer picks the product."""
        commands = await _line_commands([
            {"description": "Mystery item", "quantity": 1, "unit_price": 5, "product": "NOPE-1"},
        ])
        self.assertIsNone(commands[0][1]["product"])
        self.assertEqual(commands[0][1]["description"], "Mystery item")

    async def _a_variant(self, **vals):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        product = (await Product.create(name=vals.get("name", "Widget")))[0]
        existing = await ProductVariant.filter(product=product.id).first()
        if existing:
            await existing.update(**vals)
            return existing
        return (await ProductVariant.create(product=product.id, **vals))[0]


class TestUpload(TestCase):
    """The uploaded file becomes a real Attachment before anything reads it.

    Keeping it matters: the reviewer checks the draft against the document, and a draft
    whose source has been discarded is just a form to retype.
    """

    async def _wizard(self, upload_file):
        BillImportWizard = get_model("BillImportWizard")
        return await BillImportWizard.new({"upload_file": upload_file})

    def _data_uri(self, content: bytes, filename="bill.pdf", content_type="application/pdf"):
        payload = base64.b64encode(content).decode()
        return f"{filename};{content_type};base64,{payload}"

    async def test_upload_becomes_an_attachment_with_its_mimetype(self):
        wizard = await self._wizard(self._data_uri(b"%PDF-1.4 fake"))
        attachment = await wizard._store_upload()
        self.assertEqual(attachment.name, "bill.pdf")
        self.assertEqual(attachment.mimetype, "application/pdf")

    async def test_a_photo_keeps_its_image_mimetype(self):
        """Camera capture is the mobile entry point, so images travel the same path."""
        wizard = await self._wizard(self._data_uri(b"\xff\xd8\xff", "bill.jpg", "image/jpeg"))
        attachment = await wizard._store_upload()
        self.assertEqual(attachment.mimetype, "image/jpeg")

    async def test_no_file_asks_for_one(self):
        wizard = await self._wizard(None)
        with self.assertRaises(UserError):
            await wizard._store_upload()

    async def test_malformed_upload_is_a_readable_error(self):
        wizard = await self._wizard("not-a-data-uri")
        with self.assertRaises(UserError):
            await wizard._store_upload()
