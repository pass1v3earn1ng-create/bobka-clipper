"""Vertical 9:16 clip: webcam on top + game below (or game on a blurred background,
or — for campaigns — a 1:1 square on the speaker over a blurred background under their watermark),
subtitles in the channel style, loudness evened out for phones."""
import os
import shutil

from .text import ATTACH
from .util import FONTS, run

OUT_W, OUT_H = 1080, 1920
WHITE, BLACK, LIME = "&H00FFFFFF", "&H00100C0C", "&H002EFFC8"   # ASS colours are &HAABBGGRR


def _even(v):
    return int(round(v / 2.0)) * 2


def overlay_bar(path):
    """(top, bottom) of the solid full-width band in a campaign watermark PNG, in output pixels."""
    try:
        import cv2
        import numpy as np
        im = cv2.imread(path, cv2.IMREAD_UNCHANGED)
        if im is None or im.ndim < 3 or im.shape[2] < 4:
            return None
        rows = np.where((im[:, :, 3] > 128).mean(axis=1) >= 0.9)[0]
        if not len(rows):
            return None
        k = OUT_H / float(im.shape[0])
        return int(rows.min() * k), int(rows.max() * k)
    except Exception:
        return None


def geometry(src_w, src_h, layout, cam_box=None, face=None, bar=None, region=None):
    """Crops (in source pixels) and where the text goes (in output pixels).
    square: face = (x, y) of the speaker's face in fractions of the frame; bar = overlay_bar();
    region = [x, y, w, h] in fractions: keep the square inside it (a webcam panel over a still picture)."""
    if layout == "square":
        if region:
            rx, ry = region[0] * src_w, region[1] * src_h
            rw, rh = min(region[2] * src_w, src_w - rx), min(region[3] * src_h, src_h - ry)
            side = max(2, int(min(rw, rh)) // 2 * 2)
            lo_x, hi_x, lo_y, hi_y = rx, rx + rw - side, ry, ry + rh - side
            fx, fy = face or (region[0] + region[2] / 2, region[1] + region[3] * 0.42)
        else:
            side = _even(min(src_w, src_h))
            lo_x, hi_x, lo_y, hi_y = 0, src_w - side, 0, src_h - side
            fx, fy = face or (0.5, 0.42)
        sx = _even(min(max(fx * src_w - side / 2, lo_x), hi_x))
        sy = _even(min(max(fy * src_h - side * 0.42, lo_y), hi_y))
        sx, sy = max(0, min(sx, int(src_w) - side)), max(0, min(sy, int(src_h) - side))   # rounding never leaves the frame
        if bar:   # the watermark band sits across the bottom edge of the square
            top = _even(max(0, min(OUT_H - OUT_W, (bar[0] + bar[1]) / 2 - OUT_W)))
            tag_y = bar[1] + 20
        else:
            top = (OUT_H - OUT_W) // 2
            tag_y = top + OUT_W + 24
        face_y = min(0.75, max(0.2, (fy * src_h - sy) / side))
        return {"layout": "square", "sq": (side, sx, sy), "top": top, "face_y": face_y,
                "ru_y": top + int(OUT_W * 0.8), "tag": (OUT_W // 2, tag_y, 8)}
    if layout == "cam_top" and cam_box:
        x, y, w, h = cam_box[0] * src_w, cam_box[1] * src_h, cam_box[2] * src_w, cam_box[3] * src_h
        cam_h = max(520, min(820, _even(OUT_W * h / max(w, 1))))
        target = OUT_W / cam_h
        if w / h > target:            # wider than the panel: trim the sides
            nw = h * target
            x += (w - nw) / 2
            w = nw
        else:                         # taller: trim mostly from the bottom, keep the head
            nh = w / target
            y += (h - nh) * 0.35
            h = nh
        cam = (_even(w), _even(h), _even(x), _even(y))
        game_h = OUT_H - cam_h
        gw = src_h * OUT_W / game_h
        gh = src_h
        if gw > src_w:
            gw, gh = src_w, src_w * game_h / OUT_W
        gw, gh = _even(gw), _even(gh)
        gy = _even((src_h - gh) / 2)
        # slide the game crop sideways if the webcam sits inside it
        best = None
        for gx in sorted({_even((src_w - gw) / 2), 0, _even(src_w - gw)},
                         key=lambda v: abs(v - (src_w - gw) / 2)):
            ox = max(0, min(gx + gw, cam[2] + cam[0]) - max(gx, cam[2]))
            oy = max(0, min(gy + gh, cam[3] + cam[1]) - max(gy, cam[3]))
            overlap = ox * oy / float(gw * gh)
            if best is None or overlap < best[0] - 0.02:
                best = (overlap, gx)
        gx = best[1]
        cl, cr = cam[2], cam[2] + cam[0]
        if min(gy + gh, cam[3] + cam[1]) > max(gy, cam[3]):   # webcam shares rows with the crop
            if gx < cr < gx + 0.3 * gw:                       # its right edge pokes in from the left
                gx = min(_even(cr + 6), src_w - gw)
            elif gx + 0.7 * gw < cl < gx + gw:                # its left edge pokes in from the right
                gx = max(0, _even(cl - gw - 6))
        game = (gw, gh, gx, gy)
        ru_y = cam_h + int(game_h * 0.27)
        return {"layout": "cam_top", "cam": cam, "game": game, "cam_h": cam_h,
                "ru_y": ru_y, "tag": (28, cam_h + 22, 7),
                "game_crop_frac": [game[2] / src_w, game[3] / src_h, gw / src_w, gh / src_h]}
    # game in the middle on a blurred copy of itself
    fw = _even(src_w * 0.84)
    fg_h = _even(OUT_W * src_h / fw)
    top = (OUT_H - fg_h) // 2
    return {"layout": "blur", "fg_w": fw, "fg_h": fg_h, "top": top,
            "ru_y": top - 70, "tag": (OUT_W // 2, top + fg_h + 26, 8)}


def _t(sec):
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int(sec % 3600 // 60)
    return f"{h}:{m:02d}:{sec % 60:05.2f}"


def _esc(text):
    return text.replace("\\", "/").replace("{", "(").replace("}", ")").replace("\n", " ")


def _wrap(text, width=20):
    """Two lines at most, split near the middle."""
    if len(text) <= width or " " not in text:
        return text
    mid = len(text) // 2
    cut = min((i for i, ch in enumerate(text) if ch == " "), key=lambda i: abs(i - mid))
    return text[:cut] + "\\N" + text[cut + 1:]


HILITE, PLAIN = r"\c&H2EFFC8&", r"\c&HFFFFFF&"   # lime word that is being said, white the rest


def _karaoke(c):
    """One event per word: the whole line, the current word lit up."""
    ws = c.get("words") or []
    if len(ws) < 2:
        return [(c["start"], c["end"], _esc(c["text"]), True)]
    out = []
    for i, w in enumerate(ws):
        s = c["start"] if i == 0 else w["start"]
        e = ws[i + 1]["start"] if i + 1 < len(ws) else c["end"]
        if e - s < 0.04:
            continue
        txt = ""
        for j, x in enumerate(ws):
            piece = f"{{{HILITE}}}{_esc(x['text'])}{{{PLAIN}}}" if j == i else _esc(x["text"])
            txt += piece if (not txt or ATTACH.match(x["text"] or "")) else " " + piece
        out.append((s, e, txt, i == 0))
    return out or [(c["start"], c["end"], _esc(c["text"]), True)]


def hook_pos(geo):
    if geo["layout"] == "cam_top":
        return OUT_W // 2, geo["cam_h"]
    if geo["layout"] == "square":   # the title sits above the square
        return OUT_W // 2, max(120, geo["top"] // 2)
    return OUT_W // 2, max(200, geo["top"] - 250)


def write_ass(path, geo, ru, en, handle, dur, hook="", karaoke=True, hook_sec=3.2):
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {OUT_W}", f"PlayResY: {OUT_H}",
        "WrapStyle: 0", "ScaledBorderAndShadow: yes", "YCbCr Matrix: TV.709", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: RU,Onest ExtraBold,76,{WHITE},{WHITE},{BLACK},&H8C000000,0,0,0,0,100,100,0,0,1,6,3,2,70,70,0,1",
        f"Style: EN,Onest SemiBold,46,{LIME},{LIME},{BLACK},&H8C000000,0,0,0,0,100,100,0,0,1,4,2,8,90,90,0,1",
        f"Style: TAG,Dela Gothic One,30,{LIME},{LIME},&H38100C0C,&H00000000,0,0,0,0,100,100,1,0,3,9,0,7,0,0,0,1",
        f"Style: HOOK,Onest ExtraBold,66,{BLACK},{BLACK},{LIME},&H00000000,0,0,0,0,100,100,0,0,3,16,0,5,60,60,0,1",
        f"Style: TITLE,Onest ExtraBold,62,{BLACK},{BLACK},{WHITE},&H00000000,0,0,0,0,100,100,0,0,3,18,0,5,60,60,0,1",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    ru_y = geo["ru_y"]
    for c in ru:
        pop = r"\fscx88\fscy88\t(0,90,\fscx100\fscy100)"
        parts = _karaoke(c) if karaoke else [(c["start"], c["end"], _esc(c["text"]), True)]
        for s, e, txt, first in parts:
            lines.append(f"Dialogue: 2,{_t(s)},{_t(e)},RU,,0,0,0,,"
                         f"{{\\an2\\pos({OUT_W // 2},{ru_y}){pop if first else ''}}}{txt}")
    tag_from = 0.0
    if hook:
        hx, hy = hook_pos(geo)
        anim = r"\fad(0,250)\fscx70\fscy70\t(0,130,\fscx106\fscy106)\t(130,220,\fscx100\fscy100)"
        style = "TITLE" if geo["layout"] == "square" else "HOOK"
        lines.append(f"Dialogue: 3,{_t(0)},{_t(min(hook_sec, dur))},{style},,0,0,0,,"
                     f"{{\\an5\\pos({hx},{hy}){anim}}}{_wrap(_esc(hook))}")
        tag_from = 0.0 if geo["layout"] == "square" else min(hook_sec, dur)   # square: the tag has its own place
    for c in en:
        lines.append(f"Dialogue: 1,{_t(c['start'])},{_t(c['end'])},EN,,0,0,0,,"
                     f"{{\\an8\\pos({OUT_W // 2},{ru_y + 14})}}{_esc(c['text'])}")
    if handle:
        x, y, an = geo["tag"]
        lines.append(f"Dialogue: 0,{_t(tag_from)},{_t(dur + 1)},TAG,,0,0,0,,"
                     f"{{\\an{an}\\pos({x},{y})}}{_esc(handle)}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def _compose(geo):
    """[0:v] → [comp]: the 1080x1920 picture before effects and text."""
    if geo["layout"] == "cam_top":
        cw, ch, cx, cy = geo["cam"]
        gw, gh, gx, gy = geo["game"]
        return (f"[0:v]setpts=PTS-STARTPTS,split=2[c][g];"
                f"[c]crop={cw}:{ch}:{cx}:{cy},scale={OUT_W}:{geo['cam_h']}:flags=lanczos,setsar=1[top];"
                f"[g]crop={gw}:{gh}:{gx}:{gy},scale={OUT_W}:{OUT_H - geo['cam_h']}:flags=lanczos,setsar=1[bot];"
                f"[top][bot]vstack=inputs=2[comp]")
    fw, fh, top = geo["fg_w"], geo["fg_h"], geo["top"]
    return (f"[0:v]setpts=PTS-STARTPTS,split=2[b][f];"
            f"[b]scale=-2:480,crop=270:480,gblur=sigma=14,scale={OUT_W}:{OUT_H},"
            f"eq=brightness=-0.14:saturation=1.15,setsar=1[bg];"
            f"[f]crop={fw}:ih:(iw-{fw})/2:0,scale={OUT_W}:{fh}:flags=lanczos,setsar=1[fg];"
            f"[bg][fg]overlay=0:{top}[comp]")


def _zoom_expr(zoom, amount=0.12):
    t0, t1 = zoom
    return f"1+{amount}*clip((t-{t0:.3f})/0.25,0,1)*clip(({t1:.3f}-t)/0.3,0,1)"


def _graph(geo, fps, ass_name, segments=None, zoom=None, audio=True):
    """Full filter graph → [v] (and [a] when audio): composition, jump cuts, punch-in, text."""
    parts = [_compose(geo)]
    v, a = "comp", None
    if audio:
        parts.append("[0:a]asetpts=PTS-STARTPTS,aresample=48000[a0]")
        a = "a0"
    segs = segments or []
    if len(segs) > 1:
        n = len(segs)
        parts.append(f"[{v}]split={n}" + "".join(f"[vs{i}]" for i in range(n)))
        if audio:
            parts.append(f"[{a}]asplit={n}" + "".join(f"[as{i}]" for i in range(n)))
        pairs = ""
        for i, (s0, s1) in enumerate(segs):
            parts.append(f"[vs{i}]trim=start={s0:.3f}:end={s1:.3f},setpts=PTS-STARTPTS[vt{i}]")
            pairs += f"[vt{i}]"
            if audio:
                parts.append(f"[as{i}]atrim=start={s0:.3f}:end={s1:.3f},asetpts=PTS-STARTPTS[at{i}]")
                pairs += f"[at{i}]"
        parts.append(pairs + f"concat=n={n}:v=1:a={1 if audio else 0}[vcat]" + ("[acat]" if audio else ""))
        v, a = "vcat", ("acat" if audio else None)
    if zoom:
        z = _zoom_expr(zoom)
        fy = geo["cam_h"] / 2 if geo["layout"] == "cam_top" else OUT_H / 2   # punch in on the face
        parts.append(f"[{v}]scale=w='2*trunc({OUT_W // 2}*({z}))':h='2*trunc({OUT_H // 2}*({z}))'"
                     f":eval=frame:flags=bicubic,"
                     f"crop={OUT_W}:{OUT_H}:'(iw-{OUT_W})/2':'(ih/{OUT_H}-1)*{fy:.0f}'[vz]")
        v = "vz"
    tail = f"fps={fps},format=yuv420p" + (f",ass={ass_name}:fontsdir=fonts" if ass_name else "")
    parts.append(f"[{v}]{tail}[v]")
    if audio:
        parts.append(f"[{a}]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]")
    return ";".join(parts)


def _graph_square(geo, fps, ass_name, segments=None, zoom=None, audio=True, overlay_name=None):
    """Campaign style: jump cuts first, then a 1:1 square on the speaker over a blurred copy,
    the punch-in inside the square only, their watermark on top, then the text."""
    parts = ["[0:v]setpts=PTS-STARTPTS[v0]"]
    v, a = "v0", None
    if audio:
        parts.append("[0:a]asetpts=PTS-STARTPTS,aresample=48000[a0]")
        a = "a0"
    segs = segments or []
    if len(segs) > 1:
        n = len(segs)
        parts.append(f"[{v}]split={n}" + "".join(f"[vs{i}]" for i in range(n)))
        if audio:
            parts.append(f"[{a}]asplit={n}" + "".join(f"[as{i}]" for i in range(n)))
        pairs = ""
        for i, (s0, s1) in enumerate(segs):
            parts.append(f"[vs{i}]trim=start={s0:.3f}:end={s1:.3f},setpts=PTS-STARTPTS[vt{i}]")
            pairs += f"[vt{i}]"
            if audio:
                parts.append(f"[as{i}]atrim=start={s0:.3f}:end={s1:.3f},asetpts=PTS-STARTPTS[at{i}]")
                pairs += f"[at{i}]"
        parts.append(pairs + f"concat=n={n}:v=1:a={1 if audio else 0}[vcat]" + ("[acat]" if audio else ""))
        v, a = "vcat", ("acat" if audio else None)
    side, sx, sy = geo["sq"]
    parts.append(f"[{v}]split=2[b][f]")
    parts.append(f"[b]scale=-2:480,crop=270:480,gblur=sigma=14,scale={OUT_W}:{OUT_H},"
                 f"eq=brightness=-0.14:saturation=1.15,setsar=1[bg]")
    sq = f"[f]crop={side}:{side}:{sx}:{sy},scale={OUT_W}:{OUT_W}:flags=lanczos,setsar=1"
    if zoom:
        z = _zoom_expr(zoom)
        fy = geo.get("face_y", 0.42) * OUT_W
        sq += (f",scale=w='2*trunc({OUT_W // 2}*({z}))':h='2*trunc({OUT_W // 2}*({z}))'"
               f":eval=frame:flags=bicubic,crop={OUT_W}:{OUT_W}:'(iw-{OUT_W})/2':'(ih/{OUT_W}-1)*{fy:.0f}'")
    parts.append(sq + "[sq]")
    parts.append(f"[bg][sq]overlay=0:{geo['top']}[comp]")
    v = "comp"
    if overlay_name:
        parts.append(f"movie={overlay_name},format=rgba[ovl]")
        parts.append(f"[{v}][ovl]overlay=0:0[wm]")
        v = "wm"
    tail = f"fps={fps},format=yuv420p" + (f",ass={ass_name}:fontsdir=fonts" if ass_name else "")
    parts.append(f"[{v}]{tail}[v]")
    if audio:
        parts.append(f"[{a}]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]")
    return ";".join(parts)


def _has_audio(path):
    try:
        p = run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                 "-of", "csv=p=0", path], timeout=60)
        return bool((p.stdout or "").strip())
    except Exception:
        return True


def prepare_fonts(workdir):
    dst = os.path.join(workdir, "fonts")
    if not os.path.isdir(dst):
        shutil.copytree(FONTS, dst)


def render(src, offset, dur, geo, out_path, workdir, fps=30, ass_name=None, segments=None, zoom=None,
           overlay=None):
    """src: video file; offset: where the clip starts inside it (seconds).
    segments: parts of [0, dur] to keep (jump cuts); zoom: (t0, t1) of the punch-in, edited time.
    overlay: a campaign watermark PNG (1080x1920 with transparency), square layout only."""
    prepare_fonts(workdir)
    src, out_path = os.path.abspath(src), os.path.abspath(out_path)
    audio = _has_audio(src)
    out_dur = sum(b - a for a, b in segments) if segments else dur
    if geo["layout"] == "square":
        ovl = None
        if overlay and os.path.exists(overlay):
            ovl = "ovl_" + "".join(ch if ch.isalnum() else "_" for ch in os.path.basename(overlay))[:60] + ".png"
            shutil.copyfile(overlay, os.path.join(workdir, ovl))
        graph = _graph_square(geo, fps, ass_name, segments, zoom, audio, ovl)
    else:
        graph = _graph(geo, fps, ass_name, segments, zoom, audio)
    cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{max(0.0, offset):.3f}", "-t", f"{dur + 0.3:.3f}",
           "-i", src, "-filter_complex", graph,
           "-map", "[v]"] + (["-map", "[a]"] if audio else []) + [
           "-t", f"{out_dur:.3f}",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
           "-maxrate", "6M", "-bufsize", "12M", "-profile:v", "high", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out_path]
    run(cmd, timeout=1800, cwd=workdir)
    if os.path.getsize(out_path) > 19 * 1024 * 1024:   # the poster re-downloads it from Telegram: 20 MB max
        kbps = int(17.5 * 8 * 1024 / max(out_dur, 1)) - 160
        small = out_path[:-4] + "_s.mp4"
        run(["ffmpeg", "-v", "error", "-y", "-i", out_path, "-c:v", "libx264", "-preset", "veryfast",
             "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{2 * kbps}k",
             "-c:a", "copy", "-movflags", "+faststart", small], timeout=1800)
        os.replace(small, out_path)
    return out_path
