# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class DocumentTagCategory(Model):
    """A facet — a named group of mutually-related tags (e.g. "Department" →
    HR / Legal / Finance, or "Confidentiality" → Public / Internal / Restricted).
    Facets turn a flat tag cloud into grouped, filterable classification."""

    _verbose_name = "Tag Category"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=100, required=True, description="Category Name")
    sequence = Integer(default=10, description="Sequence")
    tags = OneToMany("DocumentTag", "category", description="Tags", clone=True)


class DocumentTag(Model):
    _verbose_name = "Document Tag"
    _order_by = ["name ASC"]

    name = Char(max_length=100, required=True, index=True, description="Tag Name")
    category = ManyToOne(
        "DocumentTagCategory",
        related_name="tags",
        on_delete="SET NULL",
        description="Facet",
    )
    color = Char(max_length=20, description="Color", hint="Shown on the tag's badge; blank for the default grey.")
