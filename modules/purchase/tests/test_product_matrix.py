# SPDX-License-Identifier: Apache-2.0
"""Buying a run of sizes is a grid, not twenty lookups.

A configurable product on a SALES order is one line and one question ("which one"). On a
purchase order it is the opposite: a buyer restocking a shirt orders eight smalls, twenty
mediums and twelve larges in one go. So picking the product opens a quantity matrix, and
confirming it hands back one line per non-zero cell — it writes nothing itself, because the
order may hold other lines still being typed.

Run with:
    ./fullfinity-server -c config.yaml test --module purchase -k matrix
"""

import uuid

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.context import ui_action_ctx

from fullfinity.modules.purchase.tests.test_purchase import PurchaseTestBase


class TestProductMatrix(PurchaseTestBase):
    async def _sized_product(self, sizes=("S", "M", "L"), colours=None):
        """A product whose combinations are worth a grid."""
        Attribute = get_model("ProductAttribute")
        Value = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")
        Product = get_model("Product")
        u = uuid.uuid4().hex[:6]

        product = await Product.create(
            name=f"Shirt {u}", track_inventory=False, purchase_allowed=True,
            sale_allowed=True, cost_price=5.0, has_variants=True,
        )

        colour_values = []
        if colours:
            colour = await Attribute.create(name=f"Colour {u}", default_create_variant="Always")
            colour_values = [await Value.create(attribute=colour, name=c) for c in colours]
            await Line.create(
                product=product, attribute=colour,
                value_ids=[["link", v.id] for v in colour_values],
            )

        size = await Attribute.create(name=f"Size {u}", default_create_variant="Always")
        size_values = [await Value.create(attribute=size, name=s) for s in sizes]
        await Line.create(
            product=product, attribute=size,
            value_ids=[["link", v.id] for v in size_values],
        )

        product = await Product.filter(id=product.id).first()
        return product, size_values, colour_values

    async def test_picking_a_configurable_product_opens_the_matrix(self):
        """One product, many combinations — the line cannot answer that on its own."""
        product, _sizes, _colours = await self._sized_product()
        po = await self.create_po()
        Line = get_model("PurchaseOrderLine")

        row = await Line.new(
            {"order": po, "display_type": "Product", "product": product.id},
            init_mode=False,
        )
        token = ui_action_ctx.set(None)
        try:
            row, _changed = await row.trigger_ui_effects("product")
            action = ui_action_ctx.get()
        finally:
            ui_action_ctx.reset(token)

        self.assertIsNotNone(action, "a product with combinations must open the matrix")
        self.assertEqual(action["model"], "ProductMatrix")
        # MANY rows — the matrix fills in a line per combination ordered, not one line.
        self.assertEqual(action["target"], "rows")
        self.assertEqual(action["derive_from"], "product_variant")
        self.assertFalse(row.product_variant, "nothing may be guessed for the buyer")

    async def test_one_attribute_draws_a_single_row_of_cells(self):
        """A grid needs two axes only when there are two. One attribute is one row."""
        product, sizes, _ = await self._sized_product()
        Matrix = get_model("ProductMatrix")
        wiz = await Matrix.new({"product": product.id})
        await wiz.hydrate_calculated_fields(only_fields={"grid"})

        grid = wiz.grid
        self.assertEqual([c["name"] for c in grid["columns"]], ["S", "M", "L"])
        self.assertEqual(len(grid["rows"]), 1, "one attribute means one row")
        self.assertEqual(grid["rows"][0]["label"], "", "an only row needs no label")

    async def test_two_attributes_draw_a_row_per_other_value(self):
        """Columns are the WIDEST attribute; rows are every combination of the rest."""
        product, sizes, colours = await self._sized_product(colours=("Red", "Blue"))
        Matrix = get_model("ProductMatrix")
        wiz = await Matrix.new({"product": product.id})
        await wiz.hydrate_calculated_fields(only_fields={"grid"})

        grid = wiz.grid
        self.assertEqual([c["name"] for c in grid["columns"]], ["S", "M", "L"])
        self.assertEqual(sorted(r["label"] for r in grid["rows"]), ["Blue", "Red"])
        # Every cell names the whole combination it stands for, so a redrawn grid finds
        # what was typed.
        for row in grid["rows"]:
            self.assertEqual(len(row["cells"]), 3)
            for cell in row["cells"]:
                self.assertEqual(len(cell["valueIds"]), 2)

    async def test_confirming_returns_one_row_per_non_zero_cell(self):
        """The answer is lines, handed back — never written."""
        product, sizes, _ = await self._sized_product()
        po = await self.create_po()
        Matrix = get_model("ProductMatrix")
        Line = get_model("PurchaseOrderLine")

        wiz = await Matrix.new({"product": product.id, "order": po.id})
        await wiz.hydrate_calculated_fields(only_fields={"grid"})
        cells = {c["name"]: wiz.grid["rows"][0]["cells"][i]["key"]
                 for i, c in enumerate(wiz.grid["columns"])}

        before = len(await Line.filter(order=po.id).all())
        wiz = await Matrix.new({
            "product": product.id,
            "order": po.id,
            # L deliberately left blank — an untouched size is not ordered.
            "quantities": {cells["S"]: 8, cells["M"]: 20},
        })
        result = await wiz.action_add()

        self.assertEqual(result["type"], "close")
        rows = result["rows"]
        self.assertEqual(len(rows), 2, "one row per non-zero cell, and only those")
        self.assertEqual(sorted(r["quantity"] for r in rows), [8.0, 20.0])
        for r in rows:
            self.assertEqual(r["product"]["id"], product.id)
            self.assertTrue(r["product_variant"]["id"])
            self.assertTrue(r["product_variant"]["display_name"])

        after = len(await Line.filter(order=po.id).all())
        self.assertEqual(
            after, before,
            "the matrix must WRITE nothing — the order may hold lines still being typed, "
            "and creating them here would force a save and a reload that discards them",
        )

    async def test_an_empty_grid_is_refused_rather_than_adding_nothing(self):
        product, _sizes, _ = await self._sized_product()
        Matrix = get_model("ProductMatrix")
        wiz = await Matrix.new({"product": product.id, "quantities": {}})
        with self.assertRaises(Exception) as caught:
            await wiz.action_add()
        self.assertIn("quantity", str(caught.exception).lower())

    async def test_a_variant_set_without_the_picker_still_names_its_product(self):
        """Imports, the API and requisition expansion all supply the variant."""
        Product = get_model("Product")
        Variant = get_model("ProductVariant")
        Line = get_model("PurchaseOrderLine")
        u = uuid.uuid4().hex[:6]
        simple = await Product.create(
            name=f"Plain Box {u}", track_inventory=False, purchase_allowed=True,
            cost_price=2.0,
        )
        variant = await Variant.filter(product=simple.id).first()
        po = await self.create_po()

        created = await Line.create(
            order=po.id, display_type="Product", product_variant=variant.id,
            description="Plain Box", quantity=1, unit_price=2.0,
        )
        line = await Line.filter(id=created[0].id).first()
        await line.fetch_related("product")
        self.assertIsNotNone(line.product, "the line must name its product")
        self.assertEqual(line.product.id, simple.id)


class TestMatrixNonVariantOptions(PurchaseTestBase):
    """An option that defines no variant is still something the buyer must be able to ask
    for — and to ask for in a QUANTITY.

    A sport cap or an engraving changes what the vendor ships even though we mint no
    variant for it. Ordering twenty standard lids and ten sport caps is two lines, so those
    attributes are axes of the grid like any other; the values simply ride on the line
    rather than on the variant.
    """

    async def _bottle(self, with_rule=False):
        """A colour that makes variants, a lid that does not, and an engraving you type."""
        Attribute = get_model("ProductAttribute")
        Value = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")
        Product = get_model("Product")
        Rule = get_model("ProductConfigurationRule")
        u = uuid.uuid4().hex[:6]

        product = await Product.create(
            name=f"Bottle {u}", track_inventory=False, purchase_allowed=True,
            cost_price=4.0, has_variants=True,
        )

        colour = await Attribute.create(name=f"Colour {u}", default_create_variant="Always")
        colours = [await Value.create(attribute=colour, name=c) for c in ("Red", "Blue")]
        await Line.create(product=product, attribute=colour,
                          value_ids=[["link", v.id] for v in colours])

        lid = await Attribute.create(name=f"Lid {u}", default_create_variant="Never")
        lids = [await Value.create(attribute=lid, name=n) for n in ("Standard", "Sport Cap")]
        await Line.create(product=product, attribute=lid,
                          value_ids=[["link", v.id] for v in lids])

        engraving = await Attribute.create(name=f"Engraving {u}", default_create_variant="Never")
        plain = await Value.create(attribute=engraving, name="None")
        typed = await Value.create(attribute=engraving, name="Personalised Text", is_custom=True)
        await Line.create(product=product, attribute=engraving,
                          value_ids=[["link", plain.id], ["link", typed.id]])

        if with_rule:
            # A sport cap has no flat face, so it cannot be engraved.
            await Rule.create(
                product=product,
                name="The sport lid cannot be engraved.",
                rule_type="Forbids",
                condition_values=[["link", lids[1].id]],
                target_values=[["link", typed.id]],
            )

        product = await Product.filter(id=product.id).first()
        return product, colours, lids, plain, typed

    def _cell(self, grid, value_ids):
        key = "-".join(str(i) for i in sorted(value_ids))
        for row in grid["rows"]:
            for cell in row["cells"]:
                if cell["key"] == key:
                    return cell
        return None

    async def test_options_that_define_no_variant_are_still_axes(self):
        """The whole reason this exists: otherwise a buyer can pick a colour and nothing
        else, and the lid and the engraving are unaskable on a purchase order."""
        product, colours, lids, plain, typed = await self._bottle()
        Matrix = get_model("ProductMatrix")
        wiz = await Matrix.new({"product": product.id})
        await wiz.hydrate_calculated_fields(only_fields={"grid"})
        grid = wiz.grid

        # Every attribute contributes: 2 colours x 2 lids x 2 engravings = 8 cells.
        cells = [c for row in grid["rows"] for c in row["cells"]]
        self.assertEqual(len(cells), 8, "every attribute is an axis, variant-defining or not")
        for cell in cells:
            self.assertEqual(len(cell["valueIds"]), 3, "a cell answers every attribute")

        # And the typed option is offered its own text box rather than being unanswerable.
        self.assertEqual([c["id"] for c in grid["customValues"]], [typed.id])

    async def test_a_forbidden_combination_is_not_typeable(self):
        """Refused where it is OFFERED, not after the buyer has filled it in."""
        product, colours, lids, plain, typed = await self._bottle(with_rule=True)
        Matrix = get_model("ProductMatrix")
        wiz = await Matrix.new({"product": product.id})
        await wiz.hydrate_calculated_fields(only_fields={"grid"})

        blocked = self._cell(wiz.grid, [colours[0].id, lids[1].id, typed.id])
        self.assertIsNotNone(blocked)
        self.assertFalse(blocked["allowed"], "sport cap + engraving is unbuildable")

        allowed = self._cell(wiz.grid, [colours[0].id, lids[0].id, typed.id])
        self.assertTrue(allowed["allowed"], "a standard lid engraves fine")

    async def test_the_chosen_options_ride_on_the_line(self):
        """The variant carries the colour; the LINE carries the lid and the engraving."""
        product, colours, lids, plain, typed = await self._bottle()
        po = await self.create_po()
        Matrix = get_model("ProductMatrix")

        sport_red = "-".join(str(i) for i in sorted([colours[0].id, lids[1].id, plain.id]))
        wiz = await Matrix.new({
            "product": product.id, "order": po.id, "quantities": {sport_red: 10},
        })
        rows = (await wiz.action_add())["rows"]

        self.assertEqual(len(rows), 1)
        carried = [v["id"] for v in rows[0]["no_variant_values"]]
        self.assertIn(lids[1].id, carried, "the sport cap must reach the line")
        self.assertIn(plain.id, carried)
        self.assertNotIn(colours[0].id, carried, "the colour is the VARIANT's, not the line's")

    async def test_typed_text_reaches_only_the_lines_that_asked_for_it(self):
        """One text box, many lines — a plain bottle must not arrive engraved."""
        product, colours, lids, plain, typed = await self._bottle()
        po = await self.create_po()
        Matrix = get_model("ProductMatrix")

        engraved = "-".join(str(i) for i in sorted([colours[0].id, lids[0].id, typed.id]))
        bare = "-".join(str(i) for i in sorted([colours[1].id, lids[0].id, plain.id]))
        wiz = await Matrix.new({
            "product": product.id, "order": po.id,
            "quantities": {engraved: 5, bare: 12},
            "custom_values": {str(typed.id): "For Dad"},
        })
        rows = (await wiz.action_add())["rows"]

        by_qty = {r["quantity"]: r for r in rows}
        self.assertEqual(by_qty[5.0]["custom_values"], {str(typed.id): "For Dad"})
        self.assertEqual(
            by_qty[12.0]["custom_values"], {},
            "a line ordered without the option must not carry its text",
        )

    async def test_the_line_describes_the_options_it_carries(self):
        """What the vendor reads has to say sport cap — the variant name never will."""
        product, colours, lids, plain, typed = await self._bottle()
        po = await self.create_po()
        Line = get_model("PurchaseOrderLine")

        variant, _values, _no_variant = await product.get_or_create_variant(
            [colours[0], lids[1], typed]
        )
        created = await Line.create(
            order=po.id, display_type="Product", product=product.id,
            product_variant=variant.id,
            quantity=1, unit_price=4.0,
            no_variant_values=[["link", [lids[1].id, typed.id]]],
            custom_values={str(typed.id): "For Dad"},
        )
        line = await Line.filter(id=created[0].id).first()

        self.assertIn("Sport Cap", line.description)
        self.assertIn("For Dad", line.description,
                      "the typed text, not the option's own name")

    async def test_too_many_combinations_says_so_instead_of_drawing_a_wall(self):
        """A grid stops being a grid long before it stops being drawable."""
        Attribute = get_model("ProductAttribute")
        Value = get_model("ProductAttributeValue")
        TemplateLine = get_model("ProductTemplateAttributeLine")
        Product = get_model("Product")
        u = uuid.uuid4().hex[:6]

        product = await Product.create(
            name=f"Huge {u}", track_inventory=False, purchase_allowed=True,
            cost_price=1.0, has_variants=True,
        )
        # 3 attributes of 8 values each = 512 cells, past the point of usefulness.
        for n in range(3):
            attribute = await Attribute.create(
                name=f"A{n} {u}", default_create_variant="Never"
            )
            values = [await Value.create(attribute=attribute, name=f"v{i}") for i in range(8)]
            await TemplateLine.create(
                product=product, attribute=attribute,
                value_ids=[["link", v.id] for v in values],
            )

        Matrix = get_model("ProductMatrix")
        wiz = await Matrix.new({"product": (await Product.filter(id=product.id).first()).id})
        await wiz.hydrate_calculated_fields(only_fields={"grid"})

        self.assertEqual(wiz.grid["rows"], [])
        self.assertTrue(wiz.grid.get("message"), "say why, rather than drawing nothing")


class TestMatrixIsAModalNotADrawer(PurchaseTestBase):
    """A grid needs WIDTH, and the drawer is the narrowest container in the app.

    Presentation is declared on the view (`display_mode`), which means it lives in the
    database and reaches the browser only if the shipped YAML actually landed there. Nothing
    raises when it does not: the wizard simply opens in the wrong container, and a colour run
    ends up in a right-hand strip scrolling inside itself to show numbers that exist to be
    compared at a glance. So pin the declaration rather than trusting it.
    """

    async def test_the_matrix_view_declares_a_modal(self):
        view = await get_model("UiView").filter(identifier="product_matrix_form_view").first()
        self.assertIsNotNone(view, "the matrix view must ship")
        self.assertEqual(
            view.display_mode, "Modal",
            "the quantity grid must open as a centred dialog, not the default drawer",
        )

    async def test_the_view_the_client_resolves_is_the_one_that_declares_it(self):
        """The client asks for the BASE wizard view of the model, not by identifier.

        A second, inheriting or same-model Wizard view sorting first would be served
        instead — carrying its own (empty) presentation and quietly restoring the drawer.
        """
        base = await get_model("UiView").filter(
            model="ProductMatrix", type="Wizard", inherited_view__isnull=True
        ).first()
        self.assertIsNotNone(base)
        self.assertEqual(base.identifier, "product_matrix_form_view")
        self.assertEqual(base.display_mode, "Modal")


class _Request:
    """Just enough of a Request for an endpoint handler: it only reads the JSON body."""

    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


class TestReconfiguringALine(PurchaseTestBase):
    """Changing your mind about a line, without deleting it and answering again.

    Edit Configuration lives on the Product picker: it re-runs the product's own effect with
    `{reask: "product"}`, so the grid opens from the row AS IT IS ON SCREEN — unsaved rows
    and unsaved edits included, nothing saved to get there — and it is locked exactly when
    the picker is (`product_locked`).
    """

    async def _line(self):
        helper = TestMatrixNonVariantOptions()
        product, colours, lids, plain, typed = await helper._bottle()
        po = await self.create_po()
        Line = get_model("PurchaseOrderLine")
        variant, _v, _n = await product.get_or_create_variant([colours[0], lids[1], plain])
        created = await Line.create(
            order=po.id, display_type="Product", product=product.id,
            product_variant=variant.id, description="Bottle", quantity=20, unit_price=4.0,
            no_variant_values=[["link", [lids[1].id, plain.id]]],
        )
        line = await Line.filter(id=created[0].id).first()
        return line, po, product, colours, lids, plain, typed

    async def _row_of(self, line, **overrides):
        """A saved line as the lines grid holds it."""
        await line.fetch_related("no_variant_values")
        return {
            "id": line.id,
            "display_type": "Product",
            "product": {"id": line.product_id},
            "product_variant": {"id": line.product_variant_id},
            "quantity": line.quantity,
            "custom_values": dict(line.custom_values or {}),
            "no_variant_values": [{"id": v.id} for v in (line.no_variant_values or [])],
            **overrides,
        }

    async def _reask(self, po, line=None, row=None, rows=None):
        """Press the Product picker's Edit Configuration, through the ui-effect endpoint.

        `line` posts a saved line's values (with `row` overriding them as unsaved edits);
        `row` alone posts an unsaved row; `rows` is the grid's live rows, which the client
        sends with the re-ask. Returns (requested action, full response)."""
        from fullfinity.engine.api.api import perform_ui_effect

        vals = {"order": {"id": po.id}, "display_type": "Product"}
        if line is not None:
            await line.fetch_related("no_variant_values")
            vals.update({
                "product": line.product_id,
                "product_variant": line.product_variant_id,
                "quantity": line.quantity,
                "custom_values": dict(line.custom_values or {}),
                "no_variant_values": [{"id": v.id} for v in (line.no_variant_values or [])],
            })
        vals.update(row or {})
        out = await perform_ui_effect(
            _Request({
                "id": line.id if line is not None else -1,
                "field_name": "product",
                "init_mode": False,
                "vals": vals,
                "ctx": {"reask": "product", **({"reask_rows": rows} if rows is not None else {})},
                "fields": ["product", "product_variant", "quantity", "description"],
            }),
            "PurchaseOrderLine",
        )
        return out.get("_action"), out

    async def test_it_reopens_the_grid_on_this_line_s_own_combination(self):
        line, po, product, colours, lids, plain, _typed = await self._line()
        action, _out = await self._reask(po, line)

        self.assertEqual(action["model"], "ProductMatrix")
        # MANY rows, so splitting one line into several is a single edit.
        self.assertEqual(action["target"], "rows")
        self.assertEqual(action["ctx"]["default_product"], product.id)

        # Pre-filled at the cell this line already occupies — the buyer moves a number rather
        # than starting from a blank grid and working out where they were.
        Matrix = get_model("ProductMatrix")
        expected = Matrix._cell_key([colours[0].id, lids[1].id, plain.id])
        self.assertEqual(action["ctx"]["default_quantities"], {expected: 20.0})

        # And it knows which line sits in that cell, so the answer addresses it by id.
        self.assertEqual(
            action["ctx"]["default_rows_by_cell"][expected]["ids"], [line.id]
        )
        self.assertNotIn("replaces", action, "answers are addressed by id, not by position")

    async def test_it_opens_on_every_row_of_that_product_as_on_screen(self):
        """A buyer editing "the blue ones" is looking at one row of a table they filled in
        as a table — a grid holding one number, on an order carrying more of the same
        product, reads as if the others were lost. The rows come from the SCREEN: a line
        not yet saved is on the order the buyer is looking at, and an edit not yet saved is
        what they see. Other products are not the grid's business."""
        line, po, product, colours, lids, plain, _typed = await self._line()
        Matrix = get_model("ProductMatrix")
        other, _v, _n = await product.get_or_create_variant([colours[1], lids[0], plain])
        unsaved_sibling = {
            "id": -5, "command": "create", "display_type": "Product",
            "product": {"id": product.id}, "product_variant": {"id": other.id}, "quantity": 8,
            "no_variant_values": [{"id": lids[0].id}, {"id": plain.id}],
        }
        unrelated = await get_model("Product").create(
            name="Something Else", track_inventory=False, purchase_allowed=True
        )
        rows = [
            await self._row_of(line, quantity=15),           # unsaved edit: 20 -> 15
            unsaved_sibling,
            {"id": -6, "display_type": "Product", "product": {"id": unrelated.id},
             "quantity": 3},
            {"id": -7, "display_type": "Section", "description": "Bottles"},
        ]
        action, _out = await self._reask(po, line, row={"quantity": 15}, rows=rows)
        self.assertEqual(
            action["ctx"]["default_quantities"],
            {
                Matrix._cell_key([colours[0].id, lids[1].id, plain.id]): 15.0,
                Matrix._cell_key([colours[1].id, lids[0].id, plain.id]): 8.0,
            },
            "the grid must open holding the whole set, as on screen",
        )
        cells = action["ctx"]["default_rows_by_cell"]
        self.assertEqual(cells[Matrix._cell_key([colours[0].id, lids[1].id, plain.id])]["ids"], [line.id])
        self.assertEqual(
            cells[Matrix._cell_key([colours[1].id, lids[0].id, plain.id])]["ids"], [-5],
            "an unsaved row is addressed by the key the client knows it by",
        )

    async def test_two_rows_of_one_combination_are_summed_into_its_cell(self):
        """A cell can only show one number, so two lines of the same thing are one cell."""
        line, po, _product, colours, lids, plain, _typed = await self._line()
        Matrix = get_model("ProductMatrix")
        rows = [await self._row_of(line), await self._row_of(line, id=-3, quantity=5)]
        action, _out = await self._reask(po, line, rows=rows)
        key = Matrix._cell_key([colours[0].id, lids[1].id, plain.id])
        self.assertEqual(action["ctx"]["default_quantities"], {key: 25.0}, "20 + 5 in one cell")

    async def test_re_asking_changes_nothing_on_the_row(self):
        """Dismissing the grid must leave the line exactly as it was."""
        line, po, *_rest = await self._line()
        _action, out = await self._reask(po, line)
        for field in ("product_variant", "quantity", "description", "no_variant_values"):
            self.assertNotIn(field, out, f"re-asking must not touch {field}")

    async def test_the_seeded_cell_is_one_the_grid_actually_draws(self):
        """A key computed one way and drawn another would silently pre-fill nothing."""
        line, po, product, _c, _l, _p, _t = await self._line()
        action, _out = await self._reask(po, line)
        seeded = list(action["ctx"]["default_quantities"])[0]

        Matrix = get_model("ProductMatrix")
        wiz = await Matrix.new({"product": product.id})
        await wiz.hydrate_calculated_fields(only_fields={"grid"})
        drawn = {c["key"] for row in wiz.grid["rows"] for c in row["cells"]}
        self.assertIn(seeded, drawn, "the pre-filled cell must be a cell of the grid")

    async def test_a_line_added_to_a_placed_order_can_be_reconfigured(self):
        """Lines are still added after the order is placed; until saved, one stays open."""
        line, po, product, colours, lids, plain, _typed = await self._line()
        await po.update(state="Purchase Order")
        Matrix = get_model("ProductMatrix")
        variant, _v, _n = await product.get_or_create_variant([colours[1], lids[1], plain])
        action, _out = await self._reask(po, row={
            "product": product.id,
            "product_variant": variant.id,
            "quantity": 6,
            "no_variant_values": [{"id": lids[1].id}, {"id": plain.id}],
        })
        self.assertEqual(
            action["ctx"]["default_quantities"],
            {Matrix._cell_key([colours[1].id, lids[1].id, plain.id]): 6.0},
        )
        self.assertEqual(
            await get_model("PurchaseOrderLine").filter(order=po.id).count(), 1,
            "re-asking saves nothing",
        )

    async def test_a_saved_line_on_a_placed_order_is_locked_and_the_write_refused(self):
        line, po, product, colours, lids, plain, _typed = await self._line()
        Line = get_model("PurchaseOrderLine")
        self.assertFalse((await Line.filter(id=line.id).first()).product_locked, "an RFQ line is open")

        await po.update(state="Purchase Order")
        line = await Line.filter(id=line.id).first()
        self.assertTrue(line.product_locked, "placing the order commits its saved lines")
        other, _v, _n = await product.get_or_create_variant([colours[1], lids[1], plain])
        with self.assertRaises(UserError):
            await line.update(product_variant=other.id)
        # Writing the same variant back is not a change.
        await line.update(product_variant=line.product_variant_id)


class TestTheEditAnswerAddressesLinesById(TestReconfiguringALine):
    """Reopened to edit, the grid answers each line BY ID.

    It used to reuse lines by position and re-derive every one of them, which swapped
    which line held which combination (carrying a negotiated price over to the other one)
    and reset the price and wording of lines the buyer had not touched.
    """

    async def _two_lines(self):
        line, po, product, colours, lids, plain, typed = await self._line()
        Line = get_model("PurchaseOrderLine")
        Matrix = get_model("ProductMatrix")
        other_variant, _v, _n = await product.get_or_create_variant([colours[1], lids[0], plain])
        created = await Line.create(
            order=po.id, display_type="Product", product=product.id,
            product_variant=other_variant.id, description="Bottle", quantity=8, unit_price=3.0,
            no_variant_values=[["link", [lids[0].id, plain.id]]],
        )
        other = await Line.filter(id=created[0].id).first()
        k1 = Matrix._cell_key([colours[0].id, lids[1].id, plain.id])
        k2 = Matrix._cell_key([colours[1].id, lids[0].id, plain.id])
        return po, product, line, other, k1, k2, (colours, lids, plain)

    async def _answer(self, po, product, line, rows, quantities):
        action, _out = await self._reask(po, line, rows=rows)
        Matrix = get_model("ProductMatrix")
        wiz = await Matrix.new(
            {}, ctx={**action["ctx"], "default_quantities": quantities}
        )
        return await wiz.action_add()

    async def test_unchanged_cells_send_nothing(self):
        po, product, line, other, k1, k2, _ = await self._two_lines()
        rows = [await self._row_of(line), await self._row_of(other)]
        result = await self._answer(po, product, line, rows, {k1: 20, k2: 8})
        self.assertEqual(result["rows"], [], "nothing changed, so no line is touched")
        self.assertEqual(result["remove"], [])

    async def test_a_changed_cell_changes_only_its_own_line(self):
        po, product, line, other, k1, k2, _ = await self._two_lines()
        rows = [await self._row_of(line), await self._row_of(other)]
        result = await self._answer(po, product, line, rows, {k1: 20, k2: 11})
        self.assertEqual(result["rows"], [{"id": other.id, "quantity": 11.0}])
        self.assertEqual(result["remove"], [])

    async def test_a_cleared_cell_removes_its_line_and_a_new_cell_adds_one(self):
        po, product, line, other, k1, k2, (colours, lids, plain) = await self._two_lines()
        Matrix = get_model("ProductMatrix")
        k3 = Matrix._cell_key([colours[1].id, lids[1].id, plain.id])
        rows = [await self._row_of(line), await self._row_of(other)]
        result = await self._answer(po, product, line, rows, {k1: 20, k2: 0, k3: 4})
        self.assertEqual(result["remove"], [other.id])
        self.assertEqual(len(result["rows"]), 1)
        new = result["rows"][0]
        self.assertNotIn("id", new, "a combination with no line yet is a new row")
        self.assertEqual(new["quantity"], 4.0)

    async def test_clearing_everything_is_an_answer_when_editing(self):
        po, product, line, other, k1, k2, _ = await self._two_lines()
        rows = [await self._row_of(line), await self._row_of(other)]
        result = await self._answer(po, product, line, rows, {})
        self.assertEqual(sorted(result["remove"]), sorted([line.id, other.id]))

    async def test_two_lines_of_one_combination_merge_only_when_the_total_changes(self):
        po, product, line, _other, k1, _k2, _ = await self._two_lines()
        rows = [await self._row_of(line), await self._row_of(line, id=-3, quantity=5)]
        unchanged = await self._answer(po, product, line, rows, {k1: 25})
        self.assertEqual((unchanged["rows"], unchanged["remove"]), ([], []),
                         "the same total leaves both lines alone")

        changed = await self._answer(po, product, line, rows, {k1: 30})
        self.assertEqual(changed["rows"], [{"id": line.id, "quantity": 30.0}])
        self.assertEqual(changed["remove"], [-3])
        self.assertIn("merged", changed["notify"], "the merge is said, not done silently")

    async def test_locked_lines_are_left_out_of_the_grid(self):
        """A saved line on a placed order cannot change — the grid must not offer it, or
        its answer would be refused at the save."""
        po, product, line, other, k1, k2, (colours, lids, plain) = await self._two_lines()
        await po.update(state="Purchase Order")
        Matrix = get_model("ProductMatrix")
        variant, _v, _n = await product.get_or_create_variant([colours[1], lids[1], plain])
        k3 = Matrix._cell_key([colours[1].id, lids[1].id, plain.id])
        new_row = {
            "id": -9, "command": "create", "display_type": "Product",
            "product": {"id": product.id}, "product_variant": {"id": variant.id}, "quantity": 2,
            "no_variant_values": [{"id": lids[1].id}, {"id": plain.id}],
        }
        rows = [await self._row_of(line), await self._row_of(other), new_row]
        action, _out = await self._reask(po, row=new_row, rows=rows)
        self.assertEqual(action["ctx"]["default_quantities"], {k3: 2.0})
        self.assertEqual(list(action["ctx"]["default_rows_by_cell"]), [k3])


class TestSeededQuantitiesActuallyLand(PurchaseTestBase):
    """A ctx default that nothing reads opens a BLANK grid and raises nothing.

    `default_quantities` is only useful if the wizard materialises it onto the field. That
    is the whole difference between "Edit Configuration" and "start again", so it is pinned
    rather than assumed.
    """

    async def test_the_wizard_opens_holding_the_seeded_quantities(self):
        helper = TestMatrixNonVariantOptions()
        product, colours, lids, plain, typed = await helper._bottle()
        Matrix = get_model("ProductMatrix")
        key = Matrix._cell_key([colours[0].id, lids[0].id, plain.id])

        wiz = await Matrix.new(
            {},
            ctx={
                "default_product": product.id,
                "default_quantities": {key: 7.0},
                "default_custom_values": {str(typed.id): "For Dad"},
            },
        )
        self.assertEqual(wiz.quantities, {key: 7.0}, "the grid must open pre-filled")
        self.assertEqual(wiz.custom_values, {str(typed.id): "For Dad"})


class TestTheGridObeysTheUnitOfMeasure(PurchaseTestBase):
    """A cell is a quantity input, and every other one in the document obeys `uom__rounding`.

    A bottle bought in whole Units accepting 1.5 puts a line on a purchase order for a
    quantity the vendor cannot ship — and nothing downstream complains, because the line
    stores what it was handed.
    """

    async def _whole_unit_product(self):
        helper = TestMatrixNonVariantOptions()
        product, colours, lids, plain, typed = await helper._bottle()
        UoM = get_model("UoM")
        units = await UoM.filter(rounding=1.0).first()
        self.assertIsNotNone(units, "a whole-unit UoM must be seeded")
        await product.update(uom=units.id)
        product = await get_model("Product").filter(id=product.id).first()
        return product, colours, lids, plain

    async def test_the_grid_tells_the_cells_what_the_unit_allows(self):
        product, _c, _l, _p = await self._whole_unit_product()
        Matrix = get_model("ProductMatrix")
        wiz = await Matrix.new({"product": product.id})
        await wiz.hydrate_calculated_fields(only_fields={"grid"})
        self.assertEqual(wiz.grid["rounding"], 1.0)

    async def test_a_fractional_quantity_is_rounded_not_ordered_as_typed(self):
        product, colours, lids, plain = await self._whole_unit_product()
        po = await self.create_po()
        Matrix = get_model("ProductMatrix")
        key = Matrix._cell_key([colours[0].id, lids[0].id, plain.id])

        wiz = await Matrix.new({"product": product.id, "order": po.id,
                                "quantities": {key: 1.5}})
        rows = (await wiz.action_add())["rows"]
        self.assertEqual(rows[0]["quantity"], 2.0, "1.5 whole Units is 2, never 1.5")

    async def test_a_quantity_that_rounds_away_orders_nothing(self):
        """At whole Units, 0.4 is not a small order — it is nothing ordered.

        Rounding AFTER the zero test would put a line on the order for a quantity the vendor
        cannot ship; rounding before it means the cell was simply not filled in.
        """
        product, colours, lids, plain = await self._whole_unit_product()
        Matrix = get_model("ProductMatrix")
        key = Matrix._cell_key([colours[0].id, lids[0].id, plain.id])

        wiz = await Matrix.new({"product": product.id, "quantities": {key: 0.4}})
        with self.assertRaises(Exception) as caught:
            await wiz.action_add()
        self.assertIn("quantity", str(caught.exception).lower())


class TestAddedLinesCanBeReconfigured(PurchaseTestBase):
    """Every line the grid adds must offer Edit Configuration, not just the one that asked.

    The Product picker's action is gated on `is_configurable`, a mirror of the product's own
    flag. A row that does not CARRY the value reads as False, so the action was silently
    dropped from every line the grid added — and the line that opened it kept the action,
    because its own effect had already filled the field in. Nothing raised; the picker
    simply offered less on some rows than others.
    """

    async def test_every_returned_row_carries_the_flag_the_row_action_reads(self):
        helper = TestMatrixNonVariantOptions()
        product, colours, lids, plain, _typed = await helper._bottle()
        po = await self.create_po()
        Matrix = get_model("ProductMatrix")

        wanted = {
            Matrix._cell_key([colours[0].id, lids[0].id, plain.id]): 3,
            Matrix._cell_key([colours[1].id, lids[0].id, plain.id]): 4,
        }
        wiz = await Matrix.new({"product": product.id, "order": po.id, "quantities": wanted})
        rows = (await wiz.action_add())["rows"]

        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertTrue(
                row.get("is_configurable"),
                "a line the grid added must still offer Edit Configuration",
            )


