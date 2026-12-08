"""Optional brain: picks the funniest moments, cuts them on the punchline, writes the hook title
and the caption, translates subtitles. Works with the free Gemini API (secret GEMINI_API_KEY) or
Claude (ANTHROPIC_API_KEY); without either everything runs on heuristics as before."""
import json
import re

from .util import log

ANTHROPIC = "https://api.anthropic.com/v1/messages"
GEMINI = "https://generativelanguage.googleapis.com/v1beta"

_STATE = {"models": None, "dead": False}   # per run: Gemini models to try; True once the daily quota is gone

VOICE = """Every text you write sounds like a real 20-something creator typing fast: blunt, plain, lowercase,
no smooth puns or "clever" punchlines, no triples like "no X, no Y, no Z", no pathos, no emojis, no swear words,
no hashtags, no quotes. Only what really happens — never invent events, people or facts."""

RANK_SYS = """You pick clips from a live stream for TikTok, YouTube Shorts and Instagram Reels.
What works: moments that make people laugh, react or send it to a friend — something funny, a fail, rage,
a wtf moment, an awkward or chaotic moment, a wild or sharp line, hype.
For each candidate you get what was said in a window (times in seconds from the window start), chat lines and loudness.
Score 0-10 how well it works as a standalone short: does it hook in the first 2 seconds, make sense without
context and pay off with a punchline or a reaction? Boring talk, tech setup, menus, silence and game cutscene
dialogue score low. A moment where the streamer watches a TV show, film or someone else's video (other people's
voices carry it, the streamer only reacts) scores 0: that footage is not ours to post.
Be strict: most candidates are not 7+.
Cut points inside the window: start right where the situation begins (never in the middle of a sentence),
end right after the punchline or the reaction.
{brief}
For every candidate you score 5 or more also write:
- "hook": the title on screen for the first seconds, max 6 words and at most 32 characters, {hook_lang}; it makes people stay to see
  what happens, using only what really happens (no lies, no clickbait); never name a game, a place or a person
  that is not clearly said or shown in the moment.
{captions}
{voice}
Reply with JSON only, one object per candidate:
[{{"id": <id>, "score": <0-10>, "start": <sec>, "end": <sec>, "why": "<3-8 words in Russian, lowercase>",
  "hook": "...", {cap_keys}}}]"""

CAPS_OWN = """- "cap_ru": the post caption in Russian as the streamer himself types it under his clip (he is male: "думал",
  not "думала"), 2-7 words, max 45 characters: his reaction to the moment or the situation in his own words,
  like a person posting, not a description of the video. Never repeat, quote or retell the lines said in the clip.
  Style only, never reuse these: «я больше не сяду за руль», «почему со мной так», «нпс тут вообще без тормозов»;
- "cap_en": a separate natural English caption for the same moment, max 45 characters, the way an English-speaking
  gamer would caption it himself — not a word-for-word translation of cap_ru, not a quote from the clip."""
CAPS_OTHER = """- "cap_en": the post caption in English, max 70 characters (mention and hashtags are added later): what a
  viewer gets from the clip or a short reaction to it, in plain words. Never repeat or quote the lines said in the clip."""

TR_SYS = """Translate Russian stream subtitle lines into short casual English, the way a 20-something gamer talks.
Keep swearing and slang, lowercase, add nothing, no quotes. Same number of lines, same order.
Reply with JSON only: ["...", "..."]"""


# ---------------------------------------------------------------- providers

def provider(cfg):
    if cfg.get("anthropic_key"):
        return "claude"
    if cfg.get("gemini_key") and not _STATE["dead"]:
        return "gemini"
    return None


def _anthropic(cfg, system, user, max_tokens):
    import requests
    r = requests.post(ANTHROPIC, timeout=180, headers={
        "x-api-key": cfg.anthropic_key, "anthropic-version": "2023-06-01",
        "content-type": "application/json"}, json={
        "model": cfg.llm_model, "max_tokens": max_tokens, "system": system,
        "messages": [{"role": "user", "content": user}]})
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
    _STATE["last"] = cfg.llm_model
    return "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")


def _version(name):
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", name)
    return float(m.group(1)) if m else 0.0


def gemini_models(cfg):
    """Models this key may call, best free choice first: the newest stable Flash, then Flash-Lite."""
    if _STATE["models"] is not None:
        return _STATE["models"]
    import requests
    names = []
    try:
        r = requests.get(f"{GEMINI}/models", params={"pageSize": 200}, timeout=60,
                         headers={"x-goog-api-key": cfg.gemini_key})
        for m in r.json().get("models") or []:
            n = str(m.get("name", "")).split("/")[-1]
            low = n.lower()
            if "generateContent" not in (m.get("supportedGenerationMethods") or []) or not low.startswith("gemini"):
                continue
            if any(x in low for x in ("image", "tts", "live", "embed", "audio", "robot", "computer", "native")):
                continue
            names.append(n)
    except Exception as e:
        log(f"список моделей Gemini не пришёл ({e})")

    def order(n):
        low = n.lower()
        tier = 0 if "flash" in low and "lite" not in low else 1 if "flash" in low else 2 if "pro" in low else 3
        unstable = any(x in low for x in ("preview", "exp", "latest"))
        return tier, unstable, -_version(low), low
    want = (cfg.get("gemini_model") or "").strip()
    found = sorted(set(names), key=order)
    _STATE["models"] = ([want] if want else []) + [n for n in found if n != want] + \
        [n for n in ("gemini-flash-latest", "gemini-flash-lite-latest") if n not in found]
    return _STATE["models"]


def _text(cand):
    return "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts") or [] if not p.get("thought"))


def _gemini(cfg, system, user, max_tokens, as_json, images=None):
    import base64
    import requests
    parts = [{"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(b).decode()}}
             for b in images or []] + [{"text": user}]
    body = {"systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": parts}],
            "safetySettings": [{"category": c, "threshold": "BLOCK_ONLY_HIGH"} for c in (
                "HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
                "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT")],
            "generationConfig": {"maxOutputTokens": max(max_tokens, 8192), "temperature": 0.6}}
    if as_json:
        body["generationConfig"]["responseMimeType"] = "application/json"
    # stream talk is full of swearing: a "SAFETY" stop on a clean scoring answer is a false alarm,
    # so such a model is asked once more with the filter's own "don't block" setting
    relaxed = dict(body, safetySettings=[dict(s, threshold="BLOCK_NONE") for s in body["safetySettings"]])
    errors = []
    models = gemini_models(cfg)
    # when every big Flash is "experiencing high demand" (503) at once, a Flash-Lite usually still answers
    spare = [m for m in models[5:] if "flash" in m.lower() and "lite" in m.lower()][:2]
    for model in list(models[:5]) + spare:
        r = None
        for req in (body, relaxed):
            try:
                r = requests.post(f"{GEMINI}/models/{model}:generateContent", json=req, timeout=240,
                                  headers={"x-goog-api-key": cfg.gemini_key, "content-type": "application/json"})
            except Exception as e:
                errors.append(f"{model}: {e}")
                r = None
                break
            if r.status_code != 200 or req is relaxed:
                break
            cand = (r.json().get("candidates") or [{}])[0]
            if cand.get("finishReason") != "SAFETY" or _text(cand).strip():
                break
        if r is None:
            continue
        if r.status_code == 200:
            js = r.json()
            cand = (js.get("candidates") or [{}])[0]
            text = _text(cand)
            if text.strip():
                _STATE["answered"] = True
                _STATE["last"] = model   # for the log: which model scored the stream
                if model in spare or "lite" in model.lower():   # a stand-in while the big ones are busy:
                    return text                                  # not moved up, not remembered
                if models[0] != model:   # remember what works for the rest of the run
                    models.remove(model)
                    models.insert(0, model)
                _STATE["ok"] = model     # ... and for the next runs (kept in state/processed.json)
                return text
            errors.append(f"{model}: пустой ответ ({cand.get('finishReason') or (js.get('promptFeedback') or {}).get('blockReason')})")
            continue
        try:   # the short reason, not the whole JSON: the log shows every model tried
            why = str(((r.json() or {}).get("error") or {}).get("message") or "")[:70]
        except (ValueError, AttributeError):
            why = r.text[:70]
        if r.status_code == 429 and "PerDay" in r.text:
            why = "дневной бесплатный лимит исчерпан"
            if model in models:
                models.remove(model)   # spent until midnight Pacific: not asked again this run
        errors.append(f"{model}: HTTP {r.status_code} {why}".strip())
        if r.status_code in (401, 403) and "API key" in r.text:
            _STATE["dead"] = True
            break
        if (r.status_code == 404 or r.status_code == 400 and "model" in r.text.lower()) and model in models:
            models.remove(model)   # not available for this key — don't try it again
    if any("HTTP 429" in e for e in errors) and all("HTTP 429" in e or "HTTP 404" in e for e in errors):
        _STATE["dead"] = True      # the free daily quota is spent: heuristics until the next run
        _STATE["quota"] = True
    raise RuntimeError("; ".join(errors)[:900] or "Gemini не ответил")


def _call(cfg, system, user, max_tokens, as_json=True):
    if provider(cfg) == "claude":
        return _anthropic(cfg, system, user, max_tokens)
    return _gemini(cfg, system, user, max_tokens, as_json)


def _json(text):
    m = re.search(r"[\[{].*[\]}]", text or "", re.S)
    return json.loads(m.group(0)) if m else None


def _name(cfg):
    return "Claude" if provider(cfg) == "claude" else "Gemini"


# ---------------------------------------------------------------- what the bot asks

def _brief(cfg):
    parts = []
    if cfg.get("is_other"):
        parts.append("This is somebody else's stream, clipped for a paid campaign: never pick anything that "
                     "makes the streamer look bad, nothing with slurs or cruelty, and never twist what he says.")
        topics = str(cfg.get("topics") or "").strip()
        if topics:
            parts.append(f"The campaign pays most for moments about: {topics}. Funny and entertaining moments are welcome too.")
    else:
        parts.append("This is a Russian-speaking GTA 6 streamer's own channel; Russian swearing and dark jokes "
                     "on stream are fine to pick, the texts you write stay clean.")
    return "\n".join(parts)


def _system(cfg):
    other = bool(cfg.get("is_other"))
    lang = cfg.get("hook_lang") or ("in English" if other or (cfg.get("language") or "ru") != "ru" else "in Russian")
    return RANK_SYS.format(brief=_brief(cfg), hook_lang=lang, voice=VOICE,
                           captions=CAPS_OTHER if other else CAPS_OWN,
                           cap_keys='"cap_en": "..."' if other else '"cap_ru": "...", "cap_en": "..."')


def rank(cfg, cands, min_len, max_len):
    if not provider(cfg) or not cands:
        return None
    out, who = {}, []
    for i in range(0, len(cands), 40):
        batch = cands[i:i + 40]
        part = _rank_batch(cfg, batch, min_len, max_len)
        model = _STATE.get("last") if part is not None else None
        # overloaded (503), timed out, or a stand-in model that scored only a few of the moments
        # (since 02.12 answers of 1-4 out of 40 came back): once more after a pause, the fuller answer wins
        if provider(cfg) and (part is None or len(part) < len(batch) / 2):
            import time
            log(("мозг не ответил" if part is None else f"мозг ({model}) оценил только {len(part)} из {len(batch)}")
                + " — пробую ещё раз через 90 секунд")
            time.sleep(90)
            again = _rank_batch(cfg, batch, min_len, max_len)
            if again is not None and (part is None or len(again) > len(part)):
                part, model = again, _STATE.get("last")
        if part is None and not out:
            return None
        out.update(part or {})
        if model and model not in who:
            who.append(model)
    log(f"{_name(cfg)} ({', '.join(who) or '?'}) оценил {len(out)} моментов из {len(cands)}")
    return out or None


def _rank_batch(cfg, cands, min_len, max_len):
    blocks = []
    for c in cands:
        w0, w1 = c["win"]
        speech = "\n".join(f"[{max(0, s['start'] - w0):.1f}-{min(w1, s['end']) - w0:.1f}] {s['text']}"
                           for s in c["segs"]) or "(no speech)"
        chat = "\n".join(c.get("chat_lines") or []) or "(none)"
        blocks.append(f"id: {c['id']}\nwindow: 0-{w1 - w0:.0f} s, reaction peak at {c['t'] - w0:.1f} s, "
                      f"loudness +{c['loud_db']} dB{', viewers wrote CLIP here' if c['marked'] else ''}\n"
                      f"speech:\n{speech}\nchat:\n{chat}")
    user = (f"Clip length must be {min_len:.0f}-{max_len:.0f} s, ideally about {cfg.clip_target_sec:.0f} s: "
            f"enough build-up to get what is going on, then the moment and the reaction.\n\n"
            + "\n\n---\n\n".join(blocks)
            + f"\n\n---\n\nThere are {len(cands)} candidates. Reply with exactly {len(cands)} objects, one for "
              f"every id above — the weak ones too, with a low score.")
    try:
        data = _json(_call(cfg, _system(cfg), user, 6000))
    except Exception as e:
        log(f"{_name(cfg)} не ответил ({e}) — выбираю сам")
        return None
    out = {}
    for d in data if isinstance(data, list) else []:
        try:
            out[int(d["id"])] = {"score": float(d["score"]), "start": float(d["start"]),
                                 "end": float(d["end"]), "why": str(d.get("why") or "")[:80],
                                 "hook": str(d.get("hook") or "")[:80],
                                 "cap_ru": str(d.get("cap_ru") or "")[:90],
                                 "cap_en": str(d.get("cap_en") or "")[:110]}
        except (KeyError, TypeError, ValueError):
            continue
    return out


def translate(cfg, lines):
    if not provider(cfg) or not lines:
        return None
    try:
        data = _json(_call(cfg, TR_SYS, json.dumps(lines, ensure_ascii=False), 2000))
    except Exception as e:
        log(f"перевод через {_name(cfg)} не вышел ({e})")
        return None
    if isinstance(data, list) and len(data) == len(lines):
        return [str(x) for x in data]
    return None


CAP_OWN = """Write the caption for a TikTok / YouTube Shorts clip from a Russian-language GTA 6 stream.
Format: "<russian part> | <english part> <2-3 hashtags in both languages>", max 100 characters total, all lowercase.
Voice: a real 20-something streamer typing fast — blunt, ironic, no smooth puns or "clever" punchlines,
no triples like "no X, no Y, no Z", no pathos, no emojis, no swearing (YouTube cuts ads for it).
Only describe what really happens in the clip; never invent events. Reply with the caption only."""

CAP_OTHER = """Write the caption for a TikTok / YouTube Shorts clip cut from someone else's stream.
English, max 100 characters, lowercase, punchy but plain, describes only what happens; end with the given
mention and hashtags exactly as given. No emojis, no swearing. Reply with the caption only."""


TITLE_SYS = """You write the title that stays on top of a short vertical clip from a live stream.
It makes people stay to see what happens: max 6 words and at most 30 characters, {lang}, lowercase, plain words, only what really
happens in the clip (no lies, no clickbait); never name a game, a place or a person that the clip doesn't name.
{brief}
{voice}
Reply with JSON only: {{"hook": "..."}}"""


def title(cfg, said):
    """A title written from what is said in the finished clip, when the ranking gave none."""
    if not provider(cfg) or not (said or "").strip() or _STATE.get("dead"):
        return None
    other = bool(cfg.get("is_other"))
    lang = cfg.get("hook_lang") or ("in English" if other or (cfg.get("language") or "ru") != "ru" else "in Russian")
    try:
        out = _json(_call(cfg, TITLE_SYS.format(lang=lang, brief=_brief(cfg), voice=VOICE),
                          f"What is said in the clip: {said[:1500]}", 150))
    except Exception as e:
        log(f"заголовок через {_name(cfg)} не вышел ({e})")
        return None
    if isinstance(out, list):
        out = out[0] if out else None
    return str(out.get("hook") or "").strip() if isinstance(out, dict) else None


DESCRIBE_SYS = """You write the post caption for a short vertical video a brand gave us to repost on TikTok,
Instagram Reels and YouTube Shorts. You see three frames from it. {about}
Write in English, about what is actually in the video:
- "hook": a title for the first seconds, max 6 words;
- "cap": the caption, max 70 characters (the brand's @ and hashtags are added later).
{voice}
Reply with JSON only: {{"hook": "...", "cap": "..."}}"""


def describe(cfg, frame_paths, about=""):
    """Gemini looks at a few frames of a ready-made video and writes its caption (image input is free)."""
    if provider(cfg) != "gemini" or _STATE.get("dead") or not frame_paths:
        return None
    imgs = []
    for p in frame_paths:
        with open(p, "rb") as f:
            imgs.append(f.read())
    sys_ = DESCRIBE_SYS.format(about=(f"About the brand: {about}" if about else ""), voice=VOICE)
    out = _json(_gemini(cfg, sys_, "Frames of the video, in order.", 300, True, images=imgs))
    if isinstance(out, list):
        out = out[0] if out else None
    return out if isinstance(out, dict) else None


LOOK_SYS = """You check moments picked from someone else's live stream before they are cut into short clips.
For every clip you get a few frames from the stream at that moment, in order.{cam}
Say what fills the picture{outside}:
- "game": a video game the streamer plays;
- "camera": the streamer's own camera: talking to the camera, his room, IRL outside, cooking, a guest next to him
  or live on a call;
- "wallpaper": a still or looping stream background, a "starting soon" or "be right back" scene, an empty desktop:
  nothing happens there;
- "foreign": footage the streamer only watches: a YouTube video, TikTok, a TV show, a film, news, someone else's
  stream or clip — edited footage of other people who are not with him live.
Reply with JSON only: {{"clips": [{{"n": 1, "main": "game|camera|wallpaper|foreign", "why": "<3-6 words>"}}]}}"""


def look(cfg, clips, cam_marked=False):
    """Someone else's stream: what fills the picture in each clip (Gemini looks at its frames, image input is
    free). clips: [[jpeg bytes, ...], ...]. Returns {clip number from 1: (main, why)}; None when the brain is out."""
    if provider(cfg) != "gemini" or not clips:
        return None
    imgs, lines = [], []
    for n, frames in enumerate(clips, 1):
        a = len(imgs) + 1
        imgs += frames
        lines.append(f"clip {n}: images {a}-{len(imgs)}")
    sys_ = LOOK_SYS.format(
        cam=" A green box marks the streamer's webcam." if cam_marked else "",
        outside=" outside the green webcam box" if cam_marked else "")
    out = _json(_gemini(cfg, sys_, "\n".join(lines), 600, True, images=imgs))
    items = out.get("clips") if isinstance(out, dict) else out
    res = {}
    for it in items if isinstance(items, list) else []:
        try:
            main = str(it.get("main") or "").strip().lower()
            if main in ("game", "camera", "wallpaper", "foreign"):
                res[int(it.get("n"))] = (main, str(it.get("why") or "")[:60])
        except (TypeError, ValueError, AttributeError):
            continue
    return res


POSTCAP_SYS = """You write the caption under a short vertical clip from a live stream (TikTok, Shorts, Reels).
{brief}
You get what is said in the clip (speech recognition, it can be wrong), why it was picked and its title.
Rules for every caption:
{caps}
{voice}
Reply with JSON only: {{{keys}}}"""


def post_caption(cfg, said, why="", hook=""):
    """The post caption for a finished clip when the ranking gave none: never built from its words."""
    if not provider(cfg) or not (said or "").strip() or _STATE.get("dead"):
        return None
    other = bool(cfg.get("is_other"))
    keys = '"cap_en": "..."' if other else '"cap_ru": "...", "cap_en": "..."'
    sys_ = POSTCAP_SYS.format(brief=_brief(cfg), caps=CAPS_OTHER if other else CAPS_OWN, voice=VOICE, keys=keys)
    user = f"Said in the clip: {said[:1500]}\nWhy it was picked: {why or '-'}\nTitle on the clip: {hook or '-'}"
    try:
        out = _json(_call(cfg, sys_, user, 250))
    except Exception as e:
        log(f"подпись через {_name(cfg)} не вышла ({e})")
        return None
    if isinstance(out, list):
        out = out[0] if out else None
    return out if isinstance(out, dict) else None


def caption(cfg, said, english, extra=""):
    """Claude only: with Gemini the captions come with the ranking (one request per stream, free quota)."""
    if provider(cfg) != "claude" or not (said or english):
        return None
    system = CAP_OTHER if cfg.get("is_other") else CAP_OWN
    user = f"What was said: {said}\nEnglish line: {english}\nMention: {cfg.get('mention') or '-'}\n" \
           f"Hashtags: {cfg.get('hashtags') or '-'}\n{extra}"
    try:
        text = _call(cfg, system, user, 200, as_json=False).strip().strip('"')
    except Exception as e:
        log(f"подпись через Claude не вышла ({e}), беру шаблон")
        return None
    return text.splitlines()[0][:150] if text else None
