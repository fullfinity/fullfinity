# SPDX-License-Identifier: Apache-2.0
"""The line shape the discount engine reads — shared by the sales order and the register."""


class DiscountLine:
    """One line of a document, in the words the discount engine speaks.

    A sales order line and a register line describe the same thing differently —
    `quantity` against `qty`, and only the order has section/note rows — so a rule that
    read either directly could only ever serve one of them. The register used to get a
    cruder second dialect instead: every discount converted into a percentage of the
    whole sale, which cannot express a scoped or buy-X-get-Y promotion and quietly
    rounds a fixed amount into drift. One contract, one engine, both documents.

    `product` is resolved by the document, page-wise, so the engine never walks a
    relation per line.
    """

    __slots__ = ("id", "unit_price", "quantity", "subtotal", "product", "is_shipping")

    def __init__(self, id, unit_price, quantity, subtotal, product, is_shipping=False):
        self.id = id
        self.unit_price = unit_price
        self.quantity = quantity
        self.subtotal = subtotal
        self.product = product
        self.is_shipping = is_shipping
