"""Kick.com: a channel's past broadcasts. The API needs curl_cffi to get past Kick's bot
protection; video and audio come straight from the stream's HLS playlists."""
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


def _item(vid):
    """The channel-list entry for kick:<slug>/<uuid> (Kick's own VOD API is not reliable)."""
    rest = vid[5:]
    if "/" not in rest:
        raise RuntimeError("для эфира с Kick нужна ссылка вида kick.com/ник/videos/…")
    slug, uuid = rest.split("/", 1)
    js = _get_json(f"https://kick.com/api/v2/channels/{slug}/videos")
    for it in (js if isinstance(js, list) else (js.get("data") or js.get("videos") or [])):
        if ((it.get("video") or {}).get("uuid") or it.get("uuid")) == uuid:
            if not it.get("source"):   # the list sometimes hides the playlist: ask the video itself
                try:
                    v = _get_json(f"https://kick.com/api/v1/video/{uuid}")
                    src = v.get("source") or ((v.get("livestream") or {}).get("source"))
                    if src:
                        it = dict(it, source=src)
                except Exception as e:
                    from .util import log
                    log(f"Kick: у записи {uuid} нет ссылки на видео, запасной адрес тоже не ответил ({e})")
            return slug, it
    raise RuntimeError(f"эфир {uuid} не найден у канала {slug} (Kick уже удалил его?)")


def _variants(master_url):
    """Renditions listed in an HLS master playlist → yt-dlp-like formats."""
    import requests
    from urllib.parse import urljoin
    text = requests.get(master_url, timeout=30).text
    out, attrs = [], None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs = dict(re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line.split(":", 1)[1]))
        elif line and not line.startswith("#") and attrs is not None:
            res = attrs.get("RESOLUTION", "")
            h = int(res.split("x")[1]) if "x" in res else 0
            fps = float(attrs.get("FRAME-RATE") or 30)
            out.append({"url": urljoin(master_url, line), "protocol": "m3u8_native", "vcodec": "avc1",
                        "height": h, "fps": fps, "tbr": int(attrs.get("BANDWIDTH") or 0) / 1000})
            attrs = None
    return out


def vod_info(vid):
    import calendar
    import time as _t
    slug, it = _item(vid)
    start = str(it.get("start_time") or it.get("created_at") or "")[:19]
    try:
        ts = calendar.timegm(_t.strptime(start, "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        ts = 0
    dur = float(it.get("duration") or 0)
    return {"id": vid, "title": it.get("session_title") or "", "duration": dur / 1000 if dur > 200000 else dur,
            "timestamp": ts, "is_live": bool(it.get("is_live")), "uploader_id": slug, "channel": slug,
            "formats": _variants(it["source"]) if it.get("source") else []}


def download_audio(vid, workdir):
    """Whole stream audio from the smallest rendition → 16 kHz mono raw PCM."""
    import os
    from .util import run
    fmts = [f for f in vod_info(vid)["formats"] if f.get("height")]
    if not fmts:
        raise RuntimeError("у эфира на Kick нет видеопотока")
    low = min(fmts, key=lambda f: (f["height"], f["tbr"]))
    raw = os.path.join(workdir, "audio16k.raw")
    run(["ffmpeg", "-v", "error", "-y", "-i", low["url"], "-vn", "-ac", "1", "-ar", "16000",
         "-f", "s16le", raw], timeout=3 * 3600)
    return raw


# ---- pieces straight from the playlist segments
# ffmpeg's own HLS seeking (-ss on the playlist) lands in the wrong place after a discontinuity
# (the stream reconnected and timestamps restarted): the piece then doesn't match the stream audio.
# Segments taken by their #EXTINF times line up with the full-stream audio exactly.

_SEGS = {}


def segments(media_url):
    """[(start_sec, dur_sec, url)] of a media playlist, and the init segment URL (fMP4) if any."""
    if media_url in _SEGS:
        return _SEGS[media_url]
    import requests
    from urllib.parse import urljoin
    text = requests.get(media_url, timeout=30).text
    segs, t, d, init = [], 0.0, 0.0, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-MAP:"):
            m = re.search(r'URI="([^"]+)"', line)
            init = urljoin(media_url, m.group(1)) if m else None
        elif line.startswith("#EXTINF:"):
            d = float(line[8:].split(",")[0] or 0)
        elif line and not line.startswith("#"):
            segs.append((t, d, urljoin(media_url, line)))
            t += d
    _SEGS[media_url] = (segs, init)
    return segs, init


def _fetch(url, tries=3):
    import time
    import requests
    for i in range(tries):
        try:
            r = requests.get(url, timeout=60)
            if r.status_code == 200 and r.content:
                return r.content
            err = f"HTTP {r.status_code}"
        except Exception as e:
            err = str(e)
        time.sleep(2 * (i + 1))
    raise RuntimeError(f"сегмент не скачался: {err}")


def download_piece(media_url, start, dur, out_path):
    """The segments covering [start, start + dur] glued into one MPEG-TS with even timestamps.
    The piece starts at a segment boundary a bit before `start`; the caller matches the audio."""
    import os
    from .util import run
    segs, init = segments(media_url)
    if not segs:
        raise RuntimeError("в плейлисте эфира нет сегментов")
    start = max(0.0, start)
    i0 = max([i for i, s in enumerate(segs) if s[0] <= start] or [0])
    i1 = i0
    while i1 + 1 < len(segs) and segs[i1 + 1][0] < start + dur:
        i1 += 1
    head = _fetch(init) if init else b""
    parts, listing = [], out_path + ".txt"
    try:
        with open(listing, "w") as lf:
            for i in range(i0, i1 + 1):
                p = f"{out_path}.{i}.seg"
                with open(p, "wb") as fh:
                    fh.write(head + _fetch(segs[i][2]))
                parts.append(p)
                lf.write(f"file '{os.path.abspath(p)}'\nduration {segs[i][1]:.3f}\n")
        # the concat demuxer lays the segments end to end: a timestamp reset inside is gone
        run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", listing,
             "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-f", "mpegts", out_path], timeout=900)
    finally:
        for p in parts + [listing]:
            try:
                os.remove(p)
            except OSError:
                pass
    return out_path
