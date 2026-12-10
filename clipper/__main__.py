"""python -m clipper check | run | post | file | probe | previews | test-telegram"""
import argparse
import copy
import os
import re
import shutil
import sys
import tempfile
import time
import traceback

from . import config, state
from .util import log


def cmd_check(cfg, args):
    """Which past broadcasts still need clips (own channel + others). Writes todo=<ids>."""
    from . import twitch
    st = state.load()
    todo = []
    if args.vod.strip():   # one link or several, separated by commas or spaces
        for part in re.split(r"[\s,]+", args.vod.strip()):
            vid = twitch.parse_vod_id(part)
            if not vid:
                log(f"не понял, какой это эфир: {part!r}. Нужна ссылка вида twitch.tv/videos/123…")
            elif vid not in todo:
                todo.append(vid)
    else:
        errors = []
        for ch in config.channels(cfg):
            try:
                todo += _new_vods(config.for_channel(cfg, ch), st, twitch, ch)
            except twitch.ListingBlocked as e:
                # Twitch's bot protection, not a broken channel: no alarm every hour, the daily check reports it
                log(f"{ch}: {e}" + (" — без ключа Twitch API (секреты TWITCH_CLIENT_ID, TWITCH_CLIENT_SECRET) "
                                    "новый эфир найду только по ссылке, присланной боту" if not twitch.helix_keys() else ""))
            except Exception as e:  # one broken channel must not stop the others
                log(f"{ch}: не смог проверить эфиры: {e}")
                errors.append(f"{ch}: {str(e)[:200]}")
        # Twitch hiccup or a typo in a nickname: say so at most twice a day, never fail the run
        if errors and time.time() - st.get("check_error_at", 0) > 12 * 3600:
            st["check_error_at"] = time.time()
            try:
                from . import telegram
                telegram.connect(cfg).text("не могу проверить эфиры:\n" + "\n".join(errors)
                                           + "\nпопробую снова через час")
            except Exception:
                pass
        # streams she sent to the bot as a link (state/campaigns.json): each is cut once, as it is
        try:
            from . import campaigns
            for link in campaigns.asked_vods():
                vid = twitch.parse_vod_id(link)
                if vid and vid not in todo and not state.is_finished(st, vid):
                    todo.append(vid)
                    log(f"эфир по ссылке из бота: {vid}")
        except Exception as e:
            log(f"ссылки на эфиры из бота не прочитались: {e}")
        # samples for streamers who might pay for clips: each one's latest stream, once
        for ch in cfg.get("demos") or []:
            if ch == cfg["channel"]:
                continue
            had = st.setdefault("demos", {}).get(ch)
            if had:   # cut once; again only when that try did not finish (the brain was down, a hiccup)
                if not state.is_finished(st, had):
                    if had not in todo:
                        todo.append(had)
                        log(f"демо {ch}: в прошлый раз не вышло — пробую {had} снова")
                    continue
                # a sample with no clip at all is no sample: his other recordings, a few tries
                rec = st["vods"].get(str(had)) or {}
                tries = sum(1 for r in st["vods"].values() if r.get("channel") == ch)
                if rec.get("status") != "done" or rec.get("clips") != 0 or tries >= DEMO_TRIES:
                    continue
                log(f"демо {ch}: с {had} не вышло ни одного клипа — беру другую его запись "
                    f"(попытка {tries + 1} из {DEMO_TRIES})")
            try:
                listed = twitch.list_vods(ch, limit=10 if had else 5)
            except Exception as e:
                log(f"демо {ch}: не смог взять записи ({e})")
                continue
            # casino or betting in his titles: not a streamer to work for (bialkooo 10.12, «!casehug» —
            # the scout did not know that word and the demo was cut for nothing)
            from .scout import gamble_word
            bet = gamble_word(v.get("title") for v in listed)
            if bet:
                log(f"демо {ch}: в названиях его эфиров «{bet}» — реклама казино или ставок, демо не режу")
                continue
            vods = [v for v in listed
                    if not v["recording"] and float(v.get("duration") or 0) >= 20 * 60
                    and not state.is_finished(st, v["id"])]
            if not vods:
                log(f"демо {ch}: нет записей длиннее 20 минут")
                continue
            vid = vods[0]["id"]
            st["demos"][ch] = vid
            if vid.startswith("kick:"):
                st.setdefault("kick_channel", {})[vid] = ch
            todo.append(vid)
            log(f"демо {ch}: режу {vid}")
        # old streams queued to be cut again, more carefully (a few per run, new streams first)
        todo += [v for v in st.get("redo", []) if v not in todo][:3]
        state.save(st)
    log("нарезать:", ", ".join(todo) or "нечего")
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as f:
            f.write(f"todo={','.join(todo)}\n")


def _new_vods(cfg, st, twitch, channel):
    todo = []
    own = channel == cfg["channel"] and not cfg.get("is_other")
    first_run = not any(r.get("channel", cfg["channel"] if own else None) == channel
                        for r in st["vods"].values())
    # campaigns that pay for all of the streamer's content: his older streams too, a few per run
    backlog = bool(cfg.get("is_other") and cfg.get("backlog"))
    old_cap, old_taken = int(cfg.get("backlog_per_run") or 1), 0
    vods = twitch.list_vods(channel, limit=20 if backlog else 5)
    if not vods:
        log(f"{channel}: нет сохранённых эфиров" + (f" — {_vodless(cfg, twitch, channel)}" if own else ""))
    for v in vods:
        rec = st["vods"].get(str(v["id"])) or {}
        if state.is_finished(st, v["id"]) and not (backlog and rec.get("status") == "skipped"):
            continue
        if backlog and rec.get("status") == "skipped" and old_taken >= old_cap:
            continue
        if v["recording"]:
            log(f"{channel} {v['id']} ещё идёт — нарежу после конца эфира")
            continue
        info = twitch.vod_info(v["id"])
        if info.get("is_live"):
            log(f"{channel} {v['id']} ещё идёт — нарежу после конца эфира")
            continue
        ended = (info.get("timestamp") or 0) + (info.get("duration") or 0)
        if ended and time.time() - ended > float(cfg.max_vod_age_hours) * 3600:
            if backlog and old_taken < old_cap:
                old_taken += 1
                log(f"{channel} {v['id']}: старая запись — режу, кампания берёт весь его контент")
            else:
                if rec.get("status") != "skipped":
                    state.mark(st, v["id"], "skipped", title=(info.get("title") or "")[:80], channel=channel)
                    log(f"{channel} {v['id']} старше {cfg.max_vod_age_hours} ч — "
                        + ("дойду до неё в следующие запуски" if backlog else "пропускаю"))
                continue
        todo.append(v["id"])
        if v["id"].startswith("kick:"):   # yt-dlp does not say the Kick channel the way we name it
            st.setdefault("kick_channel", {})[v["id"]] = channel
        if first_run:
            break   # first time we see this channel: only its newest stream, no backlog
    return todo


def _vodless(cfg, twitch, channel):
    """Her channel has no recordings: say whether there simply was no stream lately, or there was one
    and Twitch kept no recording (then «Сохранять прошлые трансляции» is off)."""
    if channel.startswith("kick:"):
        return "проверь, что записи эфиров включены"
    lb = twitch.last_broadcast(channel)
    if not lb.get("at"):
        return ("проверь, что в Twitch включено «Сохранять прошлые трансляции»"
                + (f" (когда был эфир, Twitch не сказал: {lb['error']})" if lb.get("error") else ""))
    import datetime as dt
    when = dt.datetime.fromtimestamp(lb["at"], dt.timezone.utc).strftime("%d.%m %H:%M UTC")
    hours = (time.time() - lb["at"]) / 3600
    if lb.get("live"):
        return f"эфир идёт с {when}, а запись не пишется — в Twitch выключено «Сохранять прошлые трансляции»"
    if hours <= 7 * 24:   # Twitch keeps recordings at least a week
        return f"последний эфир {when}, а записи нет — в Twitch выключено «Сохранять прошлые трансляции»"
    return f"последний эфир {when} ({int(hours // 24)} дн. назад), его запись Twitch уже удалил"


BRAIN_GIVE_UP_H = 72   # a campaign / demo stream the brain could not score for this long is dropped
DEMO_TRIES = 3         # a demo that gave no clip (a quiet stream) moves on to his other recordings, this many in all


def _quota_reset():
    """Gemini's free daily quota starts over at midnight Pacific time."""
    import datetime as dt
    from zoneinfo import ZoneInfo
    now = dt.datetime.now(ZoneInfo("America/Los_Angeles"))
    return (now + dt.timedelta(days=1)).replace(hour=0, minute=10, second=0, microsecond=0).timestamp()


def cmd_run(cfg, args):
    from . import chat, llm, pipeline, telegram, twitch
    ids = [twitch.parse_vod_id(x) for x in args.vods.split(",") if x.strip()]
    ids = [x for x in ids if x]
    if not ids:
        log("нечего нарезать")
        return
    st = state.load()
    tg = telegram.connect(cfg)
    started = time.time()
    if st.get("gemini_ok") and not cfg.get("gemini_model"):   # the free model that answered last time goes first
        cfg["gemini_model"] = st["gemini_ok"]

    def drop_redo(vid):
        if vid in st.get("redo", []):
            st["redo"].remove(vid)

    for vid in ids:
        quiet = str(vid).startswith("kick:")   # someone else's stream: its hiccups are not hers to read
        if time.time() - started > 150 * 60:   # leave the rest for the next hourly run
            log(f"уже 2,5 часа в работе — {vid} и дальше нарежу в следующий запуск")
            break
        safe = re.sub(r"[^\w.-]+", "_", vid)   # Kick ids look like kick:nick/uuid — not a file name
        work = tempfile.mkdtemp(prefix=f"vod{safe}_")
        channel = None
        try:
            log(f"=== эфир {vid} ===")
            redo = vid in st.get("redo", [])
            try:
                info = twitch.vod_info(vid)
            except Exception as e:
                gone = any(w in str(e).lower() for w in ("does not exist", "404", "not available", "unavailable"))
                if redo and gone:   # Twitch keeps streams only a week, nothing to re-cut
                    log(f"эфира {vid} на Twitch уже нет — убираю из перерезки")
                    drop_redo(vid)
                    state.mark(st, vid, "done", note="удалён на Twitch")
                    continue
                raise
            if info.get("is_live"):
                log("эфир ещё идёт — пропускаю")
                continue
            channel = str(info.get("uploader_id") or "").lower()
            if vid.startswith("kick:"):
                channel = (st.get("kick_channel", {}).get(vid)
                           or ("kick:" + vid[5:].split("/")[0] if "/" in vid else f"kick:{info.get('channel') or channel}")).lower()
            ccfg = config.for_channel(cfg, channel)
            if ccfg.get("demo"):   # the newest sample of this streamer (a re-cut by hand counts too)
                st.setdefault("demos", {})[channel] = vid
            quiet = quiet or bool(ccfg.get("is_other"))
            if ccfg.get("is_other"):
                log(f"чужой канал {channel}: свои настройки кампании")
                wait = float(st.get("brain_wait") or 0)
                if time.time() < wait and not llm._STATE.get("answered"):
                    # the brain is out (free quota spent or overloaded): don't download for nothing,
                    # the stream stays in line and no try is used up
                    log(f"мозг недоступен до {time.strftime('%d.%m %H:%M', time.gmtime(wait))} UTC — "
                        f"{vid} нарежу после")
                    continue
            if redo:   # a careful second pass over an old stream
                ccfg = config.Cfg(copy.deepcopy(dict(ccfg)))
                ccfg["thorough"] = True
                ccfg["label"] = "♻️ старый эфир заново, тщательнее\n" + ccfg.get("label", "")
                log("перерезка: тщательный режим")
            src = pipeline.TwitchSource(vid, info, work, int(ccfg.video_max_height))
            raw = twitch.download_audio(vid, work)
            chat_path = twitch.download_chat(vid, os.path.join(work, "chat.json"))
            comments = chat.load(chat_path) if chat_path else []
            res = pipeline.process(src, raw, comments, ccfg, tg, st,
                                   os.path.join(args.out, safe), work)
            state.mark(st, vid, "done", clips=len(res), title=src.title[:80], channel=channel)
            drop_redo(vid)
        except pipeline.BrainDown as e:
            # someone else's stream: no clips without the brain's scores — the next runs try again
            rec = st["vods"].get(str(vid)) or {}
            tries = int(rec.get("brain_tries") or 0) + 1
            first = float(rec.get("brain_first") or time.time())
            extra = {"channel": channel} if channel else {}
            # free daily quota spent: nothing before it starts over; overloaded: give it half an hour
            st["brain_wait"] = _quota_reset() if llm._STATE.get("quota") else time.time() + 30 * 60
            if time.time() - first > BRAIN_GIVE_UP_H * 3600:
                state.mark(st, vid, "failed", error=str(e)[:300], brain_tries=tries, brain_first=first, **extra)
                log(f"{vid}: мозг не смог оценить этот эфир за {BRAIN_GIVE_UP_H} ч ({tries} попыток) — бросаю")
            else:
                state.mark(st, vid, "retry", note=str(e)[:200], brain_tries=tries, brain_first=first, **extra)
                log(f"{vid}: {e} (попытка {tries}, жду до {BRAIN_GIVE_UP_H} ч)")
        except Exception as e:
            traceback.print_exc()
            rec = state.mark(st, vid, "error", error=str(e)[:300])
            if rec["status"] == "failed":
                drop_redo(vid)
            msg = f"не вышло нарезать эфир {vid}: {str(e)[:300]}"
            msg += "\nпопробую ещё раз через час" if rec["status"] == "error" else "\nсдаюсь после 3 попыток"
            if quiet:
                log("чужой эфир — ей не пишу, разберётся ежедневная проверка")
            else:
                try:
                    tg.text(msg)
                except Exception:
                    pass
        finally:
            if llm._STATE.get("ok"):
                st["gemini_ok"] = llm._STATE["ok"]
            if llm._STATE.get("answered"):   # the brain is back
                st.pop("brain_wait", None)
            state.save(st)
            shutil.rmtree(work, ignore_errors=True)


def cmd_file(cfg, args):
    from . import chat, pipeline, telegram
    if not os.path.exists(args.path):
        log(f"нет файла {args.path}")
        sys.exit(1)
    st = state.load()
    tg = telegram.connect(cfg) if not args.no_telegram else telegram.Telegram("", "")
    work = tempfile.mkdtemp(prefix="file_")
    try:
        src = pipeline.FileSource(os.path.abspath(args.path), work)
        raw = src.extract_audio()
        comments = chat.load(args.chat) if args.chat else []
        name = os.path.splitext(os.path.basename(args.path))[0]
        pipeline.process(src, raw, comments, cfg, tg, st, os.path.join(args.out, name), work)
        state.save(st)
    finally:
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
        else:
            log(f"рабочая папка: {work}")


def cmd_post(cfg, args):
    from . import poster
    if args.stage in ("prepare", "all"):
        deploy = poster.prepare(cfg, args.site)
        if args.github_output:
            with open(args.github_output, "a") as f:
                f.write(f"deploy={'1' if deploy else '0'}\n")
    if args.stage in ("publish", "all"):
        poster.publish(cfg, args.pages_url or os.environ.get("PAGES_URL", ""))


def cmd_probe(cfg, args):
    """Check that a source works (Twitch or Kick channel / VOD) without sending anything.
    Target "gemini" checks the free brain instead."""
    from . import kick, twitch
    t = args.target.strip()
    if t.lower() in ("gemini", "llm", "мозг"):
        from . import llm
        if not cfg.get("gemini_key"):
            log("секрета GEMINI_API_KEY нет")
            sys.exit(1)
        log("модели: " + ", ".join(llm.gemini_models(cfg)[:6]))
        out = llm._call(cfg, "Reply with JSON only.", 'Return {"ok": true, "word": "<one funny russian word>"}', 200)
        log(f"ответ: {out.strip()[:200]} — мозг работает ({llm.gemini_models(cfg)[0]})")
        # the real scoring request (answer shape, room for thinking) on a few made-up moments
        from . import config as _c

        def fake(lines):
            return [{"id": i, "win": (0.0, 40.0), "t": 30.0, "loud_db": loud, "marked": False, "chat_lines": [],
                     "segs": [{"start": 2.0 + 9 * k, "end": 10.0 + 9 * k, "text": s} for k, s in enumerate(said)]}
                    for i, (said, loud) in enumerate(lines)]
        tests = [
            # 40 moments, like one real batch: the answer's shape has to be served at full size
            ("кампания", _c.for_channel(cfg, "kick:fullyhoodrich"), fake([
                (["so you want a car loan right", "they look at your auto loan score not your regular score",
                  "first time buyer with no money down that's high risk for them", "put 10k down and they work with you"], 7.5),
                (["hold on chat let me fix the mic", "can y'all hear me now", "alright we good"], 4.0),
                (["bro i paid off a collection and my score went down", "nobody told me about pay for delete",
                  "get that letter in writing before you pay a dime", "that's the whole game right there"], 9.0)] * 13
                + [(["ok chat that's it for today", "see y'all tomorrow"], 2.0)])),
            ("свой", cfg, fake([
                (["так поехали на миссию", "ну и куда он поехал", "стой стой стой", "он меня просто бросил посреди трассы"], 11.0),
                (["так сейчас настройки звука поправлю", "ну вот вроде нормально"], 3.0),
                (["смотри как я сейчас прыгну", "ааа нет нет нет", "я в воде я утонул ахахах"], 14.0)])),
        ]
        for name, c, cands in tests:
            t0 = time.time()
            got = llm.rank(c, cands, c.clip_min_sec, c.clip_max_sec)
            log(f"оценка ({name}): {len(got or {})} из {len(cands)} за {time.time() - t0:.0f} с, "
                f"схема ответа {'не принята' if llm._STATE.get('no_schema') else 'работает'}, {llm._why_short()}")
            for k, v in sorted((got or {}).items())[:4]:
                log(f"  {k}: {v['score']:.0f} «{v['hook']}» {v['start']:.0f}-{v['end']:.0f} с · {v['why']}"
                    f" · {v['cap_ru'] or v['cap_en']}")
        return
    if t.lower() in ("подписи", "captions"):   # how the brain captions real clips (no posting)
        from . import captions, config as _c, llm
        samples = [
            ("задушила посмотри как она мочится нормально вообще ты видел? ты видел? это вообще люто фу-ка "
             "она пиздится хорошо прям тебе и болевой и туда и сюда", "нпс-девушка жёстко дерётся на улице"),
            ("ну всё побежал мальчик побежал вот и код так стеклянные мерные стаканы горелки чипсы", "разбирает лабораторию"),
            ("да давай да давай блять в смысле подход провален я же сделал", "миссию засчитали проваленной"),
        ]
        for said, why in samples:
            caps = llm.post_caption(cfg, said, why) or {}
            text = captions.compose(cfg, caps.get("cap_ru"), caps.get("cap_en"), [], [], 0)
            log(f"свой клип: «{said[:50]}…» → {text}" + (" (похоже на цитату!)" if captions.looks_quoted(text, said) else ""))
        h = _c.for_channel(cfg, "kick:fullyhoodrich")
        said = "so basically you call the collection agency and you ask them for a pay for delete letter in writing before you pay a dime"
        caps = llm.post_caption(h, said, "совет: удаление долга после оплаты") or {}
        log(f"кампания: → {captions.compose(h, None, caps.get('cap_en'), [], [], 0)}")
        return
    vid = twitch.parse_vod_id(t)
    if not vid:
        ch = ("kick:" + kick.channels_in(t)[0]) if "kick.com" in t.lower() else t.rstrip("/").split("/")[-1].lower()
        if ch.startswith("kick:"):   # show what Kick's API gives, to see which fields can be relied on
            import json as _json
            js = kick._get_json(f"https://kick.com/api/v2/channels/{ch[5:]}/videos")
            items = js if isinstance(js, list) else (js.get("data") or [])
            log("kick item: " + _json.dumps(items[:1], ensure_ascii=False)[:300])
            log("ссылки на видео в списке: " + ", ".join(
                f"{((it.get('video') or {}).get('uuid') or '?')[:8]}={'есть' if it.get('source') else 'нет'}" for it in items[:6]))
            done_items = [it for it in items if not it.get("is_live") and (it.get("video") or {}).get("uuid")]
            if done_items:
                _probe_kick_sources(ch[5:], done_items[0]["video"]["uuid"])
        else:   # Twitch: both ways of listing, to see which one works today
            if twitch.helix_keys():
                try:
                    hv = twitch.helix_vods(ch, 5)
                    log(f"Twitch API: эфиров {len(hv)}: " + ", ".join(
                        f"{v['id']} ({int(v['duration'] // 60)} мин{', идёт' if v['recording'] else ''})" for v in hv))
                except Exception as e:
                    log(f"Twitch API: {e}")
            else:
                log("ключа Twitch API нет (секреты TWITCH_CLIENT_ID, TWITCH_CLIENT_SECRET)")
            try:
                yv = twitch._ytdlp_vods(ch, 5)
                log(f"yt-dlp: эфиров {len(yv)}" + ("" if yv else
                                                  f"; Twitch ответил: {twitch.listing_problem(ch) or 'список пуст'}"))
            except Exception as e:
                log(f"yt-dlp: {e}")
            lb = twitch.last_broadcast(ch)
            if lb.get("at"):
                import datetime as dt
                log("последний эфир: " + dt.datetime.fromtimestamp(lb["at"], dt.timezone.utc).strftime("%d.%m %H:%M UTC")
                    + f" «{lb.get('title', '')[:60]}»" + (", идёт сейчас" if lb.get("live") else ""))
            else:
                log(f"последний эфир: Twitch не сказал ({lb.get('error') or 'пусто'})")
        try:
            vods = twitch.list_vods(ch, 5)
        except twitch.ListingBlocked as e:
            log(f"{ch}: {e}")
            return
        log(f"{ch}: эфиров {len(vods)}: " + ", ".join(
            f"{v['id']} ({int(v['duration'] // 60)} мин{', идёт' if v['recording'] else ''})" for v in vods))
        vods = [v for v in vods if not v["recording"]]
        if not vods:
            return
        vid = vods[0]["id"]
    info = twitch.vod_info(vid)
    log(f"{vid}: «{info.get('title')}», {int((info.get('duration') or 0) // 60)} мин, "
        f"uploader_id={info.get('uploader_id')} channel={info.get('channel')}, форматов {len(info.get('formats') or [])}")
    f = twitch.pick_video_format(info, 1080)
    log(f"видео: {f.get('height')}p {f.get('protocol')}")
    work = tempfile.mkdtemp()
    p = os.path.join(work, "probe.ts")
    mid = max(60.0, float(info.get("duration") or 600) / 2)
    if str(vid).startswith("kick:"):   # the way the bot takes Kick pieces (ffmpeg seeking hangs on an ad)
        from . import kick
        kick.download_piece(f["url"], mid, 10, p)
    else:
        twitch.download_piece(f["url"], mid, 10, p)
    log(f"кусок 10 с скачался: {os.path.getsize(p) // 1024} КБ")
    auds = [x for x in info.get("formats") or [] if x.get("vcodec") in (None, "none")]
    log(f"отдельных аудиодорожек: {len(auds)}; источник работает")
    if str(vid).startswith("kick:") or os.environ.get("PROBE_ALIGN"):
        _probe_align(vid, info, work)


def _probe_kick_sources(slug, uuid):
    """Does Kick's player API give the playlist? New list, its ids, the playlist itself, and the old id."""
    import json as _json
    import requests
    from . import kick
    try:
        web = kick.web_videos(slug)
        log(f"  новый список: {len(web)} записей; ключи {sorted(web[0])[:16] if web else '-'}")
        for it in web[:8]:   # titles and categories too: a casino or a co-watching channel shows at once
            e = kick._web_entry(it)
            cat = it.get("category")
            cat = (cat.get("name") if isinstance(cat, dict) else cat) or "?"
            day = time.strftime("%d.%m", time.gmtime(e["start"])) if e["start"] else "?"
            log(f"    {e['uuid']} {day} {int(e['duration'] // 60)} мин {e['status'] or '?'}{' идёт' if e['live'] else ''}"
                f" · {cat} · «{e['title'][:70]}»")
        first = next((kick._web_entry(it) for it in web if not it.get("is_live")), None)
        if first:
            url = kick.playback_url(first["uuid"])
            log(f"  плеер по новому id: {'ссылка есть — ' + url.split('/')[2] if url else 'ссылки нет'}")
            if url:
                txt = requests.get(url, timeout=30).text
                log(f"  плейлист: вариантов {txt.count('#EXT-X-STREAM-INF')}, сегментов {txt.count('#EXTINF')}")
    except Exception as e:
        log(f"  новый список/плеер: {e}")
    try:
        url = kick.playback_url(uuid)
        log(f"  плеер по старому id {uuid[:8]}: {'ссылка есть' if url else 'ссылки нет'}")
    except Exception as e:
        log(f"  плеер по старому id {uuid[:8]}: {e}")


def _probe_align(vid, info, work):
    """Subtitle sync check: does a piece cut from the video sit where the full-stream audio says?"""
    import numpy as np
    from . import audio, twitch
    from .util import run, stream_starts
    raw = audio.load_raw(twitch.download_audio(vid, work))
    dur = float(info.get("duration") or 0)
    log(f"звук целиком: {audio.duration(raw):.1f} с, по данным эфира {dur:.1f} с")
    fmts = [f for f in info.get("formats") or [] if f.get("height")]
    high = twitch.pick_video_format(info, 1080)
    low = min(fmts, key=lambda f: (f["height"], f.get("tbr") or 0))
    import requests
    from urllib.parse import urljoin
    segs, t, disc = [], 0.0, []
    for line in requests.get(low["url"], timeout=30).text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            d = float(line[8:].split(",")[0])
        elif line.startswith("#EXT-X-DISCONTINUITY"):
            disc.append(round(t, 1))
        elif line and not line.startswith("#"):
            segs.append((t, d, urljoin(low["url"], line)))
            t += d
    log(f"плейлист {low.get('height')}p: сегментов {len(segs)}, сумма {t:.1f} с, разрывов {len(disc)}: {disc[:12]}")
    if str(vid).startswith("kick:"):   # the bot's own list: inserted ads left out
        from . import kick
        segs = kick.segments(low["url"])[0]
        log(f"  без вставок: сегментов {len(segs)}, сумма {sum(s[1] for s in segs):.1f} с")
    for start in (600.0, 1037.0, max(60.0, dur * 0.8)):
        k = max(i for i, sg in enumerate(segs) if sg[0] <= start)
        p = os.path.join(work, f"direct_{int(start)}.ts")
        with open(p, "wb") as fh:
            for sg in segs[k:k + 6]:
                fh.write(requests.get(sg[2], timeout=60).content)
        pcm = run(["ffmpeg", "-v", "error", "-i", p, "-t", "12", "-vn", "-ac", "1", "-ar", "16000",
                   "-f", "s16le", "-"], binary=True, timeout=120).stdout
        seg = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
        got, conf = audio.align(seg, raw, segs[k][0], search=300.0)
        log(f"  сегменты напрямую с {segs[k][0]:.1f} с: в звуке эфира на {got:.2f} (сдвиг {got - segs[k][0]:+.2f} с), conf {conf:.2f}")
    if str(vid).startswith("kick:"):   # a piece exactly the way the bot cuts it: 1080p list vs the sound
        from . import kick
        hsegs = kick.segments(high["url"])[0]
        for start in (600.0, max(60.0, dur * 0.8)):
            k = max(i for i, sg in enumerate(hsegs) if sg[0] <= start)
            p = os.path.join(work, f"kp_{int(start)}.ts")
            try:
                kick.download_piece(high["url"], start, 12, p)
                pcm = run(["ffmpeg", "-v", "error", "-i", p, "-t", "12", "-vn", "-ac", "1", "-ar", "16000",
                           "-f", "s16le", "-"], binary=True, timeout=120).stdout
                seg = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
                got, conf = audio.align(seg, raw, hsegs[k][0], search=240.0)
                log(f"  кусок как у бота (1080p) с {hsegs[k][0]:.1f} с: в звуке на {got:.2f} "
                    f"(сдвиг {got - hsegs[k][0]:+.2f} с), conf {conf:.2f}")
            except Exception as e:
                log(f"  кусок как у бота с {start:.0f} с: {e}")
        return   # ffmpeg's own seeking below is not what the bot does on Kick, and it hangs on an ad
    for start in (245.0, 600.0, 1037.0, max(60.0, dur * 0.8)):
        for name, f in (("1080p", high), (f"{low.get('height')}p", low)):
            p = os.path.join(work, f"al_{int(start)}.ts")
            try:
                twitch.download_piece(f["url"], start, 20, p)
                f_st, _v, a_st = stream_starts(p)
                pcm = run(["ffmpeg", "-v", "error", "-i", p, "-t", "12", "-vn", "-ac", "1", "-ar", "16000",
                           "-f", "s16le", "-"], binary=True, timeout=120).stdout
                seg = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
                got, conf = audio.align(seg, raw, start, search=240.0)
                log(f"  {name} с {start:.0f} с: нашёлся на {got:.2f} (сдвиг {got - start:+.2f} с), "
                    f"conf {conf:.2f}, начало файла {f_st}, звука {a_st}, звук {len(seg) / 16000:.1f} с")
            except Exception as e:
                log(f"  {name} с {start:.0f} с: {e}")


def cmd_test_telegram(cfg, args):
    from . import telegram
    tg = telegram.connect(cfg)
    if tg.enabled:
        tg.text("бот на связи ✅ после эфира сюда придут клипы")
        log("сообщение отправлено")
    else:
        sys.exit(1)


def main():
    ap = argparse.ArgumentParser(prog="clipper", description="автонарезка клипов с Twitch")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("check")
    p.add_argument("--vod", default="")
    p.add_argument("--github-output", default="")
    p = sub.add_parser("run")
    p.add_argument("--vods", default="")
    p.add_argument("--out", default="clips")
    p = sub.add_parser("file")
    p.add_argument("path")
    p.add_argument("--chat", default="")
    p.add_argument("--out", default="clips")
    p.add_argument("--no-telegram", action="store_true")
    p.add_argument("--keep", action="store_true")
    pr = sub.add_parser("probe")
    pr.add_argument("target")
    p = sub.add_parser("post")
    p.add_argument("--stage", choices=["prepare", "publish", "all"], default="all")
    p.add_argument("--site", default="site")
    p.add_argument("--pages-url", default="")
    p.add_argument("--github-output", default="")
    sub.add_parser("test-telegram")
    sub.add_parser("reposts")
    p = sub.add_parser("previews")
    p.add_argument("src")
    p.add_argument("dst")
    p = sub.add_parser("scout")
    p.add_argument("dst")
    args = ap.parse_args()
    if args.cmd == "previews":   # pictures only, no config or secrets needed
        from . import preview
        preview.make(args.src, args.dst)
        return
    if args.cmd == "scout":      # streamers who might pay for clips
        from . import scout
        scout.run(args.dst)
        return
    cfg = config.load()
    if args.cmd == "reposts":
        from . import reposts
        reposts.run(cfg)
        return
    {"check": cmd_check, "run": cmd_run, "post": cmd_post, "file": cmd_file, "probe": cmd_probe,
     "test-telegram": cmd_test_telegram}[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
