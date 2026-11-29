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
