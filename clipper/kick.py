"""Kick.com: a channel's past broadcasts. The API needs curl_cffi to get past Kick's bot
protection; video and audio come straight from the stream's HLS playlists."""
import re
import time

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


def _post_json(url, body):
    import json as _json
    try:
        from curl_cffi import requests as cr
        r = cr.post(url, impersonate="chrome", timeout=30, data=_json.dumps(body),
                    headers={"Content-Type": "application/json", "Accept": "application/json"})
    except ImportError:
        import requests
        r = requests.post(url, json=body, timeout=30, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/131.0 Safari/537.36", "Accept": "application/json"})
    try:
        js = r.json()
    except ValueError:
        js = None
    if js is None or r.status_code not in (200, 404):   # 404 comes with an explanation inside
        raise RuntimeError(f"Kick ответил {r.status_code}"
                           + (" — защита от ботов не пустила" if r.status_code in (403, 429) else ""))
    return js


# ---- Kick's current player API (web.kick.com, since autumn 2026). The old channel list still
# gives titles and times but no longer the playlist; the player asks for it by POST.

_CID = {}
_CHANNEL = {}   # the channel's own answer, kept from that same request: his links for the scout


def creator_id(slug):
    if slug not in _CID:
        js = _get_json(f"https://kick.com/api/v2/channels/{slug}")
        cid = str(js.get("id") or "") if isinstance(js, dict) else ""
        if not cid:
            raise RuntimeError(f"Kick не знает канал {slug}")
        _CID[slug] = cid
        _CHANNEL[slug] = js
    return _CID[slug]


SOCIAL_URLS = {"instagram": "https://instagram.com/{}", "tiktok": "https://tiktok.com/@{}",
               "youtube": "https://youtube.com/{}", "discord": "https://discord.gg/{}",
               "twitter": "https://x.com/{}", "facebook": "https://facebook.com/{}"}


def socials(slug):
    """His links from the channel's About tab (instagram, discord…), out of the answer creator_id already got:
    no extra request. Where to write him with a demo; {} when Kick gave none."""
    js = _CHANNEL.get(slug)
    user = js.get("user") if isinstance(js, dict) else None
    out = {}
    for k, pat in SOCIAL_URLS.items():
        v = str((user or {}).get(k) or "").strip() if isinstance(user, dict) else ""
        if v:
            out[k] = v if v.lower().startswith("http") else pat.format(v.lstrip("@"))
    return out


def web_videos(slug):
    js = _get_json(f"https://web.kick.com/api/v1/channels/{creator_id(slug)}/videos")
    data = js.get("data") if isinstance(js, dict) else js
    if isinstance(data, dict):
        data = data.get("videos") or data.get("data") or []
    return data if isinstance(data, list) else []


def playback_url(video_id):
    """The VOD's master playlist, the way Kick's own player gets it."""
    js = _post_json(f"https://web.kick.com/api/v1/stream/{video_id}/playback", {
        "video_player": {"player": {}}, "video_session": {}, "user_session": {"non_personalised_ads": True}})
    err = js.get("data") if isinstance(js, dict) else None
    if isinstance(err, dict) and (err.get("type") or err.get("details")):
        raise RuntimeError("Kick: " + ": ".join(str(err[k]) for k in ("type", "details") if err.get(k)))
    pb = js.get("playback_url") if isinstance(js, dict) else None
    return (pb.get("vod") if isinstance(pb, dict) else pb if isinstance(pb, str) else None) or None


def _seconds(x):
    d = float(x or 0)
    return d / 1000 if d > 200000 else d


def _ts(s):
    import calendar
    import time as _t
    s = str(s or "")[:19].replace("T", " ")
    try:
        return calendar.timegm(_t.strptime(s, "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return 0


def _web_entry(it):
    ch = it.get("channel") or {}
    return {"uuid": str(it.get("id") or ""), "title": it.get("title") or it.get("session_title") or "",
            "duration": _seconds(it.get("duration")), "start": _ts(it.get("start_time") or it.get("created_at")),
            "live": bool(it.get("is_live")), "status": it.get("status") or "", "slug": ch.get("slug") or ""}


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
    try:
        web = [_web_entry(it) for it in web_videos(slug)]
    except Exception as e:
        from .util import log
        log(f"Kick: новый список записей {slug} не ответил ({e}), беру старый")
        web = []
    web = [w for w in web if re.fullmatch(UUID, w["uuid"], re.I)]
    if web:
        web.sort(key=lambda w: -w["start"])
        return [{"id": f"kick:{slug}/{w['uuid'].lower()}", "title": w["title"], "duration": w["duration"],
                 "recording": w["live"]} for w in web if w["status"] in ("", "public")][:limit]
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
    """Everything needed for kick:<slug>/<uuid>: title, times and the playlist ("source")."""
    from .util import log
    rest = vid[5:]
    if "/" not in rest:
        raise RuntimeError("для эфира с Kick нужна ссылка вида kick.com/ник/videos/…")
    slug, uuid = rest.split("/", 1)
    try:
        web = [_web_entry(it) for it in web_videos(slug)]
    except Exception as e:
        log(f"Kick: новый список записей {slug} не ответил ({e})")
        web = []
    found = next((w for w in web if w["uuid"].lower() == uuid.lower()), None)
    old = None
    if not found:
        js = _get_json(f"https://kick.com/api/v2/channels/{slug}/videos")
        for it in (js if isinstance(js, list) else (js.get("data") or js.get("videos") or [])):
            if ((it.get("video") or {}).get("uuid") or it.get("uuid")) == uuid:
                old = it
                break
        if old is None and not web:
            raise RuntimeError(f"эфир {uuid} не найден у канала {slug} (Kick уже удалил его?)")
        if old is not None and old.get("source"):
            return slug, old
        if old is not None and web:   # an id from the old list: the same stream by its start time
            t0 = _ts(old.get("start_time") or old.get("created_at"))
            near = min(web, key=lambda w: abs(w["start"] - t0))
            if abs(near["start"] - t0) <= 900:
                found = near
                log(f"Kick: запись {uuid[:8]} теперь зовётся {near['uuid'][:8]}")
    if found:
        it = {"session_title": found["title"], "duration": found["duration"], "is_live": found["live"],
              "start_time": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(found["start"])) if found["start"] else "",
              "status": found["status"]}
        if found["status"] == "sub_only":
            raise RuntimeError("эта запись только для подписчиков канала")
        try:
            it["source"] = playback_url(found["uuid"])
        except Exception as e:
            log(f"Kick: плеер не отдал запись {found['uuid'][:8]}: {e}")
        return slug, it
    if old is not None:
        try:   # not in the new list at all: still ask the player by the old id
            old = dict(old, source=playback_url(uuid))
        except Exception as e:
            log(f"Kick: у записи {uuid[:8]} нет ссылки на видео ({e})")
        return slug, old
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
    if not out and "#EXTINF" in text:   # already a single rendition
        out.append({"url": master_url, "protocol": "m3u8_native", "vcodec": "avc1", "height": 720,
                    "fps": 30.0, "tbr": 0})
    return out


def vod_info(vid):
    slug, it = _item(vid)
    ts = _ts(it.get("start_time") or it.get("created_at"))
    dur = float(it.get("duration") or 0)
    return {"id": vid, "title": it.get("session_title") or "", "duration": dur / 1000 if dur > 200000 else dur,
            "timestamp": ts, "is_live": bool(it.get("is_live")), "uploader_id": slug, "channel": slug,
            "formats": _variants(it["source"]) if it.get("source") else []}


def download_audio(vid, workdir):
    """Whole stream audio from the smallest rendition → 16 kHz mono raw PCM.
    Segment by segment from the same list download_piece uses (inserted ads left out): ffmpeg reading
    the player's playlist itself took the ad as the start of the stream — the sound went 30 s off the
    video (plagaplaga) or stopped after the ad (edenitoo: 30 s of sound from 6 h)."""
    import os
    from .util import hls_opts, log, run
    info = vod_info(vid)
    fmts = [f for f in info["formats"] if f.get("height")]
    if not fmts:
        raise RuntimeError("у эфира на Kick нет видеопотока")
    low = min(fmts, key=lambda f: (f["height"], f["tbr"]))
    raw = os.path.join(workdir, "audio16k.raw")
    try:
        audio_by_segments(low["url"], raw)
    except Exception as e:   # the old way: ffmpeg reads the whole playlist
        log(f"Kick: звук по сегментам не собрался ({str(e)[:150]}) — беру через плейлист")
        run(["ffmpeg", "-v", "error", "-y", *hls_opts(low["url"]), "-i", low["url"], "-vn", "-ac", "1",
             "-ar", "16000", "-f", "s16le", raw], timeout=3 * 3600)
    want = float(info.get("duration") or 0)
    got = os.path.getsize(raw) / 32000
    if want and abs(got - want) > max(5.0, 0.01 * want):
        log(f"Kick: звука {got:.0f} с, а запись идёт {want:.0f} с")
    return raw


def audio_by_segments(media_url, raw_path, threads=8):
    """16 kHz mono s16le of a whole playlist, segment by segment: each one decoded on its own and
    padded or trimmed to its #EXTINF length, so the sound sits exactly where download_piece takes video."""
    import concurrent.futures as cf
    import os
    from .util import run
    segs, init = segments(media_url)
    if not segs:
        raise RuntimeError("в плейлисте эфира нет сегментов")
    head = _fetch(init) if init else b""
    rate, bad = 16000, []
    tmp = raw_path + ".parts"
    os.makedirs(tmp, exist_ok=True)

    def one(i):
        t, d, url = segs[i]
        want = 2 * (int(round((t + d) * rate)) - int(round(t * rate)))
        p = os.path.join(tmp, f"{i}.seg")
        pcm = b""
        try:
            with open(p, "wb") as fh:
                fh.write(head + _fetch(url))
            pcm = run(["ffmpeg", "-v", "error", "-i", p, "-vn", "-ac", "1", "-ar", str(rate),
                       "-f", "s16le", "-"], binary=True, timeout=120).stdout
        except Exception:
            bad.append(i)
        finally:
            try:
                os.remove(p)
            except OSError:
                pass
        return (pcm + b"\0" * max(0, want - len(pcm)))[:want]

    with open(raw_path, "wb") as out, cf.ThreadPoolExecutor(threads) as ex:
        for k in range(0, len(segs), 64):   # in order, a few dozen at a time: memory stays small
            for chunk in ex.map(one, range(k, min(len(segs), k + 64))):
                out.write(chunk)
    try:
        os.rmdir(tmp)
    except OSError:
        pass
    if len(bad) > 0.2 * len(segs):
        raise RuntimeError(f"звук эфира: не скачались {len(bad)} из {len(segs)} сегментов")
    return raw_path


# ---- pieces straight from the playlist segments
# ffmpeg's own HLS seeking (-ss on the playlist) lands in the wrong place after a discontinuity
# (the stream reconnected and timestamps restarted): the piece then doesn't match the stream audio.
# Segments taken by their #EXTINF times line up with the full-stream audio exactly.

_SEGS = {}


def _family(url):
    """A segment's path without its own number: all segments of one recording share it
    (…/production-kick-vod/<video>/<rendition>/<n>), an inserted ad lives elsewhere."""
    from urllib.parse import urlsplit
    return urlsplit(url).path.rsplit("/", 1)[0]


def segments(media_url):
    """[(start_sec, dur_sec, url)] of a media playlist, and the init segment URL (fMP4) if any.
    Times count only the recording's own segments: Kick's player may hand out the playlist with an ad
    inside (a 30 s pre-roll on partner channels), and only in some copies of it."""
    if media_url in _SEGS:
        return _SEGS[media_url]
    import requests
    from urllib.parse import urljoin
    text = requests.get(media_url, timeout=30).text
    found, d, init = [], 0.0, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-MAP:"):
            m = re.search(r'URI="([^"]+)"', line)
            init = urljoin(media_url, m.group(1)) if m else None
        elif line.startswith("#EXTINF:"):
            d = float(line[8:].split(",")[0] or 0)
        elif line and not line.startswith("#"):
            found.append((d, urljoin(media_url, line), init))
    total, fam = sum(x[0] for x in found), {}
    for d, url, _i in found:
        fam[_family(url)] = fam.get(_family(url), 0.0) + d
    main = max(fam, key=fam.get) if fam else None
    if main is not None and fam[main] < 0.7 * total:
        main = None   # no clear "recording" part: keep everything as it is
    # an insert = a short run (an ad is 15-90 s) of segments from elsewhere; a long one is kept
    runs = []
    for j, (d, url, _i) in enumerate(found):
        k = _family(url)
        if runs and runs[-1][0] == k:
            runs[-1][1].append(j)
            runs[-1][2] += d
        else:
            runs.append([k, [j], d])
    drop = {j for k, idx, dur in runs if main is not None and k != main and dur <= 150 for j in idx}
    segs, t, first_init, extra = [], 0.0, None, []
    for j, (d, url, i) in enumerate(found):
        if j in drop:
            extra.append((d, url))
            continue
        if not segs:
            first_init = i
        segs.append((t, d, url))
        t += d
    if extra:
        from .util import log
        log(f"Kick: в плейлисте вставка не из записи (реклама?) — {len(extra)} сегм., "
            f"{sum(x[0] for x in extra):.0f} с, пропускаю; например …{_family(extra[0][1])[-60:]}")
    _SEGS[media_url] = (segs, first_init)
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
