# SPDX-License-Identifier: Apache-2.0
import json
import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, elevate, FullfinityError
from fullfinity.engine.context import env_ctx

from fullfinity.modules.hr_attendance.routes.terminal import (
    HrAttendanceTerminalController,
    _resolve_terminal,
    _company_for_token,
    _resolve_employee,
    _photo_to_file_value,
    _initials,
    _DEVICE_COOKIE,
)

# A 1x1 transparent PNG — a valid image data URL for exercising photo capture.
_PNG_1x1 = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


class _FakeUrl:
    def __init__(self, scheme="https"):
        self.scheme = scheme


class _FakeClient:
    def __init__(self, host):
        self.host = host


class _Req:
    """Stand-in for a FastAPI Request covering exactly what the terminal handlers read:
    json(), cookies, query_params, headers, client.host and url.scheme."""

    def __init__(self, data=None, cookies=None, query=None, headers=None, ip="1.2.3.4", scheme="https"):
        self._data = data or {}
        self.cookies = dict(cookies or {})
        self.query_params = dict(query or {})
        self.headers = dict(headers or {})
        self.client = _FakeClient(ip)
        self.url = _FakeUrl(scheme)

    async def json(self):
        return self._data


class TerminalBase(TestCase):
    async def _company_id(self):
        # The test env has no X-Company-IDs header, so seed the company that TWO different
        # mechanisms need:
        #
        #  * `active_company_ids` — the switcher selection the terminal roster reads through.
        #  * the acting user's `default_company` — what `env.company_id` resolves to, and the
        #    only thing company_scoped settings read and write against (Configuration
        #    ._config_company_id deliberately ignores the switcher, whose order is arbitrary).
        #
        # Seeding only the first left `env.company_id` as None, so every company_scoped save
        # here resolved to the GLOBAL scope while the assertions asked for the company's.
        env = env_ctx.get()
        if not env.active_company_ids:
            company = await get_model("Company").filter(active=True).order_by("id ASC").first()
            env.active_company_ids = [company.id]
        company_id = env.company_id
        if env.user and env.user.default_company_id != company_id:
            with elevate():
                await env.user.update(default_company=company_id)
        return company_id

    async def _emp(self, **vals):
        # Employees belong to the active company by default so they land on that company's
        # terminal roster (per-company scoping).
        if "company" not in vals:
            vals["company"] = await self._company_id()
        return await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", **vals)

    async def _enable_terminal(self, mode="PIN", require_photo=True):
        """Turn the ACTIVE company's terminal on through the real save path so it mints a
        token, and return that token."""
        await self._company_id()
        Config = get_model("Configuration")
        conf = await Config.new(
            {
                "hr_attendance_terminal_enabled": True,
                "hr_attendance_terminal_mode": mode,
                "hr_attendance_terminal_require_photo": require_photo,
            }
        )
        await conf.action_save()
        return conf.hr_attendance_terminal_token

    async def _pair(self, company_id=None):
        """Pair a device for the company (as the page GET does on first open) and return
        (device, raw_secret). The raw secret is what a paired tablet holds in its cookie."""
        company_id = company_id or await self._company_id()
        with elevate():
            device, raw = await get_model("AttendanceTerminalDevice").pair(company_id)
        return device, raw

    def _cookie(self, secret):
        return {_DEVICE_COOKIE: secret}

    def _reset_caches(self):
        from fullfinity.engine.ormcache import params_cache

        params_cache.invalidate()
        env = env_ctx.get()
        if hasattr(env, "_company_config_cache"):
            env._company_config_cache.clear()

    def _body(self, response):
        return json.loads(response.body)


class TestTerminalResolution(TerminalBase):
    async def test_enabling_mints_a_token_scoped_to_company(self):
        company_id = await self._company_id()
        token = await self._enable_terminal(mode="PIN")
        self.assertTrue(token)
        self.assertEqual(await _company_for_token(token), company_id)
        # A PAIRED DEVICE (not a URL token) is what resolves the live terminal now.
        _dev, secret = await self._pair(company_id)
        cfg = await _resolve_terminal(_Req(cookies=self._cookie(secret)))
        self.assertEqual(cfg["company_id"], company_id)
        self.assertEqual(cfg["mode"], "PIN")
        self.assertTrue(cfg["require_photo"])

    async def test_token_is_stable_across_saves(self):
        token = await self._enable_terminal()
        Config = get_model("Configuration")
        conf = await Config.new({"hr_attendance_terminal_enabled": True})
        await conf.action_save()
        self.assertEqual(conf.hr_attendance_terminal_token, token)

    async def test_no_or_unknown_device_resolves_nothing(self):
        self._reset_caches()
        await self._enable_terminal()
        self.assertIsNone(await _resolve_terminal(_Req()))  # no device cookie
        self.assertIsNone(await _resolve_terminal(_Req(cookies=self._cookie("forged"))))  # bad cookie

    async def test_config_endpoint_unavailable_without_device(self):
        await self._enable_terminal()
        ctrl = HrAttendanceTerminalController()
        resp = await ctrl.terminal_config(_Req())  # no device cookie
        self.assertFalse(self._body(resp)["ok"])


class TestPairingFlow(TerminalBase):
    """The heart of the hardening: the URL only PAIRS a device; a leaked link can't punch."""

    async def test_link_pairs_a_device_and_sets_httponly_cookie(self):
        token = await self._enable_terminal(mode="PIN")
        Device = get_model("AttendanceTerminalDevice")
        before = await Device.filter(active=True).count()
        ctrl = HrAttendanceTerminalController()
        resp = await ctrl.terminal_page(_Req(query={"token": token, "db": "testdb"}))
        # Redirects to the clean URL (token stripped) and sets an httpOnly device cookie.
        self.assertEqual(resp.status_code, 303)
        self.assertNotIn("token=", resp.headers.get("location", ""))
        set_cookie = resp.headers.get("set-cookie", "")
        self.assertIn(_DEVICE_COOKIE, set_cookie)
        self.assertIn("httponly", set_cookie.lower())
        # A device row now exists for the company.
        self.assertEqual(await Device.filter(active=True).count(), before + 1)

    async def test_page_without_valid_token_does_not_pair(self):
        await self._enable_terminal(mode="PIN")
        Device = get_model("AttendanceTerminalDevice")
        before = await Device.filter().count()
        ctrl = HrAttendanceTerminalController()
        # No token, no cookie → serve the shell (which self-reports unavailable); no device minted.
        resp = await ctrl.terminal_page(_Req(query={"db": "testdb"}))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(await Device.filter().count(), before)

    async def test_leaked_link_alone_cannot_punch(self):
        # The token presented in the body is IGNORED — only a device cookie authorizes a punch.
        token = await self._enable_terminal(mode="PIN", require_photo=False)
        await self._emp(attendance_pin="1111")
        ctrl = HrAttendanceTerminalController()
        resp = self._body(await ctrl.terminal_punch(_Req({"token": token, "pin": "1111"})))
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["reason"], "unavailable")

    async def test_revoked_device_cannot_punch(self):
        await self._enable_terminal(mode="PIN", require_photo=False)
        await self._emp(attendance_pin="2222")
        device, secret = await self._pair()
        await device.update(active=False)  # revoke the device
        ctrl = HrAttendanceTerminalController()
        resp = self._body(await ctrl.terminal_punch(_Req({"pin": "2222"}, cookies=self._cookie(secret))))
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["reason"], "unavailable")

    async def test_disabling_terminal_locks_out_paired_devices(self):
        await self._enable_terminal(mode="PIN", require_photo=False)
        await self._emp(attendance_pin="3333")
        _dev, secret = await self._pair()
        Config = get_model("Configuration")
        conf = await Config.new({"hr_attendance_terminal_enabled": False})
        await conf.action_save()
        self._reset_caches()
        ctrl = HrAttendanceTerminalController()
        resp = self._body(await ctrl.terminal_punch(_Req({"pin": "3333"}, cookies=self._cookie(secret))))
        self.assertFalse(resp["ok"])


class TestEmployeeCredentials(TerminalBase):
    async def test_duplicate_pin_rejected_same_company(self):
        await self._emp(attendance_pin="1234")
        with self.assertRaises(FullfinityError):
            await self._emp(attendance_pin="1234")

    async def test_same_pin_allowed_in_different_companies(self):
        Company = get_model("Company")
        other = await Company.create(name=f"Co {uuid.uuid4().hex[:4]}")
        await self._emp(attendance_pin="5555")
        emp2 = await self._emp(attendance_pin="5555", company=other.id)
        self.assertEqual(emp2.attendance_pin, "5555")

    async def test_duplicate_badge_rejected_on_update(self):
        await self._emp(attendance_badge="AAA")
        other = await self._emp()
        with self.assertRaises(FullfinityError):
            await get_model("Employee").update([other], attendance_badge="AAA")

    async def test_blank_pin_normalized_to_none(self):
        a = await self._emp(attendance_pin="   ")
        b = await self._emp(attendance_pin="")
        self.assertFalse(a.attendance_pin)
        self.assertFalse(b.attendance_pin)

    async def test_pin_is_trimmed(self):
        emp = await self._emp(attendance_pin="  99 ")
        self.assertEqual(emp.attendance_pin, "99")


class TestResolveEmployee(TerminalBase):
    async def test_pin_resolves_exact_employee(self):
        company_id = await self._company_id()
        emp = await self._emp(attendance_pin="4321")
        found = await _resolve_employee("PIN", {"pin": "4321"}, company_id)
        self.assertEqual(found.id, emp.id)

    async def test_wrong_pin_resolves_nobody(self):
        company_id = await self._company_id()
        await self._emp(attendance_pin="4321")
        self.assertIsNone(await _resolve_employee("PIN", {"pin": "0000"}, company_id))
        self.assertIsNone(await _resolve_employee("PIN", {"pin": ""}, company_id))

    async def test_employee_of_other_company_not_resolved(self):
        Company = get_model("Company")
        company_a = await self._company_id()
        company_b = await Company.create(name=f"Co {uuid.uuid4().hex[:4]}")
        await self._emp(attendance_pin="7000", company=company_b.id)
        self.assertIsNone(await _resolve_employee("PIN", {"pin": "7000"}, company_a))

    async def test_name_only_resolves_by_id_in_company(self):
        company_id = await self._company_id()
        emp = await self._emp()
        found = await _resolve_employee("Name Only", {"employee_id": emp.id}, company_id)
        self.assertEqual(found.id, emp.id)

    async def test_inactive_employee_not_resolved(self):
        company_id = await self._company_id()
        await self._emp(attendance_pin="7777", active=False)
        self.assertIsNone(await _resolve_employee("PIN", {"pin": "7777"}, company_id))


class TestPhotoHelper(TerminalBase):
    async def test_valid_data_url_becomes_file_value(self):
        val = _photo_to_file_value(_PNG_1x1, "punch")
        self.assertIsNotNone(val)
        self.assertTrue(val.startswith("terminal-punch.png;image/png;base64,"))

    async def test_non_image_rejected(self):
        self.assertIsNone(_photo_to_file_value("not a data url", "punch"))
        self.assertIsNone(_photo_to_file_value("data:text/plain;base64,AAAA", "punch"))
        self.assertIsNone(_photo_to_file_value(None, "punch"))

    def test_initials(self):
        self.assertEqual(_initials("Ada Lovelace"), "AL")
        self.assertEqual(_initials("Prince"), "P")
        self.assertEqual(_initials("Amir (Acme Tools)"), "AT")
        self.assertEqual(_initials(""), "?")


class TestTerminalPairingScreen(TerminalBase):
    async def _set_base_url(self, url):
        Config = get_model("Configuration")
        conf = await Config.new({"base_url": url})
        await conf.action_save()

    async def test_pairing_builds_qr_and_link(self):
        await self._set_base_url("http://localhost:8000")
        token = await self._enable_terminal(mode="PIN")
        Pairing = get_model("AttendanceTerminalPairing")
        defaults = await Pairing._default_get()
        self.assertTrue(defaults["qr_image"].startswith("data:image/svg+xml"))
        self.assertIn(f"/hr_attendance/terminal?token={token}", defaults["terminal_link"])

    async def test_pairing_notes_when_terminal_off(self):
        await self._company_id()
        self._reset_caches()
        Pairing = get_model("AttendanceTerminalPairing")
        defaults = await Pairing._default_get()
        self.assertIsNone(defaults["qr_image"])
        self.assertIsNone(defaults["terminal_link"])
        self.assertIn("turned off", defaults["status_note"])

    async def test_pairing_notes_when_no_base_url(self):
        self._reset_caches()
        await self._set_base_url("")
        await self._enable_terminal(mode="PIN")
        Pairing = get_model("AttendanceTerminalPairing")
        defaults = await Pairing._default_get()
        self.assertIsNone(defaults["qr_image"])
        self.assertIn("Base URL", defaults["status_note"])


class TestTerminalEndpoints(TerminalBase):
    async def test_identify_then_punch_pin(self):
        await self._enable_terminal(mode="PIN", require_photo=False)
        emp = await self._emp(attendance_pin="1111")
        _dev, secret = await self._pair()
        ctrl = HrAttendanceTerminalController()

        ident = self._body(
            await ctrl.terminal_identify(_Req({"pin": "1111"}, cookies=self._cookie(secret)))
        )
        self.assertTrue(ident["ok"])
        self.assertEqual(ident["employee"]["id"], emp.id)
        self.assertFalse(ident["checked_in"])

        punched = self._body(
            await ctrl.terminal_punch(_Req({"pin": "1111"}, cookies=self._cookie(secret), ip="9.9.9.9"))
        )
        self.assertTrue(punched["ok"])
        self.assertEqual(punched["action"], "check_in")

        Attendance = get_model("Attendance")
        att = await Attendance.open_attendance(emp.id)
        self.assertIsNotNone(att)
        self.assertEqual(att.punch_source, "Terminal")
        # Provenance is stamped on the punched record.
        self.assertEqual(att.terminal_device_id, _dev.id)

    async def test_punch_stamps_employee_company(self):
        Company = get_model("Company")
        other = await Company.create(name=f"Co {uuid.uuid4().hex[:4]}")
        emp = await self._emp(company=other.id)
        env = env_ctx.get()
        env.active_company_ids = []
        with elevate():
            att, action = await get_model("Attendance").punch(emp, source="Terminal")
        self.assertEqual(action, "check_in")
        self.assertEqual(att.company_id, other.id)

    async def test_punch_refused_without_photo_when_required(self):
        await self._enable_terminal(mode="PIN", require_photo=True)
        await self._emp(attendance_pin="2222")
        _dev, secret = await self._pair()
        ctrl = HrAttendanceTerminalController()
        resp = self._body(
            await ctrl.terminal_punch(_Req({"pin": "2222"}, cookies=self._cookie(secret)))
        )
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["reason"], "photo_required")
        emp = await get_model("Employee").filter(attendance_pin="2222").first()
        self.assertIsNone(await get_model("Attendance").open_attendance(emp.id))

    async def test_punch_with_photo_attaches_image(self):
        await self._enable_terminal(mode="PIN", require_photo=True)
        emp = await self._emp(attendance_pin="3333")
        _dev, secret = await self._pair()
        ctrl = HrAttendanceTerminalController()
        resp = self._body(
            await ctrl.terminal_punch(
                _Req({"pin": "3333", "photo": _PNG_1x1}, cookies=self._cookie(secret))
            )
        )
        self.assertTrue(resp["ok"])
        att = await get_model("Attendance").open_attendance(emp.id)
        self.assertIsNotNone(att.check_in_photo)

    async def test_punch_rejects_unknown_credential(self):
        await self._enable_terminal(mode="PIN", require_photo=False)
        _dev, secret = await self._pair()
        ctrl = HrAttendanceTerminalController()
        resp = self._body(
            await ctrl.terminal_punch(_Req({"pin": "0000"}, cookies=self._cookie(secret)))
        )
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["reason"], "not_recognized")

    async def test_other_company_employee_cannot_punch_here(self):
        Company = get_model("Company")
        company_b = await Company.create(name=f"Co {uuid.uuid4().hex[:4]}")
        await self._enable_terminal(mode="PIN", require_photo=False)  # active (company A)
        await self._emp(attendance_pin="9090", company=company_b.id)
        _dev, secret = await self._pair()  # device paired to company A
        ctrl = HrAttendanceTerminalController()
        resp = self._body(
            await ctrl.terminal_punch(_Req({"pin": "9090"}, cookies=self._cookie(secret)))
        )
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["reason"], "not_recognized")

    async def test_second_punch_checks_out_with_today_hours(self):
        await self._enable_terminal(mode="Name Only", require_photo=False)
        emp = await self._emp()
        _dev, secret = await self._pair()
        ctrl = HrAttendanceTerminalController()
        await ctrl.terminal_punch(_Req({"employee_id": emp.id}, cookies=self._cookie(secret)))
        out = self._body(
            await ctrl.terminal_punch(_Req({"employee_id": emp.id}, cookies=self._cookie(secret)))
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["action"], "check_out")
        self.assertIsNotNone(out["today_hours"])

    async def test_employees_endpoint_scoped_and_mode_gated(self):
        await self._enable_terminal(mode="Name Only", require_photo=False)
        await self._emp()
        _dev, secret = await self._pair()
        ctrl = HrAttendanceTerminalController()
        listed = self._body(await ctrl.terminal_employees(_Req(cookies=self._cookie(secret))))
        self.assertTrue(listed["ok"])
        self.assertGreaterEqual(len(listed["employees"]), 1)

        # In PIN mode the directory endpoint must not leak the roster.
        await self._enable_terminal(mode="PIN", require_photo=False)
        self._reset_caches()
        blocked = self._body(await ctrl.terminal_employees(_Req(cookies=self._cookie(secret))))
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["employees"], [])


class _BrokenStore:
    """A valstore whose backend is down — every call raises."""

    def __getattr__(self, name):
        async def _fail(*args, **kwargs):
            raise ConnectionError("valkey unavailable")
        return _fail


class TestIdentifyIsNotAnOracle(TerminalBase):
    """Identify answers "whose PIN is this?". Unmetered, a paired tablet (or anything holding its
    cookie) enumerates the roster's PINs in minutes; the punch limiter beside it failed OPEN."""

    async def test_repeated_wrong_pins_lock_the_device_out(self):
        from fullfinity.modules.hr_attendance.routes import terminal

        await self._enable_terminal(mode="PIN", require_photo=False)
        await self._emp(attendance_pin="4242")
        _dev, secret = await self._pair()
        ctrl = HrAttendanceTerminalController()
        for guess in range(terminal._FAILURES_BEFORE_LOCKOUT):
            r = self._body(await ctrl.terminal_identify(
                _Req({"pin": f"9{guess:03d}"}, cookies=self._cookie(secret))
            ))
            self.assertEqual(r["reason"], "not_recognized")
        # Locked: even the RIGHT pin is no longer answered, so guessing on stops paying.
        r = self._body(await ctrl.terminal_identify(_Req({"pin": "4242"}, cookies=self._cookie(secret))))
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "locked")
        # ...and a punch from the same device is refused the same way.
        r = self._body(await ctrl.terminal_punch(_Req({"pin": "4242"}, cookies=self._cookie(secret))))
        self.assertEqual(r["reason"], "locked")

    async def test_another_device_is_not_locked_by_this_one(self):
        from fullfinity.modules.hr_attendance.routes import terminal

        await self._enable_terminal(mode="PIN", require_photo=False)
        emp = await self._emp(attendance_pin="5151")
        _a, secret_a = await self._pair()
        _b, secret_b = await self._pair()
        ctrl = HrAttendanceTerminalController()
        for guess in range(terminal._FAILURES_BEFORE_LOCKOUT):
            await ctrl.terminal_identify(_Req({"pin": f"8{guess:03d}"}, cookies=self._cookie(secret_a)))
        r = self._body(await ctrl.terminal_identify(_Req({"pin": "5151"}, cookies=self._cookie(secret_b))))
        self.assertTrue(r["ok"])
        self.assertEqual(r["employee"]["id"], emp.id)

    async def test_identify_fails_closed_when_the_limiter_store_is_down(self):
        from unittest.mock import patch

        await self._enable_terminal(mode="PIN", require_photo=False)
        await self._emp(attendance_pin="6161")
        _dev, secret = await self._pair()
        ctrl = HrAttendanceTerminalController()
        env = env_ctx.get()
        with patch.object(type(env), "valstore", lambda self, ns: _BrokenStore()):
            ident = self._body(await ctrl.terminal_identify(_Req({"pin": "6161"}, cookies=self._cookie(secret))))
            punch = self._body(await ctrl.terminal_punch(_Req({"pin": "6161"}, cookies=self._cookie(secret))))
        self.assertFalse(ident["ok"])
        self.assertEqual(ident["reason"], "rate_limited")
        self.assertFalse(punch["ok"])
        self.assertEqual(punch["reason"], "rate_limited")

    async def test_a_forged_forwarded_for_header_is_not_the_client_ip(self):
        from fullfinity.engine.base import client_ip as _client_ip

        req = _Req(headers={"x-forwarded-for": "6.6.6.6"}, ip="10.1.2.3")
        self.assertEqual(_client_ip(req), "10.1.2.3")
