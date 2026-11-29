"""Kick.com: a channel's past broadcasts. Video and audio themselves go through yt-dlp
(it needs curl_cffi to get past Kick's bot protection)."""
import re

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
VOD_RE = re.compile(r"kick\.com/(?:([\w-]+)/)?videos?/(" + UUID + ")", re.I)
CHANNEL_RE = re.compile(r"kick\.com/([a-z0-9_-]{2,30})", re.I)
NOT_CHANNELS = {"video", "videos", "categories", "category", "following", "browse", "search", "clips",
                "privacy-policy", "terms-of-service", "dashboard", "community-guidelines", "api"}


def channels_in(text):
    return [m.lower() for m in CHANNEL_RE.findall(text or "") if m.lower() not in NOT_CHANNELS]


def _get_json(url):
    try:
        from curl_cffi import requests as cr          # looks like a real Chrome to Cloudflare
        r = cr.get(url, impersonate="chrome", timeout=30)
    except ImportError:
        import requests
        r = requests.get(url, timeout=30, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/131.0 Safari/537.36", "Accept": "application/json"})
    if r.status_code != 200:
        raise RuntimeError(f"Kick ответил {r.status_code}"
                           + (" — защита от ботов не пустила" if r.status_code in (403, 429) else ""))
    return r.json()


def vod_url(vid):
    """kick:<slug>/<uuid> → the page yt-dlp knows. Without the slug, ask Kick whose stream it is."""
    rest = vid[5:]
    if "/" in rest:
        slug, uuid = rest.split("/", 1)
        return f"https://kick.com/{slug}/videos/{uuid}"
    try:
        js = _get_json(f"https://kick.com/api/v1/video/{rest}")
        slug = ((js.get("livestream") or {}).get("channel") or {}).get("slug")
        if slug:
            return f"https://kick.com/{slug}/videos/{rest}"
    except Exception:
        pass
    return f"https://kick.com/video/{rest}"


def parse(s):
    m = VOD_RE.search(s or "")
    if not m:
        return None
    slug, uuid = (m.group(1) or "").lower(), m.group(2).lower()
    return f"kick:{slug}/{uuid}" if slug and slug not in NOT_CHANNELS else f"kick:{uuid}"


def list_vods(slug, limit=5):
    """Newest first: [{"id": "kick:<slug>/<uuid>", "title", "duration", "recording"}]."""
    js = _get_json(f"https://kick.com/api/v2/channels/{slug}/videos")
    items = js if isinstance(js, list) else (js.get("data") or js.get("videos") or [])
    out = []
    for it in items:
        v = it.get("video") or {}
        uuid = v.get("uuid") or it.get("uuid")
        if not uuid:
            continue
        dur = float(it.get("duration") or v.get("duration") or 0)
        out.append({"id": f"kick:{slug}/{uuid}", "title": it.get("session_title") or v.get("title") or "",
                    "duration": dur / 1000 if dur > 200000 else dur, "recording": bool(it.get("is_live"))})
        if len(out) >= limit:
            break
    return out
