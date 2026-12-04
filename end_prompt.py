#!/usr/bin/env python3
"""App-original helper (wizard-os#1266): the optional "Full discussion ↓" end prompt of a Short.

A Short that links its parent clip on YouTube shows a related-video pill under the player. With render_final
options.end_prompt the last HOLD_S seconds carry one opaque pill with the prompt text and a down arrow pointing at
it. It switches hard on and hard off (no fade: Shorts loop, wizard-os#1168) and sits at the lowest spot that
clears the caption band, every text layer of the style and YouTube's bottom UI (the bottom 22% of the frame).

plan/pill/apply are used by final_render's crop renders (stamp) and style_render's window renders; mask/verify by
the decoded-pixel checks. parse() is imported by the MCP server, so it needs nothing outside the standard library.

stamp <project> [--text T]   - crop renders: place the prompt (caption-style.json band, locked-timeline.json frames),
                               write end-prompt.json + end-prompt.png and draw it on picture-frames/ before encode.py.
"""
from __future__ import annotations

import argparse
import json
from fractions import Fraction
from pathlib import Path

HOLD_S = 2.5
TEXT = "Full discussion"
MAX_TEXT = 32
BOTTOM_UI = 0.22          # YouTube's title, channel and related-video pill
MARGIN = 24               # clear space kept around captions, text layers and the bottom UI
FONT_PX = 60
PAD_X, PAD_Y = 40, 22
FILL = (14, 14, 16)
INK = (255, 255, 255)
PRESENT_MIN = 0.90        # share of the pill's pixels matching it on a frame that shows it
ABSENT_MAX = 0.85         # ... and the most a frame without it may match by chance
PLAN = "end-prompt.json"
PILL = "end-prompt.png"


def parse(value):
    """render_final options.end_prompt -> None (no prompt) or {"text": ...}. Raises ValueError."""
    if value is None or value is False:
        return None
    if value is True:
        return {"text": TEXT}
    if isinstance(value, dict) and set(value) <= {"text"}:
        text = value.get("text", TEXT)
        if isinstance(text, str) and 1 <= len(text.strip()) <= MAX_TEXT and text.isprintable():
            return {"text": " ".join(text.split())}
    raise ValueError(f"end_prompt must be true, false or {{'text': '<1-{MAX_TEXT} characters>'}} (default text "
                     f"'{TEXT}', drawn with a down arrow)")


def start_frame(frames: int, fps) -> int:
    """First frame with the prompt: the last HOLD_S seconds, never the first frame."""
    return max(1, int(frames) - round(HOLD_S * float(Fraction(str(fps)))))


def pill(font_path: str, text: str):
    """The prompt as an RGBA image: opaque rounded pill, white text, a drawn down arrow (fonts lack the glyph)."""
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.truetype(font_path, FONT_PX)
    probe = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
    l, t, r, b = probe.textbbox((0, 0), text, font=font)
    tw, th = r - l, b - t
    aw, gap = round(th * 0.8), round(FONT_PX * 0.3)
    w, h = PAD_X * 2 + tw + gap + aw, PAD_Y * 2 + max(th, round(th * 1.15))
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, w - 1, h - 1), radius=h // 2, fill=FILL + (255,))
    ty = (h - th) // 2 - t
    d.text((PAD_X - l, ty), text, font=font, fill=INK + (255,))
    ax, top, bot = PAD_X + tw + gap, (h - th) // 2, (h + th) // 2
    shaft = max(6, round(aw * 0.28))
    head = round(aw * 0.55)
    cx = ax + aw / 2
    d.rectangle((round(cx - shaft / 2), top, round(cx + shaft / 2), bot - head + 2), fill=INK + (255,))
    d.polygon([(ax, bot - head), (ax + aw, bot - head), (cx, bot)], fill=INK + (255,))
    return img


def place(canvas, size, avoid):
    """[x, y, w, h]: centred, as low as possible above YouTube's bottom UI, clear of every avoid box [x0, y0, x1, y1]."""
    W, H = canvas
    w, h = size
    x = (W - w) // 2
    floor = round(H * (1 - BOTTOM_UI)) - MARGIN
    grown = [(b[0] - MARGIN, b[1] - MARGIN, b[2] + MARGIN, b[3] + MARGIN) for b in avoid if b]
    y = floor - h
    while y >= round(H * 0.08):
        if not any(x < b[2] and x + w > b[0] and y < b[3] and y + h > b[1] for b in grown):
            return [x, y, w, h]
        y -= 4
    raise SystemExit("no clear place for the end prompt above YouTube's bottom UI (captions and text layers fill it)")


def plan(root: Path, frames: int, fps, font_path: str, text: str, avoid, canvas=(1080, 1920)):
    """Place the prompt, write end-prompt.json + end-prompt.png into root, return (plan, pill image)."""
    img = pill(font_path, text)
    box = place(canvas, img.size, avoid)
    first = start_frame(frames, fps)
    f = float(Fraction(str(fps)))
    p = {"text": text, "arrow": "down", "box": box, "start_frame": first, "frames": int(frames) - first,
         "start_s": round(first / f, 3), "seconds": round((int(frames) - first) / f, 3), "fps": str(fps),
         "avoided": [list(b) for b in avoid if b], "bottom_ui_from_y": round(canvas[1] * (1 - BOTTOM_UI)),
         "font_path": font_path, "edges": "hard on / hard off (no fade)"}
    img.save(root / PILL)
    (root / PLAN).write_text(json.dumps(p, indent=2))
    return p, img


def load(root: Path):
    """(plan, pill image) when this render draws the prompt, else (None, None)."""
    if not (root / PLAN).is_file():
        return None, None
    from PIL import Image
    with Image.open(root / PILL) as im:
        return json.loads((root / PLAN).read_text()), im.convert("RGBA")


def apply(img, p, pill_img, frame: int):
    """Draw the prompt on a PIL RGB frame (in place) when frame is in the prompt's range."""
    if p and frame >= p["start_frame"]:
        x, y, _, _ = p["box"]
        img.paste(pill_img, (x, y), pill_img)
    return img


def mask(arr, ref, p, frame: int):
    """A copy of numpy frame arr with the prompt box taken from ref, so a picture check compares the picture only."""
    if not p or frame < p["start_frame"]:
        return arr
    x, y, w, h = p["box"]
    out = arr.copy()
    out[y:y + h, x:x + w] = ref[y:y + h, x:x + w]
    return out


def match(frame_rgb, p, pill_img) -> float:
    """Share of the pill's opaque pixels where the decoded frame shows the pill (every channel within 48)."""
    import numpy as np
    x, y, w, h = p["box"]
    a = np.asarray(pill_img)
    solid = a[..., 3] == 255
    got = frame_rgb[y:y + h, x:x + w].astype(np.int16)
    ok = np.abs(got - a[..., :3].astype(np.int16)).max(axis=-1) <= 48
    return round(float(ok[solid].mean()), 4)


def verify(final: Path, p, pill_img, ffmpeg="ffmpeg") -> dict:
    """Decode final.mp4: the prompt must be on from its first frame to the last, and off on frame 0 and the frame
    right before it starts (hard on, no fade-in)."""
    import subprocess
    import numpy as np
    frames = p["start_frame"] + p["frames"]
    s = p["start_frame"]
    on = sorted({s, s + p["frames"] // 2, frames - 1})
    off = sorted({0, s - 1})
    order = sorted(set(on + off))
    expr = "+".join(f"eq(n\\,{i})" for i in order)
    raw = subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-threads", "1", "-i", str(final), "-map", "0:v:0", "-vf",
                          f"select='{expr}'", "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                         check=True, capture_output=True).stdout
    W, H = 1080, 1920
    if len(raw) != W * H * 3 * len(order):
        raise SystemExit("could not decode the end prompt frames")
    got = {f: match(np.frombuffer(raw[i * W * H * 3:(i + 1) * W * H * 3], np.uint8).reshape(H, W, 3), p, pill_img)
           for i, f in enumerate(order)}
    shown = all(got[f] >= PRESENT_MIN for f in on)
    absent = all(got[f] < ABSENT_MAX for f in off)
    return {"text": p["text"], "box": p["box"], "start_s": p["start_s"], "seconds": p["seconds"],
            "start_frame": s, "last_frame": frames - 1, "match_on": {str(f): got[f] for f in on},
            "match_off": {str(f): got[f] for f in off}, "shown_to_the_end": shown, "absent_before": absent,
            "pass": shown and absent,
            "method": (f"decoded final.mp4 vs the drawn pill: share of its pixels within 48 levels; on its first, middle "
                       f"and last frame >= {PRESENT_MIN}, on frame 0 and the frame before it starts < {ABSENT_MAX}")}


def stamp(a) -> None:
    """Crop renders: the picture frames James' encode.py reads get the prompt; it burns the captions on top."""
    from PIL import Image
    root = a.project
    style = json.loads((root / "caption-style.json").read_text())
    timeline = json.loads((root / "locked-timeline.json").read_text())
    canvas = tuple(timeline.get("canvas") or (1080, 1920))
    p, img = plan(root, int(timeline["frames"]), timeline["fps"], style["font_path"], a.text, [style["safe_rect"]], canvas)
    frames_dir = root / "picture-frames"
    for f in range(p["start_frame"], p["start_frame"] + p["frames"]):
        path = frames_dir / f"{f:06d}.jpg"
        with Image.open(path) as im:
            frame = im.convert("RGB")
        apply(frame, p, img, f)
        # Lossless: a second JPEG pass would change pixels all over the frame (sharp edges move by > 40 levels) and the
        # picture checks compare every pixel outside the prompt. encode.py and the checks open frames by content.
        frame.save(path, format="PNG", compress_level=1)
    print(json.dumps({"box": p["box"], "start_frame": p["start_frame"], "frames": p["frames"]}))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("stamp")
    s.add_argument("project", type=Path)
    s.add_argument("--text", default=TEXT)
    a = ap.parse_args()
    {"stamp": stamp}[a.cmd](a)


if __name__ == "__main__":
    main()
