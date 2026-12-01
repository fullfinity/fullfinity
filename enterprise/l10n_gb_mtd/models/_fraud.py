# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""HMRC fraud prevention headers, connection method WEB_APP_VIA_SERVER.

Sending them on every MTD VAT call is a legal requirement (UKSI 2019/360). The specification is HMRC's "Fraud prevention" guide v3.3 and the
web-app-via-server page: sixteen headers, values in US-ASCII with keys and values
percent-encoded, lists joined with `,` and key-value pairs with `&`.

A value that cannot be collected is left out, never sent as a placeholder ("You must not include
a placeholder value, for example null or undefined") — HMRC is told of the restriction instead.
Pure: the caller gathers the inputs (the browser's own report, the request, the install).
"""

from urllib.parse import quote

CONNECTION_METHOD = "WEB_APP_VIA_SERVER"


def _enc(value):
    return quote(str(value), safe="")


def _pairs(mapping):
    return "&".join(f"{_enc(k)}={_enc(v)}" for k, v in mapping.items() if v not in (None, ""))


def timezone_header(offset_minutes):
    """`UTC±hh:mm` from the browser's offset EAST of UTC, in minutes."""
    sign = "+" if offset_minutes >= 0 else "-"
    hours, minutes = divmod(abs(int(offset_minutes)), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def build(*, browser, client_ip, client_ip_at, client_port, user_ids, multi_factor, vendor_ip,
          forwarded, product_name, versions, licence_ids):
    """The headers as a dict.

    - `browser`: what the page reported — `device_id`, `user_agent`, `screens` (each `width`,
      `height`, `scaling_factor`, `colour_depth`), `window` (`width`, `height`),
      `timezone_offset` (minutes east of UTC);
    - `client_ip` / `client_port`: the user's public address as our edge saw it, and
      `client_ip_at` when (UTC, `yyyy-MM-ddThh:mm:ss.sssZ`);
    - `user_ids`: {account name: the user's id in it};
    - `multi_factor`: [{type, timestamp, unique_reference}] for each factor the session passed;
    - `vendor_ip`: our public address the browser connected to; `forwarded`: [(by, for)] per
      TLS-terminating hop, first `by` our public address and first `for` the user's;
    - `product_name`, `versions` {software: version}, `licence_ids` {software: hashed licence}.
    """
    browser = browser or {}
    headers = {"Gov-Client-Connection-Method": CONNECTION_METHOD}

    def put(name, value):
        if value not in (None, ""):
            headers[name] = value

    put("Gov-Client-Browser-JS-User-Agent", browser.get("user_agent"))
    put("Gov-Client-Device-ID", browser.get("device_id"))
    put("Gov-Client-Multi-Factor", ",".join(
        _pairs({"type": f["type"], "timestamp": f["timestamp"], "unique-reference": f["unique_reference"]})
        for f in multi_factor or []
    ))
    put("Gov-Client-Public-IP", client_ip)
    put("Gov-Client-Public-IP-Timestamp", client_ip_at if client_ip else None)
    put("Gov-Client-Public-Port", str(client_port) if client_port else None)
    put("Gov-Client-Screens", ",".join(
        _pairs({"width": s.get("width"), "height": s.get("height"), "scaling-factor": s.get("scaling_factor"),
                "colour-depth": s.get("colour_depth")})
        for s in browser.get("screens") or []
    ))
    if browser.get("timezone_offset") is not None:
        put("Gov-Client-Timezone", timezone_header(browser["timezone_offset"]))
    put("Gov-Client-User-IDs", _pairs(user_ids or {}))
    window = browser.get("window") or {}
    if window.get("width") and window.get("height"):
        put("Gov-Client-Window-Size", _pairs({"width": window["width"], "height": window["height"]}))
    put("Gov-Vendor-Forwarded", ",".join(_pairs({"by": by, "for": for_}) for by, for_ in forwarded or []))
    put("Gov-Vendor-License-IDs", _pairs(licence_ids or {}))
    put("Gov-Vendor-Product-Name", _enc(product_name) if product_name else None)
    put("Gov-Vendor-Public-IP", vendor_ip)
    put("Gov-Vendor-Version", _pairs(versions or {}))
    return headers
