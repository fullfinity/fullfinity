# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class StripeTaxCode(Model):
    """A Stripe product tax code — what kind of thing a product is, which is what decides how
    each jurisdiction taxes it (clothing, food, software as a service, a digital download).

    Shared by every company: the list is Stripe's, not anyone's data. The common codes ship
    with the module so a product can be classified on a fresh install; Sync Now on the
    integration reads Stripe's full list."""

    _verbose_name = "Stripe Tax Code"
    _name_field = "name"

    code = Char(max_length=32, required=True, unique=True, index=True, description="Code",
                hint="Stripe's identifier for the code, e.g. txcd_99999999.")
    name = Char(max_length=255, required=True, description="Name")
    description = Text(description="Description")
