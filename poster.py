"""Buttons under the clips in Telegram → posts. Runs every few minutes (workflow poster.yml).

✅ Выложить  — own clips join a queue: one per slot from post_times (17:00 by default);
               other streamers' clips go out at once and the bot sends the links,
               because campaigns accept them only within 30 minutes of posting.
📣 В телегу  — own clips: straight to her Telegram channel (the bot must be its admin).
❌ Мимо      — nothing is posted; ↩️ brings the buttons back.
A text reply to a clip (before ✅/📣) becomes its caption."""
import datetime as dt
import json
import os
import shutil
import tempfile
import time

from . import captions, config, telegram, upload_post
from .util import ROOT, log

STATE = os.path.join(ROOT, "state", "poster.json")
KEEP = 300
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
TG_GAP_DAYS = 5   # her rule: one clip a week in the channel


def _load():
    try:
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    for k, v in (("offset", 0), ("msgs", {}), ("captions", {}), ("slots", {}), ("jobs", {})):
        st.setdefault(k, v)
    return st


def _save(st):
    for key in ("msgs", "captions"):
        if len(st[key]) > KEEP:
            st[key] = dict(sorted(st[key].items(), key=lambda kv: int(kv[0]))[-KEEP:])
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M")
    for prof, slots in st["slots"].items():   # forget slots in the past (rough UTC check is enough)
        st["slots"][prof] = sorted(s for s in slots if s >= now[:10])
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(STATE + ".tmp", STATE)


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
        rec = {"base": base, "who": who, "notes": [], "done": {}, "try": 0}
        st["msgs"][mid] = rec
    elif not rec["base"] and m.get("caption"):
        rec["base"] = m["caption"]
    return mid, rec


def _buttons(rec):
    if rec.get("skip"):
        return [[("↩️ Вернуть", "undo")]]
    done, row = rec["done"], []
    if "post" not in done:
        row.append(("✅ Выложить", f"post:{rec['who']}"))
    if rec["who"] == "own" and "tg" not in done:
        row.append(("📣 В телегу", "tg"))
    if not done:
        row.append(("❌ Мимо", "skip"))
    return [row] if row else []


def _note(rec, prefix, text=None):
    """Replace the note that starts with prefix (or drop it when text is None)."""
    rec["notes"] = [n for n in rec["notes"] if not n.startswith(prefix)]
    if text:
        rec["notes"].append(text)


def _show(tg, mid, rec):
    caption = rec["base"] + "".join("\n" + n for n in rec["notes"])
    tg.edit_caption(int(mid), caption, _buttons(rec))


def _when(d):
    return f"{WEEKDAYS[d.weekday()]} {d:%d.%m} в {d:%H:%M}"


def _links(res):
    return "".join(f"\n{p}: {u}" for p, u in res["links"].items())


def _next_slot(st, ccfg):
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(ccfg.get("timezone") or "Europe/Dublin")
    now = dt.datetime.now(tz)
    taken = set(st["slots"].get(ccfg.post_profile, []))
    for day in range(0, 366):
        d = (now + dt.timedelta(days=day)).date()
        for t in sorted(ccfg.post_times):
            hh, mm = (int(x) for x in t.split(":"))
            cand = dt.datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz)
            key = cand.strftime("%Y-%m-%dT%H:%M")
            if cand >= now + dt.timedelta(minutes=20) and key not in taken:
                return cand, key
    return None


# ---- actions

def _post(cfg, tg, st, m, mid, rec):
    if rec["done"].get("post"):
        return
    if not cfg.upload_post_key:
        _note(rec, "⚠️", "⚠️ нет ключа Upload-Post: добавь секрет UPLOAD_POST_API_KEY и жми ✅ снова")
        return _show(tg, mid, rec)
    video = m.get("video") or m.get("document") or {}
    if not video.get("file_id"):
        return
    if (video.get("file_size") or 0) > 20 * 1024 * 1024:
        _note(rec, "⚠️", "⚠️ файл больше 20 МБ — бот не может его скачать, выложи руками")
        return _show(tg, mid, rec)
    ccfg = cfg if rec["who"] == "own" else config.for_channel(cfg, rec["who"])
    text = st["captions"].get(mid) or captions.from_message(rec["base"]) or "gta 6"
    slot = _next_slot(st, ccfg) if ccfg.get("post_times") else None
    rec["done"]["post"], rec["at"] = "working", time.time()
    _note(rec, "⚠️")
    _note(rec, "⏳", "⏳ выкладываю…")
    _show(tg, mid, rec)
    _save(st)
    work = tempfile.mkdtemp(prefix="post_")
    try:
        path = tg.download(video["file_id"], os.path.join(work, "clip.mp4"))
        log(f"выкладываю {mid} → {ccfg.post_profile} {ccfg.post_platforms}"
            + (f" на {slot[1]}" if slot else " сейчас") + f": «{text}»")
        res = upload_post.upload(cfg.upload_post_key, ccfg.post_profile, ccfg.post_platforms, path, text,
                                 when=f"{slot[1]}:00" if slot else None, tz=ccfg.get("timezone"),
                                 key=f"tg{cfg.telegram_chat}-{mid}-{rec['try']}")
    except Exception as e:
        log(f"выкладка {mid} не вышла: {e}")
        rec["done"].pop("post", None)
        rec["try"] += 1
        _note(rec, "⏳")
        _note(rec, "⚠️", f"⚠️ не вышло: {str(e)[:250]}\nжми ✅ ещё раз через пару минут")
        return _show(tg, mid, rec)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    _note(rec, "⏳")
    if slot and (res["job_id"] or res["http"] == 202):
        st["slots"].setdefault(ccfg.post_profile, []).append(slot[1])
        if res["job_id"]:
            st["jobs"][res["job_id"]] = {"mid": mid, "at": slot[0].timestamp()}
        rec["done"]["post"] = "scheduled"
        _note(rec, "🗓", f"🗓 в очереди: {_when(slot[0])}")
    elif not slot and (res["ok"] or res["pending"]):
        rec["done"]["post"] = "posted"
        _note(rec, "✅", "✅ выложено" + _links(res))
    else:
        rec["done"].pop("post", None)
        rec["try"] += 1
    if res["problems"] or not rec["done"].get("post"):
        _note(rec, "⚠️", "⚠️ " + ("; ".join(res["problems"]) or "сервис не ответил, жми ✅ ещё раз"))
    _show(tg, mid, rec)
    if rec["done"].get("post") == "posted" and ccfg.get("is_other"):
        if res["links"]:
            tg.reply(int(mid), "⏱ сдай в Content Rewards за 30 минут:" + _links(res))
        else:
            tg.reply(int(mid), "⏱ клип вышел, но ссылок сервис пока не дал — возьми их в аккаунтах "
                               "и сдай в Content Rewards за 30 минут")


def _to_channel(cfg, tg, st, m, mid, rec):
    if rec["done"].get("tg") or rec["who"] != "own":
        return
    ch = st.get("channel") or cfg.get("telegram_channel")
    if not ch:
        _note(rec, "⚠️", "⚠️ сделай бота админом своего канала (право «Публикация сообщений») и жми 📣 снова")
        return _show(tg, mid, rec)
    last = st.get("tg_last") or 0
    if time.time() - last < TG_GAP_DAYS * 86400 and not rec.get("tg_sure"):
        rec["tg_sure"] = True
        days = int((time.time() - last) // 86400)
        ago = "сегодня" if days == 0 else ("вчера" if days == 1 else f"{days} дн. назад")
        _note(rec, "⚠️", f"⚠️ в канал уже кидали клип {ago}, уговор — один в неделю. всё равно? жми 📣 ещё раз")
        return _show(tg, mid, rec)
    text = st["captions"].get(mid) or captions.for_telegram(captions.from_message(rec["base"]))
    try:
        tg.video_to(ch, (m.get("video") or m.get("document") or {})["file_id"], text)
    except Exception as e:
        _note(rec, "⚠️", f"⚠️ в канал не ушло: {str(e)[:200]}")
        return _show(tg, mid, rec)
    rec["done"]["tg"], st["tg_last"] = "posted", time.time()
    _note(rec, "⚠️")
    _note(rec, "📣", "📣 в телеге")
    _show(tg, mid, rec)


def _press(cfg, tg, st, cq):
    m = cq.get("message") or {}
    if not m.get("message_id"):
        return
    data = cq.get("data") or ""
    mid, rec = _rec(st, m)
    tg.answer(cq["id"], "принял 👌")
    if data == "skip" and not rec["done"]:
        rec["skip"] = True
        _note(rec, "❌", "❌ мимо")
        _show(tg, mid, rec)
    elif data == "undo" and rec.get("skip"):
        rec["skip"] = False
        _note(rec, "❌")
        _show(tg, mid, rec)
    elif rec.get("skip"):
        return
    elif data == "tg":
        _to_channel(cfg, tg, st, m, mid, rec)
    elif data.startswith("post:"):
        rec["who"] = data[5:] or rec["who"]   # the button itself knows whose clip it is
        _post(cfg, tg, st, m, mid, rec)


# ---- things that arrive without a button press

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


def _caption_reply(tg, st, msg):
    orig = msg.get("reply_to_message") or {}
    text = (msg.get("text") or "").strip()
    if not orig.get("video") or not text or text.startswith("/"):
        return
    mid, rec = _rec(st, orig)
    st["captions"][mid] = text[:300]
    if rec["done"].get("post"):
        tip = "клип уже в работе — эта подпись пойдёт только в 📣" if rec["who"] == "own" else "клип уже выложен"
    else:
        tip = "запомнил подпись 👌 теперь жми ✅" + (" или 📣" if rec["who"] == "own" else "") + " под клипом"
        _note(rec, "✍️ твоя", f"✍️ твоя подпись: {text[:300]}")
        _show(tg, mid, rec)
    tg.reply(msg["message_id"], tip, silent=True)


def _check_jobs(cfg, tg, st):
    """Queued own clips: once their time has passed, show the links (or the problem)."""
    if not cfg.upload_post_key:
        return
    now = time.time()
    for job_id, j in list(st["jobs"].items()):
        if now < j["at"] + 300:
            continue
        res = upload_post.status(cfg.upload_post_key, job_id=job_id)
        unknown = res is None or res["pending"] or not (res["ok"] or res["problems"])
        if unknown and now < j["at"] + 6 * 3600:
            continue   # not out yet — look again on the next run
        st["jobs"].pop(job_id)
        rec = st["msgs"].get(j["mid"])
        if not rec:
            continue
        _note(rec, "🗓")
        if res and res["ok"]:
            rec["done"]["post"] = "posted"
            _note(rec, "✅", "✅ вышло" + _links(res))
        elif not unknown:
            rec["done"].pop("post", None)
            rec["try"] += 1
        if res and res["problems"]:
            _note(rec, "⚠️", "⚠️ " + "; ".join(res["problems"]))
        elif unknown:
            _note(rec, "⚠️", "⚠️ не понял, вышел ли клип — глянь в аккаунтах")
        _show(tg, j["mid"], rec)


def _unstick(tg, st):
    for mid, rec in st["msgs"].items():
        if rec["done"].get("post") == "working" and time.time() - rec.get("at", 0) > 40 * 60:
            rec["done"].pop("post")
            _note(rec, "⏳")
            _note(rec, "⚠️", "⚠️ выкладка зависла — жми ✅ ещё раз")
            _show(tg, mid, rec)


def run(cfg):
    if not cfg.telegram_token or not cfg.telegram_chat:
        log("нужны секреты TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID")
        return
    tg = telegram.Telegram(cfg.telegram_token, cfg.telegram_chat)
    st = _load()
    _unstick(tg, st)
    _check_jobs(cfg, tg, st)
    try:
        updates = tg.updates(st["offset"])
    except Exception as e:
        log(f"Telegram не ответил: {e}")
        _save(st)
        return
    mine = str(cfg.telegram_chat)
    presses = []
    for u in updates:
        st["offset"] = max(st["offset"], int(u["update_id"]) + 1)
        if u.get("my_chat_member"):
            _channel(cfg, tg, st, u["my_chat_member"])
        msg = u.get("message") or {}
        if msg and str((msg.get("chat") or {}).get("id")) == mine:
            _caption_reply(tg, st, msg)
        cq = u.get("callback_query")
        if cq and str(((cq.get("message") or {}).get("chat") or {}).get("id")) == mine:
            presses.append(cq)
    _save(st)   # the offset is kept even if a post below fails
    for cq in presses:
        try:
            _press(cfg, tg, st, cq)
        except Exception as e:
            log(f"кнопка не обработалась: {e}")
        _save(st)
    if presses or updates:
        log(f"обработано: обновлений {len(updates)}, нажатий {len(presses)}")
