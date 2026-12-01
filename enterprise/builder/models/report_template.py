# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ReportTemplateBuilder(Model):
    """Extend the core report template with the visual builder's structured source.

    `builder_arch` is the round-trippable editor state (a node tree); on save the builder
    compiles it to the `content` Jinja, which stays the render source of truth. Templates
    authored directly as Jinja leave `builder_arch` null and are edited as code.
    """

    __inherit__ = "ReportTemplate"

    builder_arch = JSON(
        description="Builder Layout",
        hint="Structured report-builder node tree. Compiled to the Jinja 'content' on save. "
        "Null for templates authored directly as Jinja/HTML (code view).",
    )
