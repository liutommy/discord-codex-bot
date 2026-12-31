"""Member-visible embed fixing: swap a post link's host for a proxy that hands Discord's
crawler the OpenGraph tags the original site withholds -- video above all.

How a Discord preview works: Discord fetches the link with its own crawler and reads only
the ``og:`` / ``twitter:`` meta tags; a video plays inline only when ``og:video`` points at an
mp4. X, TikTok, Pixiv and Tumblr give that crawler little or nothing. A fixer proxy answers
the crawler with real tags built from the site's API and sends a human straight back to
the original site (302 or meta refresh), so nobody stays on the proxy.

Every rewrite is guarded live: the proxy page is fetched with the crawler's User-Agent and
the link is swapped only when that page actually carries a card -- a video or image tag,
or, where the rule allows it, the post's own text instead of the proxy's placeholder. A
proxy that is down, blocked or serving an error page never replaces a working link; the
per-guild switch (``/<prefix>-embedfix``) turns the whole thing off without a rebuild.

PROXIES was verified live on 2026-09-16 (crawler UA vs. human UA, one real post each);
facebed.com (Facebook) on 2026-11-05: a reel answered og:video, a shared post og:image, and a
human was sent back to facebook.com with 302.
Sites without a working, redirecting proxy that beats the native preview are deliberately
absent: Instagram (ddinstagram / kkinstagram dead; instagramez sends humans to an ad
domain), Reddit (proxies add nothing over the native card), Bluesky (native already carries
video). Threads is vxthreads.com -- the .net domain from older lists refuses connections.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import aiohttp

LOGGER = logging.getLogger(__name__)

CRAWLER_UA = "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"
CRAWLER_HEADERS = {"User-Agent": CRAWLER_UA}
FETCH_TIMEOUT = 6
# Proxy pages are a few KB; Pixiv's illust JSON runs to several hundred KB. The body is read
# to EOF in chunks: `StreamReader.read(n)` returns *up to* n bytes and can stop early, which
# truncated the JSON mid-string and blocked every Pixiv swap as "rating unknown" (2026-09-16).
MAX_BYTES = 2_000_000
# Pixiv's public illust endpoint answers logged-out with `xRestrict` (0 all ages, 1 R-18,
# 2 R-18G) -- verified 2026-09-16 on eight works. Discord blurs a spoilered link's embed, so
# an age-restricted work is delivered as ||link||; when the rating cannot be read the link is
# left alone (no preview beats an unblurred one).
PIXIV_AJAX = "https://www.pixiv.net/ajax/illust/{id}"
PIXIV_HEADERS = {"Referer": "https://www.pixiv.net/"}
_PIXIV_ID = re.compile(r"^/(?:en/)?artworks/(\d+)")
# X marks a post's media as sensitive; the vxtwitter API exposes that as `possibly_sensitive`
# (the fxtwitter API has no such field -- checked 2026-09-16). Its Cloudflare front answers a
# generic User-Agent with 403 and the crawler's with 200, hence CRAWLER_HEADERS on that call.
X_API = "https://api.vxtwitter.com{path}"
_X_STATUS = re.compile(r"^/[A-Za-z0-9_]{1,20}/status/\d+")
# Hosts whose status paths the vxtwitter API answers: X itself, and the vxtwitter service under
# both of its names (fixvx.com 302-redirects to vxtwitter.com; checked 2026-11-14).
X_API_HOSTS = frozenset({"x.com", "twitter.com", "vxtwitter.com", "fixvx.com"})
# vxtwitter shows Discord at most PAGE_SIZE media per card of a post that mixes in a video or
# gif; /p<N> after the status path selects page N, and the page count covers every media item
# (photos too). A post of photos alone is one card holding all of them, whatever /pN says (since
# upstream's 96c8eff of 2026-12-08; checked on two 20-photo posts 2026-12-31). fixupx ignores
# /pN, so only vxtwitter links are paged.
PAGE_SIZE = 10
PAGED_PROXY = "vxtwitter.com"
# The member-posted links whose missing pages the Bot can add (`fill`).
FILL_HOSTS = frozenset({"vxtwitter.com", "fixvx.com"})
# Only a plain post link is paged: /photo/N already picks a single item, and the page links
# are built from this path alone, so a query such as ?s=20 never reaches them.
_PLAIN_STATUS = re.compile(r"^/([A-Za-z0-9_]{1,20})/status/(\d+)/?$")


@dataclass(frozen=True)
class Rule:
    hosts: frozenset[str]  # without www. / mobile.
    path: re.Pattern[str]
    proxies: tuple[str, ...]  # tried in order; the first whose page carries a card wins
    # A text-only post has no picture to check, and on a site whose native link previews
    # badly that is exactly the post worth swapping. `text_ok` accepts the post's own text
    # in og:description as the card. It needs `placeholders` to stay honest: an unknown or
    # dead post still answers 200 with a card, so the status code cannot tell the two
    # apart -- only the generic description can (vxthreads writes "View this post on
    # Threads." for a share code it cannot resolve; verified 2026-09-19 against a bogus code).
    text_ok: bool = False
    placeholders: frozenset[str] = frozenset()


PROXIES: tuple[Rule, ...] = (
    Rule(
        frozenset({"x.com", "twitter.com"}),
        re.compile(r"^/[A-Za-z0-9_]{1,20}/status/\d+"),
        # vxtwitter leads since 2026-09-19: measured against six real posts, fixupx answered
        # the crawler with no media tag at all on five of them while vxtwitter carried one
        # every time. fixupx stays as the fallback -- it was the better of the two in
        # 2026-09-16's measurement, so this is a swap of order, not a removal.
        ("vxtwitter.com", "fixupx.com"),
    ),
    Rule(
        frozenset({"tiktok.com"}),
        re.compile(r"^/@[^/]+/video/\d+|^/t/[A-Za-z0-9]+"),
        ("tnktok.com", "tiktxk.com"),
    ),
    Rule(
        frozenset({"threads.com", "threads.net"}),
        # Post links and the app's /share/<code> links (which vxthreads resolves to the post).
        re.compile(r"^/@[^/]+/post/[A-Za-z0-9_-]+|^/share/[A-Za-z0-9_-]+"),
        ("vxthreads.com",),
        text_ok=True,
        placeholders=frozenset({"View this post on Threads."}),
    ),
    Rule(frozenset({"pixiv.net"}), re.compile(r"^/(?:en/)?artworks/\d+"), ("phixiv.net",)),
    Rule(frozenset({"tumblr.com"}), re.compile(r"^/[A-Za-z0-9_-]+/\d{6,}"), ("tpmblr.com",)),
    Rule(
        frozenset({"facebook.com"}),
        # facebed's supported schemes: page and group posts, permalink.php / story.php,
        # share links (/share/<hash>, /share/p|r|v/<hash>) and reels.
        re.compile(
            r"^/(?:[A-Za-z0-9.]+/posts/[A-Za-z0-9]+|groups/[A-Za-z0-9.]+/posts/[A-Za-z0-9]+"
            r"|(?:permalink|story)\.php$|share/(?:[prv]/)?[A-Za-z0-9]+|reel/\d+)"
        ),
        ("facebed.com",),
        # A text post carries its own text in og:description. A post facebed cannot read
        # (private, removed or unknown) answers 200 with Facebook's login wall, whose fixed
        # description is the placeholder (verified 2026-11-05 on three bogus links).
        text_ok=True,
        placeholders=frozenset({"See posts, photos and more on Facebook."}),
    ),
)
PROXY_HOSTS = frozenset(host for rule in PROXIES for host in rule.proxies)
MEDIA_TAGS = {
    "og:video",
    "og:video:url",
    "og:video:secure_url",
    "og:image",
    "og:image:url",
    "og:image:secure_url",
    "twitter:player",
    "twitter:player:stream",
    "twitter:image",
}
_META = re.compile(r"<meta\b([^>]*)>", re.IGNORECASE)
_ATTR = re.compile(r'([\w:-]+)\s*=\s*"([^"]*)"')


def _host(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    for prefix in ("www.", "mobile.", "m.", "web."):
        host = host.removeprefix(prefix)
    return host, parts.path


def _rule(url: str) -> Rule | None:
    """The rule covering `url`, or None when it is not a post on a supported site or is
    already a proxy link."""
    host, path = _host(url)
    if not host or host in PROXY_HOSTS:
        return None
    for rule in PROXIES:
        if host in rule.hosts and rule.path.match(path):
            return rule
    return None


def candidates(url: str) -> list[str]:
    """The proxy forms of `url`, in preference order; empty when the link is not a post on
    a supported site or is already a proxy link."""
    rule = _rule(url)
    if rule is None:
        return []
    parts = urlsplit(url)
    return [urlunsplit(parts._replace(netloc=proxy)) for proxy in rule.proxies]


def _meta(html: str) -> dict[str, str]:
    """Every og:/twitter: tag as name -> content. Attribute order is not fixed (vxtwitter
    writes content= before property=), so each tag is parsed rather than matched whole."""
    tags: dict[str, str] = {}
    for tag in _META.findall(html):
        attrs = {k.lower(): v for k, v in _ATTR.findall(tag)}
        name = (attrs.get("property") or attrs.get("name") or "").lower()
        if name:
            tags.setdefault(name, attrs.get("content", ""))
    return tags


def has_media(html: str) -> bool:
    """True when the page carries an OpenGraph / Twitter-card video or image."""
    tags = _meta(html)
    return any(len(tags.get(name, "")) >= 5 for name in MEDIA_TAGS)


def has_card(html: str, rule: Rule) -> bool:
    """True when the proxy page is a preview worth swapping in: media, or -- where the rule
    allows a text post -- the post's own text rather than the proxy's generic placeholder."""
    if has_media(html):
        return True
    if not rule.text_ok:
        return False
    description = _meta(html).get("og:description", "").strip()
    return bool(description) and description not in rule.placeholders


Fetch = Callable[[str, dict[str, str]], Awaitable[str | None]]


@dataclass(frozen=True)
class Fix:
    url: str
    spoiler: bool  # deliver as ||url|| so Discord blurs the preview
    # The further page links (/p2 ...) of a post whose media do not fit one card; they are
    # delivered after `url`, which is then page 1.
    more: tuple[str, ...] = ()


async def rating(url: str, fetch: Fetch) -> bool | None:
    """Whether the work behind `url` is age-restricted: False for sites without a rating,
    None when the site has one but it could not be read."""
    restricted, _ = await _rating(url, fetch)
    return restricted


async def _rating(url: str, fetch: Fetch) -> tuple[bool | None, int | None]:
    """The rating, plus how many media items the post spreads over pages when the same answer
    says so (X only: the vxtwitter API's `media_extended`); paging needs no request of its own.
    0 for a post of photos alone, which vxtwitter does not page."""
    host, path = _host(url)
    media = None
    if host == "pixiv.net" and (match := _PIXIV_ID.match(path)):
        text = await fetch(PIXIV_AJAX.format(id=match.group(1)), PIXIV_HEADERS)
        value = _json_path(text, "body", "xRestrict")
        restricted = None if value is None else int(value) >= 1
    elif host in X_API_HOSTS and (match := _X_STATUS.match(path)):
        text = await fetch(X_API.format(path=match.group(0)), CRAWLER_HEADERS)
        value = _json_path(text, "possibly_sensitive")
        restricted = None if value is None else bool(value)
        items = _json_path(text, "media_extended")
        if isinstance(items, list):
            photos = all(_json_type(item) == "image" for item in items)
            media = 0 if photos else len(items)
    else:
        return False, None
    if restricted is None:
        LOGGER.info("embedfix: rating for %s unreadable; link left alone", url)
    return restricted, media


def page_links(url: str, media: int | None) -> tuple[str, ...]:
    """Every page link (/p1 ... /pN, on vxtwitter) of the post behind `url` when its media (the
    count from `_rating`) do not fit one card; empty when they do, when the count is unknown,
    or when `url` is not a plain post link."""
    match = _PLAIN_STATUS.match(urlsplit(url).path)
    if match is None or media is None or media <= PAGE_SIZE:
        return ()
    base = f"https://{PAGED_PROXY}/{match[1]}/status/{match[2]}"
    return tuple(f"{base}/p{n}" for n in range(1, math.ceil(media / PAGE_SIZE) + 1))


def fillable(url: str) -> bool:
    """True for a member-posted vxtwitter / fixvx post link without a page suffix: the link
    shows page 1 only, so `fill` may add the rest."""
    host, path = _host(url)
    return host in FILL_HOSTS and _PLAIN_STATUS.match(path) is not None


async def fill(url: str, fetch: Fetch) -> Fix | None:
    """The page links a member's own vxtwitter / fixvx link lacks (`url` itself stays as the
    first page); None when there is nothing to add: not such a link, one page of media, or a
    count or rating that could not be read."""
    if not fillable(url):
        return None
    restricted, media = await _rating(url, fetch)
    pages = page_links(url, media)
    if restricted is None or not pages:
        return None
    return Fix(url, restricted, pages[1:])


def _json_type(item: object) -> object:
    return item.get("type") if isinstance(item, dict) else None


def _json_path(text: str | None, *keys: str):
    try:
        node = json.loads(text or "")
        for key in keys:
            node = node[key]
        return node
    except (ValueError, TypeError, KeyError):
        return None


async def pick(url: str, fetch: Fetch, paging: bool = True) -> Fix | None:
    """The first candidate proxy whose page (as the crawler sees it) carries a card, with
    the spoiler flag from the site's rating; None when the caller should keep the link.
    With `paging`, a vxtwitter swap of a post with more media than one card shows (photos
    alone always fit) becomes page 1 plus the further page links."""
    rule = _rule(url)
    if rule is None:
        return None
    for candidate in candidates(url):
        html = await fetch(candidate, CRAWLER_HEADERS)
        if not html or not has_card(html, rule):
            LOGGER.info("embedfix: %s has no card for the crawler; not used", candidate)
            continue
        restricted, media = await _rating(url, fetch)
        if restricted is None:
            return None
        paged = paging and urlsplit(candidate).hostname == PAGED_PROXY
        pages = page_links(url, media) if paged else ()
        if pages:
            return Fix(pages[0], restricted, pages[1:])
        return Fix(candidate, restricted)
    return None


async def fetch_text(
    session: aiohttp.ClientSession, url: str, headers: dict[str, str]
) -> str | None:
    """The page body (crawler headers: as Discord's crawler would receive it). Any failure
    is None: a proxy that cannot be read is a proxy that must not replace a working link."""
    try:
        async with session.get(
            url,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=FETCH_TIMEOUT),
            allow_redirects=True,
        ) as response:
            if response.status != 200:
                return None
            body = bytearray()
            async for chunk in response.content.iter_chunked(65_536):
                body += chunk
                if len(body) > MAX_BYTES:
                    return None  # not a proxy page or a rating answer; do not guess
            return body.decode(response.charset or "utf-8", errors="replace")
    except (aiohttp.ClientError, TimeoutError, UnicodeError, OSError) as exc:
        LOGGER.info("embedfix: %s unreachable (%s)", url, type(exc).__name__)
        return None
