# SPDX-License-Identifier: Apache-2.0
"""A password mail server on a non-SSL port upgrades to TLS — and never sends the password
in clear unless the server record explicitly allows it.

It used to upgrade (STARTTLS) only for OAuth mailboxes, so a password server on port 587
either failed (the server demands TLS before AUTH) or handed the password over in clear.

Run: ./fullfinity-server -c config.yaml test --module core -k test_mail_server_starttls
"""

from unittest.mock import patch

from fullfinity.engine.base import UserError
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.models import mail as mail_module


class _FakeSMTP:
    offers_starttls = True
    instances = []

    def __init__(self, host, port):
        self.host, self.port = host, port
        self.calls = []
        _FakeSMTP.instances.append(self)

    def ehlo(self):
        self.calls.append("ehlo")

    def has_extn(self, name):
        return name == "starttls" and self.offers_starttls

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append("login")

    def close(self):
        self.calls.append("close")


class TestPasswordServerStartTLS(TestCase):
    def _connect(self, offers, **kwargs):
        _FakeSMTP.instances = []
        _FakeSMTP.offers_starttls = offers
        with patch.object(mail_module.smtplib, "SMTP", _FakeSMTP):
            return mail_module._smtp_connect_and_auth(
                "smtp.example.com", kwargs.pop("port", 587), False, "Password", "me", password="pw", **kwargs
            )

    async def test_password_login_on_587_upgrades_first(self):
        server = self._connect(True)
        self.assertIn("starttls", server.calls)
        self.assertLess(server.calls.index("starttls"), server.calls.index("login"),
                        "the password was sent before the connection was encrypted")

    async def test_no_encryption_offered_refuses_the_password(self):
        with self.assertRaises(UserError):
            self._connect(False)
        self.assertNotIn("login", _FakeSMTP.instances[0].calls)

    async def test_explicit_opt_in_allows_a_clear_login(self):
        server = self._connect(False, allow_unencrypted_login=True)
        self.assertIn("login", server.calls)

    async def test_a_relay_needing_no_login_still_works_in_clear(self):
        _FakeSMTP.offers_starttls = False
        with patch.object(mail_module.smtplib, "SMTP", _FakeSMTP):
            server = mail_module._smtp_connect_and_auth("relay.lan", 25, False, "Password", None)
        self.assertNotIn("login", server.calls)

    async def test_a_blank_port_means_the_submission_port(self):
        server = self._connect(True, port=None)
        self.assertEqual(server.port, 587)
