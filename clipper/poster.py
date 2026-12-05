"""Buttons under the clips in Telegram → posts, for free. Runs every 5 minutes (poster.yml).

✅ Выложить  — own clips join a queue, one per slot from post_times (17:00 by default);
               other streamers' clips go out at once and the bot sends their links,
               because campaigns accept a link only within 30 minutes of posting.
🚫           — takes a queued clip back out of the queue.
📣 В телегу  — own clips: straight to her Telegram channel (the bot must be its admin).
❌ Мимо      — nothing is posted; ↩️ brings the buttons back.
A text reply to a clip becomes its caption. A message with a twitch.tv/... link (and the
campaign's #tags/@mention) adds that streamer to the clipping list, «стоп ник» removes it.

Publishing goes through Buffer (free: 3 channels per account): secret BUFFER_KEY for her own
channels, BUFFER_KEY_CLIPS for the clips accounts. Buffer fetches the video by a public link,
so the clip sits on the repo's GitHub Pages for a few hours. Without a key the bot sends the
clip back at the right time, with its caption, to post by hand.

Two stages: prepare (presses, queue, downloads into the site) → GitHub Pages deploy →
publish (creates the posts, waits for the campaign links)."""
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import time

from . import buffer, campaigns, captions, config, kick, llm, state, telegram
from .util import ROOT, log

STATE = os.path.join(ROOT, "state", "poster.json")
KEEP = 300
KEEP_FILES_H = 12
LEAD_H = 72   # clips due within this many hours go to Buffer right away, with their time (free queue: 10 per network)
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
TG_GAP_DAYS = 5   # her rule: one clip a week in the channel
NAMES = {"tiktok": "тт", "youtube": "ютуб", "instagram": "инста", "facebook": "фб",
         "threads": "threads", "twitter": "x", "bluesky": "bluesky"}
NOT_CHANNELS = {"videos", "directory", "p", "settings", "downloads", "jobs", "turbo", "search",
                "subscriptions", "inventory", "wallet", "drops", "login", "signup", "store"}


def _load():
    try:
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    for k, v in (("offset", 0), ("msgs", {}), ("captions", {}), ("items", {}), ("slots", {}),
                 ("auto", {}), ("buffer", {})):
        st.setdefault(k, v)
    return st


def _save(st):
    for key in ("msgs", "captions"):
        if len(st[key]) > KEEP:
            st[key] = dict(sorted(st[key].items(), key=lambda kv: int(kv[0]))[-KEEP:])
    old = time.time() - 14 * 86400
    st["items"] = {m: it for m, it in st["items"].items()
                   if it["state"] in ("queued", "staged", "scheduled") or it.get("sent", it.get("due", 0)) > old}
    if len(st["auto"]) > 100:
        st["auto"] = dict(list(st["auto"].items())[-100:])
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    for acc, slots in st["slots"].items():
        st["slots"][acc] = sorted(s for s in slots if s >= today)
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(STATE + ".tmp", STATE)


def _tg(cfg):
    if not cfg.telegram_token or not cfg.telegram_chat:
        log("нужны секреты TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID")
        return None
    return telegram.Telegram(cfg.telegram_token, cfg.telegram_chat)


# ---- one record per clip message

def _rec(st, m):
    mid = str(m["message_id"])
    rec = st["msgs"].get(mid)
    if rec is None:
        base = m.get("caption") or ""
        who = None
        for row in (m.get("reply_markup") or {}).get("inline_keyboard", []):
            for b in row:
                if str(b.get("callback_data", "")).startswith("post:"):
                    who = b["callback_data"][5:]
        if not who:   # no buttons in this copy of the message: the caption says whose clip it is
            first = base.split("\n", 1)[0]
            who = first.split()[-1] if first.startswith("📎") and first.split() else "own"
        tg_ok = any(b.get("callback_data") == "tg"
                    for row in (m.get("reply_markup") or {}).get("inline_keyboard", []) for b in row)
        rec = {"base": base, "who": who, "notes": [], "done": {}, "tg_ok": tg_ok}
        st["msgs"][mid] = rec
    elif not rec["base"] and m.get("caption"):
        rec["base"] = m["caption"]
    return mid, rec


def _buttons(rec, item):
    if rec.get("skip"):
        return [[("↩️ Вернуть", "undo")]]
    done, row = rec["done"], []
    if item and item["state"] in ("queued", "scheduled"):
        row.append(("🚫 Убрать из очереди", "unq"))
    elif not item and "post" not in done:
        row.append(("✅ Выложить", f"post:{rec['who']}"))
    if rec["who"] == "own" and rec.get("tg_ok") and "tg" not in done:
        row.append(("📣 В телегу", "tg"))
    if not done and not item:
        row.append(("❌ Мимо", "skip"))
    return [row] if row else []


def _note(rec, prefix, text=None):
    """Replace the note that starts with prefix (or drop it when text is None)."""
    prefixes = ("🗓", "⏳", "🤖") if prefix == "🗓" else (prefix,)   # 🗓 = any queue note
    rec["notes"] = [n for n in rec["notes"] if not n.startswith(prefixes)]
    if text:
        rec["notes"].append(text)


def _show(tg, st, mid):
    rec = st["msgs"].get(mid)
    if rec:
        caption = rec["base"] + "".join("\n" + n for n in rec["notes"])
        tg.edit_caption(int(mid), caption, _buttons(rec, st["items"].get(mid)))


def _when(d):
    return f"{WEEKDAYS[d.weekday()]} {d:%d.%m} в {d:%H:%M}"


def _nm(s):
    """tiktok → тт; a second account's post is named like "tiktok:own2"."""
    b = str(s).split(":")[0]
    return NAMES.get(b, b)


def _where(services):
    return ", ".join(_nm(s) for s in services) or "никуда"


def _links(links):
    return "".join(f"\n{_nm(s)}: {u}" for s, u in links.items())


OWN_EXTRA = re.compile(r"^(?:own\d+|\d+)$")   # BUFFER_KEY_OWN2, BUFFER_KEY_2 …: more of her own networks


def _accounts(cfg, it):
    """Own clips go out through every Buffer account of hers (a free account holds 3 networks)."""
    if it.get("who") == "own" and it["account"] == "own":
        return ["own"] + sorted(a for a, k in cfg.buffer_keys.items() if k and OWN_EXTRA.match(a))
    return [it["account"]]


def _key(cfg, it, post):
    return cfg.buffer_keys.get((it.get("post_acc") or {}).get(post) or it["account"])


def _next_slot(st, ccfg, account):
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(ccfg.get("timezone") or "Europe/Dublin")
    now = dt.datetime.now(tz)
    taken = set(st["slots"].get(account, []))
    for day in range(0, 366):
        d = (now + dt.timedelta(days=day)).date()
        for t in sorted(ccfg.post_times):
            hh, mm = (int(x) for x in t.split(":"))
            cand = dt.datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz)
            key = cand.strftime("%Y-%m-%dT%H:%M")
            if cand >= now + dt.timedelta(minutes=10) and key not in taken:
                return cand, key
    return None


def _ccfg(cfg, who):
    return cfg if who == "own" else config.for_channel(cfg, who)


def _for_service(ccfg, text, service):
    """Campaigns may want another @ on each network (e.g. TikTok tags their clip page)."""
    want = (ccfg.get("mentions") or {}).get(service)
    base = (ccfg.get("mention") or "").strip()
    if not want or want.lower() in text.lower():
        return text
    if base and base in text:
        return text.replace(base, want, 1)
    return f"{want} {text}"


# ---- button presses

def _queue(cfg, tg, st, m, mid, rec, auto=False):
    if mid in st["items"] or rec["done"].get("post"):
        return
    video = m.get("video") or m.get("document") or {}
    if not video.get("file_id"):
        return
    if (video.get("file_size") or 0) > 20 * 1024 * 1024:
        _note(rec, "⚠️", "⚠️ файл больше 20 МБ — бот не может его скачать, выложи руками")
        return _show(tg, st, mid)
    ccfg = _ccfg(cfg, rec["who"])
    account = ccfg.get("post_account") or ("own" if rec["who"] == "own" else "clips")
    custom = st["captions"].get(mid)
    text = custom or captions.from_message(rec["base"])
    if not custom and captions.looks_quoted(text, captions.quote_of(rec["base"])):
        # the clip's own words (old clips) or nothing: the brain writes a real caption, or we don't post
        text = _fresh_caption(ccfg, rec)
        if not text and auto:
            _note(rec, "⚠️", "⚠️ не вышло написать нормальную подпись — этот сам не ставлю. "
                             "напиши свою ответом на клип и жми ✅")
            return _show(tg, st, mid)
        if text:
            _note(rec, "✍️", f"✍️ подпись: {text}")
        else:
            text = captions.bare(ccfg)
            _note(rec, "✍️", "✍️ подпись не получилась — выйдет только с тегами; своя — ответом на клип")
    slot = _next_slot(st, ccfg, account) if ccfg.get("post_times") else None
    st["items"][mid] = {"account": account, "who": rec["who"], "text": text, "file_id": video["file_id"],
                        "due": slot[0].timestamp() if slot else time.time(), "slot": slot[1] if slot else None,
                        "state": "queued", "posts": {}, "links": {}}
    if slot:
        st["slots"].setdefault(account, []).append(slot[1])
        _note(rec, "🗓", ("🤖 выбрал сам, " if auto else "🗓 ") + f"в очереди: {_when(slot[0])}"
              + (" (не нравится — жми 🚫)" if auto else ""))
    else:
        _note(rec, "🗓", "⏳ выложу в ближайшие ~10 минут, ссылки пришлю сюда")
    _note(rec, "⚠️")
    _show(tg, st, mid)


def _fresh_caption(ccfg, rec):
    """A caption written by the brain for a clip whose suggested one was just its own words."""
    base = rec.get("base") or ""
    said = captions.quote_of(base)
    if not said:
        return None
    lines = [x for x in base.splitlines()[1:] if x and not x.startswith(("«", "http", captions.CAPTION_LINE))]
    try:
        caps = llm.post_caption(ccfg, said, lines[0] if lines else "")
    except Exception as e:
        log(f"подпись: {e}")
        caps = None
    if not caps or not (caps.get("cap_ru") or caps.get("cap_en")):
        return None
    text = captions.compose(ccfg, caps.get("cap_ru"), caps.get("cap_en"), [], [], 0)
    return None if captions.copies(text, said) or not captions.words_of(text) else text


def _unqueue(cfg, tg, st, mid, rec):
    it = st["items"].get(mid)
    if not it or it["state"] not in ("queued", "scheduled"):
        return
    if it["state"] == "scheduled":   # already waiting in Buffer: take it back out there
        failed = []
        for svc, pid in list(it["posts"].items()):
            try:
                buffer.delete(_key(cfg, it, svc), pid)
                it["posts"].pop(svc)
            except Exception as e:
                failed.append(f"{_nm(svc)}: {str(e)[:80]}")
        if failed:
            _note(rec, "⚠️", "⚠️ не смог убрать из Buffer (" + "; ".join(failed) + ") — удали там руками")
            return _show(tg, st, mid)
        rec["done"].pop("post", None)
    st["items"].pop(mid)
    if it.get("slot"):
        slots = st["slots"].get(it["account"], [])
        if it["slot"] in slots:
            slots.remove(it["slot"])
    _note(rec, "🗓")
    _show(tg, st, mid)


def _to_channel(cfg, tg, st, m, mid, rec):
    if rec["done"].get("tg") or rec["who"] != "own" or not rec.get("tg_ok"):
        return
    ch = st.get("channel") or cfg.get("telegram_channel")
    if not ch:
        _note(rec, "⚠️", "⚠️ сделай бота админом своего канала (право «Публикация сообщений») и жми 📣 снова")
        return _show(tg, st, mid)
    last = st.get("tg_last") or 0
    if time.time() - last < TG_GAP_DAYS * 86400 and not rec.get("tg_sure"):
        rec["tg_sure"] = True
        days = int((time.time() - last) // 86400)
        ago = "сегодня" if days == 0 else ("вчера" if days == 1 else f"{days} дн. назад")
        _note(rec, "⚠️", f"⚠️ в канал уже кидали клип {ago}, уговор — один в неделю. всё равно? жми 📣 ещё раз")
        return _show(tg, st, mid)
    text = st["captions"].get(mid) or captions.for_telegram(captions.from_message(rec["base"]))
    try:
        tg.video_to(ch, (m.get("video") or m.get("document") or {})["file_id"], text)
    except Exception as e:
        _note(rec, "⚠️", f"⚠️ в канал не ушло: {str(e)[:200]}")
        return _show(tg, st, mid)
    rec["done"]["tg"], st["tg_last"] = "posted", time.time()
    _note(rec, "⚠️")
    _note(rec, "📣", "📣 в телеге")
    _show(tg, st, mid)


def _press(cfg, tg, st, cq):
    m = cq.get("message") or {}
    if not m.get("message_id"):
        return
    data = cq.get("data") or ""
    mid, rec = _rec(st, m)
    tg.answer(cq["id"], "принял 👌")
    if data == "skip" and not rec["done"] and mid not in st["items"]:
        rec["skip"] = True
        _note(rec, "❌", "❌ мимо")
        _show(tg, st, mid)
    elif data == "undo" and rec.get("skip"):
        rec["skip"] = False
        _note(rec, "❌")
        _show(tg, st, mid)
    elif rec.get("skip"):
        return
    elif data == "unq":
        _unqueue(cfg, tg, st, mid, rec)
    elif data == "tg":
        _to_channel(cfg, tg, st, m, mid, rec)
    elif data.startswith("post:"):
        rec["who"] = data[5:] or rec["who"]   # the button itself knows whose clip it is
        _queue(cfg, tg, st, m, mid, rec)


# ---- messages she writes to the bot

def _caption_reply(tg, st, msg):
    orig = msg.get("reply_to_message") or {}
    text = (msg.get("text") or "").strip()
    if not orig.get("video") or not text or text.startswith("/"):
        return
    mid, rec = _rec(st, orig)
    st["captions"][mid] = text[:300]
    it = st["items"].get(mid)
    if it and it["state"] == "queued":
        it["text"] = text[:300]
    if it and it["state"] == "scheduled":
        tip = "клип уже ждёт в Buffer — чтобы сменить подпись, жми 🚫 и потом ✅ заново"
    elif (it and it["state"] != "queued") or rec["done"].get("post"):
        tip = "клип уже выложен — эта подпись пойдёт только в 📣" if rec.get("tg_ok") else "клип уже выложен"
    else:
        tip = "запомнил подпись 👌" + ("" if it else " теперь жми ✅" + (" или 📣" if rec.get("tg_ok") else ""))
        _note(rec, "✍️ твоя", f"✍️ твоя подпись: {text[:300]}")
        _show(tg, st, mid)
    tg.reply(msg["message_id"], tip, silent=True)


def _nicks_from_page(url):
    """A campaign page usually links the streamer's Twitch. Best effort."""
    import requests
    try:
        html = requests.get(url, timeout=25, headers={"User-Agent": "Mozilla/5.0"}).text
    except Exception as e:
        log(f"страница кампании не открылась: {e}")
        return []
    found = re.findall(r"twitch\.tv/([A-Za-z0-9_]{3,25})", html)
    names = [n.lower() for n in found if n.lower() not in NOT_CHANNELS]
    names += [f"kick:{n}" for n in kick.channels_in(html)]
    return list(dict.fromkeys(names))


def _intake(cfg, tg, st, msg):
    """«twitch.tv/ник #теги @упоминание» → clip this streamer. «стоп ник», «кампании»."""
    text = (msg.get("text") or "").strip()
    if not text or msg.get("reply_to_message"):
        return
    low = text.lower()
    d = campaigns.load()
    stop = re.match(r"^\s*(стоп|stop|хватит|убери)\s+(?:https?://)?(?:www\.)?(twitch\.tv/|kick\.com/|kick:)?@?([a-z0-9_-]{2,30})", low)
    if stop:
        name = stop.group(3)
        keys = [f"kick:{name}"] if (stop.group(2) or "").startswith("kick") else [name, f"kick:{name}"]
        ok = any([campaigns.remove(d, k) for k in keys])
        campaigns.save(d)
        tg.reply(msg["message_id"], f"{name} больше не режу 👌" if ok else f"{name} и так не в списке")
        return
    if low.strip(" /") in ("buffer", "баффер", "буфер", "сети"):
        if not any(cfg.buffer_keys.values()):
            tg.reply(msg["message_id"], "ключей Buffer пока нет: секреты BUFFER_KEY и BUFFER_KEY_CLIPS в GitHub")
        _check_keys(cfg, tg, st, force=True)
        return
    if low.strip(" /") in ("кампании", "campaigns", "список"):
        rows = [f"• {n} — до {dt.datetime.fromtimestamp(c['until']):%d.%m}"
                + (f" · {c['mention']}" if c.get("mention") else "") + (f" · {c['hashtags']}" if c.get("hashtags") else "")
                for n, c in sorted(d["list"].items())]
        tg.reply(msg["message_id"], "режу для денег:\n" + "\n".join(rows) if rows else
                 "сейчас никого. пришли ссылку на твич стримера из кампании — и теги из её правил")
        return
    folder = re.search(r"https?://drive\.google\.com/drive/(?:u/\d+/)?folders/[\w-]{10,}\S*", text)
    if folder:   # a repost campaign: their ready videos go to her repost pages
        from . import reposts
        fid = reposts.folder_id(folder.group(0)) or "x"
        link = re.search(r"https?://\S*(?:contentrewards\.com|whop\.com)\S*", text)
        plain = re.sub(r"https?://\S+|[#@]\S+", " ", low)   # the name: her own words, not the links
        words = [w for w in re.findall(r"[a-z0-9]{3,20}", plain) if w not in ("repost", "reposts")]
        name = re.sub(r"[^a-z0-9_-]+", "-", (words[0] if words and not words[0].isdigit() else fid[:8]).lower())[:20]
        key = f"repost:{name}"
        tags = " ".join(dict.fromkeys(t.lower() for t in re.findall(r"#\w+", text) if t.lower() != "#ad"))
        mention = " ".join(dict.fromkeys(re.findall(r"(?<![\w/])@[\w.]{2,30}", text)))
        c = campaigns.add(d, key, mention, tags, link.group(0) if link else "", 30)
        c.update(folder=folder.group(0), name=name)
        campaigns.save(d)
        has_key = bool(cfg.buffer_keys.get("reposts"))
        tg.reply(msg["message_id"], f"беру репосты «{name}» 👌 по 3 ролика в день из папки пришлю сюда с ✅ / ❌"
                 + (f"\nв подписи будет: #ad {mention} {tags}".replace("  ", " ").rstrip() if (mention or tags) else
                    "\nесли кампания просит @ или #теги — пришли их таким же сообщением с той же ссылкой")
                 + ("" if has_key else "\nключа Buffer для страниц репостов нет (секрет BUFFER_KEY_REPOSTS) — "
                                       "пока буду отдавать ролики выложить руками"))
        return
    # a link to one stream (twitch.tv/videos/…, kick.com/ник/videos/…): cut exactly that one
    asked = [f"https://www.twitch.tv/videos/{n}" for n in re.findall(r"twitch\.tv/videos/(\d{6,})", low)]
    asked += [kick.parse(m.group(0)) for m in kick.VOD_RE.finditer(low)]
    asked = [a for a in dict.fromkeys(asked) if a]
    if asked:
        campaigns.ask_vods(d, asked)
        campaigns.save(d)
        tg.reply(msg["message_id"], ("беру этот эфир 👌" if len(asked) == 1 else f"беру эфиров: {len(asked)} 👌")
                 + " нарежу в ближайший запуск, клипы придут сюда")
        return
    nicks = [n for n in dict.fromkeys(re.findall(r"twitch\.tv/([a-z0-9_]{3,25})", low)) if n not in NOT_CHANNELS]
    nicks += [f"kick:{n}" for n in dict.fromkeys(kick.channels_in(low))]
    link = re.search(r"https?://\S*(?:contentrewards\.com|whop\.com)\S*", text)
    if not nicks and link:
        nicks = _nicks_from_page(link.group(0))
        if len(nicks) > 1:
            tg.reply(msg["message_id"], "на странице несколько твичей: " + ", ".join(nicks[:5])
                     + "\nпришли ссылку именно на того, кого режем")
            return
    nicks = [n for n in nicks if n != cfg["channel"]]
    if not nicks:
        if link:
            tg.reply(msg["message_id"], "не нашёл на странице твич стримера — пришли одним сообщением "
                                        "его twitch.tv/... и теги из правил кампании")
        return
    tags = " ".join(dict.fromkeys(t.lower() for t in re.findall(r"#\w+", text) if t.lower() != "#ad"))
    mention = " ".join(dict.fromkeys(re.findall(r"(?<![\w/])@[\w.]{2,30}", text)))
    days = int(cfg.get("campaign_days") or 10)
    for n in nicks:
        campaigns.add(d, n, mention, tags, link.group(0) if link else "", days)
    campaigns.save(d)
    until = dt.datetime.fromtimestamp(time.time() + days * 86400)
    tg.reply(msg["message_id"], f"беру {', '.join(nicks)} 👌 режу новые эфиры до {until:%d.%m}, клипы пришлю сюда"
             + (f"\nв подписи будет: #ad {mention} {tags}".replace("  ", " ").rstrip() if (mention or tags) else
                "\nтеги и @ из правил кампании пришли таким же сообщением со ссылкой — допишу в подписи"))


WHOSE = {"own": "твои сети", "clips": "аккаунты для нарезок", "hoodrich": "страницы Hoodrich",
         "reposts": "страницы репостов"}


def _check_keys(cfg, tg, st, force=False):
    """A new Buffer key: say right away which channels it sees (or that it doesn't work)."""
    for account, key in cfg.buffer_keys.items():
        if not key:
            continue
        h = hashlib.sha256(key.encode()).hexdigest()[:12]   # only a hash goes into the repo
        b = st["buffer"].setdefault(account, {})
        if b.get("key") == h and not force:
            continue
        try:
            chans = buffer.channels(key)
        except Exception as e:
            if b.get("bad") != h or force:
                tg.text(f"Buffer ({WHOSE.get(account, account)}) не пустил: {str(e)[:200]}\nпроверь ключ в секретах GitHub")
                b["bad"] = h
            continue
        b.update(key=h, list=chans, at=time.time())
        b.pop("bad", None)
        names = ", ".join(f"{NAMES.get(c['service'], c['service'])} ({c['name']})" for c in chans)
        tg.text(f"Buffer подключён ✅ {WHOSE.get(account, account)}: {names or 'пока ни одной сети — подключи их в Buffer'}")


def _expire_campaigns(tg):
    d = campaigns.load()
    gone = campaigns.pop_expired(d)
    if gone:
        campaigns.save(d)
        tg.text(f"кампании закончились по сроку: {', '.join(gone)}. если ещё идут — пришли ссылку снова", silent=True)


def _channel(cfg, tg, st, mcm):
    """She made the bot an admin of her channel: remember it (only its id goes into the repo)."""
    chat = mcm.get("chat") or {}
    if chat.get("type") != "channel" or str((mcm.get("from") or {}).get("id")) != str(cfg.telegram_chat):
        return
    new = mcm.get("new_chat_member") or {}
    if new.get("status") == "administrator":
        st["channel"] = chat["id"]
        if new.get("can_post_messages") is False:
            tg.text("бот в канале, но без права «Публикация сообщений» — включи его в правах админа")
        else:
            tg.text("канал нашёл 👌 теперь 📣 под клипом кидает его туда")
    elif st.get("channel") == chat["id"]:
        st.pop("channel", None)
        tg.text("бот больше не админ канала — 📣 не сработает, пока не вернёшь")


# ---- automatic parts

def _autopick(cfg, tg, st):
    """Own streams: autopick_hours after a stream its best clips join the queue by themselves —
    up to autopick_count per stream, counting the ones she queued herself; a clip with ❌ is never taken."""
    hours = cfg.get("autopick_hours") or 0
    want = max(1, int(cfg.get("autopick_count") or 1))
    if not hours:
        return
    for b in state.load().get("batches") or []:
        if not b.get("own") or b["key"] in st["auto"] or time.time() - b["at"] < hours * 3600:
            continue
        st["auto"][b["key"]] = "picked"
        clips = sorted((c for c in b.get("clips") or [] if c.get("mid") and c.get("file_id")), key=lambda c: c["rank"])

        def taken(c):
            r = st["msgs"].get(str(c["mid"])) or {}
            return str(c["mid"]) in st["items"] or bool((r.get("done") or {}).get("post"))
        queued = sum(1 for c in clips if taken(c))
        for top in clips:
            if queued >= want:
                break
            if taken(top) or (st["msgs"].get(str(top["mid"])) or {}).get("skip"):
                continue
            if top.get("brain") is not None and float(top["brain"]) < float(cfg.get("min_brain_score") or 5):
                continue   # a filler the brain didn't like: she can still post it with ✅
            m = {"message_id": top["mid"], "caption": top.get("caption") or "", "video": {"file_id": top["file_id"]},
                 "reply_markup": {"inline_keyboard": [[{"callback_data": "post:own"}]
                                                      + ([{"callback_data": "tg"}] if cfg.get("tg_button") else [])]}}
            mid, rec = _rec(st, m)
            log(f"автовыбор: клип {mid} из «{b['key']}»")
            _queue(cfg, tg, st, m, mid, rec, auto=True)
            queued += 1


def _press_saved(cfg, tg, st):
    """✅ pressed for her by the daily check: clip messages listed in poster.json "press" (their ids).
    A campaign clip without a Buffer key then comes back at the bottom of the chat, with its caption,
    ready to post by hand — no scrolling back days to find it."""
    want = [str(x) for x in st.pop("press", None) or []]
    if not want:
        return
    clips = {}
    for b in state.load().get("batches") or []:
        key = str(b.get("key") or "")
        who = "own" if b.get("own") else (key.split(":kick:")[0] if ":kick:" in key else key.rsplit(":", 1)[0])
        for c in b.get("clips") or []:
            if c.get("mid") and c.get("file_id"):
                clips[str(c["mid"])] = (who, c)
    for mid in want:
        if mid not in clips:
            log(f"клип {mid}: нет его в списке нарезок — не ставлю")
            continue
        who, c = clips[mid]
        m = {"message_id": int(mid), "caption": c.get("caption") or "", "video": {"file_id": c["file_id"]},
             "reply_markup": {"inline_keyboard": [[{"callback_data": f"post:{who}"}]]}}
        mid, rec = _rec(st, m)
        if rec.get("skip"):
            continue   # she said ❌ to this one
        rec["who"] = who
        log(f"✅ за неё: клип {mid} ({who})")
        _queue(cfg, tg, st, m, mid, rec)


def _manual(cfg, tg, st, mid, it):
    """No Buffer key for this account: hand the clip back at its time, ready to post."""
    rec = st["msgs"].setdefault(mid, {"base": "", "who": it["who"], "notes": [], "done": {}})
    ccfg = _ccfg(cfg, it["who"])
    ms = (ccfg.get("mentions") or {}) if it["who"] != "own" else {}
    # TikTok goes first by hand: its caption comes ready, with the @ the campaign wants there
    tg.video_to(cfg.telegram_chat, it["file_id"], _for_service(ccfg, it["text"], "tiktok") if ms else it["text"])
    tip = "⏰ пора: выложи клип выше в тт, ютуб и инсту. подпись — в нём (зажми → «Копировать»)"
    if it["who"] != "own":
        if ms:
            tip += ("\nв первой строке подписи отметь: " + ", ".join(f"{NAMES.get(k, k)} — {v}" for k, v in ms.items())
                    + (" (для тт уже стоит)" if ms.get("tiktok") else ""))
        tip += "\n⏱ и сразу сдай ссылку в Content Rewards — у тебя 30 минут"
    tg.text(tip)
    it["state"], it["sent"] = "manual", time.time()
    rec["done"]["post"] = "manual"
    _note(rec, "🗓")
    _note(rec, "✅", "✅ отдал тебе выложить руками (нет ключа Buffer)")
    _show(tg, st, mid)


def _check_links(cfg, tg, st):
    """Own clips: after publishing, fetch the links a couple of times and put them under the clip."""
    now = time.time()
    for mid, it in st["items"].items():
        key = cfg.buffer_keys.get(it["account"])
        if it["state"] == "scheduled" and key and now >= it.get("due", 0) + 120:
            _poll(cfg, it, [x for x in it["posts"] if x not in it["links"]])
            if it["links"] or it.get("errors") or now > it.get("due", 0) + 6 * 3600:
                it["state"], it["sent"], it["checks"], it["checked"] = "sent", now, 1, now
                rec = st["msgs"].get(mid)
                if rec:
                    rec["done"]["post"] = "sent"
                    _note(rec, "🗓")
                _report(tg, st, mid, it)
            continue
        if it["state"] != "sent" or not key or it.get("checks", 0) >= 3:
            continue
        if now - it.get("checked", it.get("sent", now)) < 10 * 60:
            continue
        missing = [s for s in it["posts"] if s not in it["links"]]
        if not missing:
            continue
        it["checks"], it["checked"] = it.get("checks", 0) + 1, now
        _poll(cfg, it, missing)
        _report(tg, st, mid, it)


def _poll(cfg, it, services):
    for s in services:
        key = _key(cfg, it, s)
        if not key:
            continue
        try:
            res = buffer.status(key, it["posts"][s])
        except Exception as e:
            log(f"статус {s}: {e}")
            continue
        if res["link"]:
            it["links"][s] = res["link"]
        if res["error"]:
            it.setdefault("errors", {})[s] = res["error"][:160]


def _report(tg, st, mid, it):
    rec = st["msgs"].get(mid)
    if not rec:
        return
    ok = [s for s in it["posts"] if s not in (it.get("errors") or {})]
    _note(rec, "✅", f"✅ ушло: {_where(ok)}" + _links(it["links"]))
    errs = dict(it.get("problems") or {}, **(it.get("errors") or {}))
    if errs:
        _note(rec, "⚠️", "⚠️ " + "; ".join(f"{_nm(s)}: {e}" for s, e in errs.items()))
    _show(tg, st, mid)


# ---- the two stages

def prepare(cfg, site):
    """Returns True when clips are due and the site with them must be deployed."""
    tg = _tg(cfg)
    if not tg:
        return False
    st = _load()
    try:
        updates = tg.updates(st["offset"])
    except Exception as e:
        log(f"Telegram не ответил: {e}")
        updates = []
    mine = str(cfg.telegram_chat)
    presses = []
    for u in updates:
        st["offset"] = max(st["offset"], int(u["update_id"]) + 1)
        try:
            if u.get("my_chat_member"):
                _channel(cfg, tg, st, u["my_chat_member"])
            msg = u.get("message") or {}
            if msg and str((msg.get("chat") or {}).get("id")) == mine:
                _caption_reply(tg, st, msg)
                _intake(cfg, tg, st, msg)
        except Exception as e:
            log(f"сообщение не обработалось: {e}")
        cq = u.get("callback_query")
        if cq and str(((cq.get("message") or {}).get("chat") or {}).get("id")) == mine:
            presses.append(cq)
    _save(st)   # the offset is kept even if something below fails
    for cq in presses:
        try:
            _press(cfg, tg, st, cq)
        except Exception as e:
            log(f"кнопка не обработалась: {e}")
    for step in (lambda: _check_keys(cfg, tg, st), lambda: _autopick(cfg, tg, st), lambda: _press_saved(cfg, tg, st),
                 lambda: _expire_campaigns(tg), lambda: _check_links(cfg, tg, st)):
        try:
            step()
        except Exception as e:
            log(f"шаг не вышел: {e}")
    now, staged = time.time(), []
    for mid, it in st["items"].items():
        if it["state"] != "queued":
            continue
        if not cfg.buffer_keys.get(it["account"]):
            if it["due"] <= now:
                try:
                    _manual(cfg, tg, st, mid, it)
                except Exception as e:
                    log(f"не отдал клип руками: {e}")
            continue
        if it["due"] > now + LEAD_H * 3600:
            continue
        it["state"], it["file"] = "staged", f"m/{secrets.token_hex(8)}.mp4"
        staged.append(mid)
    deploy = bool(staged) and _build_site(tg, st, site)
    _save(st)
    if updates or presses or staged:
        log(f"обновлений {len(updates)}, нажатий {len(presses)}, к выкладке {len(staged)}")
    return deploy


def _build_site(tg, st, site):
    """GitHub Pages content: the clips due now plus those posted in the last hours (Buffer may refetch)."""
    os.makedirs(os.path.join(site, "m"), exist_ok=True)
    with open(os.path.join(site, "index.html"), "w") as f:
        f.write("<!doctype html><title>clips</title>\n")
    now, ready = time.time(), False
    for mid, it in st["items"].items():
        fresh = it["state"] == "sent" and now - it.get("sent", 0) < KEEP_FILES_H * 3600
        if not it.get("file") or not (it["state"] in ("staged", "scheduled") or fresh):
            continue
        try:
            tg.download(it["file_id"], os.path.join(site, it["file"]))
            ready = ready or it["state"] == "staged"
        except Exception as e:
            log(f"клип {mid} не скачался: {e}")
            if it["state"] == "staged":
                it["state"], it["due"] = "queued", now + 600
    return ready


def _reachable(url, tries=8):
    import requests
    for _ in range(tries):
        try:
            with requests.get(url, stream=True, timeout=30) as r:
                if r.status_code == 200:
                    return True
        except Exception:
            pass
        time.sleep(10)
    return False


def _channels(cfg, st, account):
    cache = st["buffer"].get(account) or {}
    if cache.get("list") and time.time() - cache.get("at", 0) < 6 * 3600:
        return cache["list"]
    chans = buffer.channels(cfg.buffer_keys[account])
    st["buffer"][account] = {"list": chans, "at": time.time()}
    return chans


def publish(cfg, pages_url):
    tg = _tg(cfg)
    if not tg:
        return
    st = _load()
    base = (pages_url or "").rstrip("/") + "/"
    fresh = []
    for mid, it in list(st["items"].items()):
        if it["state"] != "staged":
            continue
        rec = st["msgs"].get(mid) or {"base": "", "who": it["who"], "notes": [], "done": {}}
        st["msgs"].setdefault(mid, rec)
        url = base + it["file"]
        problem = None
        if not pages_url or not _reachable(url):
            problem = "видео не открылось по ссылке (GitHub Pages включён?) — попробую ещё раз через 10 минут"
        else:
            chans, seen = [], set()
            for acc in _accounts(cfg, it):
                try:
                    for ch in _channels(cfg, st, acc):
                        tag = (ch.get("service"), str(ch.get("id") or ch.get("name") or "").lower())
                        if tag not in seen:   # the same network connected in two accounts: once
                            seen.add(tag)
                            chans.append((acc, ch))
                except Exception as e:
                    if acc == it["account"]:
                        problem = f"Buffer: {e}"
                    else:
                        log(f"Buffer ({acc}): {e}")
            if not chans and not problem:
                problem = "в Buffer не подключена ни одна сеть"
        if problem:
            it["state"], it["due"] = "queued", time.time() + 600
            _note(rec, "⚠️", "⚠️ " + problem)
            _show(tg, st, mid)
            continue
        it["problems"] = {}
        ccfg = _ccfg(cfg, it["who"])
        later = it.get("due", 0) > time.time() + 300
        it.setdefault("post_acc", {})
        for acc, ch in chans:
            post = ch["service"] if ch["service"] not in it["posts"] else f"{ch['service']}:{acc}"
            try:
                it["posts"][post] = buffer.create(cfg.buffer_keys[acc], ch,
                                                  _for_service(ccfg, it["text"], ch["service"]),
                                                  url, category=ccfg.get("yt_category"),
                                                  due=it["due"] if later else None)
                it["post_acc"][post] = acc
            except Exception as e:
                it["problems"][post] = str(e)[:160]
        log(f"клип {mid}: {list(it['posts'])} {it['problems'] or ''}{' на ' + str(it.get('slot')) if later else ''}")
        if it["posts"] and later:   # Buffer publishes it at its time by itself
            from zoneinfo import ZoneInfo
            it["state"] = "scheduled"
            rec["done"]["post"] = "scheduled"
            when = dt.datetime.fromtimestamp(it["due"], ZoneInfo(ccfg.get("timezone") or "Europe/Dublin"))
            auto = any(n.startswith("🤖") for n in rec["notes"])
            _note(rec, "🗓", ("🤖 выбрал сам, " if auto else "🗓 ") + f"в Buffer, выйдет {_when(when)} (🚫 — убрать)")
            errs = it["problems"]
            _note(rec, "⚠️", ("⚠️ " + "; ".join(f"{_nm(x)}: {e}" for x, e in errs.items())) if errs else None)
            _show(tg, st, mid)
            _save(st)
            continue
        if it["posts"]:
            it["state"], it["sent"] = "sent", time.time()
            rec["done"]["post"] = "sent"
            _note(rec, "🗓")
            _note(rec, "⚠️")
            _report(tg, st, mid, it)
            fresh.append(mid)
        else:
            st["items"].pop(mid)
            _note(rec, "🗓")
            _note(rec, "⚠️", "⚠️ не вышло: " + "; ".join(f"{_nm(s)}: {e}"
                                                         for s, e in it["problems"].items()) + "\nжми ✅ ещё раз")
            _show(tg, st, mid)
        _save(st)
    # campaigns: the links are needed within 30 minutes — wait for them here
    waiting = [m for m in fresh if st["items"][m]["who"] != "own"]
    deadline = time.time() + 9 * 60
    while waiting and time.time() < deadline:
        time.sleep(45)
        for mid in list(waiting):
            it = st["items"][mid]
            missing = [s for s in it["posts"] if s not in it["links"] and s not in (it.get("errors") or {})]
            _poll(cfg, it, missing)
            if all(s in it["links"] or s in (it.get("errors") or {}) for s in it["posts"]):
                waiting.remove(mid)
    for mid in fresh:
        it = st["items"][mid]
        _report(tg, st, mid, it)
        if it["who"] != "own":
            tg.reply(int(mid), ("⏱ сдай в Content Rewards за 30 минут:" + _links(it["links"])) if it["links"] else
                     "⏱ клип ушёл в сети, но ссылок Buffer пока не дал — возьми их в аккаунтах "
                     "и сдай в Content Rewards за 30 минут")
        it["checked"] = time.time()
    _save(st)
