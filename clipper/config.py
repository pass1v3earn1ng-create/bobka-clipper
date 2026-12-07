"""Settings: config.yaml merged over defaults, secrets from the environment.

Own channel uses the top-level settings. Other streamers (clipping campaigns) are listed
under `others`; each may override any setting for its own streams."""
import copy
import os
import re

from .util import ROOT, log

DEFAULTS = {
    "channel": "1rlandectv",
    "clips_min": 3,
    "clips_max": 8,
    "strictness": 1.0,
    "clip_min_sec": 18,
    "clip_max_sec": 30,
    "clip_target_sec": 22,
    "language": "ru",
    "subtitles": True,
    "english_line": True,
    "handle_text": "twitch.tv/1rlandectv",
    "layout": "auto",
    "cam_box": None,
    "skip_start_sec": 120,
    "skip_end_sec": 60,
    "chat_delay_sec": 6,
    "max_vod_age_hours": 48,
    "fps": 30,
    "whisper_fast": "small",
    "whisper_subs": "medium",
    "llm_model": "claude-sonnet-5-5",
    "gemini_model": "",       # free Gemini (secret GEMINI_API_KEY): empty = the best free Flash model it offers
    "send_clean_copy": False,
    "video_max_height": 1080,
    "force_marks": True,      # "клип" in chat always makes it into the batch
    "autopost": False,        # buttons ✅ 📣 ❌ under clips; ✅ posts via Buffer
    "post_account": "own",    # which Buffer account: own (secret BUFFER_KEY) or clips (BUFFER_KEY_CLIPS)
    "post_times": ["17:00"],  # own clips: one per slot, in timezone below; [] = post at once
    "timezone": "Europe/Dublin",
    "autopick_hours": 12,     # after this many hours the best clips of a stream join the queue by themselves; 0 = off
    "autopick_count": 1,      # ... up to this many per stream, counting the ones she queued herself (❌ keeps one out)
    "disclosure": "",         # campaigns: "#ad" goes into the caption and onto the clip
    "campaign_days": 10,      # a streamer sent to the bot is clipped this long
    "edit_cuts": True,        # cut long silent pauses (jump cuts)
    "edit_zoom": True,        # punch-in zoom on the peak
    "edit_hook": True,        # big title with the peak line for the first 3 seconds
    "edit_karaoke": True,     # the word being said lights up in the subtitles
    "thorough": False,        # slower, more careful search (set by itself for re-cuts)
    "tg_button": False,       # 📣 under own clips: send one to her Telegram channel
    "telegram_channel": "",   # found by itself once the bot is the channel's admin
    "hashtags": "#gta6 #гта6",
    "mention": "",            # e.g. the @ a campaign requires
    "mentions": {},           # campaigns: another @ per network, e.g. {tiktok: "@a", youtube: "@b"}
    "overlay": "",            # campaigns: their watermark PNG laid over the whole clip (path from the repo root)
    "topics": "",             # campaigns: words that make a moment worth more (what they want clipped)
    "cut_gap": 0.9,           # pauses longer than this are cut out
    "hook_full": False,       # the title stays on screen for the whole clip, not only the first seconds
    "yt_category": "20",      # YouTube category: 20 gaming, 22 people & blogs, 24 entertainment
    "swear_boost": True,      # swearing makes a moment hotter (off for campaigns that want it clean)
    "avoid_slurs": False,     # never offer moments with slurs (campaigns: don't make the streamer look bad)
    "min_brain_score": 5.0,   # the brain's 0-10 score a moment needs to become a clip
    "backlog": False,         # campaigns: also cut the streamer's older streams (see OTHER_DEFAULTS)
    "backlog_per_run": 1,
    "others": [],
    "demos": [],              # streamers who might pay for clips: their latest stream is cut once, as a sample
    "reposts": [],            # repost campaigns: {name, folder: Google Drive link, mention, hashtags, per_day}
}

# what changes by default for somebody else's channel
OTHER_DEFAULTS = {
    "language": None,         # detect by itself
    "english_line": False,
    "force_marks": False,     # big chats spam "clip it" — count it, don't obey it
    "post_account": "clips",
    "post_times": [],         # campaigns: post at once, the link is due within 30 minutes
    "autopick_hours": 0,      # someone else's clip goes out only when she is there to submit it
    "hashtags": "#gta6",
    "disclosure": "#ad",      # Content Rewards: a paid clip has to say so
    "avoid_slurs": True,
    "min_brain_score": 6.0,   # paid pages: only what the brain really likes (5s were dull talk)
    "clips_min": 0,           # no fillers on someone else's page: below the bar means no clip
    "backlog": False,         # true: the campaign pays for all his content — older streams get cut too
    "backlog_per_run": 1,     # older streams per run (new ones always go first)
}
NULLABLE = ("cam_box", "language")


class Cfg(dict):
    def __getattr__(self, k):
        try:
            return self[k]
        except KeyError as e:
            raise AttributeError(k) from e


def _normalize(cfg):
    cfg["clip_min_sec"] = max(3, float(cfg["clip_min_sec"]))
    cfg["clip_max_sec"] = max(cfg["clip_min_sec"] + 2, float(cfg["clip_max_sec"]))
    cfg["clip_target_sec"] = min(cfg["clip_max_sec"], max(cfg["clip_min_sec"], float(cfg["clip_target_sec"])))
    cfg["clips_min"] = max(0, int(cfg["clips_min"]))
    cfg["clips_max"] = max(0, int(cfg["clips_max"]))
    cfg["strictness"] = min(3.0, max(0.3, float(cfg["strictness"])))
    cfg["min_brain_score"] = min(9.5, max(0.0, float(cfg.get("min_brain_score") or 5.0)))
    if isinstance(cfg.get("language"), str) and not cfg["language"].strip():
        cfg["language"] = None
    cfg["post_times"] = _times(cfg.get("post_times"))
    m = cfg.get("mentions") if isinstance(cfg.get("mentions"), dict) else {}
    cfg["mentions"] = {str(k).strip().lower(): str(v).strip() for k, v in m.items() if str(v or "").strip()}
    cfg["cut_gap"] = min(3.0, max(0.3, float(cfg.get("cut_gap") or 0.9)))
    cfg["yt_category"] = str(cfg.get("yt_category") or "20")
    if cfg.get("layout") not in ("auto", "cam_top", "blur", "square"):
        cfg["layout"] = "auto"
    return cfg


def _times(v):
    """["17:00", "21:30"]. YAML 1.1 reads an unquoted 17:00 as the number 1020 — undo that."""
    if v in (None, "", False):
        return []
    if isinstance(v, (str, int)):
        v = [v]
    out = []
    for t in v:
        if isinstance(t, int):
            t = f"{t // 60}:{t % 60:02d}"
        for part in str(t).split(","):
            part = part.strip()
            if part:
                hh, _, mm = part.partition(":")
                out.append(f"{int(hh):02d}:{int(mm or 0):02d}")
    return sorted(set(out))


def _others(raw):
    out = []
    for o in raw or []:
        if isinstance(o, str):
            o = {"channel": o}
        if isinstance(o, dict) and str(o.get("channel") or "").strip():
            o = dict(o)
            raw = str(o["channel"]).strip().lower().lstrip("@")
            if "kick.com/" in raw or raw.startswith("kick:"):
                o["channel"] = "kick:" + raw.split("kick.com/")[-1].split("kick:")[-1].strip("/").split("/")[0]
            else:
                o["channel"] = raw.split("/")[-1]
            out.append(o)
    return out


def _reposts(raw):
    out = []
    for r in raw or []:
        if not isinstance(r, dict) or not str(r.get("folder") or "").strip():
            continue
        r = dict(r)
        name = re.sub(r"[^a-z0-9_-]+", "-", str(r.get("name") or r.get("key", "")[7:] or "repost").lower()).strip("-")[:20]
        r["key"] = r.get("key") or f"repost:{name or 'repost'}"
        r["name"] = r.get("name") or name
        out.append(r)
    return out


def load(path=None):
    cfg = copy.deepcopy(DEFAULTS)
    path = path or os.environ.get("CLIPPER_CONFIG") or os.path.join(ROOT, "config.yaml")
    if os.path.exists(path):
        try:
            import yaml
            with open(path, encoding="utf-8") as f:
                user = yaml.safe_load(f) or {}
            for k, v in user.items():
                if k in DEFAULTS and (v is not None or k in NULLABLE):
                    cfg[k] = v
        except Exception as e:  # a typo in config must not kill the run
            log(f"config.yaml не прочитался ({e}), беру настройки по умолчанию")
    cfg["channel"] = str(cfg["channel"]).strip().lower()
    cfg["others"] = _others(cfg.get("others"))
    demos = _others(cfg.get("demos"))
    cfg["demos"] = [o["channel"] for o in demos]
    # a demo may name the streamer's language: {channel: kick.com/nick, language: ru} — speech and titles in it,
    # not what Whisper guesses from a quiet stream full of English game voices
    cfg["demo_langs"] = {o["channel"]: str(o["language"]).strip().lower() for o in demos
                         if str(o.get("language") or "").strip()}
    cfg["reposts"] = _reposts(cfg.get("reposts"))
    listed = {o["channel"] for o in cfg["others"]}
    try:   # streamers she sent to the bot (state/campaigns.json)
        from . import campaigns
        cfg["others"] += [o for o in _others(campaigns.active()) if o["channel"] not in listed
                          and o["channel"] != cfg["channel"]]
        have = {r["key"] for r in cfg["reposts"]}
        cfg["reposts"] += [r for r in _reposts(campaigns.reposts()) if r["key"] not in have]
    except Exception as e:
        log(f"список кампаний не прочитался ({e})")
    _normalize(cfg)
    cfg["channel_key"] = cfg["channel"]
    cfg["label"] = ""
    cfg["is_other"] = False
    cfg["telegram_token"] = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    cfg["telegram_chat"] = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    cfg["anthropic_key"] = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    cfg["gemini_key"] = os.environ.get("GEMINI_API_KEY", "").strip()
    cfg["buffer_keys"] = buffer_keys()
    cfg["models_dir"] = os.environ.get("WHISPER_MODELS_DIR", os.path.join(ROOT, ".models"))
    return Cfg(cfg)


def buffer_keys():
    """BUFFER_KEY = her own networks; every BUFFER_KEY_<NAME> secret is one more set of up to 3 networks
    (a free Buffer account each): clips, hoodrich, ... A campaign picks one with post_account: <name>."""
    import json
    found = {}
    try:
        found.update(json.loads(os.environ.get("SECRETS_JSON") or "{}"))
    except ValueError:
        pass
    found.update({k: v for k, v in os.environ.items() if k.startswith("BUFFER_KEY") and v.strip()})
    keys = {"own": str(found.get("BUFFER_KEY") or "").strip(), "clips": ""}
    for k, v in found.items():
        if k.startswith("BUFFER_KEY_") and isinstance(v, str) and v.strip():
            keys[k[len("BUFFER_KEY_"):].lower()] = v.strip()
    return keys


def channels(cfg):
    return [cfg["channel"]] + [o["channel"] for o in cfg["others"]]


def for_channel(cfg, channel):
    """Settings for a stream of `channel`: own settings, or the campaign's for someone else."""
    ch = (channel or "").strip().lower()
    if not ch or ch == cfg["channel"]:
        return cfg
    if ch.startswith("repost:"):   # a repost campaign: their ready videos on her repost pages
        e = next((r for r in cfg.get("reposts") or [] if r["key"] == ch), {"key": ch})
        c = Cfg(copy.deepcopy(dict(cfg)))
        c.update(OTHER_DEFAULTS)
        c.update(hashtags="", post_times=[], autopost=True, yt_category="24", cam_box=None)
        for k in ("mention", "mentions", "hashtags", "disclosure", "timezone", "yt_category"):
            if e.get(k) is not None:
                c[k] = e[k]
        c["post_account"] = e.get("post_account") or "reposts"
        _normalize(c)
        c.update(channel_key=ch, is_other=True, label=f"🔁 репост · {e.get('name') or ch[7:]}\n")
        return c
    entries = [o for o in cfg["others"] if o["channel"] == ch] or [{"channel": ch}]   # a one-off link
    for o in entries:
        if o["channel"] == ch:
            c = Cfg(copy.deepcopy(dict(cfg)))
            c.update(OTHER_DEFAULTS)
            c["cam_box"] = None
            for k, v in o.items():
                if k in DEFAULTS and k not in ("others", "channel") and (v is not None or k in NULLABLE):
                    c[k] = v
            if "handle_text" not in o:
                home = f"kick.com/{ch[5:]}" if ch.startswith("kick:") else f"twitch.tv/{ch}"
                if c.get("overlay"):   # their watermark already shows where the stream is
                    home = ""
                c["handle_text"] = " · ".join(x for x in (c.get("disclosure"), home) if x)
            _normalize(c)
            c["channel_key"] = ch
            c["label"] = f"📎 чужой канал {ch}\n"
            c["is_other"] = True
            if o is entries[0] and not any(x["channel"] == ch for x in cfg["others"]) and ch in (cfg.get("demos") or []):
                home = f"kick.com/{ch[5:]}" if ch.startswith("kick:") else f"twitch.tv/{ch}"
                # a sample for a streamer who might pay: his channel on the clip, no #ad, no posting
                c.update(demo=True, autopost=False, disclosure="", handle_text=home, clips_max=4,
                         min_brain_score=6.0,   # whether to send it on: the daily check looks first (a weak or risky demo stays here)
                         # one shot at selling: 90 spots instead of 40, heard by the accurate model — the small one
                         # garbles Ukrainian and Polish, and the brain cannot see a joke in a garbled line
                         # (26 demos by 07.12, none with 2 clips at 7+)
                         thorough=True,
                         label=f"🎁 демо для {home} — пока не пересылай: годится ли, скажу в ежедневном отчёте\n")
                if (cfg.get("demo_langs") or {}).get(ch):
                    c["language"] = cfg["demo_langs"][ch]
            return c
    return cfg
