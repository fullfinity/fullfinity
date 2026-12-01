# SPDX-License-Identifier: Apache-2.0
"""What one visit to a website is: where it came from, on what kind of device, and whether it counts.

The one answer to each of these questions. The page counter (`routes/traffic.py`) uses them as
views arrive, and any module that records something a visitor did — a demo request, a sign-up —
reads a visit's source through `describe` too, so the Traffic screen and that module can never
disagree about the same visit.

Nothing here identifies a person. The browser keeps a visit's landing page, referrer and campaign
tags in the TAB only (sessionStorage — never a cookie, gone when the tab closes) and sends them
with the first page view of that tab; these functions turn that untrusted text into labels.
"""
import re
from urllib.parse import urlsplit

DIRECT = "Direct"
_MAX = 120

# The kinds of place a visit comes from, in the order the Traffic screen lists them.
CHANNELS = ["Direct", "Search", "AI Assistants", "Social", "Email", "Paid", "Campaign", "Referral"]
DEVICES = ["Desktop", "Mobile", "Tablet", "Unknown"]

# Crawlers, link previewers and uptime probes. The counter is called from page script, which most
# of them never run; this catches the ones that do (headless browsers announce themselves).
_BOT = re.compile(
    r"bot|crawl|spider|slurp|preview|monitor|headless|lighthouse|pingdom|uptime|watchdog|"
    r"curl|wget|python|httpx|go-http|java/|okhttp|axios|node-fetch|scrapy|phantomjs|facebookexternalhit|"
    r"embedly|quora link|outbrain|vkshare|w3c_validator|whatsapp|telegram|discord|skype",
    re.I)

# Paths that are not pages of the website: the back office, the API, sign-in, the portal, files.
NOT_A_PAGE = re.compile(r"^/(app|web|api|auth|portal|login|logout|filestore|website/traffic)(/|$)")

# Referring hosts by channel. Matched on the host or any parent domain of it, so
# `www.google.co.uk` and `news.google.com` are both search, `m.facebook.com` social.
_SEARCH = ("google.", "bing.com", "duckduckgo.com", "yahoo.", "yandex.", "baidu.com", "ecosia.org",
           "search.brave.com", "startpage.com", "qwant.com", "naver.com", "seznam.cz", "sogou.com")
_AI = ("chatgpt.com", "chat.openai.com", "perplexity.ai", "claude.ai", "gemini.google.com",
       "copilot.microsoft.com", "you.com", "phind.com", "chat.mistral.ai", "deepseek.com",
       "grok.com", "meta.ai")
_SOCIAL = ("facebook.com", "fb.com", "instagram.com", "t.co", "twitter.com", "x.com", "linkedin.com",
           "lnkd.in", "reddit.com", "youtube.com", "youtu.be", "tiktok.com", "pinterest.",
           "threads.net", "bsky.app", "mastodon.", "news.ycombinator.com", "tumblr.com", "vk.com",
           "weibo.com", "quora.com", "snapchat.com", "discord.com", "telegram.org", "t.me",
           "whatsapp.com", "medium.com", "producthunt.com")
_EMAIL_HOSTS = ("mail.google.com", "outlook.live.com", "outlook.office.com", "mail.yahoo.com",
                "mail.proton.me")
# utm_medium values, lower-cased, that name a channel.
_EMAIL_MEDIUMS = {"email", "e-mail", "newsletter", "mail"}
_PAID_MEDIUMS = {"cpc", "ppc", "paid", "paidsearch", "paid_search", "paid-search", "paidsocial",
                 "paid_social", "paid-social", "display", "banner", "cpm", "ads", "ad"}
_SOCIAL_MEDIUMS = {"social", "social-network", "social_network", "social-media", "social_media", "sm"}


def _clip(value):
    return (str(value or "").strip())[:_MAX]


def host_of(url):
    """The bare host of a URL or `//host`, without `www.`; "" for anything that is not one."""
    try:
        host = (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _matches(host, patterns):
    for pattern in patterns:
        if pattern.endswith("."):
            # "google." — any of Google's country domains, on the host or a subdomain of it.
            if host.startswith(pattern) or f".{pattern}" in f".{host}":
                return True
        elif host == pattern or host.endswith(f".{pattern}"):
            return True
    return False


def channel_of(source, medium, referrer_host, tagged):
    """The kind of place a visit came from.

    A campaign tag says what the sender meant, so its medium decides first (email, paid, social);
    a tagged visit with an unrecognised medium is a Campaign. Untagged, the referring site decides.
    """
    medium = (medium or "").lower()
    if tagged:
        if medium in _EMAIL_MEDIUMS:
            return "Email"
        if medium in _PAID_MEDIUMS:
            return "Paid"
        if medium in _SOCIAL_MEDIUMS or _matches(source, _SOCIAL):
            return "Social"
        if medium == "organic" or _matches(source, _SEARCH):
            return "Search"
        return "Campaign"
    if not referrer_host:
        return "Direct"
    # Gemini lives under google.com, so assistants are matched before search.
    if _matches(referrer_host, _AI):
        return "AI Assistants"
    if _matches(referrer_host, _SEARCH):
        return "Search"
    if _matches(referrer_host, _SOCIAL):
        return "Social"
    if _matches(referrer_host, _EMAIL_HOSTS):
        return "Email"
    return "Referral"


def describe(raw, own_host=""):
    """The attribution of one visit, from what the browser kept: landing page, referrer and tags.

    `raw` is untrusted client input (keys `landing`, `ref`, `src`, `med`, `cmp`); every value is
    clipped and nothing is used as anything but text. Rule, in order: an explicit campaign tag
    (utm_source) names the source; otherwise the referring site's host; otherwise Direct. A
    referrer on the site itself is not a source — it is the visitor moving around.
    """
    raw = raw if isinstance(raw, dict) else {}
    utm_source = _clip(raw.get("src")).lower()
    referrer_host = host_of(_clip(raw.get("ref")) if "//" in str(raw.get("ref") or "") else "")
    own = host_of(f"//{own_host}") if own_host else ""
    if referrer_host and referrer_host == own:
        referrer_host = ""
    source = utm_source or referrer_host or DIRECT
    medium = _clip(raw.get("med")).lower()
    landing = urlsplit(_clip(raw.get("landing"))).path or ""
    return {
        "source": source,
        "medium": medium,
        "campaign": _clip(raw.get("cmp")),
        "channel": channel_of(source, medium, referrer_host, bool(utm_source)),
        "landing_path": landing,
        "referrer": referrer_host,
    }


def device_of(user_agent):
    """Desktop, Mobile or Tablet, from the browser's own description of itself."""
    agent = user_agent or ""
    if not agent:
        return "Unknown"
    if re.search(r"iPad|Tablet|PlayBook|Silk|Kindle|SM-T\d|Nexus (7|9|10)", agent, re.I) or (
            re.search(r"Android", agent, re.I) and not re.search(r"Mobile", agent, re.I)):
        return "Tablet"
    if re.search(r"Mobi|iPhone|iPod|Android|Windows Phone|BlackBerry|Opera Mini", agent, re.I):
        return "Mobile"
    return "Desktop"


def is_bot(user_agent):
    """True for a crawler, previewer or script — and for a request that names no browser at all."""
    agent = user_agent or ""
    return not agent or bool(_BOT.search(agent))


def page_path(raw):
    """The page a view was of, normalised — or None when it is not a page of the website."""
    raw = str(raw or "")[:255]
    # Only a path on this site: "//host/x" is another site, which urlsplit would read as "/x".
    if not raw.startswith("/") or raw.startswith("//"):
        return None
    path = urlsplit(raw).path
    if NOT_A_PAGE.match(path):
        return None
    return path.rstrip("/") or "/"


