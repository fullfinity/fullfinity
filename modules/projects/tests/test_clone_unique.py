# SPDX-License-Identifier: Apache-2.0
"""An optional `unique=True` scalar is not carried onto a copy.

Project.identifier is unique but not required, so clone() leaves it out of the create
rather than copying it — which would raise IntegrityError. The framework then assigns the
copy its own cross-reference key, so the copy ends up with a fresh identifier rather than
the source's.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestProjectCloneUniqueIdentifier(TestCase):
    async def test_optional_unique_identifier_is_not_copied(self):
        Project = get_model("Project")

        project = await Project.create(name="Clone Unique Project", identifier="CUP-001")
        clone = await project.clone()

        self.assertNotEqual(
            clone.identifier, "CUP-001", "unique identifier was copied verbatim onto the clone"
        )

        refreshed = await Project.filter(id=project.id).first()
        self.assertEqual(refreshed.identifier, "CUP-001", "source identifier was disturbed")

    async def test_clone_of_a_project_is_creatable_at_all(self):
        """Regression: copying the unique identifier used to make duplicate raise."""
        Project = get_model("Project")

        project = await Project.create(name="Dup Guard Project", identifier="DGP-001")
        first = await project.clone()
        second = await project.clone()

        self.assertNotEqual(first.id, second.id)
        self.assertNotEqual(first.identifier, second.identifier, "clones collided on identifier")
