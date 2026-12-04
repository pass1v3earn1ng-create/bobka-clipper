"""The text a clip is posted with — taken from what was actually said on stream,
no invented jokes. A text reply to the clip in Telegram replaces it."""
import re

from .text import SWEAR

CAPTION_LINE = "✍️ "
TAIL_SEC = 10.0   # the reaction sits at the end of a clip


def clean(text):
    """No swearing in captions and titles: YouTube cuts ads for it, TikTok hides it."""
    text = text or ""
    for pat, rep in ((r"\bwhat\s+the\s+(fuck|hell|shit)\w*", "what"), (r"\b(holy|oh)\s+(?=(shit|fuck))", " "),
                     (r"\bчто\s+за\s+(хуйн\w*|хрен\w*|бля\w*)", "что"), (r"\bда\s+ну\s+нахуй", "да ну")):
        text = re.sub(pat, rep, text, flags=re.I)
    text = SWEAR.sub(" ", text)
    text = re.sub(r"\s+([,.!?…])", r"\1", text)
    text = re.sub(r"([,.!?…]){2,}", r"\1", text)
    return re.sub(r"\s+", " ", text).strip(" ,.-—–").lower()


def _fit(text, n, from_end=False):
    if len(text) <= n:
        return text
    if from_end:
        tail = text[-n:]
        parts = tail.split(" ", 1)
        return (parts[1] if len(parts) > 1 and parts[1] else tail).strip(" ,.-—–")
    head = text[:n].rsplit(" ", 1)[0]
    return (head or text[:n]).strip(" ,.-—–")


def quote(chunks, dur, n):
    """What was said in the last seconds of the clip, cleaned and cut to n characters."""
    if isinstance(chunks, str):
        return _fit(clean(chunks), n, from_end=True)
    tail = [c["text"] for c in chunks if c["start"] >= dur - TAIL_SEC] or [c["text"] for c in chunks]
    return _fit(clean(" ".join(tail)), n, from_end=True)


def template(cfg, ru, en, dur):
    """Own clips: "русский | english #теги" (≤100).
    Other streamers: "#ad @mention <english> #теги" — disclosure and the tag first, as campaigns require."""
    tags = (cfg.get("hashtags") or "").strip()
    mention = (cfg.get("mention") or "").strip()
    if cfg.get("is_other"):
        ad = (cfg.get("disclosure") or "").strip()
        base = quote(en if en else ru, dur, max(30, 95 - len(tags) - len(mention) - len(ad)))
        words = " ".join(x for x in (ad, mention, base, tags) if x).split()   # the @ in the first line
        return " ".join(w for i, w in enumerate(words) if not (w.startswith(("#", "@")) and w in words[:i]))
    ru_q = quote(ru, dur, 48)
    en_q = quote(en, dur, max(0, 96 - len(tags) - len(ru_q) - 3)) if en else ""
    base = f"{ru_q} | {en_q}" if ru_q and en_q else (ru_q or en_q)
    return f"{base} {tags}".strip()


STYLE_EXAMPLES = {"я больше не сяду за руль", "почему со мной так", "нпс тут вообще без тормозов"}


def bare(cfg):
    """No caption words: only what must be there (#ad and @ for campaigns, hashtags)."""
    tags = (cfg.get("hashtags") or "").strip()
    if cfg.get("is_other"):
        return " ".join(x for x in ((cfg.get("disclosure") or "").strip(), (cfg.get("mention") or "").strip(), tags) if x)
    return tags


def words_of(text):
    """The caption's own words: without #tags, @mentions and the English half."""
    base = (text or "").split(" | ")[0]
    return re.findall(r"[^\W\d_]+", re.sub(r"[#@]\S+", " ", base).lower())


def looks_quoted(text, quote):
    """True when a caption is just the clip's own words (the old template) or has no words at all."""
    w = words_of(text)
    if len(w) < 2:
        return True
    q = set(re.findall(r"[^\W\d_]+", (quote or "").lower()))
    return bool(q) and sum(x in q for x in w) >= 0.6 * len(w)


def copies(text, quote):
    """True when the caption's words run word for word inside what was said (a cut-out quote)."""
    w = words_of(text)
    q = " " + " ".join(re.findall(r"[^\W\d_]+", (quote or "").lower())) + " "
    return len(w) >= 2 and (" " + " ".join(w) + " ") in q


def compose(cfg, cap_ru, cap_en, ru, en, dur):
    """The caption from what the brain wrote. Never from the clip's own words: without it — bare()."""
    tags = (cfg.get("hashtags") or "").strip()
    if cfg.get("is_other"):
        base = clean(cap_en)
        if len(base) < 4:
            return bare(cfg)
        ad, mention = (cfg.get("disclosure") or "").strip(), (cfg.get("mention") or "").strip()
        tag_list = tags.split()
        # the whole thought beats the hashtags: drop tags from the end before cutting the caption
        while tag_list and len(" ".join(x for x in (ad, mention, base, " ".join(tag_list)) if x)) > 100:
            tag_list.pop()
        base = _fit(base, max(30, 99 - len(" ".join(tag_list)) - len(mention) - len(ad) - 2))
        words = " ".join(x for x in (ad, mention, base, " ".join(tag_list)) if x).split()
        return " ".join(w for i, w in enumerate(words) if not (w.startswith(("#", "@")) and w in words[:i]))
    r, e = clean(cap_ru), clean(cap_en)
    if r.lower() in STYLE_EXAMPLES:   # the brain copied a style example from its instructions
        r, e = "", ""
    if len(r) < 4 and len(e) < 4:
        return bare(cfg)
    r = _fit(r, 48)
    e = _fit(e, max(0, 96 - len(tags) - len(r) - 3))
    base = f"{r} | {e}" if r and e else (r or e)
    return f"{base} {tags}".strip()


def tidy(text, n=150):
    return _fit(clean(text), n) if text else ""


def for_telegram(post_text):
    """Her Telegram channel: Russian only, no hashtags."""
    ru = (post_text or "").split(" | ")[0]
    return re.sub(r"\s*#\S+", "", ru).strip()


def from_message(caption):
    """The suggested post text, read back from the clip message in Telegram."""
    lines = (caption or "").splitlines()
    for line in lines:
        if line.startswith(CAPTION_LINE):
            return line[len(CAPTION_LINE):].strip()
    return ""   # never the clip's own words: the poster asks the brain for a caption instead


def quote_of(caption):
    """What was said in the clip, from its «…» line in the Telegram message."""
    for line in (caption or "").splitlines():
        if line.startswith("«") and line.endswith("»"):
            return line[1:-1]
    return ""
