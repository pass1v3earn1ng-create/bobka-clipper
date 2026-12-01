"""Pictures of finished clips (a few frames side by side) and their texts, so the clips can be checked
without downloading the videos: python -m clipper previews <clips dir> <out dir>."""
import json
import os

AT = (0.7, 0.3, 0.6, 0.92)   # the first frame shows the title, the rest how the clip goes on


def sheet(mp4, out_jpg, width=270):
    import cv2
    import numpy as np
    cap = cv2.VideoCapture(mp4)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    n = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
    dur = n / fps if n else 0
    frames = []
    for i, t in enumerate(AT):
        sec = t if i == 0 else dur * t
        cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, sec) * 1000)
        ok, fr = cap.read()
        if not ok:
            continue
        h = int(fr.shape[0] * width / fr.shape[1])
        frames.append(cv2.resize(fr, (width, h), interpolation=cv2.INTER_AREA))
    cap.release()
    if not frames:
        return False
    gap = np.full((frames[0].shape[0], 6, 3), 255, np.uint8)
    row = [frames[0]]
    for f in frames[1:]:
        row += [gap, f]
    cv2.imwrite(out_jpg, np.hstack(row), [cv2.IMWRITE_JPEG_QUALITY, 72])
    return True


def make(src, dst):
    os.makedirs(dst, exist_ok=True)
    meta = {}
    for root, _, files in os.walk(src):
        if "clips.json" in files:
            try:
                for r in json.load(open(os.path.join(root, "clips.json"), encoding="utf-8")):
                    meta[os.path.basename(r.get("path") or "")] = r
            except ValueError:
                pass
    made = []
    for root, _, files in os.walk(src):
        for name in sorted(files):
            if not name.endswith(".mp4") or name.endswith("_clean.mp4"):
                continue
            stem = os.path.splitext(name)[0]
            folder = os.path.basename(root.rstrip("/"))
            tag = f"{folder}__{stem}" if folder not in ("", ".", os.path.basename(src.rstrip("/"))) else stem
            if sheet(os.path.join(root, name), os.path.join(dst, tag + ".jpg")):
                r = meta.get(name, {})
                made.append({"file": tag + ".jpg", "dur": r.get("dur"), "hook": r.get("hook"), "said": r.get("said"),
                             "why": r.get("why"), "brain": r.get("brain"), "post_text": r.get("post_text"),
                             "link": r.get("link")})
    with open(os.path.join(dst, "clips.json"), "w", encoding="utf-8") as f:
        json.dump(made, f, ensure_ascii=False, indent=1)
    print(f"превью: {len(made)}")
    return made
