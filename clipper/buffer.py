"""Publishing through Buffer (buffer.com). The free plan gives 3 channels per account and an API key.
Buffer is an approved partner of TikTok, YouTube and Instagram, so its posts go out public —
a home-made app is stuck with private-only uploads on TikTok and YouTube until an audit,
and TikTok does not audit apps for personal use.
Docs: https://developers.buffer.com (GraphQL)."""
import time

API = "https://api.buffer.com"

Q_ORGS = "query { account { organizations { id } } }"
Q_CHANNELS = """query Channels($org: OrganizationId!) {
  channels(input: {organizationId: $org}) { id service name displayName }
}"""
M_CREATE = """mutation CreatePost($input: CreatePostInput!) {
  createPost(input: $input) {
    ... on PostActionSuccess { post { id status externalLink } }
    ... on MutationError { message }
  }
}"""
Q_POST = """query Post($id: PostId!) {
  post(input: {id: $id}) { id status externalLink sentAt error { message } }
}"""


M_DELETE = """mutation DeletePost($id: PostId!) {
  deletePost(input: {id: $id}) { __typename ... on MutationError { message } }
}"""


class BufferError(RuntimeError):
    pass


def _call(key, query, variables=None, tries=3):
    import requests
    last = None
    for attempt in range(tries):
        try:
            r = requests.post(API, json={"query": query, "variables": variables or {}},
                              headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                              timeout=120)
        except Exception as e:   # network hiccup
            last = str(e)
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code == 401:
            raise BufferError("Buffer не принял ключ — проверь секрет с ключом Buffer")
        if r.status_code == 429 or r.status_code >= 500:
            last = f"HTTP {r.status_code}"
            time.sleep(15 * (attempt + 1))
            continue
        try:
            js = r.json()
        except ValueError:
            raise BufferError(f"Buffer ответил не JSON (HTTP {r.status_code})")
        if js.get("errors"):
            raise BufferError("; ".join(str(e.get("message")) for e in js["errors"])[:300])
        return js.get("data") or {}
    raise BufferError(f"Buffer не отвечает ({last})")


def channels(key):
    """[{id, service, name}] of every channel connected in this Buffer account."""
    out = []
    for org in (_call(key, Q_ORGS).get("account") or {}).get("organizations") or []:
        for ch in _call(key, Q_CHANNELS, {"org": org["id"]}).get("channels") or []:
            out.append({"id": ch["id"], "service": str(ch.get("service") or "").lower(),
                        "name": ch.get("displayName") or ch.get("name") or ""})
    return out


def _metadata(service, title, category=None):
    if service == "youtube":
        return {"youtube": {"title": title[:100], "categoryId": str(category or "20"),   # 20 = Gaming
                            "madeForKids": False, "notifySubscribers": True,
                            "privacy": "public", "type": "short"}}
    if service == "instagram":
        return {"instagram": {"type": "reel", "shouldShareToFeed": True}}
    if service == "tiktok":
        return {"tiktok": {"title": title[:150]}}
    if service == "facebook":   # vertical video → a reel (type is required for Facebook)
        return {"facebook": {"type": "reel"}}
    return None   # X, Threads, Bluesky: text + video are enough


def create(key, channel, text, video_url, title=None, category=None, due=None):
    """Publish a video to one channel: right now, or — with `due` (unix time) — Buffer itself publishes it
    at that time (our GitHub runs can be hours late, Buffer's clock is not). Returns the Buffer post id."""
    inp = {"channelId": channel["id"], "text": text, "schedulingType": "automatic", "mode": "shareNow",
           "needsApproval": False,
           "assets": [{"video": {"url": video_url, "metadata": {"thumbnailOffset": 1000}}}]}
    if due and due > time.time() + 300:
        import datetime as _dt
        inp["mode"] = "customScheduled"
        inp["dueAt"] = _dt.datetime.fromtimestamp(due, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    meta = _metadata(channel["service"], (title or text or "gta 6").strip(), category)
    if meta:
        inp["metadata"] = meta
    res = _call(key, M_CREATE, {"input": inp}, tries=1).get("createPost") or {}
    post = res.get("post")
    if not post:
        raise BufferError(res.get("message") or "Buffer не создал пост")
    return post["id"]


def delete(key, post_id):
    """Take a scheduled post back out of Buffer."""
    res = _call(key, M_DELETE, {"id": post_id}, tries=2).get("deletePost") or {}
    if res.get("message"):
        raise BufferError(res["message"])
    return True


def status(key, post_id):
    """-> {"status", "link", "error"}; link appears once the network has published the post."""
    p = _call(key, Q_POST, {"id": post_id}, tries=2).get("post") or {}
    err = (p.get("error") or {}).get("message")
    return {"status": str(p.get("status") or ""), "link": p.get("externalLink"), "error": err}
