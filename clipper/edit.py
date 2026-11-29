"""Cosmetic editing of a clip, decided from what is said and heard in it:
- dead air is cut out (long silent pauses shrink to a quick jump cut), never around the peak;
- a punch-in zoom on the peak moment (on the face when the webcam is on top);
- a hook title for the first seconds: the line said at the peak, so people wait for it.
Times are seconds from the clip start; `segments` are the parts of the source that stay."""
import numpy as np

from . import audio, captions
from .text import FILLER, glue

GAP = 0.9            # pauses longer than this are cut
KEEP = 0.15          # what stays on each side of a cut
GUARD = (2.5, 2.0)   # no cuts this long before / after the peak
MAX_CUT = 0.40       # never cut more than this share of the clip
MIN_OUT = 12.0       # and never below this many seconds (clip_min_sec from config wins)


def _words(chunks):
    return sorted((w for c in chunks for w in (c.get("words") or [])), key=lambda w: w["start"])


def _loud(raw, start, dur, hop=0.1):
    a = np.asarray(audio.slice_f32(raw, start, start + dur), dtype=np.float32)
    k = int(audio.SR * hop)
    n = len(a) // k
    if n == 0:
        return np.array([-90.0], np.float32), hop
    blk = a[: n * k].reshape(n, k)
    return 20 * np.log10(np.sqrt(np.mean(blk * blk, axis=1) + 1e-12) + 1e-6), hop


def _cuts(dur, words, peak, raw, abs_start, min_out=MIN_OUT, gap=GAP):
    """Kept segments after removing the quiet pauses between words."""
    if len(words) < 2:
        return [(0.0, dur)]
    db, hop = _loud(raw, abs_start, dur)
    ref = float(np.median(db))
    gaps = [(words[0]["start"] - 0.3, 0.0, words[0]["start"])]   # silence before the first word
    gaps += [(b["start"] - a["end"], a["end"], b["start"]) for a, b in zip(words, words[1:])]
    lo, hi = peak - GUARD[0], peak + GUARD[1]
    clipped = []
    for _, g0, g1 in gaps:   # the part of a pause next to the peak stays
        for a, b in ((g0, min(g1, lo)), (max(g0, hi), g1)):
            if b - a >= gap and not (a < hi and b > lo):
                clipped.append((b - a, a, b))
    removed, total = [], 0.0
    for length, g0, g1 in sorted(clipped, reverse=True):
        seg = db[int(max(0.0, g0) / hop): int(g1 / hop) + 1]
        if len(seg) and float(seg.max()) > ref + 1.0:   # something audible happens in the pause
            continue
        a = 0.0 if g0 <= 0 else g0 + KEEP
        b = g1 - (KEEP if g1 < lo or g1 >= dur or g0 >= hi else 0.0)
        cut = b - a
        if cut <= 0.2 or total + cut > MAX_CUT * dur or dur - total - cut < min_out:
            continue
        removed.append((a, b))
        total += cut
    kept, t = [], 0.0
    for a, b in sorted(removed):
        if a - t > 0.2:
            kept.append((t, a))
        t = b
    if dur - t > 0.2:
        kept.append((t, dur))
    return kept or [(0.0, dur)]


def remap(segments, t, side="start"):
    """Source time → output time. A time inside a cut snaps to the nearest kept edge."""
    out = 0.0
    for a, b in segments:
        if t < a:
            return out if side == "start" else max(0.0, out - 0.01)
        if t <= b:
            return out + t - a
        out += b - a
    return out


def apply_times(chunks, segments):
    """Subtitle chunks (and their words) moved onto the edited timeline; dropped if cut out."""
    if len(segments) == 1 and segments[0][0] == 0:
        return chunks
    res = []
    for c in chunks:
        s, e = remap(segments, c["start"], "start"), remap(segments, c["end"], "end")
        if e - s < 0.15:
            continue
        n = dict(c, start=s, end=e)
        if c.get("words"):
            n["words"] = [dict(w, start=remap(segments, w["start"], "start"),
                               end=remap(segments, w["end"], "end")) for w in c["words"]]
        res.append(n)
    return res


def _hook(words, chunks, peak, dur):
    near = [w["text"] for w in words if peak - 1.8 <= w["start"] <= peak + 2.5]
    text = captions.clean(glue(near))
    if len(text.split()) < 2 or len(text) < 8:
        text = captions.quote(chunks, dur, 34)
    text = captions._fit(text, 34)
    return text if len(text) >= 6 else ""


def plan(c, dur, chunks, raw, cfg):
    peak = float(c.get("t", c["start"] + dur * 0.7)) - c["start"]
    words = [w for w in _words(chunks) if not FILLER.match(w.get("text") or "")]   # an "um" counts as a pause
    segments = [(0.0, dur)]
    if cfg.get("edit_cuts", True) and raw is not None:
        try:
            segments = _cuts(dur, words, peak, raw, c["start"],
                             max(MIN_OUT, float(cfg.get("clip_min_sec") or MIN_OUT)),
                             float(cfg.get("cut_gap") or GAP))
        except Exception:
            segments = [(0.0, dur)]
    out_dur = sum(b - a for a, b in segments)
    zoom = None
    if cfg.get("edit_zoom", True) and 0.5 < peak < dur - 0.5:
        p = remap(segments, peak)
        zoom = (max(0.0, p - 0.35), min(out_dur, p + 1.6))
    hook = _hook(words, chunks, peak, dur) if cfg.get("edit_hook", True) else ""
    return {"segments": segments, "out_dur": round(out_dur, 2), "zoom": zoom, "hook": hook,
            "cut": round(dur - out_dur, 1)}
