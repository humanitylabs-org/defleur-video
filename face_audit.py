#!/usr/bin/env python3
"""App-original helper (not part of James DeFleur's plugin).

Face audit and fixed portrait crop per setup, following James' contract
(skills/defleur-edit/SKILL.md "Picture, visual and caption planning" and
references/project-contract.md crop-ledger.json): sample real source frames
across every kept segment, detect faces locally with OpenCV's YuNet model,
choose ONE fixed crop per setup (never a detector-driven pan), and audit that
every detected face sits inside the crop with a safety margin and above the
caption band. With no face at all the crop is centered and flagged.

Outputs in OUT: crop-ledger.json, face-audit.json, face-audit-setup-<k>.json,
setup-<k>-crop.png. Evidence for review; not a perceptual judgement.

Only live faces count (wizard-os#1128): a face that sits still in the same place across the sampled frames (a
marble bust, a statue, a poster or a painting on the set) is not a person, so it is neither framed nor counted as
"detected". A face is still when it is seen at least STILL_MIN_SEEN times in the same place (box overlap >= STILL_IOU)
within STILL_WINDOW_S and the median change between consecutive sightings is under STILL_PATCH_DIFF (mean grey
difference of the same face region in the two frames; a centre or size change >= STILL_SHIFT of the face width is a
move). The detector's own box jitter of a few pixels is not movement. Measured on real interview footage: a person's
median change is 7-25, a still bust overlaid on the same footage 0.
A face seen fewer times is kept.
A face also moves when only PART of it changes (wizard-os#1268: James looking down while he talks, his head still and
only his mouth moving, was called "a face that never moves" in 88 of 90 samples, because the mouth barely changes the
mean of the whole face box: median 1.0 on such footage against 0.01 for a frozen picture). The face region is compared
as a STILL_CELLS x STILL_CELLS grid; when its most-changed cell changes by at least STILL_CELL_DIFF and by more than
STILL_NOISE_K times the frame's own noise (the median cell change over the whole frame), the face moved.
--framing speaker_x (wizard-os#1275): where the caller knows the speaker sits (an earlier render of the same footage):
each sample frames the face nearest that place within SPEAKER_X_NEAR of the source width, even one the motion check
called still, and sets every other face aside, so a bust elsewhere in the frame is never framed, even one whose camera
noise made it look live; a sample with nobody at that place frames nobody. The audit says so (framed_at_speaker_x).
speaker_x may also be a LIST of known places, one per camera angle (wizard-os#1336: the TSR cross-cut, James at x 598 on
his angle and Novaire at x 1400 on his, the bust at the left of Novaire's angle): each sample frames the face at
whichever known place has one (a live face first, then the nearest), a face at no known place is set aside, and where
two samples of one kept segment frame different places the camera cut between them is found to the frame (the largest
whole-picture change) and the segment is split there, each part with its own fixed crop. One place's crop is never used
on the other angle. Without speaker_x nothing changes.

--framing (optional) lets the operator pick, per kept segment, which detected face
a two-person shot frames (largest|left|right|center) and force new setups at
named segments. A change of target always starts a new fixed-crop setup.
"""
from __future__ import annotations

import argparse
import json
import subprocess
from fractions import Fraction
from pathlib import Path

DETECT_WIDTH = 960
MAX_SAMPLES = 240
SCORE = 0.6
MARGIN = 0.15          # fraction of the face box kept clear on every side
ZOOMS = (1.0, 0.92, 0.85, 0.78)
BAND_SLACK_PX = 24     # wizard-os#1343: a face box's margin may reach this far (output px) into the caption band ...
BAND_SLACK_SHARE = 0.1  # ... in at most this share of a setup's sampled faces (at least one) without failing the setup
FACE_TOP = 0.36        # preferred face-center height in the crop (fraction of crop height)
STILL_IOU = 0.6        # same place: box overlap (intersection over union)
STILL_WINDOW_S = 8.0   # sightings compared within this many seconds of each other
STILL_MIN_SEEN = 3     # a face must be seen this often in one place before it can be called still
STILL_SHIFT = 0.1      # centre or size change, as a fraction of the face width, that counts as movement by itself
STILL_PATCH_DIFF = 2.0  # mean grey-level difference (0-255) of the face region that counts as movement
STILL_CELLS = 4         # wizard-os#1268: the face region is also compared as this many cells across and down
STILL_CELL_DIFF = 1.5   # ... and its most-changed cell changing this much (mean grey level) is movement (a mouth)
STILL_NOISE_K = 3.0     # ... when that is also this many times the frame's own noise (median cell change)
SPEAKER_X_NEAR = 0.12   # framing speaker_x: a face this close (share of the source width) is the speaker
SPEAKER_PLACES_MAX = 8  # framing speaker_x as a list: at most this many known places (one per camera angle)
SPEAKER_PLACE_NEAR = 0.08  # ... and a face this close to one of them (share of the width) sits there: a seated speaker's
                           # face centre moves ~50 px at 1080p; a picture on the wall a camera away must not count
CUT_WIDTH = 160         # wizard-os#1336: frames between two samples are compared this small to find a camera cut
CUT_MIN_DIFF = 6.0      # ... a cut changes the whole picture at least this much (mean grey level, 0-255)
CUT_K = 3.0             # ... and this many times the next-largest change between the two samples (a real cut, not motion)
NOISE_GRID = (16, 9)    # cells the whole frame is split into to measure its noise


def even(v: float) -> int:
    return max(2, int(v // 2) * 2)


def ffmpeg_input(source: Path) -> list[str]:
    return ["-protocol_whitelist", "file", "-format_whitelist", "mov", "-f", "mov", "-enable_drefs", "0",
            "-use_absolute_path", "0", "-threads", "1", "-i", str(source)]


def probe(source: Path) -> dict:
    out = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                   "stream=width,height,r_frame_rate,nb_frames", "-of", "json", str(source)], text=True)
    s = json.loads(out)["streams"][0]
    return {"width": int(s["width"]), "height": int(s["height"]), "fps": Fraction(s["r_frame_rate"])}


def decode_frames(source: Path, indices: list[int], width: int, height: int, out_w: int):
    """Yield (index, BGR array) for the sorted unique source frame indices, scaled to out_w."""
    import numpy as np
    out_h = even(height * out_w / width)
    expr = "+".join(f"eq(n\\,{i})" for i in indices)
    cmd = ["ffmpeg", "-v", "error", "-nostdin", *ffmpeg_input(source), "-map", "0:v:0", "-vf",
           f"select='{expr}',scale={out_w}:{out_h}:flags=area", "-fps_mode", "passthrough",
           "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"]
    size = out_w * out_h * 3
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as p:
        assert p.stdout is not None
        for index in indices:
            data = p.stdout.read(size)
            if len(data) != size:
                break
            yield index, np.frombuffer(data, np.uint8).reshape(out_h, out_w, 3)
        p.stdout.close()
        if p.wait() != 0:
            raise SystemExit("ffmpeg failed while sampling frames")


def _iou(a, b) -> float:
    ax1, ay1, bx1, by1 = a[0] + a[2], a[1] + a[3], b[0] + b[2], b[1] + b[3]
    iw, ih = min(ax1, bx1) - max(a[0], b[0]), min(ay1, by1) - max(a[1], b[1])
    if iw <= 0 or ih <= 0:
        return 0.0
    inter = iw * ih
    return inter / (a[2] * a[3] + b[2] * b[3] - inter)


GREY_WIDTH = 480         # each sampled frame is kept as a small grey image to compare faces between samples


def grey_frame(img):
    import cv2
    h = even(img.shape[0] * GREY_WIDTH / img.shape[1])
    return cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), (GREY_WIDTH, h), interpolation=cv2.INTER_AREA).astype("float32")


def region_diff(ga, gb, box, width) -> float | None:
    """Mean grey-level difference of the SAME face region (box in source px, source width `width`) in two frames, or
    None when the region is too small. One fixed region for both frames, so detector jitter never counts as movement."""
    k = GREY_WIDTH / width
    x0, y0 = max(0, int(box[0] * k)), max(0, int(box[1] * k))
    x1, y1 = min(ga.shape[1], int((box[0] + box[2]) * k) + 1), min(ga.shape[0], int((box[1] + box[3]) * k) + 1)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    return float(abs(ga[y0:y1, x0:x1] - gb[y0:y1, x0:x1]).mean())


def _cell_means(d, rows: int, cols: int) -> list[float]:
    h, w = d.shape[:2]
    out = []
    for r in range(rows):
        for c in range(cols):
            cell = d[h * r // rows:h * (r + 1) // rows, w * c // cols:w * (c + 1) // cols]
            if cell.size:
                out.append(float(cell.mean()))
    return out


def frame_noise(ga, gb) -> float:
    """The frame's own change between two samples: the median cell change over the whole frame (codec and sensor noise
    on a static set; most of an interview frame doesn't move)."""
    means = sorted(_cell_means(abs(ga - gb), NOISE_GRID[1], NOISE_GRID[0]))
    return means[len(means) // 2] if means else 0.0


def cell_change(ga, gb, box, width) -> float | None:
    """wizard-os#1268: the largest mean grey change of one cell of the face region (a talking mouth in a still head),
    or None when the region is too small to split."""
    k = GREY_WIDTH / width
    x0, y0 = max(0, int(box[0] * k)), max(0, int(box[1] * k))
    x1, y1 = min(ga.shape[1], int((box[0] + box[2]) * k) + 1), min(ga.shape[0], int((box[1] + box[3]) * k) + 1)
    if x1 - x0 < 2 * STILL_CELLS or y1 - y0 < 2 * STILL_CELLS:
        return None
    means = _cell_means(abs(ga[y0:y1, x0:x1] - gb[y0:y1, x0:x1]), STILL_CELLS, STILL_CELLS)
    return max(means) if means else None


def part_moved(ga, gb, box, width, noise=None) -> bool:
    """Part of the face changed (wizard-os#1268): its most-changed cell clears both STILL_CELL_DIFF and the frame's noise."""
    cell = cell_change(ga, gb, box, width)
    if cell is None:
        return False
    noise = frame_noise(ga, gb) if noise is None else noise
    return cell >= max(STILL_CELL_DIFF, STILL_NOISE_K * noise)


def change(a, b, diff) -> float:
    """How much a face changed between two sightings in the same place: the mean grey difference of its region, or
    infinity for a real move (centre or size change >= STILL_SHIFT of its width) or when the pixels can't be compared."""
    w = max(1.0, (a[2] + b[2]) / 2)
    shift = max(abs((a[0] + a[2] / 2) - (b[0] + b[2] / 2)), abs((a[1] + a[3] / 2) - (b[1] + b[3] / 2))) / w
    if shift >= STILL_SHIFT or abs(a[2] - b[2]) / w >= STILL_SHIFT or diff is None:
        return float("inf")
    return diff


def still_faces(found: dict, greys: dict, times: dict, width: int) -> set:
    """{(frame index, row index)} of faces that never move: seen >= STILL_MIN_SEEN times in one place within
    STILL_WINDOW_S whose median change between consecutive sightings is under STILL_PATCH_DIFF. found: frame -> rows [x, y, w, h, score]; greys: frame -> grey."""
    frames = sorted(found)
    out = set()
    noises = {}

    def noise(a, b):
        if (a, b) not in noises:
            noises[(a, b)] = frame_noise(greys[a], greys[b])
        return noises[(a, b)]

    for f in frames:
        for i, row in enumerate(found[f]):
            same = [(f, i)]
            for g in frames:
                if g == f or abs(times[g] - times[f]) > STILL_WINDOW_S:
                    continue
                k = max(range(len(found[g])), key=lambda j: _iou(row, found[g][j]), default=None)
                if k is not None and _iou(row, found[g][k]) >= STILL_IOU:
                    same.append((g, k))
            if len(same) < STILL_MIN_SEEN:
                continue
            # Consecutive sightings in time; the median change, so one noisy frame (a keyframe, a flash) decides nothing.
            same.sort()
            changes = []
            for (a, i_a), (b, i_b) in zip(same, same[1:]):
                c = change(found[a][i_a], found[b][i_b], region_diff(greys[a], greys[b], found[a][i_a], width))
                # wizard-os#1268: a still head whose mouth moves is a person talking, not a statue
                if c < STILL_PATCH_DIFF and part_moved(greys[a], greys[b], found[a][i_a], width, noise(a, b)):
                    c = STILL_PATCH_DIFF
                changes.append(c)
            changes.sort()
            if changes[len(changes) // 2] < STILL_PATCH_DIFF:
                out.add((f, i))
    return out


def speaker_places(speaker_x) -> list[float]:
    """framing speaker_x as a list of known places: one number (wizard-os#1275) or a list of them (wizard-os#1336)."""
    if speaker_x is None:
        return []
    if isinstance(speaker_x, (list, tuple)):
        return [float(v) for v in speaker_x][:SPEAKER_PLACES_MAX]
    return [float(speaker_x)]


def frame_at_places(found: dict, ignored: dict, places, width: int) -> dict:
    """wizard-os#1336: framing speaker_x as several known places, one per camera angle. In each sample the face framed
    is one sitting at a known place (within SPEAKER_PLACE_NEAR of the width): a live face first, then the one nearest its
    place, live or still (a calm speaker the motion check took for a picture). Every other face, the bust or a picture
    at no known place, is set aside with the still ones. A sample with nobody at any known place frames nobody.
    found/ignored: frame -> rows, changed in place. Returns {frame: index of the place that framed it} for every sample
    that has a face at a known place (so the caller can tell the camera angles apart)."""
    xs = speaker_places(places)
    at = {}
    if not xs:
        return at
    def near(r):
        c = r[0] + r[2] / 2
        i = min(range(len(xs)), key=lambda i: abs(c - xs[i]))
        return i, abs(c - xs[i])
    for f in found:
        live, still = found[f], ignored.get(f) or []
        cand = [(r, *near(r)) for r in live + still]
        cand = [c for c in cand if c[2] <= SPEAKER_PLACE_NEAR * width]
        if not cand:
            if live:
                found[f], ignored[f] = [], still + live
            continue
        pick, place, _ = min(cand, key=lambda c: (not any(c[0] is r for r in live), c[2]))
        at[f] = place
        found[f] = [pick]
        ignored[f] = [r for r in live + still if r is not pick]
    return at


def picture_cuts(source: Path, pairs: list, width: int, height: int) -> dict:
    """wizard-os#1336: {(a, b): first source frame of the camera cut between sampled frames a < b, or None}. Every frame
    from a to b is compared with the one before it (grey, CUT_WIDTH wide; all pairs in one decode): a cut is one change
    of the whole picture of at least CUT_MIN_DIFF that is CUT_K times larger than any other change in the run (a person
    moving or camera noise changes far less)."""
    import numpy as np
    wanted = sorted({f for a, b in pairs for f in range(a, b + 1)})
    greys = {}
    if wanted:
        for index, img in decode_frames(source, wanted, width, height, CUT_WIDTH):
            greys[index] = img.astype(np.float32).mean(axis=2)
    out = {}
    for a, b in pairs:
        frames = list(range(a, b + 1))
        if len(frames) < 2 or any(f not in greys for f in frames):
            out[(a, b)] = None
            continue
        diffs = [float(abs(greys[y] - greys[x]).mean()) for x, y in zip(frames, frames[1:])]
        i = max(range(len(diffs)), key=lambda i: diffs[i])
        rest = diffs[:i] + diffs[i + 1:]
        second = max(rest) if rest else 0.0
        out[(a, b)] = frames[i + 1] if diffs[i] >= CUT_MIN_DIFF and diffs[i] >= CUT_K * second else None
    return out


def output_time(edit: dict, seg: dict, frame: int, fps) -> float:
    """Output seconds where source frame `frame` (inside kept segment `seg`) is first shown, from the edit map's
    per-output-frame source indices when it has them (frame exact), else linearly."""
    idx = edit.get("source_frame_indices")
    if idx:
        o0, o1 = int(round(seg["output_start"] * fps)), int(round(seg["output_end"] * fps))
        for o in range(max(0, o0), min(len(idx), o1)):
            if idx[o] >= frame:
                return o / float(fps)
    return seg["output_start"] + frame / float(fps) - seg["start_s"]


def frame_at_speaker(found: dict, ignored: dict, speaker_x, width: int) -> set:
    """wizard-os#1275: framing speaker_x, where the caller knows the speaker sits (an earlier render of this footage).
    In each sample, the face nearest speaker_x (within SPEAKER_X_NEAR of the width), live or still, is the one framed,
    and every other face there is set aside with the still ones: motion alone can't tell a speaker who sits nearly
    still behind a microphone from a bust or a picture once camera noise and codec flicker are as large as his movement
    (a noisy bust can even look live), so the known place decides. A sample with no face near that place frames nobody
    (it is reported as a sample without a face, for the caller to cover or refuse) rather than whatever looked live
    elsewhere. found/ignored: frame -> rows, changed in place. Returns the frames the known place decided."""
    placed = set()
    if speaker_x is None:
        return placed
    x = float(speaker_x)
    dist = lambda r: abs(r[0] + r[2] / 2 - x)
    for f in found:
        live, still = found[f], ignored.get(f) or []
        near = [r for r in live + still if dist(r) <= SPEAKER_X_NEAR * width]
        if not near:
            if live:
                found[f], ignored[f] = [], still + live
                placed.add(f)
            continue
        pick = min(near, key=dist)
        others = [r for r in live + still if r is not pick]
        if pick in live and not [r for r in live if r is not pick]:
            continue  # the motion check already framed him alone
        found[f] = [pick]
        ignored[f] = others
        placed.add(f)
    return placed


def band_slack_ok(depths, n) -> bool:
    """wizard-os#1343: a few face boxes whose safety margin reaches a few px into the caption band don't make a setup
    faceless: at most BAND_SLACK_SHARE of its n sampled faces, each at most BAND_SLACK_PX (output px) deep."""
    over = [d for d in depths if d > 0]
    return len(over) <= max(1, int(BAND_SLACK_SHARE * n)) and max(over, default=0.0) <= BAND_SLACK_PX


def band_depths(boxes, crop, cap_frac, out_h=1920):
    """Output px each face box (+ its own margin) reaches below the caption top of this crop (0 when clear)."""
    band = crop[1] + crop[3] * cap_frac
    return [max(0.0, (b[1] + b[3] * (1 + MARGIN) - band) * out_h / crop[3]) for b in boxes]


def plan_crop(boxes, width, height, aspect, cap_frac, out_h=1920):
    """Fixed crop [x,y,w,h] containing every face box plus margin and above the caption band.
    wizard-os#1343: the first plan uses the median face's margin; when that crop leaves a larger face box's own margin
    under the captions (trickster #3: 1 of 72 samples, 6 px, so the whole setup failed), the crop is planned again
    with each box's own margin (what judge() checks), and failing that the crop that leaves the least under the
    captions is accepted when only a few samples reach a few px in (band_slack_ok)."""
    crop, zoom, ok = _plan_crop(boxes, width, height, aspect, cap_frac, False)
    if not boxes or (ok and all(judge(b, crop, cap_frac) == (True, True) for b in boxes)):
        return crop, zoom, ok
    crop2, zoom2, ok2 = _plan_crop(boxes, width, height, aspect, cap_frac, True)
    if ok2:
        return crop2, zoom2, True
    near = None
    for z in ZOOMS:  # every face inside the crop; the crop as low as that allows, so the captions cover the least
        ch = even(min(height, width / aspect) * z); cw = even(ch * aspect)
        if cw > width or ch > height:
            continue
        x_lo = max(0, max(b[0] + b[2] * (1 + MARGIN) for b in boxes) - cw)
        x_hi = min(width - cw, min(b[0] - MARGIN * b[2] for b in boxes))
        y_hi = min(height - ch, min(b[1] - MARGIN * b[3] for b in boxes))
        if x_lo > x_hi or y_hi < 0:
            continue
        cx = (min(b[0] for b in boxes) + max(b[0] + b[2] for b in boxes)) / 2
        c = [int(round(min(max(cx - cw / 2, x_lo), x_hi))), int(y_hi), cw, ch]
        if not all(judge(b, c, cap_frac)[0] for b in boxes):
            continue
        depths = band_depths(boxes, c, cap_frac, out_h)
        key = (sum(1 for d in depths if d > 0), max(depths))
        if near is None or key < near[0]:
            near = (key, c, z, depths)
    if near and band_slack_ok(near[3], len(boxes)):
        return near[1], near[2], True
    return crop, zoom, ok


def _plan_crop(boxes, width, height, aspect, cap_frac, own_margin):
    full_h = min(height, width / aspect)
    if not boxes:
        ch = even(full_h); cw = even(ch * aspect)
        return [even((width - cw) / 2) if width > cw else 0, even((height - ch) / 2) if height > ch else 0, cw, ch], 1.0, False
    fw = sorted(b[2] for b in boxes)[len(boxes) // 2]
    fh = sorted(b[3] for b in boxes)[len(boxes) // 2]
    mx, my = MARGIN * fw, MARGIN * fh
    ux0, uy0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    ux1, uy1 = max(b[0] + b[2] for b in boxes), max(b[1] + b[3] for b in boxes)
    cx, cy = (ux0 + ux1) / 2, (uy0 + uy1) / 2
    if own_margin:  # each box with its own margin, as judge() checks it
        l0, t0 = min(b[0] - MARGIN * b[2] for b in boxes), min(b[1] - MARGIN * b[3] for b in boxes)
        r1, b1 = max(b[0] + b[2] * (1 + MARGIN) for b in boxes), max(b[1] + b[3] * (1 + MARGIN) for b in boxes)
    else:
        l0, t0, r1, b1 = ux0 - mx, uy0 - my, ux1 + mx, uy1 + my
    best = None
    for zoom in ZOOMS:
        ch = even(full_h * zoom); cw = even(ch * aspect)
        if cw > width or ch > height:
            continue
        x_lo, x_hi = max(0, r1 - cw), min(width - cw, l0)
        y_lo, y_hi = max(0, b1 - ch * cap_frac), min(height - ch, t0)
        x = min(max(cx - cw / 2, x_lo), x_hi) if x_lo <= x_hi else min(max(cx - cw / 2, 0), width - cw)
        y = min(max(cy - FACE_TOP * ch, y_lo), y_hi) if y_lo <= y_hi else min(max(cy - FACE_TOP * ch, 0), height - ch)
        crop = [int(round(x)), int(round(y)), cw, ch]
        if x_lo <= x_hi and y_lo <= y_hi:
            return crop, zoom, True
        if best is None:
            best = (crop, zoom, False)
    assert best is not None, 'source smaller than a 9:16 crop'
    return best


def judge(box, crop, cap_frac):
    x, y, w, h = box
    cx, cy, cw, ch = crop
    mx, my = MARGIN * w, MARGIN * h
    inside = x - mx >= cx and y - my >= cy and x + w + mx <= cx + cw and y + h + my <= cy + ch
    clear = y + h + my <= cy + ch * cap_frac
    return inside, clear


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("source", type=Path)
    ap.add_argument("edit_map", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--model", type=Path, required=True)
    ap.add_argument("--canvas", default="1080x1920")
    ap.add_argument("--caption-top", type=int, required=True, help="caption safe_rect top on the output canvas")
    ap.add_argument("--framing", type=Path, help="optional JSON {targets: {segment: largest|left|right|center}, new_setup_at: [segment], speaker_x: source px}")
    a = ap.parse_args()
    framing = json.loads(a.framing.read_text()) if a.framing else {}
    targets = {int(k): v for k, v in (framing.get("targets") or {}).items()}
    breaks = set(int(k) for k in framing.get("new_setup_at") or [])
    speaker_x = framing.get("speaker_x")
    places = speaker_places(speaker_x)
    several = len(places) > 1  # wizard-os#1336: one known place per camera angle
    import cv2
    cw_out, ch_out = (int(v) for v in a.canvas.split("x"))
    aspect, cap_frac = cw_out / ch_out, a.caption_top / ch_out
    edit = json.loads(a.edit_map.read_text())
    info = probe(a.source)
    W, H, fps = info["width"], info["height"], Fraction(edit["fps"])
    segments = edit["segments"]
    total = sum(s["end_s"] - s["start_s"] for s in segments)
    step = max(0.5, total / MAX_SAMPLES)
    samples = []  # (segment, source frame)
    for k, s in enumerate(segments):
        t, frames = s["start_s"] + 0.04, set()
        while t < s["end_s"] - 0.02:
            frames.add(int(t * fps)); t += step
        frames.add(max(int(s["start_s"] * fps), int((s["end_s"] - 0.04) * fps)))
        samples += [(k, f) for f in sorted(frames)]
    wanted = sorted({f for _, f in samples})
    scale = W / DETECT_WIDTH
    detector = None
    found, thumbs, greys = {}, {}, {}
    for index, img in decode_frames(a.source, wanted, W, H, DETECT_WIDTH):
        if detector is None:
            detector = cv2.FaceDetectorYN.create(str(a.model), "", (img.shape[1], img.shape[0]), SCORE)
        _, faces = detector.detect(img)
        rows = [] if faces is None else sorted(([float(v) * scale for v in f[:4]] + [float(f[14])] for f in faces),
                                               key=lambda r: -r[2] * r[3])
        found[index] = rows
        if rows:
            greys[index] = grey_frame(img)
        if len(thumbs) < 64:
            thumbs[index] = img
    if len(found) != len(wanted):
        raise SystemExit(f"sampled {len(found)} of {len(wanted)} frames")
    # wizard-os#1128: a bust or statue is never the face a Short frames.
    still = still_faces(found, greys, {f: f / float(fps) for f in found}, W)
    ignored = {f: [r for i, r in enumerate(found[f]) if (f, i) in still] for f in found}
    found = {f: [r for i, r in enumerate(found[f]) if (f, i) not in still] for f in found}
    if several:
        place_of = frame_at_places(found, ignored, places, W)
        at_speaker = set(place_of)
    else:
        place_of = {}
        at_speaker = frame_at_speaker(found, ignored, None if speaker_x is None else places[0], W)
    # wizard-os#1336: kept segments split at each camera cut between two samples framed at different known places.
    # A part is (kept segment, source start, source end, output start, output end); without cuts, one part per segment.
    parts = []
    cuts_found = []
    seqs = {k: [f for kk, f in samples if kk == k and f in place_of] for k in range(len(segments))}
    found_cuts = picture_cuts(a.source, [(fa, fb) for seq in seqs.values() for fa, fb in zip(seq, seq[1:])
                                         if place_of[fa] != place_of[fb]], W, H) if several else {}
    for k, s in enumerate(segments):
        lo = (s["start_s"], s["output_start"])
        seq = seqs[k]
        for fa, fb in zip(seq, seq[1:]):
            if place_of[fa] == place_of[fb]:
                continue
            c = found_cuts.get((fa, fb))
            if c is None:
                continue
            t_src, t_out = c / float(fps), output_time(edit, s, c, fps)
            if t_src - lo[0] < 0.04 or s["end_s"] - t_src < 0.04 or t_out <= lo[1]:
                continue
            parts.append((k, lo[0], t_src, lo[1], t_out))
            cuts_found.append({"segment": k, "source_s": round(t_src, 3), "output_s": round(t_out, 3),
                               "from_x": round(places[place_of[fa]], 1), "to_x": round(places[place_of[fb]], 1)})
            lo = (t_src, t_out)
        parts.append((k, lo[0], s["end_s"], lo[1], s["output_end"]))
    part_of = {}
    for k, f in samples:
        t = f / float(fps)
        part_of[(k, f)] = next((u for u, p in enumerate(parts) if p[0] == k and p[1] - 1e-6 <= t < p[2]),
                               max(u for u, p in enumerate(parts) if p[0] == k))
    def choose(k, faces):
        """The face this segment frames: the largest (default), or the operator's per-segment speaker choice."""
        mode = targets.get(k, "largest")
        if not faces or mode == "largest":
            return faces[0] if faces else None
        big = [r for r in faces if r[2] * r[3] >= 0.35 * faces[0][2] * faces[0][3]] or faces[:1]
        key = {"left": lambda r: r[0] + r[2] / 2, "right": lambda r: -(r[0] + r[2] / 2),
               "center": lambda r: abs(r[0] + r[2] / 2 - W / 2)}[mode]
        return min(big, key=key)
    for k, f in samples:
        if found[f]:
            chosen = choose(k, found[f])
            found[(k, f)] = [chosen] + [r for r in found[f] if r is not chosen]
    face = lambda k, f: found.get((k, f), found[f])
    seg_boxes = {u: [face(kk, f)[0][:4] for kk, f in samples if part_of[(kk, f)] == u and found[f]] for u in range(len(parts))}
    seg_k = lambda u: parts[u][0]
    # Greedy setups: consecutive kept segments (parts of one, split at a camera cut) share one fixed crop while their
    # faces still fit it.
    setups, current = [], []
    for u in range(len(parts)):
        k = seg_k(u)
        trial = current + [u]
        boxes = [b for j in trial for b in seg_boxes[j]]
        first = u == 0 or seg_k(u - 1) != k
        forced = (first and k in breaks) or (current and targets.get(k, "largest") != targets.get(seg_k(current[-1]), "largest"))
        # wizard-os#1128: a kept segment with no live face at all (only a bust, or nobody) is its own setup, so it fails
        # the audit instead of riding on its neighbour's crop.
        forced = forced or (current and bool(seg_boxes[u]) != bool(seg_boxes[current[-1]]))
        # wizard-os#1336: a camera cut to another known place starts a new setup
        forced = forced or (not first and current and current[-1] == u - 1)
        if current and (forced or not plan_crop(boxes, W, H, aspect, cap_frac)[2] and plan_crop([b for j in current for b in seg_boxes[j]], W, H, aspect, cap_frac)[2]):
            setups.append(current); current = [u]
        else:
            current = trial
    setups.append(current)
    ledger = {"source_mode": "cfr", "canvas": [cw_out, ch_out], "source_size": [W, H], "ranges": [], "fullscreen_exceptions": [],
              "detector": "OpenCV FaceDetectorYN (YuNet 2023mar, opencv_zoo, MIT)", "policy": "fixed crop per setup; no detector-driven motion"}
    summary = {"setups": [], "samples": len(samples), "pass": True, "flags": [], "live_faces_only": True}
    if several:
        summary["speaker_places"] = [round(x, 1) for x in places]
        summary["camera_cuts"] = cuts_found
    for sid, units in enumerate(setups):
        members = sorted({seg_k(u) for u in units})
        boxes = [b for j in units for b in seg_boxes[j]]
        crop, zoom, feasible = plan_crop(boxes, W, H, aspect, cap_frac, ch_out)
        rows, bad, edge, band, depth = [], 0, 0, 0, []
        scale = ch_out / crop[3]
        for k, f in samples:
            if part_of[(k, f)] not in units:
                continue
            faces = face(k, f)
            row = {"segment": k, "target": targets.get(k, "largest"), "source_frame": f, "source_s": round(f / float(fps), 3), "faces": len(faces)}
            if f in at_speaker:
                row["framed_at_speaker_x"] = True
            if ignored.get(f):
                row["still_faces_ignored"] = [[round(v, 1) for v in r[:4]] for r in ignored[f]]
            if faces:
                inside, clear = judge(faces[0][:4], crop, cap_frac)
                row.update({"box": [round(v, 1) for v in faces[0][:4]], "score": round(faces[0][4], 3), "inside_crop_with_margin": inside,
                            "clear_of_caption_band": clear})
                bad += not (inside and clear)
                edge += not inside
                if not clear:
                    band += 1
                    x0, y0, w0, h0 = faces[0][:4]
                    # output px the face box (+margin) reaches below the caption top: the chin/neck region under captions
                    depth.append((y0 + h0 + MARGIN * h0 - (crop[1] + crop[3] * cap_frac)) * scale)
            rows.append(row)
        detected = sum(1 for r in rows if r["faces"])
        stills = sum(1 for r in rows if r.get("still_faces_ignored"))
        placed = sum(1 for r in rows if r.get("framed_at_speaker_x"))
        flags = []
        if placed and several:
            used = sorted({round(places[place_of[r["source_frame"]]]) for r in rows if r["source_frame"] in place_of})
            flags.append(f"{placed} of {len(rows)} samples framed the face at a known speaker place (x "
                         f"{', '.join(str(x) for x in used)} of {', '.join(str(round(x)) for x in places)}); faces at no known "
                         f"place (a bust, a picture) were set aside")
        elif placed:
            flags.append(f"{placed} of {len(rows)} samples framed the face at the known speaker place (x {float(places[0]):.0f}) "
                         f"instead of what the motion check alone would have framed (a still picture, or nothing)")
        if not detected:
            flags.append(f"no live face found: centered crop (a face that never moves, like a bust or statue, was seen in "
                         f"{stills} of {len(rows)} samples and ignored)" if stills else "no face found: centered crop")
        elif stills:
            flags.append(f"a face that never moves (a bust, statue or picture) was ignored in {stills} of {len(rows)} samples")
        if edge:
            flags.append(f"{edge} of {detected} sampled face(s) within the {int(MARGIN * 100)}% safety margin of the crop edge")
        # wizard-os#1343: a few px of a face box's margin under the captions in a handful of samples is accepted
        slack = bool(band) and band_slack_ok(depth, detected)
        if slack:
            flags.append(f"{band} of {detected} sampled face box(es) reach at most {max(depth):.0f} px of their {int(MARGIN * 100)}% "
                         f"margin into the caption band on the 1080x1920 output; accepted (up to "
                         f"{max(1, int(BAND_SLACK_SHARE * detected))} samples, {BAND_SLACK_PX} px)")
        elif band:
            med = sorted(depth)[len(depth) // 2]
            flags.append(f"{band} of {detected} sampled face box(es) (+{int(MARGIN * 100)}% margin) reach into the caption band; median "
                         f"{med:.0f} px, max {max(depth):.0f} px below the caption top on the 1080x1920 output (the chin/neck area "
                         f"sits under the captions{'' if feasible else '; no fixed crop of this setup can avoid it'})")
        if detected and detected < len(rows):
            flags.append(f"face missed in {len(rows) - detected} of {len(rows)} samples")
        if zoom < 1.0:
            flags.append(f"crop zoomed to {zoom:.2f} of full height to keep the face above the captions")
        passed = bool(detected) and not edge and (not band or slack) and feasible
        audit = {"setup": f"setup-{sid}", "segments": members, "crop": crop, "zoom": zoom, "samples": rows, "detected": detected,
                 "still_faces_ignored": stills,
                 "violations": bad, "near_crop_edge": edge, "into_caption_band": band,
                 "caption_band_overlap_px": {"median": round(sorted(depth)[len(depth) // 2]), "max": round(max(depth))} if depth else None,
                 "caption_band_overlap_accepted": slack,
                 "pass": passed, "flags": flags, "margin_fraction": MARGIN, "caption_band_top_fraction": round(cap_frac, 4),
                 "scope": "Sampled-frame face containment of live faces; a face missed by the detector is not audited, and a "
                          "face that never moves between samples (a bust, statue or picture) is not a person."}
        (a.out / f"face-audit-setup-{sid}.json").write_text(json.dumps(audit, indent=2))
        for u in units:
            k, s0, s1, o0, o1 = parts[u]
            ledger["ranges"].append({"start": o0, "end": o1, "setup": f"setup-{sid}", "crop": crop,
                                     "source_start_s": s0, "source_end_s": s1, "face_audit": f"face-audit-setup-{sid}.json",
                                     "target": targets.get(k, "largest")})
        # Evidence image: a representative sampled frame with crop (green), faces (red) and caption band (yellow).
        pick = next((f for k, f in samples if part_of[(k, f)] in units and f in thumbs), None)
        if pick is not None:
            img = thumbs[pick].copy()
            s_ = 1 / scale
            x, y, w, h = crop
            cv2.rectangle(img, (int(x * s_), int(y * s_)), (int((x + w) * s_), int((y + h) * s_)), (0, 255, 0), 3)
            band_y = int((y + h * cap_frac) * s_)
            cv2.line(img, (int(x * s_), band_y), (int((x + w) * s_), band_y), (0, 220, 255), 2)
            for fx, fy, fw, fh, _ in found[pick]:
                cv2.rectangle(img, (int(fx * s_), int(fy * s_)), (int((fx + fw) * s_), int((fy + fh) * s_)), (0, 0, 255), 2)
            for fx, fy, fw, fh, _ in ignored.get(pick) or []:  # still faces (bust, statue): grey
                cv2.rectangle(img, (int(fx * s_), int(fy * s_)), (int((fx + fw) * s_), int((fy + fh) * s_)), (128, 128, 128), 2)
            cv2.imwrite(str(a.out / f"setup-{sid}-crop.png"), img)
        # wizard-os#1244: where no live face was found (turned away, only hands, half a face): the setup still passes on
        # its other samples, so the caller gets the places to cover with a picture ([segment, source seconds]).
        missed = [[r["segment"], r["source_s"]] for r in rows if not r["faces"]]
        # wizard-os#1275: where the faces the motion check called still sat (a bust, or a speaker it misjudged), so the
        # caller can ask again with speaker_x at a place it knows is the speaker
        spots = []
        for r in rows:
            for x0, _, w0, _ in r.get("still_faces_ignored") or []:
                cx = x0 + w0 / 2
                near = next((c for c in spots if abs(c["xs"][0] - cx) <= SPEAKER_X_NEAR * W), None)
                if near is None:
                    spots.append({"xs": [cx], "ws": [w0]})
                else:
                    near["xs"].append(cx); near["ws"].append(w0)
        still_spots = sorted(({"x": round(sorted(c["xs"])[len(c["xs"]) // 2], 1), "w": round(sorted(c["ws"])[len(c["ws"]) // 2], 1),
                               "seen": len(c["xs"])} for c in spots), key=lambda c: -c["seen"])[:6]
        # wizard-os#1336: where the faces this setup framed sat (one spot per place: a setup over a camera cut has two),
        # so the caller can learn each camera angle's speaker place from the footage itself
        framed = []
        for r in rows:
            if r.get("box"):
                cx, w0 = r["box"][0] + r["box"][2] / 2, r["box"][2]
                near = next((c for c in framed if abs(c["xs"][0] - cx) <= SPEAKER_X_NEAR * W), None)
                if near is None:
                    framed.append({"xs": [cx], "ws": [w0]})
                else:
                    near["xs"].append(cx); near["ws"].append(w0)
        face_spots = sorted(({"x": round(sorted(c["xs"])[len(c["xs"]) // 2], 1), "w": round(sorted(c["ws"])[len(c["ws"]) // 2], 1),
                              "seen": len(c["xs"])} for c in framed), key=lambda c: -c["seen"])[:6]
        split = [[round(parts[u][1], 3), round(parts[u][2], 3)] for u in units] if len(parts) > len(segments) else None
        summary["setups"].append({"setup": f"setup-{sid}", "segments": members, **({"source_spans": split} if split else {}),
                                  "crop": crop, "zoom": zoom, "samples": len(rows),
                                  "missed_s": missed, "sample_step_s": round(step, 3), "still_spots": still_spots,
                                  "face_spots": face_spots,
                                  "detected": detected, "still_faces_ignored": stills, "framed_at_speaker_x": placed, "violations": bad, "near_crop_edge": edge, "into_caption_band": band,
                 "caption_band_overlap_px": {"median": round(sorted(depth)[len(depth) // 2]), "max": round(max(depth))} if depth else None,
                 "caption_band_overlap_accepted": slack, "pass": passed, "flags": flags})
        summary["pass"] = summary["pass"] and passed
        summary["flags"] += [f"setup-{sid}: {x}" for x in flags]
    ledger["ranges"].sort(key=lambda r: r["start"])
    (a.out / "crop-ledger.json").write_text(json.dumps(ledger, indent=2))
    (a.out / "face-audit.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps({"setups": len(setups), "pass": summary["pass"], "samples": len(samples)}))


if __name__ == "__main__":
    main()
