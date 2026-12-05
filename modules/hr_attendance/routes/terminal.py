# SPDX-License-Identifier: Apache-2.0
"""Attendance Terminal — a public, token-scoped self-service clock-in/out page.

The terminal is any browser pointed at `/hr_attendance/terminal?token=<t>&db=<db>` — a
wall-mounted tablet by the door, a shared iPad at reception. No login: the link token
(minted in Setup) is the device's key. Employees identify themselves per the configured
mode (PIN pad / badge scan / tap-your-name) and punch in or out.

Per-company: every terminal belongs to exactly one company. The token maps to that company
(it's a `company_scoped` setting), and the terminal only serves — lists, resolves, and files
punches for — that company's employees. So the token both authorizes the device AND selects
the tenant company; a company-A token can never see or punch a company-B employee.

Security model, deliberately layered:
  - The **token** gates the device AND scopes it to one company — a random secret in the URL,
    validated (and resolved to its company) on every call.
  - The **credential** (PIN / badge / picked name) gates the person — punch re-resolves the
    employee from the credential each time (within that company), so holding the token alone
    lets you punch only as someone whose PIN/badge you actually have (Name Only mode is
    trust-based by design — that's the tradeoff the admin opts into).
  - A **photo** captured at punch is the buddy-punch deterrent (see Attendance.check_*_photo).

All handlers are public and run under `elevate()` — the walk-up user is anonymous, so ACL
can't apply; the token + credential + photo are the real boundary. The page itself is a
self-contained vanilla island (no login, no app bundle) so it runs on the cheapest tablet.

The device passes its `db` as an `X-DB-NAME` header on every fetch (baked in by the page
from its own URL) so the middleware resolves the right tenant even cookieless/cross-origin.
"""

import base64
import json

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from fullfinity.engine.base import elevate, env_ctx, get_model, initials_of
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.base import client_ip
from fullfinity.engine.module_registry import framework_script_tags, stamped_asset_url

_TOKEN_KEY = "hr_attendance_terminal_token"
_DEVICE_COOKIE = "hr_att_device"
# Credential-attempt ceiling per device, shared by identify and punch — each person costs two (a
# shift change at a busy door tops out well under this; anything above is a script).
_ATTEMPT_LIMIT_PER_MIN = 60
# Wrong credentials a device may present before it is locked out, and for how long. A PIN is four
# to six digits: unthrottled, the identify step — which answers "who is this PIN?" — enumerates a
# whole roster in minutes. Ten misses in the window is far past a fumbling thumb.
_FAILURES_BEFORE_LOCKOUT = 10
_FAILURE_WINDOW_SECONDS = 15 * 60
_LOCKOUT_SECONDS = 15 * 60


async def _company_for_token(token):
    """The company whose terminal token equals `token`, or None. Company-scoped settings
    live in CompanyConfig keyed by field name; the token is unique per company, so a linear
    scan of the (few) token rows resolves the tenant without coupling to the JSON encoding."""
    if not token:
        return None
    CompanyConfig = get_model("CompanyConfig")
    rows = await CompanyConfig.filter(key=_TOKEN_KEY).all()
    for row in rows:
        try:
            stored = json.loads(row.value) if row.value else None
        except (ValueError, TypeError):
            stored = row.value
        if stored == token and row.company_id:
            return row.company_id
    return None



async def _device_refusal(device):
    """Why this device may not present a credential right now — ``"locked"`` or
    ``"rate_limited"`` — or None when it may.

    Counts the attempt as it asks. Fails CLOSED: if the counters cannot be read the answer is
    ``"rate_limited"``, never "go ahead" — a limiter that steps aside whenever its store hiccups
    is a limiter an attacker only has to wait out.
    """
    try:
        store = env_ctx.get().valstore("hr_attendance")
        if await store.exists(f"locked:{device.id}"):
            return "locked"
        rate_key = f"attempts:{device.id}"
        if await store.hit(rate_key, _ATTEMPT_LIMIT_PER_MIN, 60):
            return "rate_limited"
    except Exception:
        return "rate_limited"
    return None


async def _record_failed_credential(device):
    """Count a wrong credential against the device; lock it out once the window holds too many."""
    try:
        store = env_ctx.get().valstore("hr_attendance")
        key = f"failures:{device.id}"
        # The Nth failure in the window is the one that locks: over N-1.
        if await store.hit(key, _FAILURES_BEFORE_LOCKOUT - 1, _FAILURE_WINDOW_SECONDS):
            await store.set(f"locked:{device.id}", True, ttl=_LOCKOUT_SECONDS)
            await store.delete(key)
    except Exception:
        # The next attempt's `_device_refusal` reads the same store and fails closed.
        pass


async def _pairing_company_for_token(token):
    """The company a terminal link may PAIR a device for — the token's ONLY power, valid while
    the company's terminal is enabled. Pairing creates a revocable device (see the Paired Devices
    list); the token itself can never punch. So a leaked link can at most enroll a device you can
    see and remove — it cannot clock anyone in by itself."""
    company_id = await _company_for_token((token or "").strip())
    if not company_id:
        return None
    if not await get_model("Configuration").get_config("hr_attendance_terminal_enabled", company_id):
        return None
    return company_id


async def _resolve_device(request):
    """The paired, active device this request's cookie identifies — the real credential — or
    None. Also requires the device's company to still have the terminal enabled, so disabling
    the terminal instantly locks out every paired device."""
    secret = request.cookies.get(_DEVICE_COOKIE)
    if not secret:
        return None
    device = await get_model("AttendanceTerminalDevice").resolve(secret)
    if not device:
        return None
    if not await get_model("Configuration").get_config("hr_attendance_terminal_enabled", device.company_id):
        return None
    return device


async def _resolve_terminal(request):
    """Resolve a data request to its live terminal via the DEVICE COOKIE (never a URL token):
    {company_id, mode, require_photo, device}, or None. The token can only pair (on the page
    GET); every data endpoint requires an already-paired device, so a leaked link alone can't
    read the roster or file a punch."""
    device = await _resolve_device(request)
    if not device:
        return None
    Configuration = get_model("Configuration")
    company_id = device.company_id
    return {
        "company_id": company_id,
        "mode": await Configuration.get_config("hr_attendance_terminal_mode", company_id) or "PIN",
        "require_photo": bool(
            await Configuration.get_config("hr_attendance_terminal_require_photo", company_id)
        ),
        "device": device,
    }


async def _resolve_employee(mode, data, company_id):
    """Resolve the one employee a credential identifies within this terminal's company, or
    None. PIN/badge are unique per employee within a company (enforced on write), so a match
    is unambiguous. The company scope is what keeps a token bound to its own roster."""
    Employee = get_model("Employee")
    if mode == "PIN":
        pin = (data.get("pin") or "").strip()
        if not pin:
            return None
        return await Employee.filter(attendance_pin=pin, active=True, company=company_id).first()
    if mode == "Badge / RFID":
        badge = (data.get("badge") or "").strip()
        if not badge:
            return None
        return await Employee.filter(attendance_badge=badge, active=True, company=company_id).first()
    if mode == "Name Only":
        emp_id = data.get("employee_id")
        if not emp_id:
            return None
        return await Employee.filter(id=emp_id, active=True, company=company_id).first()
    return None


def _initials(name):
    # The one avatar rule (engine/initials.py), so the kiosk shows the same letters as
    # the back office.
    return initials_of(name, "?")


def _photo_to_file_value(data_url, action):
    """Turn a browser data URL ('data:image/jpeg;base64,…') into the File field's
    'filename;content_type;base64,data' form. Returns None if it isn't a valid image
    data URL — the caller decides whether that's fatal (require_photo)."""
    if not data_url or not isinstance(data_url, str) or not data_url.startswith("data:image/"):
        return None
    try:
        header, b64 = data_url.split(",", 1)
        mime = header[len("data:"):].split(";")[0] or "image/jpeg"
    except ValueError:
        return None
    if not b64:
        return None
    ext = "png" if mime == "image/png" else "jpg"
    return f"terminal-{action}.{ext};{mime};base64,{b64}"


class HrAttendanceTerminalController(Controller):
    _name = "hr_attendance_terminal"

    @route("/hr_attendance/terminal", methods=["GET"], auth="public")
    async def terminal_page(self, request: Request):
        """Serve the terminal — but access is a paired DEVICE, not the URL. Access is the httpOnly
        device cookie; the URL token can only PAIR a device. Whenever a token is present we always
        redirect to the CLEAN url (pairing along the way if the device isn't paired yet), so the
        token never lingers in the address bar or history — whether this device was just paired or
        was already paired. Once on the clean url, the page self-resolves via its cookie (and shows
        'unavailable' if there is none). So the token's only power is that one-time pair."""
        from fullfinity.engine.api.auth import current_session_db

        # The database this request is served from — not only a `db` cookie, which a freshly set
        # up kiosk on a single-database deployment never has.
        db = request.query_params.get("db") or current_session_db(request) or ""
        token = request.query_params.get("token")

        # No token in the url → serve the page directly; it resolves via the device cookie.
        if not token:
            return HTMLResponse(content=_TERMINAL_HTML.replace("__FRAMEWORK_SCRIPTS__", framework_script_tags())
                                .replace("__TERMINAL_JS__", stamped_asset_url("/hr_attendance/static/src/js/components.js")))

        # A token is present. Pair this device if it isn't already, then redirect to the clean url
        # (token stripped). We redirect even when already paired — that's what removes a token a
        # re-opened link would otherwise leave behind.
        raw = None
        with elevate():
            device = await _resolve_device(request)
            if not device:
                company_id = await _pairing_company_for_token(token)
                if company_id:
                    _device, raw = await get_model("AttendanceTerminalDevice").pair(
                        company_id, ip=client_ip(request)
                    )
        dest = f"/hr_attendance/terminal?db={db}" if db else "/hr_attendance/terminal"
        resp = RedirectResponse(url=dest, status_code=303)
        if raw:
            resp.set_cookie(
                _DEVICE_COOKIE,
                raw,
                httponly=True,
                samesite="lax",
                max_age=60 * 60 * 24 * 365,
                path="/hr_attendance",
                secure=request.url.scheme == "https",
            )
        return resp

    @route("/hr_attendance/terminal/config", methods=["POST"], auth="public")
    async def terminal_config(self, request: Request):
        """Hand the page its runtime config: identification mode, whether a photo is
        required, and the company name for the header. `ok:false` → the terminal is off or
        the token is wrong (the page shows an 'unavailable' screen either way)."""
        data = await request.json()
        with elevate():
            cfg = await _resolve_terminal(request)
            if not cfg:
                return JSONResponse({"ok": False})
            company = await get_model("Company").filter(id=cfg["company_id"]).first()
        return JSONResponse(
            {
                "ok": True,
                "mode": cfg["mode"],
                "require_photo": cfg["require_photo"],
                "company": company.name if company else "",
            }
        )

    @route("/hr_attendance/terminal/employees", methods=["POST"], auth="public")
    async def terminal_employees(self, request: Request):
        """The tap-your-name directory (Name Only mode). Returns active employees with just
        enough to render a tile — no PII beyond name + department."""
        data = await request.json()
        with elevate():
            cfg = await _resolve_terminal(request)
            if not cfg or cfg["mode"] != "Name Only":
                return JSONResponse({"ok": False, "employees": []})
            Employee = get_model("Employee")
            employees = await Employee.filter(
                active=True, company=cfg["company_id"]
            ).order_by("name ASC").all()
            rows = []
            for emp in employees:
                await emp.fetch_related("department")
                rows.append(
                    {
                        "id": emp.id,
                        "name": emp.name,
                        "initials": _initials(emp.name),
                        "department": emp.department.name if emp.department else "",
                    }
                )
        return JSONResponse({"ok": True, "employees": rows})

    @route("/hr_attendance/terminal/identify", methods=["POST"], auth="public")
    async def terminal_identify(self, request: Request):
        """Preview step: resolve the credential to an employee and report their current
        clock state, so the page can show 'Check In' vs 'Check Out' before the punch."""
        data = await request.json()
        with elevate():
            cfg = await _resolve_terminal(request)
            if not cfg:
                return JSONResponse({"ok": False, "reason": "unavailable"})
            # Identify is the step that answers "whose PIN is this?", so it is metered exactly
            # like the punch: per device, with a lockout after repeated misses.
            refusal = await _device_refusal(cfg["device"])
            if refusal:
                return JSONResponse({"ok": False, "reason": refusal})
            employee = await _resolve_employee(cfg["mode"], data, cfg["company_id"])
            if not employee:
                await _record_failed_credential(cfg["device"])
                return JSONResponse({"ok": False, "reason": "not_recognized"})

            Attendance = get_model("Attendance")
            open_att = await Attendance.open_attendance(employee.id)
            since = None
            if open_att and open_att.check_in:
                since = open_att.check_in.isoformat()
            await employee.fetch_related("department")
            return JSONResponse(
                {
                    "ok": True,
                    "employee": {
                        "id": employee.id,
                        "name": employee.name,
                        "initials": _initials(employee.name),
                        "department": employee.department.name if employee.department else "",
                    },
                    "checked_in": bool(open_att),
                    "since": since,
                }
            )

    @route("/hr_attendance/terminal/punch", methods=["POST"], auth="public")
    async def terminal_punch(self, request: Request):
        """Toggle the clock for the credentialed employee. Re-resolves the employee from the
        credential (never trusts a bare id from the client), enforces the photo requirement,
        then delegates to Attendance.punch which owns the in/out + overtime logic."""
        data = await request.json()
        ip = client_ip(request)
        with elevate():
            cfg = await _resolve_terminal(request)
            if not cfg:
                return JSONResponse({"ok": False, "reason": "unavailable"})
            device = cfg["device"]

            # Same meter and lockout as identify — a punch also resolves a credential, so it is
            # the other half of the same guessing surface. Fails closed (see _device_refusal).
            refusal = await _device_refusal(device)
            if refusal:
                return JSONResponse({"ok": False, "reason": refusal})

            employee = await _resolve_employee(cfg["mode"], data, cfg["company_id"])
            if not employee:
                await _record_failed_credential(device)
                return JSONResponse({"ok": False, "reason": "not_recognized"})

            photo_value = _photo_to_file_value(data.get("photo"), "punch")
            if cfg["require_photo"] and not photo_value:
                # 'Require photo' means enforced: without a usable capture we refuse rather
                # than record an unverifiable punch.
                return JSONResponse({"ok": False, "reason": "photo_required"})

            # Record the device's activity (last-seen + IP for the Paired Devices list).
            await device.touch(ip)

            Attendance = get_model("Attendance")
            attendance, action = await Attendance.punch(
                employee, photo=photo_value, source="Terminal"
            )
            # Stamp which tablet the punch came from (provenance shown on the attendance record).
            await attendance.update(terminal_device=device.id)

            when = attendance.check_out if action == "check_out" else attendance.check_in
            when_iso = when.isoformat()
            today_hours = None
            if action == "check_out":
                today_hours = await Attendance.today_worked_hours(employee.id)
            return JSONResponse(
                {
                    "ok": True,
                    "action": action,
                    "name": employee.name,
                    "time": when_iso,
                    "today_hours": today_hours,
                }
            )


# ---------------------------------------------------------------------------
# The page: one self-contained monochrome island (matches the app theme), full-screen,
# vanilla JS. Reads token+db from its own URL, fetches config, then runs the PIN pad /
# badge scan / name grid, a confirm screen with live camera, and a result screen that
# auto-returns to idle. No app bundle, no dependencies.
# ---------------------------------------------------------------------------
_TERMINAL_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Attendance Terminal</title>
<style>
  :root{
    --bg:#08080a; --surface:rgba(255,255,255,.045); --surface2:rgba(255,255,255,.09);
    --line:rgba(255,255,255,.08); --line2:rgba(255,255,255,.14);
    --text:#fafafa; --dim:#8a8f98; --accent:#fafafa;
    --in:#22c55e; --out:#f97316; --danger:#ef4444;
    --shadow:0 1px 2px rgba(0,0,0,.5), inset 0 1px 0 rgba(255,255,255,.05);
  }
  *{box-sizing:border-box;margin:0;padding:0;}
  html,body{height:100%;}
  body{
    background:radial-gradient(1200px 720px at 50% -12%, #17171b 0%, #0b0b0d 52%, #060608 100%);
    color:var(--text);
    font-family:Geist,Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
    -webkit-font-smoothing:antialiased; overflow:hidden; user-select:none;
    -webkit-tap-highlight-color:transparent;
  }
  #app{position:fixed;inset:0;display:flex;flex-direction:column;}
  .head{display:flex;align-items:center;justify-content:space-between;padding:24px 30px 18px;}
  .head .co{font-weight:600;font-size:clamp(16px,2.2vw,21px);letter-spacing:-.01em;}
  .head .clock{font-variant-numeric:tabular-nums;color:var(--dim);font-size:clamp(14px,1.9vw,18px);font-weight:500;}
  .rule{height:1px;background:linear-gradient(90deg,transparent,var(--line) 12%,var(--line) 88%,transparent);margin:0 30px;}
  .body{flex:1;min-height:0;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:20px;text-align:center;}
  .prompt{font-size:clamp(22px,3vw,32px);font-weight:700;letter-spacing:-.02em;margin-bottom:8px;}
  .sub{color:var(--dim);font-size:clamp(14px,1.9vw,17px);margin-bottom:30px;font-weight:450;}

  /* PIN pad */
  .pin{display:flex;flex-direction:column;align-items:center;gap:28px;}
  .dots{display:flex;gap:18px;height:20px;align-items:center;}
  .dot{width:13px;height:13px;border-radius:50%;border:1.5px solid rgba(255,255,255,.30);transition:transform .18s,background .18s,box-shadow .18s,border-color .18s;}
  .dot.on{background:var(--text);border-color:var(--text);transform:scale(1.15);box-shadow:0 0 0 5px rgba(255,255,255,.05);}
  .pad{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;}
  .key{width:clamp(66px,12vw,86px);height:clamp(66px,12vw,86px);border-radius:22px;
    background:linear-gradient(180deg,rgba(255,255,255,.05),rgba(255,255,255,.02));
    border:1px solid var(--line);box-shadow:var(--shadow);color:var(--text);
    font-size:clamp(23px,3vw,30px);font-weight:600;font-variant-numeric:tabular-nums;
    display:flex;align-items:center;justify-content:center;cursor:pointer;
    transition:transform .09s ease,background .14s,box-shadow .14s;}
  .key:hover{background:linear-gradient(180deg,rgba(255,255,255,.08),rgba(255,255,255,.035));}
  .key:active{transform:scale(.93);background:rgba(255,255,255,.12);}
  .key.wide{font-size:clamp(13px,1.6vw,16px);font-weight:600;color:var(--dim);letter-spacing:.02em;}
  .key.go{background:var(--accent);color:#0a0a0a;border-color:transparent;box-shadow:0 8px 22px rgba(255,255,255,.14);}
  .key.go:hover{background:#fff;}
  .key.go:active{background:#f0f0f0;}

  /* Badge */
  .badge-box{display:flex;flex-direction:column;align-items:center;gap:30px;}
  .badge-ico{width:138px;height:138px;border-radius:32px;
    background:linear-gradient(180deg,rgba(255,255,255,.06),rgba(255,255,255,.02));
    border:1px solid var(--line);box-shadow:var(--shadow);display:flex;align-items:center;justify-content:center;}
  .badge-ico svg{width:64px;height:64px;stroke:var(--text);}
  .badge-ico.wait svg{animation:pulse 1.6s ease-in-out infinite;}
  @keyframes pulse{0%,100%{opacity:.45;transform:scale(.97)}50%{opacity:1;transform:scale(1)}}
  .badge-in{position:absolute;opacity:0;pointer-events:none;}

  /* Name grid */
  .search{width:min(560px,92vw);margin:0 auto 22px;padding:16px 20px;border-radius:16px;
    background:var(--surface);border:1px solid var(--line);color:var(--text);font-size:17px;outline:none;
    transition:border-color .15s,background .15s;}
  .search:focus{border-color:var(--line2);background:rgba(255,255,255,.06);}
  .search::placeholder{color:var(--dim);}
  .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(154px,1fr));gap:14px;width:min(940px,94vw);
    max-height:62vh;overflow-y:auto;padding:6px;}
  .tile{background:var(--surface);border:1px solid var(--line);border-radius:18px;padding:22px 14px;cursor:pointer;
    display:flex;flex-direction:column;align-items:center;gap:12px;transition:transform .1s,background .12s,border-color .12s;}
  .tile:hover{background:rgba(255,255,255,.07);border-color:var(--line2);}
  .tile:active{transform:scale(.97);}
  .av{width:62px;height:62px;border-radius:50%;display:flex;align-items:center;justify-content:center;
    font-weight:700;font-size:22px;letter-spacing:.01em;
    background:linear-gradient(180deg,rgba(255,255,255,.12),rgba(255,255,255,.05));border:1px solid var(--line2);}
  .tile .nm{font-size:15px;font-weight:600;line-height:1.25;}
  .tile .dp{font-size:12px;color:var(--dim);}
  /* Placeholders while the terminal's config or the roster loads (the framework's skeletons). */
  .boot{display:flex;flex-direction:column;align-items:center;gap:14px;}
  .boot .ff-skeleton-lines{width:min(220px,50vw);}
  .tile.wait{cursor:default;pointer-events:none;}
  .tile.wait .ff-skeleton-circle{width:62px;}
  .tile.wait .ff-skeleton-lines{width:70%;}

  /* Confirm */
  .confirm{display:flex;flex-direction:column;align-items:center;gap:24px;}
  .who{display:flex;flex-direction:column;align-items:center;gap:12px;}
  .who .av{width:104px;height:104px;font-size:38px;box-shadow:0 10px 30px rgba(0,0,0,.4);}
  .who .nm{font-size:clamp(26px,3.4vw,36px);font-weight:800;letter-spacing:-.02em;}
  .who .st{font-size:clamp(14px,2vw,18px);color:var(--dim);}
  .cam{width:min(300px,78vw);aspect-ratio:4/3;border-radius:20px;overflow:hidden;background:var(--surface);
    border:1px solid var(--line);position:relative;box-shadow:0 12px 34px rgba(0,0,0,.45);}
  .cam video{width:100%;height:100%;object-fit:cover;transform:scaleX(-1);}
  .cam .camerr{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;padding:16px;
    color:var(--dim);font-size:14px;text-align:center;}
  .actions{display:flex;gap:14px;flex-wrap:wrap;justify-content:center;}
  .btn{padding:19px 44px;border-radius:18px;border:1px solid var(--line);background:var(--surface);color:var(--text);
    font-size:clamp(18px,2.4vw,22px);font-weight:700;cursor:pointer;min-width:210px;
    transition:transform .08s,filter .12s,background .12s;}
  .btn:hover{background:rgba(255,255,255,.08);}
  .btn:active{transform:scale(.97);}
  .btn.in{background:var(--in);border-color:transparent;color:#052e16;box-shadow:0 8px 24px rgba(34,197,94,.28);}
  .btn.in:hover{filter:brightness(1.06);background:var(--in);}
  .btn.out{background:var(--out);border-color:transparent;color:#3d1200;box-shadow:0 8px 24px rgba(249,115,22,.28);}
  .btn.out:hover{filter:brightness(1.06);background:var(--out);}
  .btn.ghost{min-width:0;padding:19px 28px;color:var(--dim);}
  .btn[disabled]{opacity:.5;pointer-events:none;}

  /* Result */
  .result{display:flex;flex-direction:column;align-items:center;gap:20px;animation:rise .35s ease;}
  @keyframes rise{from{opacity:0;transform:translateY(12px)}to{opacity:1;transform:translateY(0)}}
  .result .ring{width:140px;height:140px;border-radius:50%;display:flex;align-items:center;justify-content:center;
    background:radial-gradient(circle at 50% 40%,rgba(34,197,94,.16),transparent 70%);
    border:2px solid var(--in);box-shadow:0 0 0 8px rgba(34,197,94,.06);}
  .result.out .ring{border-color:var(--out);background:radial-gradient(circle at 50% 40%,rgba(249,115,22,.16),transparent 70%);
    box-shadow:0 0 0 8px rgba(249,115,22,.06);}
  .result .ring svg{width:68px;height:68px;stroke:var(--in);}
  .result.out .ring svg{stroke:var(--out);}
  .result .big{font-size:clamp(30px,4.6vw,48px);font-weight:800;letter-spacing:-.02em;}
  .result .meta{font-size:clamp(15px,2.2vw,19px);color:var(--dim);}

  /* The one surface that does NOT use the shared framework toast, deliberately: this is a
     wall-mounted terminal read from a few feet away, so a 360px card with 14px body text is
     unreadable here. Same idea, kiosk scale — a bottom-centred pill in the terminal's own
     type sizes. Every message it raises is a failure, hence the single red treatment. Do not
     copy this into an ordinary page; there, use window.fullfinity.toast. */
  .toast{position:fixed;left:50%;bottom:40px;transform:translateX(-50%) translateY(16px);
    background:var(--danger);color:#fff;padding:14px 26px;border-radius:14px;font-weight:600;font-size:16px;
    box-shadow:0 10px 30px rgba(0,0,0,.4);opacity:0;visibility:hidden;z-index:9;max-width:90vw;text-align:center;
    transition:opacity .25s ease,transform .25s ease,visibility .25s;}
  .toast.show{opacity:1;visibility:visible;transform:translateX(-50%) translateY(0);}
  .center-msg{display:flex;flex-direction:column;align-items:center;gap:14px;color:var(--dim);}
  .center-msg .big{font-size:clamp(24px,3.4vw,32px);font-weight:800;color:var(--text);}
  .shake{animation:shake .4s;}
  @keyframes shake{10%,90%{transform:translateX(-2px)}20%,80%{transform:translateX(4px)}
    30%,50%,70%{transform:translateX(-8px)}40%,60%{transform:translateX(8px)}}
  ::-webkit-scrollbar{width:8px;}::-webkit-scrollbar-thumb{background:rgba(255,255,255,.14);border-radius:8px;}
</style>
</head>
<body>
<!-- The terminal is a window.fullfinity (Preact) island. Auth is the device cookie set at
     pairing; the db is read from this page's URL for the X-DB-NAME header. framework.js loads
     the vendor bundle + exposes window.fullfinity and auto-hydrates [data-component]. -->
<div data-component="AttendanceTerminal"></div>
__FRAMEWORK_SCRIPTS__
<script type="module" src="__TERMINAL_JS__"></script>
</body>
</html>
"""
