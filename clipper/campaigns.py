"""Streamers she is clipping for money right now. She sends the bot a link — the poster keeps
the list in state/campaigns.json and the clipper picks it up on its next hourly run."""
import json
import os
import time

from .util import ROOT

PATH = os.path.join(ROOT, "state", "campaigns.json")


def load():
    try:
        with open(PATH, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    d.setdefault("list", {})
    return d


def save(d):
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    with open(PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(PATH + ".tmp", PATH)


def active(d=None):
    """Entries in the shape config.yaml `others` uses."""
    d = d or load()
    now = time.time()
    out = []
    for nick, c in sorted(d["list"].items()):
        if nick.startswith("repost:"):   # a folder of ready videos, not a streamer to cut
            continue
        if c.get("until", 0) > now:
            e = {"channel": nick}
            for k in ("mention", "hashtags"):
                if c.get(k):
                    e[k] = c[k]
            out.append(e)
    return out


def add(d, nick, mention="", hashtags="", link="", days=10):
    old = d["list"].get(nick, {})
    d["list"][nick] = {"mention": mention or old.get("mention", ""),
                       "hashtags": hashtags or old.get("hashtags", ""),
                       "link": link or old.get("link", ""),
                       "added": old.get("added", time.time()), "until": time.time() + days * 86400}
    return d["list"][nick]


def remove(d, nick):
    return d["list"].pop(nick, None) is not None


def pop_expired(d):
    now = time.time()
    gone = [n for n, c in d["list"].items() if c.get("until", 0) <= now]
    for n in gone:
        d["list"].pop(n)
    return gone


ASK_DAYS = 3   # a stream she sent as a link is tried this long (the clipper marks it done once cut)


def ask_vods(d, links):
    """Streams she sent to the bot as links (twitch.tv/videos/…, kick.com/…/videos/…): the clipper cuts each once."""
    now = time.time()
    keep = [v for v in d.get("vods") or [] if now - float(v.get("at") or 0) < ASK_DAYS * 86400]
    have = {v.get("id") for v in keep}
    keep += [{"id": x, "at": now} for x in links if x not in have]
    d["vods"] = keep
    return keep


def asked_vods(d=None):
    d = d or load()
    now = time.time()
    return [v["id"] for v in d.get("vods") or [] if v.get("id") and now - float(v.get("at") or 0) < ASK_DAYS * 86400]


def reposts(d=None):
    """Repost campaigns she sent to the bot (a Google Drive folder link), in config.yaml `reposts` shape."""
    d = d or load()
    now = time.time()
    out = []
    for key, c in sorted(d["list"].items()):
        if key.startswith("repost:") and c.get("until", 0) > now and c.get("folder"):
            e = {"key": key, "name": c.get("name") or key[7:], "folder": c["folder"], "campaign": c.get("link", "")}
            for k in ("mention", "hashtags"):
                if c.get(k):
                    e[k] = c[k]
            out.append(e)
    return out
