"""
Custom Douyin extractor — the "Gemini path".

yt-dlp fails on Douyin because it calls Douyin's *signed* internal JSON API
(the msToken / a_bogus wall). But the Douyin share PAGE embeds all the video
data — title, author, stats and the CDN play URL — in a JSON blob in the HTML
(`_ROUTER_DATA` / `RENDER_DATA`). We fetch that page (with the user's cookies +
a mobile User-Agent) and parse the blob directly. No signature required.

This is inherently fragile: Douyin changes its page structure periodically, so
the parsing here deep-searches for the video object rather than relying on a
fixed path. Returns a normalized dict or raises RuntimeError with a clear note.
"""

from __future__ import annotations

import re
import json
import http.cookiejar
import urllib.parse
from typing import Any, Optional

import requests

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 "
    "Mobile/15E148 Safari/604.1"
)
DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


# --------------------------------------------------------------------------- #
# Cookies
# --------------------------------------------------------------------------- #
def _session(cookiefile: Optional[str]) -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": MOBILE_UA,
            "Referer": "https://www.douyin.com/",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
    )
    if cookiefile:
        try:
            cj = http.cookiejar.MozillaCookieJar()
            cj.load(cookiefile, ignore_discard=True, ignore_expires=True)
            s.cookies = cj  # type: ignore[assignment]
        except Exception:
            pass
    return s


# --------------------------------------------------------------------------- #
# Resolve a short / share link to the numeric aweme id
# --------------------------------------------------------------------------- #
_ID_PATTERNS = [
    re.compile(r"/(?:video|note|share/video|share/note)/(\d+)"),
    re.compile(r"modal_id=(\d+)"),
    re.compile(r"aweme_id=(\d+)"),
    re.compile(r"/(\d{15,25})"),
]


def resolve_aweme_id(url: str, session: requests.Session) -> Optional[str]:
    # v.douyin.com short links redirect to the full URL.
    try:
        r = session.get(url, allow_redirects=True, timeout=20)
        final = r.url
    except Exception:
        final = url
    for pat in _ID_PATTERNS:
        m = pat.search(final)
        if m:
            return m.group(1)
    # Sometimes the id is only in the original url
    for pat in _ID_PATTERNS:
        m = pat.search(url)
        if m:
            return m.group(1)
    return None


# --------------------------------------------------------------------------- #
# Pull the embedded JSON blob out of the share-page HTML
# --------------------------------------------------------------------------- #
def _extract_blob(html: str) -> Optional[dict]:
    # Newer Douyin: window._ROUTER_DATA = {...};
    m = re.search(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", html, re.S)
    if not m:
        m = re.search(r"_ROUTER_DATA\s*=\s*(\{.*\})", html, re.S)
    if m:
        blob = _loads_greedy(m.group(1))
        if blob:
            return blob
    # Older Douyin: <script id="RENDER_DATA" ...>urlencoded-json</script>
    m = re.search(
        r'<script[^>]*id="RENDER_DATA"[^>]*>(.*?)</script>', html, re.S
    )
    if m:
        try:
            decoded = urllib.parse.unquote(m.group(1))
            return json.loads(decoded)
        except Exception:
            pass
    return None


def _loads_greedy(text: str) -> Optional[dict]:
    """Try to JSON-decode, trimming trailing junk after the top-level object."""
    text = text.strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    # Walk back to the last balanced closing brace.
    depth = 0
    end = None
    for i, ch in enumerate(text):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end:
        try:
            return json.loads(text[:end])
        except Exception:
            return None
    return None


# --------------------------------------------------------------------------- #
# Deep-search the blob for the aweme detail object
# --------------------------------------------------------------------------- #
def _find_aweme(obj: Any) -> Optional[dict]:
    """DFS for a dict that looks like a Douyin video item."""
    if isinstance(obj, dict):
        looks_like = ("desc" in obj or "aweme_id" in obj) and (
            "video" in obj or "play_addr" in obj or "awemeId" in obj
        )
        if looks_like:
            return obj
        for v in obj.values():
            found = _find_aweme(v)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_aweme(v)
            if found:
                return found
    return None


def _first_url(play_addr: Any) -> Optional[str]:
    if isinstance(play_addr, dict):
        urls = play_addr.get("url_list") or play_addr.get("urlList") or []
        if urls:
            url = urls[0]
            # Prefer https and the no-watermark play endpoint when present.
            return url.replace("http://", "https://")
    return None


def _get(d: dict, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and k in d and d[k] not in (None, ""):
            return d[k]
    return default


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #
def extract(url: str, cookiefile: Optional[str] = None) -> dict:
    """Return a normalized dict:
    {id, title, uploader, like_count, comment_count, play_url, music_url,
     cover, duration_seconds, webpage_url}
    Raises RuntimeError with a readable message on failure.
    """
    session = _session(cookiefile)
    aweme_id = resolve_aweme_id(url, session)
    if not aweme_id:
        raise RuntimeError(
            "Couldn't determine the Douyin video id from that link."
        )

    # Try a few share-page hosts; structures differ but our parser is generic.
    candidates = [
        f"https://www.iesdouyin.com/share/video/{aweme_id}/",
        f"https://www.douyin.com/video/{aweme_id}",
    ]
    blob = None
    last_err = None
    for page in candidates:
        try:
            html = session.get(page, timeout=20).text
        except Exception as e:  # noqa: BLE001
            last_err = e
            continue
        if "验证" in html and "captcha" in html.lower():
            last_err = "Douyin returned a captcha/verification page."
            continue
        blob = _extract_blob(html)
        if blob:
            break

    if not blob:
        raise RuntimeError(
            "Couldn't find the embedded video data on the Douyin page"
            + (f" ({last_err})" if last_err else "")
            + ". Douyin may have changed its page format or is showing a "
            "verification wall. Make sure your cookies are fresh (re-export "
            "after visiting douyin.com while logged in)."
        )

    aweme = _find_aweme(blob)
    if not aweme:
        raise RuntimeError(
            "Found the Douyin page data but couldn't locate the video object "
            "inside it (page structure may have changed)."
        )

    video = aweme.get("video") or {}
    play_url = (
        _first_url(video.get("play_addr"))
        or _first_url(video.get("playAddr"))
        or _first_url(aweme.get("play_addr"))
        or _first_url(video.get("download_addr"))
    )
    # Fallback: the public play endpoint by URI (usually no signature needed).
    if not play_url:
        uri = _get(video.get("play_addr", {}) if isinstance(video.get("play_addr"), dict) else {}, "uri")
        if uri:
            play_url = f"https://www.douyin.com/aweme/v1/play/?video_id={uri}&ratio=1080p&line=0"

    author = aweme.get("author") or {}
    stats = aweme.get("statistics") or {}
    music = aweme.get("music") or {}

    return {
        "id": aweme_id,
        "platform": "douyin",
        "title": _get(aweme, "desc", default="") or "Douyin video",
        "uploader": _get(author, "nickname", "nick_name"),
        "like_count": _get(stats, "digg_count", "diggCount"),
        "comment_count": _get(stats, "comment_count", "commentCount"),
        "play_count": _get(stats, "play_count", "playCount"),
        "duration_seconds": (video.get("duration") or aweme.get("duration") or 0)
        and round((video.get("duration") or aweme.get("duration") or 0) / 1000, 2),
        "cover": _first_url(video.get("cover") or video.get("origin_cover")),
        "music_url": _first_url(music.get("play_url") or music.get("playUrl")),
        "play_url": play_url,
        "webpage_url": f"https://www.douyin.com/video/{aweme_id}",
    }
