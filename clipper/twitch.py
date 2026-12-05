"""Everything that talks to Twitch: listing VODs, audio, chat, video pieces.

Uses yt-dlp (no Twitch keys needed) and TwitchDownloaderCLI for the chat replay.
"""
import glob
import os
import re
import shutil
import time

from .util import log, run

VOD_RE = re.compile(r"(?:videos/|^v?)(\d{6,})")


def parse_vod_id(s):
    """Twitch VOD → its number; Kick VOD → "kick:<uuid>"."""
    from . import kick
    s = (s or "").strip()
    k = kick.parse(s)
    if k:
        return k
    if re.match(r"^kick:([\w-]+/)?" + kick.UUID + "$", s, re.I):
        return s.lower()
    m = VOD_RE.search(s)
    return m.group(1) if m else None


def vod_url(vid):
    if vid.startswith("kick:"):
        from . import kick
        return kick.vod_url(vid)
    return f"https://www.twitch.tv/videos/{vid}"


def _ydl(extra=None):
    from yt_dlp import YoutubeDL
    opts = {
        "quiet": True, "no_warnings": True, "noprogress": True,
        "socket_timeout": 30, "retries": 10, "fragment_retries": 10,
    }
    opts.update(extra or {})
    return YoutubeDL(opts)


class ListingBlocked(RuntimeError):
    """Twitch answered the list of past broadcasts with an error (its bot protection), not with streams."""


YTDLP_CID = "ue6666qo983tsx6so1t0vnawi233wa"   # the client id yt-dlp itself sends; used only to read its error
_HELIX = {}


def list_vods(channel, limit=5):
    """Newest past broadcasts first. 'recording' = the stream is still live.
    Twitch: its official API when the free app keys are in the secrets, otherwise yt-dlp."""
    if channel.startswith("kick:"):
        from . import kick
        return kick.list_vods(channel[5:], limit)
    if helix_keys():
        try:
            return helix_vods(channel, limit)
        except Exception as e:
            log(f"{channel}: Twitch API не ответил ({e}) — пробую через yt-dlp")
    vods = _ytdlp_vods(channel, limit)
    if not vods:
        why = listing_problem(channel)
        if why:
            raise ListingBlocked(f"Twitch не отдал список эфиров ({why})")
    return vods


def helix_keys():
    """Twitch's official API: a free app at dev.twitch.tv/console → secrets TWITCH_CLIENT_ID, TWITCH_CLIENT_SECRET."""
    cid = os.environ.get("TWITCH_CLIENT_ID", "").strip()
    secret = os.environ.get("TWITCH_CLIENT_SECRET", "").strip()
    return (cid, secret) if cid and secret else None


def helix(path, params):
    import requests
    keys = helix_keys()
    if not keys:
        raise RuntimeError("нет секретов TWITCH_CLIENT_ID и TWITCH_CLIENT_SECRET")
    cid, secret = keys
    for attempt in range(2):
        if not _HELIX.get("token"):
            r = requests.post("https://id.twitch.tv/oauth2/token", timeout=30, data={
                "client_id": cid, "client_secret": secret, "grant_type": "client_credentials"})
            try:
                js = r.json()
            except ValueError:
                js = {}
            if not js.get("access_token"):
                raise RuntimeError(f"ключ Twitch API не подошёл: HTTP {r.status_code} {str(js.get('message') or '')[:80]}")
            _HELIX["token"] = js["access_token"]
        r = requests.get(f"https://api.twitch.tv/helix/{path}", params=params, timeout=30,
                         headers={"Client-Id": cid, "Authorization": f"Bearer {_HELIX['token']}"})
        if r.status_code == 401 and attempt == 0:   # the token ran out: one new one
            _HELIX.pop("token", None)
            continue
        if r.status_code != 200:
            raise RuntimeError(f"Twitch API {path}: HTTP {r.status_code} {r.text[:150]}")
        return r.json()
    raise RuntimeError(f"Twitch API {path}: ключ не принят")


def _api_len(s):
    """Twitch API durations look like "3h8m33s"."""
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", str(s or "").strip())
    return sum(int(x or 0) * k for x, k in zip(m.groups(), (3600, 60, 1))) if m else 0


def helix_vods(channel, limit=5):
    users = helix("users", {"login": channel}).get("data") or []
    if not users:
        raise RuntimeError(f"на Twitch нет канала {channel}")
    uid = users[0]["id"]
    live = helix("streams", {"user_id": uid}).get("data") or []
    live_id = str(live[0].get("id") or "") if live else ""
    data = helix("videos", {"user_id": uid, "type": "archive", "sort": "time",
                            "first": min(100, max(1, int(limit)))}).get("data") or []
    return [{"id": str(v["id"]), "title": v.get("title") or "", "duration": _api_len(v.get("duration")),
             "recording": bool(live_id) and str(v.get("stream_id") or "") == live_id}
            for v in data if v.get("id")]


def listing_problem(channel):
    """yt-dlp found no past broadcasts: ask Twitch the very question yt-dlp asks and return its error
    ("failed integrity check" is Twitch's bot protection) — or "" when the channel really has none."""
    import json
    import requests
    try:
        from yt_dlp.extractor.twitch import TwitchBaseIE
        sha = TwitchBaseIE._OPERATION_HASHES["FilterableVideoTower_Videos"]
    except Exception:
        return ""
    body = [{"operationName": "FilterableVideoTower_Videos",
             "variables": {"channelOwnerLogin": channel, "broadcastType": "ARCHIVE", "videoSort": "TIME", "limit": 5},
             "extensions": {"persistedQuery": {"version": 1, "sha256Hash": sha}}}]
    try:
        js = requests.post("https://gql.twitch.tv/gql", data=json.dumps(body), timeout=30,
                           headers={"Client-ID": YTDLP_CID, "Content-Type": "text/plain;charset=UTF-8"}).json()
    except Exception as e:
        return f"Twitch не ответил: {str(e)[:120]}"
    first = js[0] if isinstance(js, list) and js else js if isinstance(js, dict) else {}
    first = first if isinstance(first, dict) else {}
    errs = first.get("errors") or []
    if errs:
        return "; ".join(str(e.get("message") if isinstance(e, dict) else e)[:120] for e in errs[:2])
    user = (first.get("data") or {}).get("user")
    if user is None:
        return "канал не найден"
    if ((user.get("videos") or {}).get("edges")) if isinstance(user, dict) else None:
        return "эфиры есть, но yt-dlp их не разобрал — проверю через час"
    return ""


def last_broadcast(channel):
    """When the channel last went live, by Twitch's own channel info (a plain question, the same client id
    yt-dlp uses): {"at": unix time, "title", "live"}, or {"error": ...} when Twitch did not say.
    Tells "no stream lately" apart from "streamed, but Twitch kept no recording"."""
    import calendar
    import json
    import requests
    q = "query($login: String!) { user(login: $login) { lastBroadcast { startedAt title } stream { id } } }"
    try:
        js = requests.post("https://gql.twitch.tv/gql", timeout=30,
                           data=json.dumps({"query": q, "variables": {"login": channel}}),
                           headers={"Client-ID": YTDLP_CID, "Content-Type": "text/plain;charset=UTF-8"}).json()
    except Exception as e:
        return {"error": f"Twitch не ответил: {str(e)[:100]}"}
    js = js[0] if isinstance(js, list) and js else js
    if not isinstance(js, dict):
        return {"error": "непонятный ответ"}
    if js.get("errors") or js.get("error"):
        errs = js.get("errors") or [js.get("message") or js.get("error")]
        return {"error": "; ".join(str(e.get("message") if isinstance(e, dict) else e)[:100] for e in errs[:2])}
    user = (js.get("data") or {}).get("user")
    if not isinstance(user, dict):
        return {"error": "канал не найден"}
    lb = user.get("lastBroadcast") or {}
    at = 0
    try:
        at = calendar.timegm(time.strptime(str(lb.get("startedAt") or "")[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        pass
    return {"at": at, "title": str(lb.get("title") or ""), "live": bool(user.get("stream"))}


def _ytdlp_vods(channel, limit=5):
    url = f"https://www.twitch.tv/{channel}/videos?filter=archives&sort=time"
    with _ydl({"extract_flat": "in_playlist", "playlistend": limit, "skip_download": True}) as y:
        info = y.extract_info(url, download=False) or {}
    vods = []
    for e in info.get("entries") or []:
        vid = parse_vod_id(str(e.get("id") or e.get("url") or ""))
        if not vid:
            continue
        thumb = str(e.get("thumbnail") or "")
        vods.append({
            "id": vid,
            "title": e.get("title") or "",
            "duration": e.get("duration") or 0,
            "recording": "404_processing" in thumb,
        })
    return vods


def vod_info(vod_id):
    if str(vod_id).startswith("kick:"):
        from . import kick
        return kick.vod_info(vod_id)
    with _ydl({"skip_download": True}) as y:
        return y.extract_info(vod_url(vod_id), download=False)


def _is_hls(f):
    return str(f.get("protocol") or "").startswith("m3u8")


def pick_video_format(info, max_h=1080):
    vids = [f for f in info.get("formats") or []
            if _is_hls(f) and f.get("vcodec") not in (None, "none") and f.get("height")]
    if not vids:
        raise RuntimeError("у эфира нет видеопотоков (VOD удалён или только для сабов?)")
    ok = [f for f in vids if f["height"] <= max_h] or vids
    return max(ok, key=lambda f: (f.get("height") or 0, f.get("fps") or 0, f.get("tbr") or 0))


def download_audio(vod_id, workdir):
    """Whole stream audio -> 16 kHz mono raw PCM (int16). Returns path."""
    if str(vod_id).startswith("kick:"):
        from . import kick
        return kick.download_audio(vod_id, workdir)
    tmpl = os.path.join(workdir, "audio_src.%(ext)s")
    with _ydl({"format": "bestaudio/worst", "outtmpl": tmpl,
               "concurrent_fragment_downloads": 8}) as y:
        y.download([vod_url(vod_id)])
    src = [p for p in glob.glob(os.path.join(workdir, "audio_src.*")) if not p.endswith(".part")]
    if not src:
        raise RuntimeError("звук эфира не скачался")
    raw = os.path.join(workdir, "audio16k.raw")
    from .util import hls_opts
    run(["ffmpeg", "-v", "error", "-y", *hls_opts(src[0]), "-i", src[0], "-vn", "-ac", "1", "-ar", "16000",
         "-f", "s16le", raw], timeout=3600)
    os.remove(src[0])
    return raw


def find_tdl():
    for cand in (os.environ.get("TDL_PATH"), shutil.which("TwitchDownloaderCLI"),
                 os.path.join(os.getcwd(), "tools", "TwitchDownloaderCLI")):
        if cand and os.path.exists(cand):
            return cand
    return None


def download_chat(vod_id, out_path):
    if str(vod_id).startswith("kick:"):
        return None   # no chat replay for Kick: moments are found by sound and speech
    exe = find_tdl()
    if not exe:
        log("TwitchDownloaderCLI не найден — ищу моменты без чата")
        return None
    try:
        run([exe, "chatdownload", "--id", vod_id, "-o", out_path,
             "--collision", "Overwrite", "--banner", "false", "-t", "4"],
            timeout=1800, retries=2)
    except Exception as e:
        log(f"чат не скачался ({e}) — ищу моменты без чата")
        return None
    return out_path if os.path.exists(out_path) else None


def download_piece(media_url, start, dur, out_path):
    """Copy a piece of the VOD (no re-encode). Start may land a bit early (keyframes) —
    the exact offset is found later by matching audio."""
    from .util import hls_opts
    run(["ffmpeg", "-v", "error", "-y", "-ss", f"{max(0.0, start):.2f}", *hls_opts(media_url), "-i", media_url,
         "-t", f"{dur:.2f}", "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
         "-f", "mpegts", out_path], timeout=900, retries=3)
    return out_path
