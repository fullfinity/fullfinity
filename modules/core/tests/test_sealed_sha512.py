# SPDX-License-Identifier: Apache-2.0
"""Guard: the frontend-integrity path hashes with the SEALED SHA-512, and it is correct.

`bundle.py` verifies `static/` against a signed manifest, and for a long time it computed the
per-file digests with `hashlib.sha512` — a replaceable module attribute. `sitecustomize` is
imported before the engine loads, so a customer could install a shim that returns whatever
digest the manifest expects and the whole check would agree with a rebranded bundle. That was a
deliberate, documented concession: the sealed `_sha512` was written in Python-int arithmetic and
took ~19 s over the bundle, against ~30 ms for `hashlib`.

The premise was wrong. Typed as C `unsigned long long` the identical algorithm runs ~350x faster
(~48 ms for the whole bundle), so the concession was withdrawn and `hashlib` is off this path.

WHAT THIS FILE COVERS. The suite runs UNCOMPILED, so it cannot observe the C typing or the speed —
those are asserted at release time by `build_engine.py:verify_sha512_is_typed()`, which reads the
generated C before it is deleted. What IS observable here, and matters just as much:

  * the hand-written SHA-512 is CORRECT — it backs Ed25519, so a wrong digest silently invalidates
    every licence token, the shell identity blob and the bundle manifest at once;
  * it stays correct in the dev tree specifically. The compiled build gets machine-word wraparound
    for free; uncompiled, Python ints grow without bound, so dropping the `& _MASK64` masks would
    break the suite and every dev install while the shipped artifact stayed fine;
  * `bundle.py` does not import `hashlib` again. That is a one-line edit that looks like a cleanup.
"""

import ast
import hashlib
import pathlib

from fullfinity.engine.licensing import bundle
from fullfinity.engine.licensing._verify import _sha512
from fullfinity.engine.testing import TestCase

_BUNDLE_SOURCE = pathlib.Path("fullfinity/engine/licensing/bundle.py")


class TestSealedSha512(TestCase):
    async def test_matches_hashlib_across_block_boundaries(self):
        """The padding rule is where a hand-written SHA-512 goes wrong, so straddle it.

        SHA-512 pads to a 128-byte block with a 16-byte length field, so 111/112/113 and
        127/128/129 are the lengths that exercise "fits", "needs an extra block" and "exactly
        full" — the three cases a naive implementation gets wrong while passing on `b"abc"`.
        """
        for size in (0, 1, 3, 55, 110, 111, 112, 113, 127, 128, 129, 255, 1000, 100_000):
            data = bytes((i * 7 + size) % 256 for i in range(size))
            self.assertEqual(
                _sha512(data),
                hashlib.sha512(data).digest(),
                f"sealed SHA-512 disagrees with hashlib at length {size}",
            )

    async def test_wraparound_is_masked_for_the_uncompiled_tree(self):
        """A long input overflows 64 bits many times over; unmasked Python ints would diverge.

        This is the specific regression the `& _MASK64` guards against in the dev tree. The
        compiled build wraps in hardware and would pass with the masks removed, so nothing else
        catches it — the suite, every dev install and CI all run this uncompiled.
        """
        data = b"\xff" * 4096
        self.assertEqual(_sha512(data), hashlib.sha512(data).digest())

    async def test_bundle_does_not_import_hashlib(self):
        """Re-adding `import hashlib` restores a replaceable attribute on the integrity path.

        Source-scanned rather than attribute-checked: `bundle` is compiled in a shipped build, and
        the point is to fail in review, on the source, before anything is built.
        """
        tree = ast.parse(_BUNDLE_SOURCE.read_text(encoding="utf-8"))
        imported = {
            alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            node.module.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }
        self.assertNotIn(
            "hashlib",
            imported,
            "bundle.py imports hashlib again. Frontend digests must use the sealed `_sha512`; "
            "`hashlib.sha512` can be replaced from sitecustomize before the engine loads.",
        )

    async def test_hash_file_agrees_with_hashlib_on_a_real_file(self):
        """`hash_file` is what the manifest is built from and compared against."""
        self.assertEqual(
            bundle.hash_file(str(_BUNDLE_SOURCE)),
            hashlib.sha512(_BUNDLE_SOURCE.read_bytes()).hexdigest(),
        )
