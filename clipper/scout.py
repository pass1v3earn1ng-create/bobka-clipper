"""Who could pay for clips: live streams by language with a modest audience → a list of leads.
python -m clipper scout <out dir>  (runs in scout.yml; the list goes to the "scout" branch)."""
import json
import os
import re
import time

import requests

GQL = "https://gql.twitch.tv/gql"
CID = "kimne78kx3ncx6brgo4mv6wki5h1ko"   # Twitch's own web client id, public
LANGS = ("RU", "UK", "PL")
MIN_V, MAX_V = 15, 400          # small enough to want help, big enough to pay a little

Q_STREAMS = """query($first: Int!, $after: Cursor, $langs: [Language!]) {
  streams(first: $first, after: $after, options: {languages: $langs, sort: VIEWER_COUNT}) {
    edges { cursor node { viewersCount title game { name }
      broadcaster { login displayName followers { totalCount } } } }
    pageInfo { hasNextPage }
  }
}"""

Q_USER = """query($login: String!) {
  user(login: $login) {
    channel { socialMedias { name url } }
    videos(first: 5, type: ARCHIVE, sort: TIME) { edges { node { createdAt lengthSeconds } } }
  }
}"""


def _gql(query, variables):
    r = requests.post(GQL, json={"query": query, "variables": variables}, timeout=30,
                      headers={"Client-ID": CID, "User-Agent": "Mozilla/5.0"})
    js = r.json()
    if isinstance(js, dict) and js.get("errors"):
        raise RuntimeError(js["errors"][0].get("message") or str(js["errors"])[:200])
    return js["data"]


def twitch_leads(lang, pages=60):
    out, after = [], None
    for _ in range(pages):
        data = _gql(Q_STREAMS, {"first": 30, "after": after, "langs": [lang]})   # Twitch allows 30 a page
        edges = ((data or {}).get("streams") or {}).get("edges") or []
        if not edges:
            break
        for e in edges:
            n = e["node"] or {}
            b = n.get("broadcaster") or {}
            v = int(n.get("viewersCount") or 0)
            if MIN_V <= v <= MAX_V and b.get("login"):
                out.append({"platform": "twitch", "lang": lang.lower(), "login": b["login"],
                            "name": b.get("displayName") or b["login"], "viewers": v,
                            "followers": ((b.get("followers") or {}).get("totalCount")),
                            "game": ((n.get("game") or {}).get("name") or ""), "title": (n.get("title") or "")[:90],
                            "url": f"https://twitch.tv/{b['login']}"})
        after = edges[-1].get("cursor")
        last_v = int((edges[-1]["node"] or {}).get("viewersCount") or 0)
        if last_v < MIN_V or not ((data["streams"].get("pageInfo") or {}).get("hasNextPage")) or not after:
            break
        time.sleep(0.3)
    return out


def helix_leads(lang, pages=10):
    """The same list through Twitch's official API (secrets TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET):
    the web endpoint above now answers «failed integrity check»."""
    from . import twitch
    out, after = [], None
    for _ in range(pages):
        params = {"language": lang.lower(), "first": 100}
        if after:
            params["after"] = after
        js = twitch.helix("streams", params)
        data = js.get("data") or []
        for s in data:
            v = int(s.get("viewer_count") or 0)
            login = s.get("user_login")
            if MIN_V <= v <= MAX_V and login:
                out.append({"platform": "twitch", "lang": lang.lower(), "login": login, "uid": s.get("user_id"),
                            "name": s.get("user_name") or login, "viewers": v, "followers": None,
                            "game": s.get("game_name") or "", "title": (s.get("title") or "")[:90],
                            "url": f"https://twitch.tv/{login}",
                            "thumb": str(s.get("thumbnail_url") or "").replace("{width}", "640").replace("{height}", "360")})
        after = (js.get("pagination") or {}).get("cursor")
        if not data or not after or int(data[-1].get("viewer_count") or 0) < MIN_V:
            break
        time.sleep(0.2)
    return out


def enrich(lead):
    """Their socials (TikTok/YouTube already there?) and how often they stream."""
    if lead.get("uid"):   # found through the official API: it gives the streams, not the socials
        from . import twitch
        try:
            vids = twitch.helix("videos", {"user_id": lead["uid"], "type": "archive", "first": 5}).get("data") or []
        except Exception as e:
            lead["note"] = f"нет данных: {e}"[:80]
            return lead
        lead["vods"] = len(vids)
        lead["last_vod"] = (vids[0].get("created_at") or "")[:10] if vids else ""
        return lead
    try:
        u = (_gql(Q_USER, {"login": lead["login"]}) or {}).get("user") or {}
    except Exception as e:
        lead["note"] = f"нет данных: {e}"[:80]
        return lead
    socials = ((u.get("channel") or {}).get("socialMedias") or [])
    lead["socials"] = {s.get("name", "").lower(): s.get("url") for s in socials if s.get("url")}
    vids = [e["node"] for e in ((u.get("videos") or {}).get("edges") or []) if e.get("node")]
    lead["vods"] = len(vids)
    lead["last_vod"] = (vids[0].get("createdAt") or "")[:10] if vids else ""
    return lead


def kick_enrich(lead):
    """Kick: his last recordings — how many anyone can open (sub-only ones the bot cannot cut), and whether
    casino shows up among them: xn0rth (05.12) was in GTA live, but 5 of his last 8 streams were «Slots & Casino»."""
    from . import kick
    try:
        vids = kick.web_videos(lead["login"])[:10]
    except Exception as e:
        lead["note"] = f"нет данных: {e}"[:80]
        return lead
    cats, titles, open_ = [], [], []
    for v in vids:
        c = v.get("category")
        cats.append(str((c.get("name") if isinstance(c, dict) else c) or "").lower())
        titles.append(str(v.get("title") or v.get("session_title") or "").lower())
        if str(v.get("status") or "public").lower() == "public":
            open_.append(v)
    lead["vods"] = len(open_)
    if open_:
        start = kick._web_entry(open_[0])["start"]
        lead["last_vod"] = time.strftime("%Y-%m-%d", time.gmtime(start)) if start else ""
    lead["gamble"] = (any(w in c for c in cats for w in NOT_FOR_US)
                      or any(_gamble_in(t) for t in titles))
    try:   # where to send him the demo: his instagram / discord from the About tab (Twitch leads have them already)
        lead["socials"] = kick.socials(lead["login"]) or lead.get("socials") or {}
    except Exception:
        pass
    return lead


NOT_FOR_US = ("casino", "slots", "poker", "gambling", "betting", "roulette", "blackjack")
RERUN = ("24/7", "24\\7", "24-7", "rerun", "повтор", "запис")
# casino under "Just Chatting" (seen 03.12: «КАЗИНО», «лудоман», «бездеп»; 07.12: «денёк на стейк» in GTA 6)
# case openings and bookmakers advertised in the title are casino too (bialkooo 10.12: «#REKLAMA !casehug KOD: …»,
# vaniszek1916 09.12 and yom1s 05.12: «!g4» — G4Skins)
GAMBLE_TITLE = ("казино", "casino", "лудоман", "stake", "стейк", "слоты", "бездеп", "кешбек", "кэшбек", "фриспин",
                "заносим", "tonplay",
                "casehug", "keydrop", "key-drop", "hellcase", "g4skin", "!g4", "farmskins", "datdrop", "csgoroll",
                "skinclub", "clash.gg", "csgoempire", "gamdom", "roobet", "rollbit", "bc.game", "duelbits", "packdraw",
                "hypedrop", "csfail", "cs.fail", "ggdrop", "forcedrop", "csgorun", "easydrop", "bulldrop",
                # makito 11.12: «!csgoskins» is csgoskins.gg — case battles on stream, not a price list as thought on 07.12
                "csgoskins", "case battle", "casebattle", "кейс батл", "кейс-батл",
                "открытие кейсов", "открываю кейсы", "otwieranie skrzynek", "otwieram skrzynki",
                "1xbet", "parimatch", "vavada", "melbet", "fonbet", "winline", "betboom", "favbet", "pokerdom",
                "superbet", "betclic", "lvbet", "betfan", "totalbet", "bukmacher", "букмекер",
                # kirpichtv 11.12: «105k dep ЛОВИМ МАКСВИН» passed as clean — slots slang
                "максвин", "maxwin", "додеп", "додэп", "бонусбай", "бонус бай",
                "bonus buy", "bonusbuy", "депаю", "депнул", "депаем",
                # 14.12: decoyjke «Розыгрыши бонусок + микролудка», kalashburmaldash228 — «лудка», «бурмалда» are casino slang
                "лудк", "бурмалд", "burmald", "бонуск")
# casino in the channel name itself (sweet-casino 12.12, kalashburmaldash228 14.12): only unmistakable words here,
# a nickname is too short for the slang above
GAMBLE_LOGIN = ("casino", "kazino", "burmald", "slots", "ludoman")
# short slang only as a whole word: «dep» / «деп» (deposit) — not inside «depresja», «депутат»; «max win», not «max winter»
GAMBLE_WORD_RE = re.compile(r"(?<![a-zа-яё])(dep|деп|дэп|max win|макс вин)(?![a-zа-яё])")


def _gamble_in(t):
    """The casino or betting word in one title (any case), '' when there is none."""
    t = str(t or "").lower()
    for w in GAMBLE_TITLE:
        if w in t:
            return w
    m = GAMBLE_WORD_RE.search(t)
    return m.group(1) if m else ""


def gamble_word(titles):
    """The first casino or betting word in these stream titles, '' when there is none."""
    for t in titles:
        w = _gamble_in(t)
        if w:
            return w
    return ""
# watching TV, films, anime: the footage on such clips belongs to someone else (juli_storm 04.12: a TV show)
WATCHING = ("дивимось", "дивимося", "смотрим", "oglądamy", "фильм", "фільм", "сериал", "серіал", "аниме",
            "аніме", "анімезал", "шоу", "кохання на виживання", "реакция на", "реакція на", "watchparty",
            "watch party",
            # 14.12: top4uuuk «ТОХА СМОТРИТ ДЕТЕКТОР ЛЖИ» — one person watching is a watch-along too
            # (not «смотрю»: zadrot100lvl «СМОТРЮ ВПЕРВЫЕ … ПРОХОЖДЕНИЕ SILENT HILL 2» plays the game himself)
            "смотрит")


def _fits(x):
    """No gambling streams (her rule), no 24/7 reruns, no watch-alongs."""
    game, title = x.get("game", "").lower(), x.get("title", "").lower()
    login = str(x.get("login") or "").lower()
    return (not any(w in game for w in NOT_FOR_US) and not any(w in title for w in RERUN)
            and not _gamble_in(title) and not any(w in login for w in GAMBLE_LOGIN)
            and not any(w in title for w in WATCHING))


def _thumb(it):
    """The live picture of a stream in Kick's lists, however it is packed."""
    for k in ("thumbnail", "thumbnail_url", "thumb"):
        v = it.get(k) if isinstance(it, dict) else None
        if isinstance(v, dict):
            v = v.get("url") or v.get("src") or next(
                (x for x in v.values() if isinstance(x, str) and x.startswith("http")), None)
        if isinstance(v, str) and v.startswith("http"):
            return v.split(" ")[0]
    return ""


def cam_check(leads, limit=80):
    """Is the streamer's face on the stream? One live picture each, the bot's own face detector.
    A demo without a face never passes (03-04.12: 4 of 7 demo streamers had no webcam)."""
    try:
        import cv2
        import numpy as np
        from . import facecam
    except Exception as e:
        print(f"вебка: проверка недоступна ({e})")
        return
    from . import kick
    for x in leads[:limit]:
        url = x.get("thumb") or ""
        if not url and x["platform"] == "kick":
            try:
                live = (kick._get_json(f"https://kick.com/api/v2/channels/{x['login']}") or {}).get("livestream") or {}
                url = _thumb(live)
            except Exception:
                url = ""
        if not url:
            continue
        try:
            r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
            img = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR) if r.status_code == 200 else None
            if img is None:
                continue
            W = img.shape[1]
            faces = facecam._faces([img])
            x["cam"] = any(f[3] >= 0.04 * W and f[5] >= 0.75 for f in faces)
        except Exception as e:
            print(f"вебка {x['login']}: {str(e)[:80]}")
        time.sleep(0.2)
    seen = [x for x in leads[:limit] if "cam" in x]
    print(f"вебка: проверено {len(seen)}, с лицом {sum(1 for x in seen if x['cam'])}")


KICK_PAGES = 8   # 50 streams a page, biggest first: in the evening the first page ends near 120 viewers
PAGE_PARAMS = ("after", "cursor", "next_cursor", "page_token")   # 11.12: Kick takes «after»
_PAGE_PARAM = None   # the one Kick answered to, once found


def _kick_items(js):
    data = js.get("data") if isinstance(js, dict) else js
    if isinstance(data, dict):
        data = data.get("livestreams") or data.get("data") or []
    return data if isinstance(data, list) else []


def _kick_next(js):
    """Where Kick's list says the next page is, if it says so: (key, value)."""
    boxes = [js] if isinstance(js, dict) else []
    for b in list(boxes):
        for k in ("data", "meta", "pagination", "links"):
            v = b.get(k)
            if isinstance(v, dict):
                boxes.append(v)
                boxes += [v[k2] for k2 in ("pagination", "meta", "links") if isinstance(v.get(k2), dict)]
    for b in boxes:
        for k in ("next_cursor", "nextCursor", "cursor", "after", "next_page_url", "next"):
            v = b.get(k)
            if isinstance(v, (str, int)) and str(v) not in ("", "None", "null"):
                return k, str(v)
    return None, None


def _shape(o, depth=3):
    """The keys of an answer, short — how Kick packs its pages (for the log)."""
    if isinstance(o, list):
        return f"[{len(o)}]"
    if not isinstance(o, dict) or depth == 0:
        return "…"
    return "{" + ", ".join(f"{k}: {_shape(v, depth - 1)}" if isinstance(v, (dict, list)) else str(k)
                           for k, v in list(o.items())[:12]) + "}"


def _kick_lead(it, lang):
    ch = it.get("channel") or {}
    slug = ch.get("slug") or it.get("slug")
    return slug, int(it.get("viewer_count") or it.get("viewers") or 0), {
        "platform": "kick", "lang": lang, "login": slug, "name": slug,
        "viewers": int(it.get("viewer_count") or it.get("viewers") or 0),
        "followers": ch.get("followers_count"), "title": (it.get("session_title") or it.get("title") or "")[:90],
        "game": ((it.get("category") or (it.get("categories") or [{}])[0]) or {}).get("name", ""),
        "url": f"https://kick.com/{slug}", "thumb": _thumb(it)}


def kick_probe(lang="ru"):
    """Kick's live streams by language, biggest first, page after page down to MIN_V viewers.
    Until 11.12 only the first page was read: the same 20–25 channels every evening."""
    try:
        from curl_cffi import requests as cr
    except ImportError:
        return []
    global _PAGE_PARAM
    from urllib.parse import quote

    def get(url):
        r = cr.get(url, impersonate="chrome", timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        return r.json()

    found, seen = [], set()
    base = f"https://web.kick.com/api/v1/livestreams?limit=50&sort=viewer_count_desc&language={lang}"
    try:
        js = get(base)
        print(f"kick {lang}: ответ {_shape(js)}")
    except Exception as e:
        print(f"kick {lang}: {str(e)[:100]}")
        js = None
    page = 1
    while js is not None and page <= KICK_PAGES:
        items = _kick_items(js)
        new, last_v = 0, None
        for it in items:
            slug, v, lead = _kick_lead(it, lang)
            last_v = v
            if not slug or slug in seen:
                continue
            seen.add(slug)
            new += 1
            if MIN_V <= v <= MAX_V:
                found.append(lead)
        print(f"kick {lang} стр. {page}: эфиров {len(items)}, новых {new}, у последнего {last_v} зрит.")
        if not items or not new or (last_v is not None and last_v < MIN_V):
            break
        # the answer names the next page (data.pagination.next_cursor), not the parameter it goes back in:
        # 11.12 «cursor=» gave the first page again, so try the usual names and keep the one that works
        key, val = _kick_next(js)
        if not key:
            tries = [("page", str(page + 1))]
        elif val.startswith("http"):
            tries = [(None, val)]
        else:
            tries = [(p, val) for p in ([_PAGE_PARAM] if _PAGE_PARAM else PAGE_PARAMS)]
        js = None
        for p, v in tries:
            try:
                nxt = get(v if p is None else f"{base}&{p}={quote(v)}")
            except Exception as e:
                print(f"kick {lang} стр. {page + 1} ({p}): {str(e)[:80]}")
                continue
            if {_kick_lead(it, lang)[0] for it in _kick_items(nxt)} - seen:
                if p not in (None, "page") and _PAGE_PARAM != p:
                    _PAGE_PARAM = p
                    print(f"kick: следующая страница — параметр «{p}»")
                js = nxt
                break
            time.sleep(0.3)
        if js is None:
            print(f"kick {lang}: дальше стр. {page} не листается (пробовал: {', '.join(str(p) for p, _ in tries)})")
        page += 1
        time.sleep(0.5)
    if not found:   # the old list, in case the new one stops answering
        try:
            r = cr.get(f"https://kick.com/stream/livestreams/{lang}?page=1&limit=50&sort=desc",
                       impersonate="chrome", timeout=30)
            print(f"kick {lang} (старый список): HTTP {r.status_code}")
            if r.status_code == 200:
                for it in _kick_items(r.json())[:200]:
                    slug, v, lead = _kick_lead(it, lang)
                    if slug and MIN_V <= v <= MAX_V:
                        found.append(lead)
        except Exception as e:
            print(f"kick {lang} (старый список): {str(e)[:100]}")
    return found


def _kind(x):
    """What a demo is made for: GTA and RP first, then live talk; other games last."""
    game, title = x.get("game", "").lower(), x.get("title", "").lower()
    if "grand theft auto" in game or re.search(r"\b(rp|roleplay)\b", title):
        return 0
    if any(w in game for w in ("just chatting", "irl", "talk", "podcast")):
        return 1
    return 2


def _known():
    """Channels already tried or turned down: every name config.yaml mentions, comments included."""
    try:
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml"),
                  encoding="utf-8") as f:
            return set(re.findall(r"[a-z0-9_][a-z0-9_-]{2,}", f.read().lower()))
    except OSError:
        return set()


def run(dst):
    os.makedirs(dst, exist_ok=True)
    from . import twitch
    leads, errors = [], []
    for lang in LANGS:
        try:
            got = helix_leads(lang) if twitch.helix_keys() else twitch_leads(lang)
            print(f"twitch {lang}: {len(got)} каналов на {MIN_V}–{MAX_V} зрителей")
            leads += got
        except Exception as e:
            errors.append(f"twitch {lang}: {e}")
            print(errors[-1])
    for lang in ("ru", "uk", "pl"):
        leads += kick_probe(lang)
    leads = [x for x in leads if _fits(x)]
    known = _known()
    for x in leads:
        x["known"] = x["login"].lower() in known   # already a demo or turned down (config.yaml)
    # new channels first, GTA / RP and live talk before other games, then by audience
    leads.sort(key=lambda x: (x["known"], _kind(x), -x["viewers"]))
    for x in leads[:120]:
        if x["platform"] == "twitch":
            enrich(x)
        else:
            kick_enrich(x)
        time.sleep(0.3)
    gamblers = [x["login"] for x in leads if x.get("gamble")]
    if gamblers:
        print("казино в прошлых эфирах — убираю: " + ", ".join(gamblers))
    leads = [x for x in leads if not x.get("gamble")]
    cam_check(leads, limit=120)
    # a face on the stream first: without it a demo never gets sent
    leads.sort(key=lambda x: (x["known"], _kind(x), {True: 0, None: 1, False: 2}[x.get("cam")], -x["viewers"]))
    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    with open(os.path.join(dst, "leads.json"), "w", encoding="utf-8") as f:
        json.dump({"at": stamp, "errors": errors, "leads": leads}, f, ensure_ascii=False, indent=1)
    lines = [f"# Кандидаты на нарезку на заказ — {stamp}", "",
             "Сверху — новые каналы (в config.yaml их ещё нет), внизу с пометкой «было» — уже пробованные или отклонённые.", "",
             "| язык | канал | зрит. | фолл. | игра | вебка | соцсети | записи | было |",
             "|---|---|---|---|---|---|---|---|---|"]
    for x in leads[:200]:
        soc = ", ".join(sorted((x.get("socials") or {}).keys())) or "—"
        cam = {True: "да", False: "нет"}.get(x.get("cam"), "?")
        lines.append(f"| {x['lang']} | [{x['name']}]({x['url']}) | {x['viewers']} | {x.get('followers') or ''} | "
                     f"{x.get('game', '')[:24]} | {cam} | {soc} | {x.get('vods', '')} | {'было' if x['known'] else ''} |")
    with open(os.path.join(dst, "leads.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"кандидатов: {len(leads)}" + (f"; ошибки: {errors}" if errors else ""))
    return leads
