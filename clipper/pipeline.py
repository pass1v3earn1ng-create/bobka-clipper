"""From a stream recording to finished vertical clips in Telegram."""
import json
import os
import re
import time

import numpy as np

from . import audio, captions, chat, detect, edit, llm, render, text
from .asr import ASR
from .util import ROOT, grab_frame, hms, human_len, log, run, stream_starts, twitch_t, video_size, \
    media_duration

PRE_WIN, POST_WIN = 32.0, 12.0   # seconds of speech looked at around each loud moment
START = time.time()


class BrainDown(RuntimeError):
    """The brain did not answer: someone else's stream waits for the next run instead of being
    cut by loudness alone (those clips were dull talk with titles cut mid-sentence)."""


# ---------------------------------------------------------------- sources

class TwitchSource:
    """A past broadcast on Twitch. Stream time = time in the VOD."""

    def __init__(self, vod_id, info, workdir, max_h=1080):
        from . import twitch
        self.vod_id = vod_id
        self.workdir = workdir
        self.url = twitch.pick_video_format(info, max_h)["url"]
        self.title = (info.get("title") or "").strip() or f"эфир {vod_id}"
        self.duration = float(info.get("duration") or 0)

    def link(self, t):
        if str(self.vod_id).startswith("kick:"):
            from . import kick
            return kick.vod_url(self.vod_id)
        return f"https://www.twitch.tv/videos/{self.vod_id}?t={twitch_t(t)}"

    def piece(self, start, dur, idx, raw):
        """Download a piece; return (file, stream time of the file's zero point)."""
        from . import twitch
        path = os.path.join(self.workdir, f"piece_{idx}.ts")
        if str(self.vod_id).startswith("kick:"):   # Kick: by playlist segments, ffmpeg seeking misses
            from . import kick
            kick.download_piece(self.url, start, dur, path)
        else:
            twitch.download_piece(self.url, start, dur, path)
        f_st, _v_st, a_st = stream_starts(path)
        pcm = run(["ffmpeg", "-v", "error", "-i", path, "-t", "12", "-vn", "-ac", "1",
                   "-ar", "16000", "-f", "s16le", "-"], binary=True, timeout=120).stdout
        got, conf = audio.align(np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0, raw, start)
        if conf < 0.3:
            log(f"кусок {idx}: звук не сопоставился (conf {conf:.2f}), беру время как есть")
            got = start
        return path, got - (a_st - f_st)

    def extra_frames(self, n, workdir):
        out = []
        if self.duration < 60:
            return out
        kick_vod = str(self.vod_id).startswith("kick:")
        for k in range(n):
            t = self.duration * (0.08 + 0.84 * k / max(1, n - 1))
            p = os.path.join(workdir, f"frame_x{k}.jpg")
            try:
                if kick_vod:   # one segment from the list (ffmpeg seeking in a Kick playlist with an ad hangs)
                    from . import kick
                    seg = os.path.join(workdir, f"frame_x{k}.ts")
                    kick.download_piece(self.url, t, 1, seg)
                    out.append(grab_frame(seg, 0.5, p))
                    os.remove(seg)
                else:
                    out.append(grab_frame(self.url, t, p))
            except Exception as e:
                log(f"кадр {hms(t)} не скачался: {str(e)[:200]}")
        return out


class FileSource:
    """A local recording (e.g. what OBS writes to disk)."""

    def __init__(self, path, workdir):
        self.path = path
        self.workdir = workdir
        self.title = os.path.basename(path)
        self.duration = media_duration(path)
        f_st, _v, a_st = stream_starts(path)
        self.shift = a_st - f_st   # audio sample 0 sits this far into the file

    def extract_audio(self):
        raw = os.path.join(self.workdir, "audio16k.raw")
        run(["ffmpeg", "-v", "error", "-y", "-i", self.path, "-vn", "-ac", "1", "-ar", "16000",
             "-f", "s16le", raw], timeout=7200)
        return raw

    def link(self, t):
        return f"{self.title} @ {hms(t)}"

    def piece(self, start, dur, idx, raw):
        return self.path, -self.shift

    def extra_frames(self, n, workdir):
        out = []
        for k in range(n):
            t = self.duration * (0.05 + 0.9 * k / max(1, n - 1))
            p = os.path.join(workdir, f"frame_x{k}.jpg")
            try:
                out.append(grab_frame(self.path, t + self.shift, p))
            except Exception:
                pass
        return out


# ---------------------------------------------------------------- steps

def _iou(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix = max(0, min(ax + aw, bx + bw) - max(ax, bx))
    iy = max(0, min(ay + ah, by + bh) - max(ay, by))
    inter = ix * iy
    return inter / max(1e-9, aw * ah + bw * bh - inter)


def find_webcam(src, chosen, cfg, st, workdir, tg):
    if cfg.layout in ("blur", "square"):
        return None
    if cfg.cam_box:
        return {"box": [float(v) for v in cfg.cam_box], "how": "из config.yaml"}
    import cv2
    from . import facecam
    paths = []
    for c in chosen:
        for frac in (0.3, 0.7):
            t = c["start"] + frac * (c["end"] - c["start"]) - c["origin"]
            p = os.path.join(workdir, f"frame_{c['id']}_{int(frac * 10)}.jpg")
            try:
                paths.append(grab_frame(c["piece"], t, p))
            except Exception:
                pass
    paths += src.extra_frames(8, workdir)
    imgs = [im for im in (cv2.imread(p) for p in paths) if im is not None]
    if imgs:
        size = max({im.shape for im in imgs}, key=lambda s: sum(im.shape == s for im in imgs))
        imgs = [im for im in imgs if im.shape == size]
    debug = os.path.join(workdir, "webcam.jpg")
    cam = facecam.detect(imgs, debug_path=debug) if len(imgs) >= 3 else None
    key = cfg.get("channel_key") or cfg["channel"]
    cams = st.setdefault("cams", {})
    prev = cams.get(key) or (st.get("cam") if not cfg.get("is_other") else None)
    if cam:
        if not prev or _iou(prev["box"], cam["box"]) < 0.7:
            try:
                tg.photo(debug, cfg.get("label", "") + "так вижу вебку (зелёная рамка) — она пойдёт "
                                "сверху клипа. если рамка мимо, пропиши cam_box в config.yaml")
            except Exception as e:
                log(f"не отправил кадр с вебкой: {e}")
        cams[key] = cam
        return _with_moving(cam, imgs)
    if facecam.LAST.get("why") == "picture":   # the "webcam" was a logo: forget it, the game goes on a blurred bg
        cams.pop(key, None)
        return None
    if prev and cfg.layout != "blur":
        log("беру прошлое положение вебки")
        return _with_moving(prev, imgs)
    return None


STILL_SHARE = 0.25   # less than this much of the picture around the webcam moves: no game there, just a still scene


def _with_moving(cam, imgs):
    """The webcam, plus how much of the picture around it moves between frames far apart in time
    ("moving", 0..1): a game moves almost everywhere, a just-chatting scene behind a small webcam barely does."""
    out = dict(cam)
    out.pop("moving", None)
    if len(imgs) >= 6:
        try:
            from . import facecam
            share = facecam.moving_outside(imgs, cam["box"])
            if share is not None:
                out["moving"] = round(share, 3)
        except Exception as e:
            log(f"не понял, двигается ли картинка вокруг вебки: {e}")
    return out


def _inside(face, box):
    return bool(face) and box[0] <= face[0] <= box[0] + box[2] and box[1] <= face[1] <= box[1] + box[3]


def _topics(cfg):
    """Campaign words ("credit, funding, money") as one regex; None when there are none."""
    words = [w.strip().lower() for w in re.split(r"[,;\n]+|\s{2,}", str(cfg.get("topics") or "")) if w.strip()]
    if not words:
        return None
    return re.compile(r"\b(" + "|".join(re.escape(w) for w in words) + r")\w*", re.I)


def face_at(piece, c, workdir, n=3):
    """Where the speaker's face is in this clip: (x, y) in fractions of the frame, or None."""
    import cv2
    from . import facecam
    frames = []
    for k in range(n):
        t = c["start"] + (0.2 + 0.6 * k / max(1, n - 1)) * (c["end"] - c["start"]) - c["origin"]
        p = os.path.join(workdir, f"face_{c['id']}_{k}.jpg")
        try:
            im = cv2.imread(grab_frame(piece, t, p))
        except Exception:
            im = None
        if im is not None:
            frames.append(im)
    if not frames:
        return None
    H, W = frames[0].shape[:2]
    frames = [f for f in frames if f.shape[:2] == (H, W)]
    best = {}
    for i, x, y, w, h, _score in facecam._faces(frames):   # the biggest face on each frame: the speaker
        if i not in best or w * h > best[i][2] * best[i][3]:
            best[i] = (x, y, w, h)
    if not best:
        return None
    cx = float(np.median([x + w / 2 for x, y, w, h in best.values()])) / W
    cy = float(np.median([y + h / 2 for x, y, w, h in best.values()])) / H
    return cx, cy


def looks(cfg, clips, cam, workdir):
    """Someone else's stream (a demo or a campaign): what fills the picture in each clip — the brain looks at
    three frames of it. pustun41k 07.12: the brain picked by the words, and two of four clips were a YouTube video
    he watched. Returns {clip id: (main, why, private)}; {} when the brain could not look (then nothing is dropped)."""
    import cv2
    batch = []
    for c in clips:
        frames = []
        for k, frac in enumerate((0.2, 0.5, 0.8)):
            t = c["start"] + frac * (c["end"] - c["start"]) - c["origin"]
            p = os.path.join(workdir, f"look_{c['id']}_{k}.jpg")
            try:
                im = cv2.imread(grab_frame(c["piece"], t, p))
            except Exception:
                im = None
            if im is None:
                continue
            h, w = im.shape[:2]
            if cam:   # the webcam in a green box: the model is asked about the picture around it
                x, y, bw, bh = cam["box"]
                cv2.rectangle(im, (int(x * w), int(y * h)), (int((x + bw) * w) - 1, int((y + bh) * h) - 1),
                              (0, 255, 0), max(3, w // 200))
            im = cv2.resize(im, (640, max(2, int(h * 640 / w))), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", im, [cv2.IMWRITE_JPEG_QUALITY, 80])
            if ok:
                frames.append(buf.tobytes())
        if frames:
            batch.append((c, frames))
    if not batch:
        return {}
    try:
        got = llm.look(cfg, [f for _c, f in batch], cam_marked=bool(cam))
    except Exception as e:
        log(f"мозг не посмотрел кадры клипов ({str(e)[:150]}) — беру как есть")
        return {}
    out = {}
    for n, (c, _f) in enumerate(batch, 1):
        if got and n in got:
            out[c["id"]] = got[n]
    if out:
        log("на экране: " + ", ".join(f"{hms(c['start'])} {out[c['id']][0] or '?'}"
                                      + (" + личные данные" if out[c["id"]][2:3] == (True,) else "")
                                      for c, _f in batch if c["id"] in out))
    return out


def pick_moments(raw, comments, cfg):
    loud = audio.loudness_db(raw)
    speech = audio.speech_mask(raw, len(loud))
    chatf = chat.features(comments, len(loud), cfg.chat_delay_sec) if comments else None
    cands, chat_w = detect.candidates(loud, speech, chatf, cfg)
    log(f"кандидатов {len(cands)}; чат: {chatf['total'] if chatf else 0} сообщений "
        f"(вес {chat_w}), «клип» в чате: {len(chatf['marks']) if chatf else 0}")
    if not cands:
        return [], chatf
    dur = audio.duration(raw)
    fast = ASR(cfg.whisper_subs if cfg.get("thorough") else cfg.whisper_fast, cfg)   # thorough: the accurate model
    pre = max(PRE_WIN, float(cfg.clip_max_sec) + 4.0)   # long campaign clips need a longer look back
    topics = _topics(cfg)
    for i, c in enumerate(cands):
        w0, w1 = max(0.0, c["t"] - pre), min(dur, c["t"] + POST_WIN)
        c.update(id=i, win=(w0, w1))
        c["segs"] = fast.transcribe(audio.slice_f32(raw, w0, w1), w0, beam=1)
        c["tscore"], c["tfeat"] = text.text_score(c["segs"], c["t"], 0.7 if cfg.get("swear_boost", True) else 0.0)
        if cfg.get("avoid_slurs") and text.SLUR.search(text.window_text(c["segs"], w0, w1)):
            c["tfeat"]["slur"] = 1
        if topics:   # what the campaign pays for: credit, funding, money...
            hits = len(topics.findall(text.window_text(c["segs"], w0, w1)))
            c["tfeat"]["topic"] = hits
            c["tscore"] += 0.5 * min(hits, 6)
        c["chat_lines"] = chat.lines_between(chatf, w0, w1)
    if cfg.get("demo"):   # a sample for the streamer: titles in the language his stream speaks
        # a language from config.yaml wins: in a quiet GTA stream the NPCs' English outtalks the streamer
        lang = text.lang_name(" ".join(text.window_text(c["segs"], *c["win"]) for c in cands[:25]),
                              cfg.get("language"))
        log(f"демо: заголовки {lang}")
        # one language for the whole sample, even where the streamer switches languages mid-stream;
        # with its own letters: dynksxmonster 14.12 got «plan ucieczki nie wypalil», «jak stracic 10 kola w sekunde»
        cfg["hook_lang"] = (f"{lang}, spelled correctly with all of the language's own letters and accents, never "
                            "plain Latin in their place (every title in this one language, even where the streamer "
                            "speaks another)")
    sig = np.array([c["signal"] for c in cands], np.float32)
    ts = np.array([c["tscore"] for c in cands], np.float32)
    zs = (sig - sig.mean()) / (sig.std() + 1e-6)
    zt = (ts - ts.mean()) / (ts.std() + 1e-6)
    for c, a, b in zip(cands, zs, zt):
        c["final"] = float(0.6 * a + 0.4 * b + (1.5 if c["marked"] else 0.0))
    ranked = llm.rank(cfg, cands, cfg.clip_min_sec, cfg.clip_max_sec)
    if not ranked and cfg.get("is_other") and (cfg.get("gemini_key") or cfg.get("anthropic_key")):
        # campaigns and demos get only what the brain rated, never the loudness fallback
        raise BrainDown("мозг не ответил — чужой эфир без его оценки не режу, повторю в следующий запуск")
    if ranked:
        for c in cands:
            r = ranked.get(c["id"])
            c["llm"] = r
            c["final"] = (r["score"] if r else -5.0) + 0.15 * c["final"] + (2.0 if c["marked"] else 0)
    cands.sort(key=lambda c: -c["final"])
    for c in cands:
        log(f"  {hms(c['t'])}  итог {c['final']:+.2f}  сигнал {c['signal']:+.2f}  "
            f"текст {c['tscore']:+.2f}  громче на {c['loud_db']} дБ"
            f"{'  «клип»' if c['marked'] else ''}  {c['tfeat']}")
    # no quota: every moment that is worth it goes in
    strict = float(cfg.strictness)

    def worth_it(c):
        if c["marked"] and cfg.get("force_marks", True):   # somebody wrote "клип"
            return True
        if ranked:
            return bool(c.get("llm")) and c["llm"]["score"] >= min(9.5, 6.0 * strict)
        f = c["tfeat"]
        reaction = c["signal"] >= 4.0 * strict and (f["words"] >= 3 or f["laugh"] >= 1)
        emotion = c["signal"] >= 2.5 * strict and (f["laugh"] >= 1 or f["swear"] >= 1 or f["inter"] >= 2)
        return reaction or emotion

    def has_something(c):                    # speech, laughter, a "клип" or a really loud bang
        f = c["tfeat"]
        return c["marked"] or f["words"] >= 3 or f["laugh"] >= 1 or c["loud_db"] >= 12

    cands = [c for c in cands if not c["tfeat"].get("slur")]   # campaigns: nothing that makes him look bad
    cap = int(cfg.clips_max)
    force = bool(cfg.get("force_marks", True))
    marked = [c for c in cands if c["marked"]] if force else []
    rest = [c for c in cands if (not force or not c["marked"]) and has_something(c)]
    if ranked:
        rest = [c for c in rest if c.get("llm")
                and c["llm"]["score"] >= min(9.5, float(cfg.get("min_brain_score", 5.0)) * strict)]
    if cap:   # only the strongest few of this stream (cands are sorted best first)
        rest = rest[: max(0, cap - len(marked))]
    else:
        rest = [c for c in rest if worth_it(c)]
    chosen = marked + rest
    if len(chosen) < int(cfg.clips_min):   # even a quiet stream gives a few to pick from
        have = {c["id"] for c in chosen}
        chosen += [c for c in cands if c["id"] not in have][: int(cfg.clips_min) - len(chosen)]
    chosen.sort(key=lambda c: -c["final"])
    log(f"клипов будет: {len(chosen)} из {len(cands)} кандидатов")
    for c in chosen:
        lo, hi = c["win"]
        r = c.get("llm")
        if r and 0 <= r["start"] < r["end"] <= hi - lo + 0.5 and \
                cfg.clip_min_sec - 1 <= r["end"] - r["start"] <= cfg.clip_max_sec + 1:
            c["start"], c["end"] = lo + r["start"], min(hi, lo + r["end"])
        else:
            c["start"], c["end"] = text.choose_bounds(text.all_words(c["segs"]), c["t"], lo, hi,
                                                      cfg.clip_min_sec, cfg.clip_max_sec,
                                                      cfg.clip_target_sec)
    kept = []
    for c in chosen:   # best first: a clip that mostly repeats a better one is dropped
        dup = next((k for k in kept if min(c["end"], k["end"]) - max(c["start"], k["start"])
                    > 0.35 * min(c["end"] - c["start"], k["end"] - k["start"])), None)
        if dup and not c["marked"]:
            log(f"  {hms(c['start'])}: почти тот же кусок, что и {hms(dup['start'])} — не дублирую")
            continue
        kept.append(c)
    if len(kept) < len(chosen):
        log(f"клипов будет: {len(kept)} (без повторов)")
    return kept, chatf


def subtitles(raw, c, cfg, subs_asr):
    cs, ce = c["start"], c["end"]
    a = audio.slice_f32(raw, cs - 0.3, ce + 0.3)
    segs = subs_asr.transcribe(a, cs - 0.3)
    ru = text.subtitle_chunks(text.all_words(segs), cs, ce)
    en = []
    if cfg.english_line and segs:
        tr = llm.translate(cfg, [text.norm_line(s["text"]) for s in segs])
        if tr:
            en = text.subtitle_lines([dict(s, text=t) for s, t in zip(segs, tr)], cs, ce)
        else:
            en = text.subtitle_lines(subs_asr.transcribe(a, cs - 0.3, task="translate"), cs, ce)
    return ru, en


def _safe(what, fn):
    try:
        fn()
    except Exception as e:
        log(f"Telegram: {what} не отправилось ({e})")


def _fetch(src, c, raw):
    c["piece"], c["origin"] = src.piece(c["start"] - 4, c["end"] - c["start"] + 8, c["id"], raw)


def _caption(r):
    lines = [f"#{r['rank']} · {hms(r['start'])} · {r['dur']:.0f} сек"
             + (" · кто-то написал «клип»" if r["marked"] else "")]
    if r["said"]:
        lines.append(f"«{r['said'][:300]}»")
    if r["why"]:
        lines.append(r["why"])
    lines.append(r["link"])
    return "\n".join(lines)


def process(src, raw_path, comments, cfg, tg, st, outdir, workdir):
    outdir = os.path.abspath(outdir)
    os.makedirs(outdir, exist_ok=True)
    raw = audio.load_raw(raw_path)
    log(f"эфир «{src.title}», {human_len(audio.duration(raw))}")
    full = float(getattr(src, "duration", 0) or 0)
    if full > 20 * 60 and audio.duration(raw) < 0.5 * full:
        # half the sound is missing: cutting now would give a "done" stream with no clips — try again later
        raise RuntimeError(f"звук эфира скачался не целиком: {human_len(audio.duration(raw))} "
                           f"из {human_len(full)}")
    chosen, _chatf = pick_moments(raw, comments, cfg)
    if not chosen:
        _safe("сообщение", lambda: tg.text(cfg.get("label", "") + f"«{src.title}»: годных моментов не нашлось 🤷"))
        return []
    first = chosen[:8]                      # enough frames to find the webcam
    for c in first:
        _fetch(src, c, raw)
    cam = find_webcam(src, first, cfg, st, workdir, tg)
    src_w, src_h = video_size(first[0]["piece"])
    seen = {}
    # a demo: footage he only watches is not his stream to sell. Not for campaigns: Hoodrich airs his own
    # edited vlogs on stream (several rooms in one clip) — the model would call that someone else's video.
    # Chat roulette is out too: strangers who never agreed to be clipped, teenagers among them
    # (dosiaczux 13.12: «ile masz lat? szesnaście»).
    # Any stream not hers (a campaign or a demo): other people's private data on screen is out — Hoodrich 14.12
    # scrolled his CRM: clients' names with their credit scores and payments; a clip would spread them further
    if cfg.get("is_other"):
        seen = looks(cfg, first, cam, workdir)
        what = {"foreign": "чужое видео", "strangers": "чат-рулетка с незнакомыми"} if cfg.get("demo") else {}
        gone = []
        for c in first:
            main, why, private = (tuple(seen.get(c["id"]) or ()) + ("", "", False))[:3]
            if main in what or private:
                gone.append(c)
                log(f"  {hms(c['start'])}: на экране {what.get(main) or 'чужие личные данные'} ({why}) — не беру")
        for c in gone:
            piece = c.get("piece")
            if piece and isinstance(src, TwitchSource) and os.path.exists(piece):
                os.remove(piece)
        if gone:
            chosen = [c for c in chosen if c not in gone]
            first = [c for c in first if c not in gone]
            log(f"клипов будет: {len(chosen)} (без чужого видео, чат-рулетки и чужих личных данных)")
        if not chosen:
            _safe("сообщение", lambda: tg.text(cfg.get("label", "") + f"«{src.title}»: в годных моментах на экране "
                                               "чужое видео, чат-рулетка или чужие личные данные — такое не режу 🤷"))
            return []
    overlay = os.path.join(ROOT, cfg.overlay) if cfg.get("overlay") else None
    if overlay and not os.path.exists(overlay):
        log(f"водяной знак {cfg.overlay} не найден — клипы без него")
        overlay = None
    bar = render.overlay_bar(overlay) if overlay else None
    faces = {}
    # a "webcam" as big as half the picture is no webcam: the stream is the camera itself (just chatting, IRL) —
    # a square on the speaker, not the same picture stacked twice
    full_cam = bool(cam) and cfg.layout == "auto" and cam["box"][2] * cam["box"][3] >= 0.5
    if full_cam:
        log(f"«вебка» на {cam['box'][2] * cam['box'][3]:.0%} кадра — эфир целиком с камеры: квадрат на говорящем")
    # a small webcam over a still picture (just chatting, pustun41k 07.12): no game under it, only the same
    # wallpaper on every clip — a square on the speaker, kept inside the webcam panel
    still = (bool(cam) and cfg.layout == "auto" and not full_cam
             and cam.get("moving") is not None and cam["moving"] < STILL_SHARE)
    region = cam["box"] if still else None
    if cam and cam.get("moving") is not None:
        log(f"вокруг вебки меняется {cam['moving']:.0%} картинки"
            + (" — игры нет, неподвижная сцена: квадрат на говорящем внутри вебки" if still else ""))
    if cfg.layout == "square" or full_cam or still:   # campaigns: a square on the speaker under their watermark
        for c in first:
            try:
                faces[c["id"]] = face_at(c["piece"], c, workdir)
            except Exception as e:
                log(f"лицо в клипе {c['id']} не нашлось: {e}")
            if region and faces.get(c["id"]) and not _inside(faces[c["id"]], region):
                faces[c["id"]] = None   # a face on the picture behind, not the streamer
        found = [f for f in faces.values() if f]
        usual = (float(np.median([f[0] for f in found])), float(np.median([f[1] for f in found]))) if found else None
        if region and not usual and cam.get("face"):
            fb = cam["face"]
            usual = (fb[0] + fb[2] / 2, fb[1] + fb[3] / 2)
        geo = render.geometry(src_w, src_h, "square", face=usual, bar=bar, region=region)
        log(f"раскладка: квадрат, лицо {usual}, водяной знак {'есть' if overlay else 'нет'}"
            + (f", внутри вебки {region}" if region else ""))
    else:
        layout = "cam_top" if cam and cfg.layout in ("auto", "cam_top") else "blur"
        geo = render.geometry(src_w, src_h, layout, cam["box"] if cam else None)
        log(f"раскладка: {geo['layout']}")
    subs_asr = ASR(cfg.whisper_subs, cfg) if cfg.subtitles else None
    hint = ""
    if cfg.get("autopost"):
        when = f"по очереди в {', '.join(cfg.post_times)}" if cfg.get("post_times") else "сразу"
        if cfg.get("is_other"):
            hint = ("\n✅ — в их тт, ютуб и инсту при следующем запуске бота (обычно в пределах 1–2 часов), "
                    "ссылки пришлю — сдай их за 30 минут · ❌ — мимо"
                    "\nжми ✅, когда ближайшие пару часов телефон будет под рукой")
        else:
            hint = f"\n✅ — в тт, ютуб и инсту {when}" + (" · 📣 — в твой канал" if cfg.get("tg_button") else "") + " · ❌ — мимо"
            if cfg.get("autopick_hours"):
                n = int(cfg.get("autopick_count") or 1)
                hint += (f"\nчерез {cfg.autopick_hours} ч лучшие {n} встанут в очередь сами"
                         if n > 1 else f"\nне выберешь за {cfg.autopick_hours} ч — сам поставлю в очередь клип №1")
                hint += " · ❌ — этот не ставить"
        hint += "\nсвоя подпись: ответь на клип текстом, потом жми кнопку"
    _safe("заголовок", lambda: tg.text(
        cfg.get("label", "") + f"🎬 {src.title}\n{human_len(src.duration)} · лучших моментов: {len(chosen)}. "
        f"присылаю по одному, сверху лучшие" + hint))

    budget = float(os.environ.get("CLIPPER_BUDGET_MIN", "250")) * 60
    results = []
    batch = {"key": f"{cfg.get('channel_key')}:{getattr(src, 'vod_id', '') or src.title}"[:120], "at": time.time(),
             "own": not cfg.get("is_other"), "clips": []}
    if cfg.get("autopost"):
        st["batches"] = (st.get("batches") or [])[-29:] + [batch]   # the poster reads these
    for rank_i, c in enumerate(chosen, 1):
        if time.time() - START > budget:
            left = len(chosen) - rank_i + 1
            log(f"время запуска на исходе, не успеваю ещё {left}")
            _safe("остаток", lambda: tg.text(
                f"не успел ещё {left} клипов: GitHub даёт запуску 5 часов. лучшие уже выше", silent=True))
            break
        try:
            if "piece" not in c:
                _fetch(src, c, raw)
            src_dur = c["end"] - c["start"]
            ru, en = subtitles(raw, c, cfg, subs_asr) if subs_asr else ([], [])
            if cfg.get("avoid_slurs") and text.SLUR.search(" ".join(x["text"] for x in ru)):
                # the fast model heard the moment cleaner than it is: the accurate subtitles carry a slur
                # (Hoodrich 09.12, «spending 400 on cologne») — never on a paid page
                log(f"  {hms(c['start'])}: в субтитрах оскорбление — для кампании не беру")
                continue
            ed = edit.plan(c, src_dur, ru, raw, cfg)          # jump cuts, punch-in, hook title
            brain = c.get("llm") or {}
            raw_hook = captions.clean(brain.get("hook") or "")
            hook, hook_src = captions._fit(raw_hook, 34), "мозг"
            if len(raw_hook) > 34:   # a cut title reads as nonsense: ask for a shorter one instead
                hook = ""
            if cfg.get("edit_hook", True) and len(hook) < 6 and llm.provider(cfg):
                # no title from the ranking: the brain writes one from the clip's own words
                hook = captions._fit(captions.clean(llm.title(cfg, " ".join(x["text"] for x in ru)) or ""), 34)
                hook_src = "мозг по тексту клипа"
            if cfg.get("edit_hook", True) and len(hook) >= 6:
                ed["hook"] = hook
            else:   # never a title made of the clip's own words: no brain title — no title
                ed["hook"], hook_src = "", "без заголовка"
                if cfg.get("is_other") and not cfg.get("demo"):
                    log(f"  {hms(c['start'])}: мозг не дал заголовок — для кампании без заголовка не режу")
                    continue
            ru = edit.apply_times(ru, ed["segments"])
            en = edit.apply_times(en, ed["segments"])
            dur = ed["out_dur"]
            name = f"{rank_i:02d}_{hms(c['start']).replace(':', '-')}"
            cgeo = geo
            if geo["layout"] == "square":   # follow the speaker clip by clip
                if c["id"] not in faces:
                    try:
                        faces[c["id"]] = face_at(c["piece"], c, workdir)
                    except Exception:
                        faces[c["id"]] = None
                if region and faces.get(c["id"]) and not _inside(faces[c["id"]], region):
                    faces[c["id"]] = None
                if faces.get(c["id"]):
                    cgeo = render.geometry(src_w, src_h, "square", face=faces[c["id"]], bar=bar, region=region)
            elif cam and geo["layout"] == "cam_top" and (seen.get(c["id"]) or ("",))[0] == "wallpaper" \
                    and min(cam["box"][2] * src_w, cam["box"][3] * src_h) >= 300:
                # under the small webcam only a stream background, no game: the same wallpaper twice is no clip —
                # a square on the speaker inside the webcam (the "still" layout, decided clip by clip;
                # a webcam under 300 px would be blown up into mush, then the wallpaper stays)
                try:
                    f = face_at(c["piece"], c, workdir)
                except Exception:
                    f = None
                if f and not _inside(f, cam["box"]):
                    f = None
                if not f and cam.get("face"):
                    fb = cam["face"]
                    f = (fb[0] + fb[2] / 2, fb[1] + fb[3] / 2)
                cgeo = render.geometry(src_w, src_h, "square", face=f, bar=bar, region=cam["box"])
                log(f"  {hms(c['start'])}: под вебкой заставка — квадрат на говорящем внутри вебки")
            ass = render.write_ass(os.path.join(workdir, f"{name}.ass"), cgeo, ru, en,
                                   cfg.handle_text, dur, hook=ed["hook"],
                                   karaoke=cfg.get("edit_karaoke", True),
                                   hook_sec=dur if cfg.get("hook_full") else 3.2)
            out = os.path.join(outdir, f"{name}.mp4")
            render.render(c["piece"], c["start"] - c["origin"], src_dur, cgeo, out, workdir, cfg.fps,
                          os.path.basename(ass), ed["segments"], ed["zoom"], overlay=overlay)
            log(f"  монтаж: вырезано {ed['cut']} с пауз, зум на {ed['zoom']}, заголовок «{ed['hook']}» ({hook_src})")
            clean = None
            if cfg.send_clean_copy:
                clean = os.path.join(outdir, f"{name}_clean.mp4")
                render.render(c["piece"], c["start"] - c["origin"], src_dur, cgeo, clean, workdir,
                              cfg.fps, None, ed["segments"], ed["zoom"], overlay=overlay)
            said = " ".join(x["text"] for x in ru) or text.norm_line(
                text.window_text(c["segs"], c["start"], c["end"]))
            english = " ".join(x["text"] for x in en)
            r = {"rank": rank_i, "path": out, "clean": clean, "start": round(c["start"], 2),
                 "end": round(c["end"], 2), "dur": round(dur, 2), "said": said,
                 "why": (c.get("llm") or {}).get("why", ""), "marked": c["marked"],
                 "loud_db": c["loud_db"], "score": round(c["final"], 2), "hook": ed["hook"],
                 "brain": (c.get("llm") or {}).get("score"),
                 "link": src.link(c["start"])}
            results.append(r)
            log(f"клип {rank_i}: {hms(c['start'])} +{dur:.0f}с «{said[:60]}»")
            msg, buttons = _caption(r), None
            if cfg.get("autopost"):
                caps = brain if (brain.get("cap_ru") or brain.get("cap_en")) else (
                    llm.post_caption(cfg, said, r["why"], ed["hook"]) or {})
                post_text = captions.compose(cfg, caps.get("cap_ru"), caps.get("cap_en"), ru, en, dur)
                r["post_text"], r["cap_src"] = post_text, "мозг" if (caps.get("cap_ru") or caps.get("cap_en")) else "нет"
                msg += "\n" + captions.CAPTION_LINE + post_text
                if cfg.get("is_other"):
                    buttons = [[("✅ Выложить", f"post:{cfg.get('channel_key')}"), ("❌ Мимо", "skip")]]
                else:
                    buttons = [[("✅ Выложить", "post:own")] + ([("📣 В телегу", "tg")] if cfg.get("tg_button") else [])
                               + [("❌ Мимо", "skip")]]
            sent = {}

            def _send():
                sent["m"] = tg.video(r["path"], msg, 1080, 1920, r["dur"], buttons)
            _safe(f"клип {rank_i}", _send)
            m = sent.get("m") or {}
            if cfg.get("autopost") and m.get("message_id"):
                batch["clips"].append({"mid": m["message_id"], "rank": rank_i, "caption": msg,
                                       "brain": (c.get("llm") or {}).get("score"),
                                       "file_id": (m.get("video") or m.get("document") or {}).get("file_id")})
            if clean:
                _safe(f"чистый клип {rank_i}", lambda: tg.document(clean, f"#{rank_i} без субтитров"))
        except Exception as e:
            log(f"клип {rank_i} не получился: {e}")
        finally:
            piece = c.get("piece")
            if piece and isinstance(src, TwitchSource) and os.path.exists(piece):
                os.remove(piece)

    with open(os.path.join(outdir, "clips.json"), "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=1)
    n = len(results)
    word = "клип" if n % 10 == 1 and n % 100 != 11 else \
        "клипа" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "клипов"
    _safe("итог", lambda: tg.text(cfg.get("label", "") + f"всё, {n} {word} с «{src.title}»", silent=True))
    return results
