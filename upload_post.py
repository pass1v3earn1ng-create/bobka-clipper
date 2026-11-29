"""Publishing through Upload-Post (upload-post.com): one call posts a video to TikTok,
YouTube Shorts and Instagram Reels. Their apps are approved by the platforms — a home-made
script isn't, and TikTok/YouTube keep its uploads private.
Docs: https://docs.upload-post.com/api/upload-video"""
import time

from .util import log

API = "https://api.upload-post.com/api"
PENDING = ("queued", "processing", "retryable", "pending", "in_progress", "scheduled")
POST_MARK = {"tiktok": ("/video/", "/photo/"), "youtube": ("/shorts/", "watch?v=", "youtu.be/"),
             "instagram": ("/reel/", "/p/")}


def _form(user, platforms, caption, title, when=None, tz=None):
    fields = [("user", user), ("title", title), ("description", caption)]
    fields += [("platform[]", p) for p in platforms]
    if "tiktok" in platforms:
        fields += [("tiktok_title", caption), ("privacy_level", "PUBLIC_TO_EVERYONE")]
    if "youtube" in platforms:
        fields += [("youtube_title", title), ("youtube_description", caption),
                   ("privacyStatus", "public"), ("selfDeclaredMadeForKids", "false"),
                   ("categoryId", "20")]   # 20 = Gaming
    if "instagram" in platforms:
        fields += [("instagram_title", caption), ("media_type", "REELS"), ("share_to_feed", "true")]
    if "facebook" in platforms:
        fields += [("facebook_title", title), ("facebook_description", caption)]
    if when:
        fields += [("scheduled_date", when), ("timezone", tz or "UTC")]
    return fields


def _is_post(platform, url):
    marks = POST_MARK.get(platform)
    return isinstance(url, str) and url.startswith("http") and (not marks or any(m in url for m in marks))


def parse(js, http=200):
    """Both answer shapes (upload: results keyed by platform; status: a list) → one summary."""
    res = {"ok": [], "links": {}, "problems": [], "pending": False, "http": http,
           "job_id": None, "request_id": None}
    if not isinstance(js, dict):
        res["problems"].append(str(js)[:200])
        return res
    res["job_id"], res["request_id"] = js.get("job_id"), js.get("request_id")
    status = str(js.get("status") or "").lower()
    items = js.get("results") or []
    if isinstance(items, dict):
        items = [dict(v, platform=k) if isinstance(v, dict) else {"platform": k, "success": bool(v)}
                 for k, v in items.items()]
    for it in items:
        p = str(it.get("platform") or "?").lower()
        st = str(it.get("status") or "").lower()
        msg = str(it.get("error") or it.get("message") or "")
        if it.get("skipped"):
            why = str(it.get("skip_reason") or it.get("error_code") or "")
            res["problems"].append(f"{p}: не подключён в Upload-Post" if "config" in why or "mapping" in why
                                   else f"{p}: пропущен ({why[:80]})")
            continue
        if st in PENDING or msg.lower() in PENDING:
            res["pending"] = True
        elif it.get("success") is False or st == "failed":
            res["problems"].append(f"{p}: {msg[:160] or 'ошибка'}")
        elif it.get("success") or st == "completed":
            res["ok"].append(p)
        url = it.get("url") or it.get("post_url")
        if _is_post(p, url):
            res["links"][p] = url
    if status in PENDING:
        res["pending"] = True
    if status in ("failed", "not_found") and not res["problems"]:
        res["problems"].append(str(js.get("message") or status)[:200])
    if js.get("success") is False and not items and not res["problems"]:
        res["problems"].append(str(js.get("message") or js.get("error") or "ошибка")[:200])
    return res


def status(api_key, request_id=None, job_id=None):
    import requests
    params = {"request_id": request_id} if request_id else {"job_id": job_id}
    try:
        r = requests.get(f"{API}/uploadposts/status", headers={"Authorization": f"Apikey {api_key}"},
                         params=params, timeout=60)
        return parse(r.json(), r.status_code)
    except Exception as e:
        log(f"Upload-Post: статус не прочитался ({e})")
        return None


def upload(api_key, user, platforms, video_path, caption, title=None, when=None, tz=None,
           key=None, wait_sec=480):
    """when: local "YYYY-MM-DDTHH:MM" in tz → scheduled post (answer has job_id).
    Otherwise posts now and waits for the result up to wait_sec."""
    import requests
    title = (title or caption or "gta 6")[:100]
    headers = {"Authorization": f"Apikey {api_key}"}
    if key:
        headers["Idempotency-Key"] = key   # a retry after a timeout returns the same job, no double post
    with open(video_path, "rb") as f:
        r = requests.post(f"{API}/upload", headers=headers,
                          data=_form(user, platforms, caption, title, when, tz),
                          files={"video": ("clip.mp4", f, "video/mp4")}, timeout=900)
    try:
        js = r.json()
    except ValueError:
        js = {"success": False, "message": r.text[:300]}
    if r.status_code == 401:
        raise RuntimeError("Upload-Post не принял ключ — проверь секрет UPLOAD_POST_API_KEY")
    if r.status_code >= 400:
        msg = js.get("message") or js.get("error") or js if isinstance(js, dict) else js
        raise RuntimeError(f"Upload-Post {r.status_code}: {str(msg)[:300]}")
    res = parse(js, r.status_code)
    if when:
        return res
    deadline = time.time() + wait_sec
    while res["request_id"] and (res["pending"] or not (res["ok"] or res["problems"])):
        if time.time() > deadline:
            break
        time.sleep(15)   # the service asks for ≥5 s between status checks
        new = status(api_key, request_id=res["request_id"])
        if new:
            new["request_id"] = new["request_id"] or res["request_id"]
            res = new
    return res
