# SPDX-License-Identifier: Apache-2.0
"""Passwords hashed before passlib was removed still sign in — including long ones.

The two stored hashes below were produced by passlib 1.7.4 (`passlib.hash.bcrypt.hash`), the
hasher every existing password and backup code was written with. If `engine.passwords` ever
stops accepting them, every user is locked out at once; that is what this pins.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k passwords
"""

from fullfinity.engine.passwords import hash_password, verify_password
from fullfinity.engine.testing import TestCase

PASSLIB_HASH = "$2b$12$.qwK2VuBvKTrzFwB7JNHTeHdtNiukWqbXVxVtZLbmEDSL/6UVYbYW"   # "correct horse battery staple"
PASSLIB_LONG = "$2b$12$M6lE9Pf8QD5njzoTB3gQquQxuiGa9rkrZvQbPVgXsjPVAPNK8U/pS"   # "x" * 100


class PasswordsTest(TestCase):
    async def test_hashes_written_by_passlib_still_verify(self):
        self.assertTrue(verify_password("correct horse battery staple", PASSLIB_HASH))
        self.assertFalse(verify_password("correct horse", PASSLIB_HASH))

    async def test_a_long_password_reads_its_first_72_bytes_as_passlib_did(self):
        self.assertTrue(verify_password("x" * 100, PASSLIB_LONG))
        self.assertTrue(verify_password("x" * 72, PASSLIB_LONG))
        self.assertTrue(verify_password("y" * 300, hash_password("y" * 300)))

    async def test_round_trip_and_broken_records(self):
        hashed = hash_password("s3cret")
        self.assertTrue(hashed.startswith("$2b$12$"))
        self.assertTrue(verify_password("s3cret", hashed))
        self.assertFalse(verify_password("other", hashed))
        self.assertFalse(verify_password("s3cret", ""))
        self.assertFalse(verify_password("s3cret", "$bcrypt$hash"))
        self.assertFalse(verify_password("", hashed))
