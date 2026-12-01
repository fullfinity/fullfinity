# SPDX-License-Identifier: Apache-2.0
"""Tests for the ALTCHA proof-of-work challenge used on public forms.

Proves the full round-trip (issue → solve → verify), plus the rejections that make
it a real bot deterrent: tampered signatures, wrong proofs, expired challenges,
malformed payloads, and single-use replay protection.
"""

import base64
import hashlib
import hmac
import json
import time

from fullfinity.engine.testing import TestCase
from fullfinity.engine import altcha


def _solve(challenge: dict) -> str:
    """Brute-force the challenge the way a browser would, then encode the payload."""
    salt = challenge["salt"]
    target = challenge["challenge"]
    for n in range(challenge["maxnumber"] + 1):
        if hashlib.sha256(f"{salt}{n}".encode()).hexdigest() == target:
            return base64.b64encode(
                json.dumps(
                    {
                        "algorithm": challenge["algorithm"],
                        "challenge": target,
                        "number": n,
                        "salt": salt,
                        "signature": challenge["signature"],
                    }
                ).encode()
            ).decode()
    raise AssertionError("no solution found for challenge")


class AltchaTest(TestCase):
    async def test_altcha_happy_path_round_trip(self):
        """A correctly solved, freshly issued challenge verifies."""
        challenge = altcha.create_challenge(max_number=500)
        payload = _solve(challenge)
        self.assertTrue(altcha.verify_solution(payload))

    async def test_altcha_replay_is_rejected(self):
        """The same solved payload can't be submitted twice (single-use)."""
        challenge = altcha.create_challenge(max_number=500)
        payload = _solve(challenge)
        self.assertTrue(altcha.verify_solution(payload))
        # Second submission of the identical proof is a replay.
        self.assertFalse(altcha.verify_solution(payload))

    async def test_altcha_tampered_signature_is_rejected(self):
        """A challenge we didn't sign (forged signature) fails verification."""
        challenge = altcha.create_challenge(max_number=500)
        payload = _solve(challenge)
        data = json.loads(base64.b64decode(payload))
        data["signature"] = "0" * 64
        forged = base64.b64encode(json.dumps(data).encode()).decode()
        self.assertFalse(altcha.verify_solution(forged))

    async def test_altcha_wrong_number_is_rejected(self):
        """A number that doesn't reproduce the challenge hash fails the proof of work."""
        challenge = altcha.create_challenge(max_number=500)
        payload = _solve(challenge)
        data = json.loads(base64.b64decode(payload))
        data["number"] = data["number"] + 1  # no longer hashes to the challenge
        bad = base64.b64encode(json.dumps(data).encode()).decode()
        self.assertFalse(altcha.verify_solution(bad))

    async def test_altcha_expired_challenge_is_rejected(self):
        """A validly-signed but expired challenge is rejected."""
        # Issue with a negative TTL so it's already expired, but still correctly signed.
        challenge = altcha.create_challenge(max_number=500, ttl=-1)
        payload = _solve(challenge)
        self.assertFalse(altcha.verify_solution(payload))

    async def test_altcha_malformed_payloads_are_rejected(self):
        """Empty / non-base64 / non-JSON payloads are rejected, never crash."""
        for bad in ["", "not-base64!!", base64.b64encode(b"not json").decode()]:
            self.assertFalse(altcha.verify_solution(bad))
