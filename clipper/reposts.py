"""Repost campaigns (Content Rewards «reposting»): the brand gives finished videos in a public Google
Drive folder and pays per 1,000 views for posting them. This job takes a few new videos a day from the
folder, fits them to 9:16 for TikTok / Reels / Shorts, writes a caption from what is in the frames and
sends them to her bot with ✅ / ❌. ✅ posts them on her repost pages (Buffer key BUFFER_KEY_REPOSTS,
or by hand without a key) and the bot brings back the links, which she submits within 30 minutes.

A campaign comes from config.yaml `reposts:` or from a message to the bot with the folder link.
python -m clipper reposts"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time

from . import captions, config, llm, telegram
from .util import ROOT, log

STATE = os.path.join(ROOT, "state", "reposts.json")
VIDEO = (".mp4", ".mov", ".m4v", ".webm", ".mkv")
MAX_MB = 18   # the bot can fetch files from Telegram only up to 20 MB


def _load():
    try:
        with open(STATE, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    d.setdefault("sent", {})    # campaign key -> {file id: {day, name, at, mid}}
    d.setdefault("bad", {})     # campaign key -> {file id: why it was skipped}
    d.setdefault("folder_error", {})
    return d


def _save(d):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(STATE + ".tmp", STATE)


def folder_id(url):
    m = re.search(r"drive\.google\.com/drive/(?:u/\d+/)?folders/([\w-]{10,})", url or "")
    return m.group(1) if m else None


def list_folder(url):
    """[(file id, name)] of the videos in a public Google Drive folder (subfolders too)."""
    import gdown
    files = gdown.download_folder(url=url, skip_download=True, quiet=True, remaining_ok=True) or []
    out = []
    for f in files:
        fid = getattr(f, "id", None) or (f[0] if isinstance(f, (list, tuple)) else None)
        path = str(getattr(f, "path", None) or (f[1] if isinstance(f, (list, tuple)) and len(f) > 1 else ""))
        if fid and path.lower().endswith(VIDEO):
            out.append((fid, os.path.basename(path)))
    return sorted(out, key=lambda x: x[1].lower())


def download(fid, out):
    import gdown
    got = gdown.download(id=fid, output=out, quiet=True)
    if not got or not os.path.exists(out) or os.path.getsize(out) < 10_000:
        raise RuntimeError("файл не скачался (доступ к нему закрыт?)")
    return out


def probe(path):
    p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height:format=duration", "-of", "json", path],
                       capture_output=True, text=True, timeout=60)
    js = json.loads(p.stdout or "{}")
    st = (js.get("streams") or [{}])[0]
    return int(st.get("width") or 0), int(st.get("height") or 0), float((js.get("format") or {}).get("duration") or 0)


def fit(src, out, max_sec=180):
    """1080×1920, H.264/AAC, under 18 MB. A video that isn't vertical sits on its own blurred copy."""
    w, h, dur = probe(src)
    if not w or not h or dur < 3:
        raise RuntimeError("это не видео или оно короче 3 секунд")
    dur = min(dur, max_sec)
    kbps = max(800, min(6000, int(MAX_MB * 8 * 1024 / dur) - 160))
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", src, "-t", f"{dur:.2f}"]
    if h >= w * 1.6:
        cmd += ["-vf", "scale=1080:1920:force_original_aspect_ratio=decrease,"
                       "pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1", "-map", "0:v:0", "-map", "0:a:0?"]
    else:
        cmd += ["-filter_complex",
                "[0:v]split=2[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
                "boxblur=30:2,eq=brightness=-0.08[bg];[b]scale=1080:-2[fg];[bg][fg]overlay=0:(H-h)/2,setsar=1[v]",
                "-map", "[v]", "-map", "0:a:0?"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.3)}k",
            "-bufsize", f"{kbps * 2}k", "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", out]
    subprocess.run(cmd, check=True, timeout=900)
    if os.path.getsize(out) > 19.5 * 1024 * 1024:
        raise RuntimeError("видео не влезло в 20 МБ")
    return dur


def frames(path, dur, workdir):
    out = []
    for i, t in enumerate((0.15, 0.5, 0.85)):
        p = os.path.join(workdir, f"f{i}.jpg")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{dur * t:.2f}", "-i", path, "-frames:v", "1",
                        "-vf", "scale=432:-2", "-q:v", "5", p], timeout=60)
        if os.path.exists(p):
            out.append(p)
    return out


def _bare(ccfg):
    return " ".join(x for x in ((ccfg.get("disclosure") or "").strip(), (ccfg.get("mention") or "").strip(),
                                (ccfg.get("hashtags") or "").strip()) if x)


def run(cfg):
    entries = cfg.get("reposts") or []
    if not entries:
        log("кампаний на репост нет")
        return
    tg = telegram.connect(cfg)
    d = _load()
    today = time.strftime("%Y-%m-%d", time.gmtime())
    for e in entries:
        key = e["key"]
        ccfg = config.for_channel(cfg, key)
        per_day = max(1, int(e.get("per_day") or 3))
        sent = d["sent"].setdefault(key, {})
        bad = d["bad"].setdefault(key, {})
        left = per_day - sum(1 for v in sent.values() if v.get("day") == today)
        if left <= 0:
            log(f"{key}: на сегодня уже {per_day}")
            continue
        try:
            files = list_folder(e["folder"])
        except Exception as ex:
            log(f"{key}: папка не открылась ({ex})")
            if d["folder_error"].get(key) != today:   # say it at most once a day
                d["folder_error"][key] = today
                try:
                    tg.text(f"🔁 {e.get('name') or key}: папка с роликами не открывается — "
                            "в кампании проверь, что ссылка на папку правильная и открыта для всех")
                except Exception:
                    pass
            continue
        fresh = [f for f in files if f[0] not in sent and f[0] not in bad]
        log(f"{key}: в папке {len(files)} видео, новых {len(fresh)}, беру {min(left, len(fresh))}")
        for fid, name in fresh[:left]:
            work = tempfile.mkdtemp()
            try:
                src = download(fid, os.path.join(work, "src" + (os.path.splitext(name)[1] or ".mp4")))
                out = os.path.join(work, "post.mp4")
                dur = fit(src, out)
                desc = None
                try:
                    desc = llm.describe(cfg, frames(out, dur, work), e.get("about") or "")
                except Exception as ex:
                    log(f"подпись через мозг не вышла: {ex}")
                cap = captions.clean((desc or {}).get("cap") or e.get("caption") or "")
                post_text = captions.compose(ccfg, None, cap, [], [], dur) if len(cap) >= 4 else _bare(ccfg)
                msg = ((ccfg.get("label") or "") + f"{name} · {dur:.0f} сек\n"
                       "✅ — выложу на страницы репостов и пришлю ссылки, сдай их за 30 минут · ❌ — мимо\n"
                       + captions.CAPTION_LINE + post_text)
                m = tg.video(out, msg, 1080, 1920, dur, [[("✅ Выложить", f"post:{key}"), ("❌ Мимо", "skip")]])
                sent[fid] = {"day": today, "name": name, "at": int(time.time()), "mid": (m or {}).get("message_id")}
                log(f"{key}: отправил {name}")
            except Exception as ex:
                log(f"{key}/{name}: {ex}")
                bad[fid] = str(ex)[:120]
            finally:
                shutil.rmtree(work, ignore_errors=True)
            _save(d)
    _save(d)
