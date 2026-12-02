"""Bounded externally authored editing decisions; no model/runtime dependency.

Acoustic review follows the per-edge +/-0.8 second window contract in recovered
DeFleur speech_cut_audit.py. FFmpeg replaces its numpy/matplotlib renderer here;
we do not execute that CLI or pretend generated evidence is reviewed evidence.
"""
import difflib
import math
import os
import shutil
import stat as _stat
import sys


class Rejected(ValueError):
    pass


_FICLONE = 0x40049409  # Linux ioctl: share blocks copy-on-write (Btrfs, XFS); a separate file either way


def copy_plain(src, dst):
    """Copy src to a NEW file at dst (never a hard link). Runtipi's pre-update backup refuses app data holding any file
    with more than one name, so the app must not hard-link files it keeps (#26). Reflinks where the filesystem can,
    else a byte copy."""
    import fcntl
    try:
        os.unlink(dst)  # replace, never write through: dst may be another name of src's file
    except FileNotFoundError:
        pass
    with open(src, "rb") as s, open(dst, "xb") as d:
        try:
            fcntl.ioctl(d.fileno(), _FICLONE, s.fileno())
            return dst
        except OSError:
            shutil.copyfileobj(s, d, 1024 * 1024)
    return dst


def break_hard_links(root, reserve=64 * 1024 * 1024):
    """Give every regular file under root that has more than one name its own copy, so the app's data can be backed up
    and updated (#26). Never follows symlinks; skips a file when copying it would leave less than `reserve` bytes free."""
    done = skipped = 0
    for dirpath, dirnames, files in os.walk(root, followlinks=False):
        for name in files:
            path = os.path.join(dirpath, name)
            if name.startswith(".") and ".unlink-" in name and name.endswith(".tmp"):
                try:  # left by an earlier run that stopped mid-copy
                    os.unlink(path)
                except OSError:
                    pass
                continue
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            if not _stat.S_ISREG(st.st_mode) or st.st_nlink < 2:
                continue
            if shutil.disk_usage(dirpath).free < st.st_size + reserve:
                skipped += 1
                continue
            tmp = os.path.join(dirpath, f".{name}.unlink-{os.getpid()}.tmp")
            try:
                copy_plain(path, tmp)
                os.chmod(tmp, _stat.S_IMODE(st.st_mode))
                os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
                os.replace(tmp, path)
                done += 1
            except OSError as exc:
                skipped += 1
                print(f"defleur-video: could not unlink {path}: {exc}", file=sys.stderr)
                try:
                    os.unlink(tmp)
                except FileNotFoundError:
                    pass
    if done or skipped:
        print(f"defleur-video: gave {done} hard-linked data file(s) their own copy; {skipped} left", file=sys.stderr)
    return {"copied": done, "skipped": skipped}


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def timed_rows(rows, duration, text_key, maximum):
    if not isinstance(rows, list) or not 1 <= len(rows) <= maximum:
        raise Rejected("timed rows must be a bounded nonempty list")
    previous = 0
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"start_s", "end_s", text_key}:
            raise Rejected("timed row has unknown or missing fields")
        start, end, text = row["start_s"], row["end_s"], row[text_key]
        if not number(start) or not number(end) or not previous <= start < end <= duration:
            raise Rejected("timings must be finite, ordered, nonoverlapping and within timeline")
        if not isinstance(text, str) or not text.strip() or len(text) > 200 or any(ord(c) < 32 and c != "\n" for c in text):
            raise Rejected("invalid timed text")
        previous = end


def validate_options(plan, metadata):
    duration = sum(row["end_s"] - row["start_s"] for row in plan["segments"])
    if "captions" in plan:
        timed_rows(plan["captions"], duration, "text", 64)
        for cue in plan["captions"]:
            lines = cue["text"].split("\n")
            # Fixed monospaced font, 16px, 24 columns, two lines in 246x64 box.
            # No font fallback, arbitrary markup, expression or user font path.
            if len(lines) > 2 or any(not line.strip() or len(line) > 24 for line in lines) or any(not 32 <= ord(c) <= 126 for c in cue["text"] if c != "\n"):
                raise Rejected("captions support printable ASCII, 1-2 lines, at most 24 columns each")
            if cue["end_s"] - cue["start_s"] < 1 / 24:
                raise Rejected("caption must last at least one preview frame")
    framing = plan.get("framing", {"mode": "contain"})
    if not isinstance(framing, dict):
        raise Rejected("invalid framing")
    if framing == {"mode": "contain"}:
        return
    if set(framing) != {"mode", "crop", "protected_region"} or framing["mode"] != "crop":
        raise Rejected("framing must be contain or fixed crop with protected_region")
    if metadata is None:
        raise Rejected("crop requires source metadata")
    if metadata.get("sample_aspect_ratio") not in ("1:1", "0:1") or metadata.get("rotation") != 0:
        raise Rejected("crop requires square-pixel unrotated source")
    for name in ("crop", "protected_region"):
        rect = framing[name]
        if not isinstance(rect, dict) or set(rect) != {"x", "y", "width", "height"} or any(type(v) is not int for v in rect.values()):
            raise Rejected("rectangles require integer x/y/width/height")
        if not (0 <= rect["x"] < rect["x"] + rect["width"] <= metadata["width"] and 0 <= rect["y"] < rect["y"] + rect["height"] <= metadata["height"]):
            raise Rejected("rectangle outside source")
    crop, protected = framing["crop"], framing["protected_region"]
    if any(crop[k] % 2 for k in crop) or crop["width"] * 16 != crop["height"] * 9:
        raise Rejected("crop must use even coordinates/dimensions and exact 9:16 ratio")
    for axis, size in (("x", "width"), ("y", "height")):
        margin = crop[size] * .05
        if protected[axis] < crop[axis] + margin or protected[axis] + protected[size] > crop[axis] + crop[size] - margin:
            raise Rejected("protected region must remain inside crop with five percent safety margin")
    if plan.get("captions") and (protected["y"] + protected["height"] - crop["y"]) * 480 / crop["height"] > 392:
        raise Rejected("protected region overlaps reserved caption band; revise framing or captions")


def validate_transcript(value, duration):
    if not isinstance(value, dict) or set(value) != {"language", "provenance", "words"}:
        raise Rejected("transcript requires language, provenance, words")
    for key in ("language", "provenance"):
        if not isinstance(value[key], str) or not value[key].strip() or len(value[key]) > 500:
            raise Rejected("transcript language and truthful provenance required")
    timed_rows(value["words"], duration, "word", 1000)
    return value


def visual_filters(plan, directory, stem, part="all"):
    """Preview picture chain. part='geometry': crop/scale/pad only (per source frame; run it BEFORE trimming segments so
    the concat queue buffers 270x480 frames, not full-size ones); 'post': fps + captions (output timeline); 'all': both."""
    framing = plan.get("framing", {"mode": "contain"})
    if framing["mode"] == "contain":
        filters = ["scale=270:480:force_original_aspect_ratio=decrease:force_divisible_by=2", "pad=270:480:(ow-iw)/2:(oh-ih)/2"]
    else:
        c = framing["crop"]
        filters = [f"crop={c['width']}:{c['height']}:{c['x']}:{c['y']}", "scale=270:480"]
    filters += ["setsar=1"]
    if part == "geometry":
        return ",".join(filters)
    if part == "post":
        filters = []
    filters += ["fps=24"]
    for i, cue in enumerate(plan.get("captions", [])):
        name = f"{stem}-caption-{i}.txt"
        (directory / name).write_text(cue["text"], encoding="ascii")
        filters.append("drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf:"
                       f"textfile={name}:expansion=none:fontsize=16:fontcolor=white:"
                       "borderw=1:bordercolor=black:box=1:boxcolor=black@0.65:boxborderw=4:"
                       "x=(w-text_w)/2:y=400:line_spacing=4:"
                       f"enable='gte(t,{cue['start_s']})*lt(t,{cue['end_s']})'")
    return ",".join(filters)


def review_artifacts(source, target, plan, metadata, native, input_args, digest):
    """Separate source-edge waveform/spectrum/WAV plus exact-preview WAV.

    Numeric coordinates and content hashes identify evidence, never a fabricated
    acoustic pass. Images have no axes; the manifest carries exact time/frequency
    scales and cut-marker positions for independent clients.
    """
    root, stem = target.parent, target.stem
    artifacts, edges = {}, []

    def register(name, kind):
        path = root / name
        artifacts[name] = {"sha256": digest(path), "bytes": path.stat().st_size, "content_type": kind}
        return name

    base = ["/usr/bin/ffmpeg", "-v", "error", "-xerror", "-n", *input_args()]
    for i, row in enumerate(plan["segments"]):
        for edge in ("start", "end"):
            point = row[edge + "_s"]
            low, high = max(0, point - .8), min(metadata["duration"], point + .8)
            # Source windows, not edited windows, expose removed context too.
            prefix = f"{stem}-edge-{i}-{edge}"
            wav, wave, spectrum = [root / (prefix + suffix) for suffix in (".wav", "-waveform.png", "-spectrogram.png")]
            marker = min(639, max(0, round((point - low) / (high - low) * 640)))
            filters = (f"[0:a]atrim=start={low}:end={high},asetpts=PTS-STARTPTS,aresample=16000,"
                       "aformat=channel_layouts=mono,asplit=3[a][w][s];"
                       f"[w]showwavespic=s=640x200:colors=white,drawbox=x={marker}:y=0:w=1:h=200:color=red:t=fill[wave];"
                       f"[s]showspectrumpic=s=640x200:legend=0:scale=log:fscale=lin,drawbox=x={marker}:y=0:w=1:h=200:color=white:t=fill[spec]")
            native([*base, "-filter_complex_threads", "1", "-filter_complex", filters,
                    "-map", "[a]", "-c:a", "pcm_s16le", wav,
                    "-map", "[wave]", "-frames:v", "1", "-threads", "1", wave,
                    "-map", "[spec]", "-frames:v", "1", "-threads", "1", spectrum], source, timeout=20)
            edges.append({"segment": i, "edge": edge, "source_s": point, "window_start_s": low,
                          "window_end_s": high, "cut_marker_x": marker, "frequency_hz": [0, 8000],
                          "time_axis": "left-to-right", "frequency_axis": "bottom-to-top, linear",
                          "waveform": register(wave.name, "image/png"),
                          "spectrogram": register(spectrum.name, "image/png"),
                          "audio": register(wav.name, "audio/wav"), "review_status": "unreviewed"})
    audio = root / (stem + "-preview-audio.wav")
    native([*base, "-map", "0:a:0", "-vn", "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", audio], target, timeout=30)
    register(audio.name, "audio/wav")
    return {"artifacts": artifacts, "edges": edges, "preview_audio": audio.name,
            "basis": "Source +/-0.8s edge windows per recovered speech_cut_audit contract; native FFmpeg adapter.",
            "audio_lock": False, "human_audition": False,
            "caption_timing_basis": "externally supplied output seconds, 24fps quantization; alignment unverified",
            "protected_region_basis": "caller assertion; geometry checked, no face detection or tracking"}


def cut_regions(words, blocks, duration, timed=False):
    """Keep/drop regions for James' speech_cut_audit.py built from the ASSEMBLED blocks (sample-exact edit-map
    segments), so every region's retained time equals what it claims. A word crossing a block edge is split into
    a keep part and a drop part; drop regions for the cuts are the exact gaps between blocks. Returns
    (regions, removed_words, kept_words) where a word counts as removed when most of it lies outside the blocks.

    timed=True: kept_words are {word, start, end, index} dicts with the SOURCE timing (index into `words`), and words
    whose alignment collapsed to (near) zero length are kept when their instant lies inside a block: they were spoken,
    so the re-transcription will hear them (they get no audit region; their timing is unusable)."""
    spans = sorted((float(b["start_s"]), float(b["end_s"])) for b in blocks)
    gaps, cursor = [], 0.0
    for a, b in spans:
        if a - cursor > 1e-9:
            gaps.append((cursor, a))
        cursor = max(cursor, b)
    if duration - cursor > 1e-9:
        gaps.append((cursor, float(duration)))
    regions, removed, kept = [], [], []
    for index, w in enumerate(words):
        s, e = float(w["start"]), float(w["end"])
        if e - s < 0.005:
            if timed:
                t = (s + e) / 2
                inside_block = any(a <= t <= b for a, b in spans)
                if inside_block:
                    kept.append({"word": w["word"], "start": s, "end": e, "index": index})
                else:
                    removed.append(w["word"])
            continue
        inside = 0.0
        for a, b in spans:
            lo, hi = max(s, a), min(e, b)
            if hi - lo >= 0.001:
                regions.append({"mode": "keep", "start_s": lo, "end_s": hi, "word": str(w["word"])[:100]})
                inside += hi - lo
        for a, b in gaps:
            lo, hi = max(s, a), min(e, b)
            if hi - lo >= 0.001:
                regions.append({"mode": "drop", "start_s": lo, "end_s": hi, "word": str(w["word"])[:100], "reason": "inside an approved cut"})
        if inside >= (e - s) / 2:
            kept.append({"word": w["word"], "start": s, "end": e, "index": index} if timed else w["word"])
        else:
            removed.append(w["word"])
    for a, b in gaps:
        regions.append({"mode": "drop", "start_s": a, "end_s": b, "reason": "approved cut (exact assembled gap)"})
    regions.sort(key=lambda r: (r["start_s"], r["end_s"]))
    return regions, removed, kept


def align_words(a, b, indices=False):
    """Minimal-edit word alignment (banded Levenshtein on normalized tokens). Returns (lost, added): tokens of `a`
    missing from `b` and tokens of `b` not in `a`. Unlike difflib's longest-block matching, repeated phrases can't
    shift the alignment by a whole repetition, so one dropped word in a long repetitive transcript is reported as
    exactly that word. indices=True returns positions in `a` and `b` instead of tokens."""
    n, m = len(a), len(b)
    band = abs(n - m) + 256
    INF = n + m + 1
    rows = []  # per i: (lo, list of costs for j in lo..hi)
    prev_lo, prev = 0, list(range(0, min(m, band) + 1))
    rows.append((prev_lo, prev))
    for i in range(1, n + 1):
        lo, hi = max(0, i - band), min(m, i + band)
        cur = []
        for j in range(lo, hi + 1):
            best = INF
            if j == 0:
                best = i
            else:
                if prev_lo <= j - 1 < prev_lo + len(prev):
                    best = prev[j - 1 - prev_lo] + (a[i - 1] != b[j - 1])
                if cur:
                    best = min(best, cur[-1] + 1)
            if prev_lo <= j < prev_lo + len(prev):
                best = min(best, prev[j - prev_lo] + 1)
            cur.append(best)
        rows.append((lo, cur))
        prev_lo, prev = lo, cur
    cost = lambda i, j: rows[i][1][j - rows[i][0]] if rows[i][0] <= j < rows[i][0] + len(rows[i][1]) else INF
    lost, added = [], []
    i, j = n, m
    while i > 0 or j > 0:
        c = cost(i, j)
        if i > 0 and j > 0 and c == cost(i - 1, j - 1) + (a[i - 1] != b[j - 1]):
            if a[i - 1] != b[j - 1]:
                lost.append(i - 1); added.append(j - 1)
            i, j = i - 1, j - 1
        elif i > 0 and c == cost(i - 1, j) + 1:
            lost.append(i - 1); i -= 1
        else:
            added.append(j - 1); j -= 1
    lost, added = lost[::-1], added[::-1]
    if indices:
        return lost, added
    return [a[k] for k in lost], [b[k] for k in added]


# ---------- silence checks and edit candidates (pure; used by mcp_server.py) ----------

FILLERS = {"um", "umm", "uhm", "uh", "uhh", "erm", "er", "ah", "hmm", "mm", "mhm"}
# Tokens reported separately when one transcript has them and the other doesn't (James' asr.py: ASR can omit fillers).
REPORT_FILLERS = FILLERS | {"oh", "ahh", "eh"}
PAUSE_S = 0.35         # gaps between words longer than this are pause candidates (wizard-os#1078: was 0.5)
HANDLE_S = 0.12        # silence kept on each side of a cut
SPEECH_DROP_DB = 15.0  # a 10 ms frame louder than (file speech level - 15 dB) is speech-like
SPEECH_FLOOR_DB = -50.0
SPEECH_GUARD_S = 0.06  # speech-like audio an applied cut may contain outside transcribed words
REVIEW_MIN_S = 0.1     # speech-like audio inside a gap (after edge tails) that makes it untranscribed_sound
WORD_PAD_S = 0.05
EDGE_GUARD_S = 0.1     # minimum distance from a pause cut to the nearest (aligned) word: with TAIL_MARGIN_S a
                       # shortened pause keeps a ~0.2 s beat (0.1 s past each audible edge; wizard-os#1078, was 0.15)
TAIL_MARGIN_S = 0.1    # extra silence kept after a word's audible tail / before its audible onset
TAIL_DROP_DB = 30.0    # word tails/onsets (sibilants, soft onsets): frames above (level - 30 dB) or floor + 6 dB
NOISE_MARGIN_DB = 6.0  # room tone: a frame must also be this far above the file's noise floor to count as speech-like

# James' tightening rules (house default). A repeated word is a stutter/restart unless it is one of these legitimate
# doubles ("I know that that works", "very very"). Comma-isolated discourse markers are verbal padding.
LEGIT_DOUBLES = {"that", "had", "very", "really", "no", "yeah", "bye", "so", "is", "do", "ha", "go"}
DISCOURSE_MARKERS = (("you", "know"), ("i", "mean"), ("right",), ("like",), ("basically",), ("literally",), ("kind", "of"), ("sort", "of"))


def _norm(word):
    return "".join(c for c in str(word).lower() if c.isalnum())


def _band(env, broadband=False):
    """The envelope used to judge speech: the voice band (300-3400 Hz) when energy.py wrote it, else broadband.
    Room rumble, AC hum and handling noise sit mostly below 300 Hz and must not make a silent pause look like speech.
    Word tails/onsets (sibilants up to 8 kHz) are protected on the 300-8000 Hz tail band (broadband=True), which keeps
    the sibilants and drops the rumble; older envelopes without it fall back to broadband."""
    if broadband:
        return env.get("tail_dbfs") or env["dbfs"]
    return env.get("voice_dbfs") or env["dbfs"]


def noise_floor(env):
    """10th-percentile voice-band frame level: the room tone. Cached on the envelope (it is read per gap)."""
    if "_noise_floor" not in env:
        db = sorted(_band(env))
        env["_noise_floor"] = db[len(db) // 10] if db else -120.0
    return env["_noise_floor"]


def speech_level(env, words, broadband=False):
    """Median loudness (dBFS, voice band unless broadband) of transcribed words of at least 80 ms: the speech level."""
    fs, db = env["frame_s"], _band(env, broadband)
    vals = []
    for w in words:
        if w["end"] - w["start"] < 0.08:
            continue
        frames = db[int(w["start"] / fs):int(w["end"] / fs)]
        if frames:
            power = sum(10 ** (d / 10) for d in frames) / len(frames)
            vals.append(10 * math.log10(power) if power > 0 else -120.0)
    if not vals:
        loud = sorted(db)
        return loud[int(len(loud) * 0.9)] if loud else None
    vals.sort()
    return round(vals[len(vals) // 2], 1)


def speech_like(env, a, b, level, words=()):
    """Seconds of speech-like 10 ms frames in [a, b) outside transcribed word spans (+-50 ms)."""
    if level is None:
        return 0.0
    fs, db = env["frame_s"], _band(env)
    # Speech-like = within SPEECH_DROP_DB of the speech level AND clearly above the room's noise floor. On a noisy
    # phone recording the floor sits only ~10 dB under speech, so level - 15 dB alone flags pure room tone.
    threshold = max(level - SPEECH_DROP_DB, noise_floor(env) + NOISE_MARGIN_DB, SPEECH_FLOOR_DB)
    spans = [(w["start"] - WORD_PAD_S, w["end"] + WORD_PAD_S) for w in words if w["end"] > a - 1 and w["start"] < b + 1]
    n = 0
    for i in range(max(0, int(a / fs)), min(len(db), int(math.ceil(b / fs)))):
        t = (i + 0.5) * fs
        if a <= t < b and db[i] > threshold and not any(lo <= t <= hi for lo, hi in spans):
            n += 1
    return round(n * fs, 2)


def _edge_threshold(env, level):
    db = sorted(_band(env, broadband=True))
    floor = db[len(db) // 10] if db else -120.0
    return max(level - TAIL_DROP_DB, floor + 6.0)


def quiet_span(env, level, a, b, lead=False, trail=False):
    """Cut range inside the gap [a, b] between two words that keeps their audible tail/onset.

    Starts at least EDGE_GUARD_S after `a` and TAIL_MARGIN_S after the last audible frame of the run that continues
    from `a` (a quiet "ts" or breathy release), and ends symmetrically before `b`. lead/trail: the gap is the file's
    start/end (no word on that side). Returns (lo, hi) or None when nothing safe is left."""
    fs, db = env["frame_s"], _band(env, broadband=True)
    thr = _edge_threshold(env, level)
    lo, hi = (0.0 if lead else a + EDGE_GUARD_S), (b if trail else b - EDGE_GUARD_S)
    if not lead:
        last, i = a, int(a / fs)
        while i < len(db) and (i + 0.5) * fs < b:
            t = (i + 0.5) * fs
            if db[i] > thr:
                last = t + fs / 2
            elif t - last > 0.12:
                break
            i += 1
        lo = max(lo, last + TAIL_MARGIN_S)
    if not trail:
        first, i = b, min(len(db) - 1, int(b / fs))
        while i >= 0 and (i + 0.5) * fs > a:
            t = (i + 0.5) * fs
            if db[i] > thr:
                first = t - fs / 2
            elif first - t > 0.12:
                break
            i -= 1
        hi = min(hi, first - TAIL_MARGIN_S)
    return (round(lo, 3), round(hi, 3)) if hi - lo >= 0.1 else None


# start_edit's duration is the decoded AUDIO length; the project's video duration can be a few ms shorter
# (owner's iPhone file: 121.728 vs 121.726 s). Spans may end this far past the end and are clamped to it.
DURATION_TOLERANCE_S = 0.05
NEIGHBOUR_MARGIN_S = 0.01  # a word cut stays this far inside the neighbours' aligned edges
ROOM_S = 0.25              # wizard-os#1175: how far a removed word's sound may run past its (squeezed) aligned edges


def _inside_neighbours(lo, hi, w, prev_end, next_start, duration):
    """Clamp a padded word cut [lo, hi] to [prev_end, next_start]: padding may use a gap but never eat a neighbour.
    With adjacent neighbours the cut is pulled NEIGHBOUR_MARGIN_S inside them (trimming the word's own edge) rather
    than padded into them; if that leaves nothing, the word's own aligned span clamped to the neighbours is used."""
    floor = 0.0 if prev_end is None else prev_end + NEIGHBOUR_MARGIN_S
    ceil = duration if next_start is None else next_start - NEIGHBOUR_MARGIN_S
    a, b = max(0.0, lo, floor), min(duration, hi, ceil)
    if b - a < 0.01:
        a = max(w["start"], 0.0 if prev_end is None else prev_end)
        b = min(w["end"], duration if next_start is None else next_start)
    return round(a, 3), round(b, 3)


def _marker_at(words, i):
    """Length of a comma-isolated discourse marker ("..., you know, ...", "..., like, ...") starting at word i, else 0.
    Needs ASR punctuation: the previous word ends with a comma (or the marker opens a sentence) and the marker's last
    word ends with a comma. Unpunctuated uses ("I like it", "you know what I mean") are never touched."""
    if not i or not str(words[i - 1]["word"]).strip().endswith((",", ".", "?", "!")):
        return 0
    for marker in DISCOURSE_MARKERS:
        j = i + len(marker) - 1
        if j + 1 >= len(words):
            continue
        if tuple(_norm(words[k]["word"]) for k in range(i, j + 1)) == marker and str(words[j]["word"]).strip().endswith(","):
            return len(marker)
    return 0


def word_span_cut(words, i, j, duration, env=None, level=None, elevel=None):
    """Cut [lo, hi] that removes words i..j (inclusive) and nothing of their neighbours.

    The span's own aligned edges +-0.02 s, kept inside the neighbours (_inside_neighbours), then extended into the
    measured-silent part of the gaps on each side (quiet_span: past the neighbour's audible tail/onset + TAIL_MARGIN_S),
    so removing a word also shortens the pause around it to the same ~0.2 s beat a pause cut leaves. Without an
    energy envelope only the tight word span is cut."""
    if env is not None and level is None:
        level, elevel = speech_level(env, words), speech_level(env, words, broadband=True)
    first, last = words[i], words[j]
    prev_end = words[i - 1]["end"] if i else 0.0
    next_start = words[j + 1]["start"] if j + 1 < len(words) else duration
    cut = list(_inside_neighbours(first["start"] - 0.02, last["end"] + 0.02, first, prev_end if i else None,
                                  next_start if j + 1 < len(words) else None, duration))
    if j > i:  # _inside_neighbours' fallback uses the first word only; a span always reaches its last word
        cut[1] = max(cut[1], round(min(last["end"], next_start if j + 1 < len(words) else duration), 3))
    if env:
        # Aligned edges between words that touch are only estimates (wizard-os#1078: a removed "like" kept its "-ke").
        # Move each edge to the quietest 10 ms frame near it (the dip between two words), never past a neighbour's middle.
        prev_mid = (words[i - 1]["start"] + words[i - 1]["end"]) / 2 if i else 0.0
        next_mid = (words[j + 1]["start"] + words[j + 1]["end"]) / 2 if j + 1 < len(words) else duration
        # A word aligned late or early: its sound runs on into the gap. Follow that unbroken audible run to its real
        # onset/offset (never past the neighbour's aligned edge), then look for the dip there.
        s0 = _audible_run(env, elevel, first["start"], (prev_end + NEIGHBOUR_MARGIN_S) if i else 0.0, -1)
        e0 = _audible_run(env, elevel, last["end"], (next_start - NEIGHBOUR_MARGIN_S) if j + 1 < len(words) else duration, 1)
        lo = _valley(env, elevel, max(prev_mid, s0 - VALLEY_OUT_S), min(s0 + VALLEY_IN_S, last["end"]), s0)
        hi = _valley(env, elevel, max(e0 - VALLEY_IN_S, first["start"]), min(next_mid, e0 + VALLEY_OUT_S), e0)
        if lo is None and s0 < first["start"] - 0.02:
            lo = s0
        if hi is None and e0 > last["end"] + 0.02:
            hi = e0
        if lo is not None and (i == 0 or lo > prev_end - VALLEY_OUT_S):
            cut[0] = round(lo, 3)
        if hi is not None and hi > cut[0] + 0.01:
            cut[1] = round(hi, 3)
        # Then extend into the measured-silent part of the gaps around the span (between the neighbour and the removed
        # word's real edge found above), never into a neighbour's tail: the pause closes to the same ~0.2 s beat.
        loud = lambda a, b: speech_like(env, a, b, level, words)
        lo = 0.0 if i == 0 else _beat_edge(env, elevel, prev_end, cut[0], 1)
        hi = duration if j + 1 == len(words) else _beat_edge(env, elevel, next_start, cut[1], -1)
        if lo < cut[0] and loud(lo, cut[0]) <= SPEECH_GUARD_S:
            cut[0] = round(lo, 3)
        if hi > cut[1] and loud(cut[1], hi) <= SPEECH_GUARD_S:
            cut[1] = round(hi, 3)
    return cut


def _beat_edge(env, elevel, t, toward, step):
    """Where a cut may start (step +1: after the word that ends at t) or end (step -1: before the word that starts at
    t): EDGE_GUARD_S past t and TAIL_MARGIN_S past that word's audible tail/onset, never past `toward`."""
    run = _audible_run(env, elevel, t, toward, step, bridge_s=0.12)
    edge = max(t + EDGE_GUARD_S, run + TAIL_MARGIN_S) if step > 0 else min(t - EDGE_GUARD_S, run - TAIL_MARGIN_S)
    return min(edge, toward) if step > 0 else max(edge, toward)


VALLEY_OUT_S = 0.08   # how far outside a removed word's aligned edge its real edge may lie
VALLEY_IN_S = 0.08    # and how far inside (an early-aligned word: its neighbour's vowel runs on past the aligned edge)
GAP_EDGE_DB = 30.0    # a 10 ms frame this far below the speech level (300-8000 Hz band) is a gap between words
CLEAN_EDGE_DB = 10.0  # a cut edge at least this far below it is a junction (consonant, closure), not inside a vowel
JUNCTION_S = 0.06     # how far a cut between touching words may move off the aligned edge to reach such a frame


def _audible_run(env, elevel, t, limit, step, bridge_s=0.0):
    """From t, follow frames above the word-edge threshold (step -1: backwards, +1: forwards), never past limit; quiet
    stretches up to bridge_s don't end the run (a breathy release). Returns where the run ends (t when it's quiet there)."""
    if elevel is None:
        return t
    fs, db, thr = env["frame_s"], _band(env, broadband=True), _edge_threshold(env, elevel)
    k = int(round(t / fs)) - (1 if step < 0 else 0)
    edge, quiet = t, 0.0
    while 0 <= k < len(db) and ((k * fs >= limit - 1e-9) if step < 0 else ((k + 1) * fs <= limit + 1e-9)):
        if db[k] > thr:
            edge, quiet = (k * fs if step < 0 else (k + 1) * fs), 0.0
        else:
            quiet += fs
            if quiet > bridge_s:
                break
        k += step
    return edge


def _gap_level(env, elevel):
    db = sorted(_band(env, broadband=True))
    floor = db[len(db) // 10] if db else -120.0
    # Above room tone, but never within CLEAN_EDGE_DB of speech (a file with no pause has a "floor" made of speech).
    return min(elevel - CLEAN_EDGE_DB, max(elevel - GAP_EDGE_DB, floor + NOISE_MARGIN_DB))


def _clean_level(env, elevel):
    return elevel - CLEAN_EDGE_DB


def edge_in_sound(env, t, elevel=None, words=()):
    """True when source time t lies in a 10 ms frame louder than a clean cut point: cutting there clips a sound."""
    if env is None:
        return False
    if elevel is None:
        elevel = speech_level(env, words, broadband=True)
    if elevel is None:
        return False
    fs, db = env["frame_s"], _band(env, broadband=True)
    k = min(len(db) - 1, max(0, int(t / fs)))
    return db[k] > _clean_level(env, elevel)


def _valley(env, elevel, a, b, prefer):
    """Where to cut near a word edge in [a, b]: the gap frame nearest `prefer` (the word's edge), else the nearest
    junction frame within JUNCTION_S, else None. Measured on the 300-8000 Hz band, so a sibilant ("it's") is sound, not a
    gap: the cut lands next to the word, not inside a neighbour (between its "t" and its "s")."""
    if elevel is None or b - a < env["frame_s"]:
        return None
    fs, db = env["frame_s"], _band(env, broadband=True)
    frames = [k for k in range(max(0, int(a / fs)), min(len(db), int(math.ceil(b / fs)))) if a <= (k + 0.5) * fs <= b]
    gap = [(abs((k + 0.5) * fs - prefer), k) for k in frames if db[k] <= _gap_level(env, elevel)]
    if gap:  # a real gap between the words: the one nearest the word's edge
        return (min(gap)[1] + 0.5) * fs
    # Words that touch: move as little as possible, to the nearest frame clearly below speech (a consonant, a closure),
    # within JUNCTION_S. Never the deepest dip further away: that is often inside a neighbour (between its "t" and "s").
    near = [(abs((k + 0.5) * fs - prefer), k) for k in frames
            if abs((k + 0.5) * fs - prefer) <= JUNCTION_S and db[k] <= _clean_level(env, elevel)]
    return (min(near)[1] + 0.5) * fs if near else None


def removed_still_heard(word_cuts, words, kept, blocks, edited_words, window_s=0.45):
    """Removed words the re-transcribed edit still hears at their splice: a leftover fragment (wizard-os#1078).

    For each word cut, count each removed token among the edited ASR words within window_s of the splice, and among the
    KEPT source words that land in that window; more heard than kept means part of the removed word is still there."""
    out = []
    for c in word_cuts:
        a, b = c["words"]
        at = source_to_edited(c["start_s"], blocks)
        if at is None:
            at = next((source_to_edited(float(x["start_s"]), blocks) for x in sorted(blocks, key=lambda x: float(x["start_s"]))
                       if float(x["start_s"]) >= c["end_s"] - 1e-6), None)
        if at is None:
            continue
        heard = [_norm(w["word"]) for w in edited_words if abs((float(w["start"]) + float(w["end"])) / 2 - at) <= window_s]
        near_kept = []
        for k in kept:
            t = source_to_edited((float(k["start"]) + float(k["end"])) / 2, blocks)
            if t is not None and abs(t - at) <= window_s:
                near_kept.append(_norm(k["word"]))
        for tok in {_norm(w["word"]) for w in words[a:b + 1]} - {""}:
            if heard.count(tok) > near_kept.count(tok):
                out.append({"word": tok, "words": [a, b], "source_cut": [c["start_s"], c["end_s"]], "edited_s": round(at, 3)})
                break
    return out


WORD_REMOVALS_MAX = 200


def word_removal_cuts(words, removals, duration, env=None):
    """apply_cuts(remove_words=...): [{first, last, reason}] word-index ranges (start_edit's `words` indexes, inclusive)
    -> ([{start_s, end_s, reason, words}] cuts placed against the waveform by word_span_cut, [skipped]): a removal whose
    edge can't land in a quiet frame is skipped (the word stays) rather than clip a sound. Raises ValueError with a
    plain reason for a malformed list. The caller (an editor: Clips' tightening pass or the agent) owns WHICH words go;
    this only places the cut so no neighbouring word is clipped (wizard-os#1078)."""
    if not isinstance(removals, list) or len(removals) > WORD_REMOVALS_MAX:
        raise ValueError(f"remove_words must be a list of at most {WORD_REMOVALS_MAX} {{first, last, reason}} word ranges")
    level = speech_level(env, words) if env else None
    elevel = speech_level(env, words, broadband=True) if env else None
    out, skipped, taken = [], [], set()
    for r in removals:
        if not isinstance(r, dict):
            raise ValueError("each remove_words entry must be an object {first, last, reason}")
        first, last = r.get("first"), r.get("last", r.get("first"))
        if any(isinstance(v, bool) or not isinstance(v, int) for v in (first, last)) or not 0 <= first <= last < len(words):
            raise ValueError(f"remove_words entry {r} needs word indexes 0 <= first <= last < {len(words)} (start_edit's words)")
        if last - first >= 12:
            raise ValueError(f"remove_words entry {first}-{last} is longer than 12 words; cut ranges that long with segments")
        if taken & set(range(first, last + 1)):
            raise ValueError(f"remove_words entry {first}-{last} overlaps another entry")
        taken |= set(range(first, last + 1))
        reason = str(r.get("reason", "")).strip()
        if not reason:
            raise ValueError("every remove_words entry needs a truthful reason")
        lo, hi = word_span_cut(words, first, last, duration, env, level, elevel)
        if hi - lo < 0.01:
            continue
        text = " ".join(str(w["word"]) for w in words[first:last + 1])
        loud = [x for x, t in (("start", lo), ("end", hi)) if t not in (0.0, duration) and edge_in_sound(env, t, elevel)]
        if loud:
            # No quiet point between this span and its neighbour (wizard-os#1078 kept the word then). wizard-os#1175: the
            # caller asked for it to go, and kept tag "right?"s were heard in every Short, so it is cut anyway: a hard cut
            # over where its sound can be (its aligned span widened by ROOM_S, never into the neighbours' aligned
            # spans), the splice de-clicked like every splice. The short-window re-check reports a leftover, and the
            # dialogue gate a neighbour it clipped.
            a, b = words[first], words[last]
            p_end = float(words[first - 1]["end"]) + NEIGHBOUR_MARGIN_S if first else 0.0
            n_start = float(words[last + 1]["start"]) - NEIGHBOUR_MARGIN_S if last + 1 < len(words) else float(duration)
            lo2 = round(max(p_end, min(lo, float(a["start"]) - ROOM_S)), 3)
            hi2 = round(min(n_start, max(hi, float(b["end"]) + ROOM_S)), 3)
            if hi2 - lo2 < 0.01:
                skipped.append({"words": [first, last], "text": text[:120], "start_s": lo, "end_s": hi,
                                "why": f"no quiet point to cut at its {' and '.join(loud)} and no room between its neighbours"})
                continue
            out.append({"start_s": lo2, "end_s": hi2, "reason": f"{reason[:300]} ('{text[:120]}')", "words": [first, last],
                        "no_quiet_point": " and ".join(loud)})
            continue
        out.append({"start_s": lo, "end_s": hi, "reason": f"{reason[:300]} ('{text[:120]}')", "words": [first, last]})
    return out, skipped


def candidates_from(words, duration, env=None):
    """Filler / repeat / pause candidates, the default cut proposal, and gaps with untranscribed sound.

    A pause (or the span around a filler) is proposed only when the audio there is actually near-silent: ASR can skip
    whole sentences, so a transcript gap is not proof of silence. Gaps with speech-like audio go to
    `untranscribed_sound` for owner review and are never proposed. Without an energy envelope nothing but tight
    filler spans is proposed."""
    level = speech_level(env, words) if env else None
    elevel = speech_level(env, words, broadband=True) if env else None  # word tails/onsets: broadband (sibilants)
    loud = (lambda a, b: speech_like(env, a, b, level, words)) if env else (lambda a, b: None)
    cands, review = [], []
    around = lambda a, b: (" ".join(w["word"] for w in words if w["end"] <= a)[-60:], " ".join(w["word"] for w in words if w["start"] >= b)[:60])
    for i, w in enumerate(words):
        n = _norm(w["word"])
        prev_end = words[i - 1]["end"] if i else 0.0
        next_start = words[i + 1]["start"] if i + 1 < len(words) else duration
        if n in FILLERS:
            cut = word_span_cut(words, i, i, duration, env, level, elevel)
            cands.append({"kind": "filler", "word": w["word"], "word_index": i, "start_s": w["start"], "end_s": w["end"],
                          "cut": cut, "reason": f"filler '{w['word']}'"})
        if i + 1 < len(words) and n and n == _norm(words[i + 1]["word"]) and n not in FILLERS:
            auto = n not in LEGIT_DOUBLES
            cands.append({"kind": "repeat", "word": w["word"], "word_index": i, "start_s": w["start"], "end_s": w["end"],
                          "cut": list(_inside_neighbours(w["start"] - 0.02, max(w["start"], words[i + 1]["start"] - 0.02), w,
                                                         prev_end if i else None, words[i + 1]["start"], duration)),
                          "proposed": auto,
                          "reason": (f"stutter: repeated '{w['word']}' (first instance removed)" if auto else
                                     f"repeated word '{w['word']}' (often grammatical; review, not proposed)")})
        marker = _marker_at(words, i)
        if marker:
            j = i + marker - 1
            nxt = words[j + 1]["start"] if j + 1 < len(words) else duration
            cut = list(_inside_neighbours(w["start"] - 0.02, words[j]["end"] + 0.02, w, prev_end if i else None,
                                          nxt if j + 1 < len(words) else None, duration))
            if env:
                right = quiet_span(env, elevel, words[j]["end"], nxt, trail=j + 1 == len(words))
                if right and loud(words[j]["end"], right[1]) <= SPEECH_GUARD_S:
                    cut[1] = right[1]
            text = " ".join(x["word"] for x in words[i:j + 1])
            cands.append({"kind": "discourse_marker", "word": text, "word_index": i, "start_s": w["start"],
                          "end_s": words[j]["end"], "cut": cut, "proposed": True,
                          "reason": f"verbal padding '{text.strip(',')}' set off by commas"})
    edges = [(0.0, words[0]["start"] if words else duration, "leading silence")]
    edges += [(words[i]["end"], words[i + 1]["start"], "long pause") for i in range(len(words) - 1)]
    if words:
        edges.append((words[-1]["end"], duration, "trailing silence"))
    for a, b, label in edges:
        if b - a < PAUSE_S:
            continue
        span = quiet_span(env, elevel, a, b, lead=label == "leading silence", trail=label == "trailing silence") if env else (a + HANDLE_S, b - HANDLE_S)
        if not span or span[1] - span[0] < 0.1:
            continue
        lo, hi = span
        sound = loud(lo, hi)
        if sound is None or sound > REVIEW_MIN_S:
            before, after = around(a, b)
            review.append({"start_s": round(a, 3), "end_s": round(b, 3), "speech_like_s": sound, "before": before, "after": after,
                           "note": ("silence not measured (no energy envelope); review before cutting" if sound is None else
                                    f"about {sound:.1f} s of speech-like sound with no transcript in this {label}: possibly a "
                                    "sentence or filler the ASR skipped. Review before cutting; not proposed.")})
            continue
        cands.append({"kind": "pause", "start_s": round(a, 3), "end_s": round(b, 3), "cut": [round(lo, 3), round(hi, 3)],
                      "speech_like_s": sound, "reason": f"{label} {b - a:.2f} s (measured near-silent)"})
    cands.sort(key=lambda c: c["cut"][0])
    merged = []
    for c in cands:
        if c.get("proposed") is False:
            continue  # grammatical doubles are review items, not default cuts
        bridged = merged and any(_norm(w["word"]) not in FILLERS and w["end"] > merged[-1]["end_s"] and w["start"] < c["cut"][0]
                                 for w in words)
        if merged and c["cut"][0] <= merged[-1]["end_s"] + 0.05 and not bridged:
            merged[-1]["end_s"] = max(merged[-1]["end_s"], c["cut"][1])
            merged[-1]["reason"] += "; " + c["reason"]
        else:
            merged.append({"start_s": c["cut"][0], "end_s": c["cut"][1], "reason": c["reason"]})
    screen = {"speech_level_dbfs": level, "speech_like_threshold_db_below_level": SPEECH_DROP_DB,
              "review_min_s": REVIEW_MIN_S, "edge_guard_s": EDGE_GUARD_S, "tail_margin_s": TAIL_MARGIN_S,
              "tail_threshold_db_below_level": TAIL_DROP_DB, "measured": env is not None,
              "basis": "10 ms RMS envelope of the 48 kHz source vs the median loudness of aligned words; frames inside "
                       "aligned words (+-50 ms) are not counted. Gaps over " f"{PAUSE_S:g} s are shortened; cuts stay >= "
                       f"{EDGE_GUARD_S:g} s from words and {TAIL_MARGIN_S:g} s past any audible tail/onset (frames above "
                       "level - 30 dB or noise floor + 6 dB), leaving a ~0.2 s beat.", "pause_min_s": PAUSE_S}
    return cands, merged, review, screen


def cut_sound_check(cuts, env, words):
    """Measure every applied cut (proposed or hand-written). A cut with more than SPEECH_GUARD_S of speech-like audio
    outside transcribed words fails unless it carries owner_approved_sound: true."""
    level = speech_level(env, words)
    rows, failures = [], []
    for c in cuts:
        s = speech_like(env, c["start_s"], c["end_s"], level, words)
        # Words wholly inside the cut are being removed: when their alignment is off (often the first word of a file),
        # their own sound sits elsewhere in the cut and is not "unexplained". Allow up to their aligned length.
        inside = round(sum(w["end"] - w["start"] for w in words if w["start"] >= c["start_s"] - 1e-6 and w["end"] <= c["end_s"] + 1e-6), 2)
        row = {"start_s": c["start_s"], "end_s": c["end_s"], "speech_like_s": s, "removed_words_s": inside,
               "owner_approved_sound": bool(c.get("owner_approved_sound"))}
        rows.append(row)
        if s > SPEECH_GUARD_S + inside and not row["owner_approved_sound"]:
            failures.append(f"cut {c['start_s']:.2f}-{c['end_s']:.2f} s contains about {s:.1f} s of speech-like audio "
                            "that the transcript does not account for")
    return {"speech_level_dbfs": level, "guard_s": SPEECH_GUARD_S, "cuts": rows, "failures": failures,
            "pass": not failures,
            "override": "set owner_approved_sound: true on a cut only after the owner listened and approved removing that sound"}


def _edit_distance(a, b):
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _phonetic(word):
    """Small Soundex-style key: first letter + consonant classes, vowels/h/w/y dropped, repeats collapsed."""
    codes = {**dict.fromkeys("bfpv", "1"), **dict.fromkeys("cgjkqsxz", "2"), **dict.fromkeys("dt", "3"), "l": "4",
             **dict.fromkeys("mn", "5"), "r": "6"}
    w = "".join(c for c in word.lower() if c.isalpha())
    if not w:
        return ""
    out, last = [w[0]], codes.get(w[0])
    for c in w[1:]:
        k = codes.get(c)
        if k and k != last:
            out.append(k)
        last = k if c not in "hw" else last
    return "".join(out)


def spelling_variant(a, b):
    """True when two ASR tokens are the same spoken word spelled differently between two transcriptions
    (e.g. trellis/trellies): both >= 4 letters and normalized edit distance <= 0.34 or the same phonetic key."""
    if a == b or len(a) < 4 or len(b) < 4 or not a.isalpha() or not b.isalpha():
        return False
    return _edit_distance(a, b) / max(len(a), len(b)) <= 0.34 or _phonetic(a) == _phonetic(b)


def diff_words(expected, got, variants=False):
    """Content words lost/added between two normalized token lists, with fillers diffed separately.

    Fillers are removed before the alignment (ASR can omit them, James' asr.py), so a filler present in only one
    transcript can never pair with, or hide, a real content word. An aligned substitution between near-identical
    spellings (spelling_variant) is an ASR spelling variant, not a lost word. Returns (lost, added,
    fillers_only_in_expected, fillers_only_in_got) and, with variants=True, a fifth list of [expected, got] pairs."""
    out, pairs, _ = _diff_core(expected, got)
    return (*out, pairs) if variants else out


def _diff_core(expected, got):
    """diff_words plus the positions in `expected` of every lost token."""
    from collections import Counter
    pos = [k for k, w in enumerate(expected) if w not in REPORT_FILLERS]
    ce, cg = [expected[k] for k in pos], [w for w in got if w not in REPORT_FILLERS]
    li, ai = align_words(ce, cg, indices=True)
    pairs, lost_set, added_set = [], set(li), set(ai)
    # align_words emits a substitution as a lost/added pair with equal running position; pair them in order.
    for i in li:
        # the substituted counterpart is the added index whose matched-prefix position equals i's
        for j in ai:
            if j in added_set and (i - sum(1 for x in li if x < i)) == (j - sum(1 for y in ai if y < j)) and spelling_variant(ce[i], cg[j]):
                pairs.append([ce[i], cg[j]]); lost_set.discard(i); added_set.discard(j)
                break
    lost_pos = [pos[i] for i in li if i in lost_set]
    lost, added = [expected[k] for k in lost_pos], [cg[j] for j in ai if j in added_set]
    fe, fg = Counter(w for w in expected if w in REPORT_FILLERS), Counter(w for w in got if w in REPORT_FILLERS)
    return (lost, added, sorted((fe - fg).elements()), sorted((fg - fe).elements())), pairs, lost_pos


# A kept word whose source audio lies wholly inside one assembled block, at least this far from every cut edge, is
# byte-identical PCM in the edit (assemble_pcm.py copies sample ranges). If the re-transcription misses it, that is
# ASR variance (a second Whisper pass segments real speech differently), not something the edit removed.
CUT_PROXIMITY_S = 0.5
USABLE_WORD_S = 0.005


def edit_word_review(kept, got, blocks, duration, words):
    """Lost/added kept words between the source-aligned transcript and the re-transcribed edit, each lost word located.

    kept: cut_regions(..., timed=True) dicts (source timing + index into `words`). got: tokens of the edited ASR.
    A lost word fails the gate when it is within CUT_PROXIMITY_S of a cut edge or its source span is not provably
    inside one block. A word with collapsed (zero-length) alignment is located by its nearest usable neighbours in
    the source; with none, it is unusable and fails. Everything is reported; nothing is dropped from the lists."""
    toks = [(_norm(k["word"]), k) for k in kept]
    toks = [(t, k) for t, k in toks if t]
    (lost, added, f_src, f_edit), variants, lost_pos = _diff_core([t for t, _ in toks], [t for t in map(_norm, got) if t])
    spans = sorted((float(b["start_s"]), float(b["end_s"])) for b in blocks)
    edges = sorted({x for a, b in spans for x in (a, b) if 1e-6 < x < float(duration) - 1e-6})
    usable = lambda w: float(w["end"]) - float(w["start"]) >= USABLE_WORD_S
    near, far = [], []
    for p in lost_pos:
        k = toks[p][1]
        row = {"word": k["word"], "source_index": k.get("index"), "source_start_s": round(float(k["start"]), 3),
               "source_end_s": round(float(k["end"]), 3)}
        if usable(k):
            lo, hi, row["timing"] = float(k["start"]), float(k["end"]), "aligned"
        else:
            i = k.get("index")
            prev = next((w for w in reversed(words[:i]) if usable(w)), None) if i is not None else None
            nxt = next((w for w in words[i + 1:] if usable(w)), None) if i is not None else None
            if prev is None and nxt is None:
                near.append({**row, "timing": "unusable (zero length, no timed neighbours)", "nearest_cut_edge_s": None})
                continue
            lo = float(prev["end"]) if prev else 0.0
            hi = float(nxt["start"]) if nxt else float(duration)
            row.update(timing="collapsed alignment; bounded by neighbours", bounded_start_s=round(lo, 3), bounded_end_s=round(hi, 3))
        gap = min((max(e - hi, lo - e, 0.0) for e in edges), default=None)
        inside = any(a <= lo and hi <= b for a, b in spans)
        row["nearest_cut_edge_s"] = None if gap is None else round(gap, 3)
        if inside and (gap is None or gap >= CUT_PROXIMITY_S):
            far.append(row)
        else:
            near.append(row)
    return {"lost": lost, "added": added, "fillers_source_only": f_src, "fillers_edit_only": f_edit, "variants": variants,
            "lost_near_cuts": near, "asr_variance_far_from_cuts": far, "fail": bool(near),
            "basis": (f"A lost word fails the gate when its source span is within {CUT_PROXIMITY_S} s of a cut edge, crosses a "
                      "cut, or has unusable timing. A kept word wholly inside one assembled block and further than that from "
                      "every cut is sample-identical audio in the edit (assemble_pcm copies PCM ranges), so a second ASR pass "
                      "missing it is ASR variance; it is listed under asr_variance_far_from_cuts and does not fail the gate.")}


RECHECK_PAD_S = 4.0      # local re-check window: this much edited audio on each side of a near-cut lost word
RECHECK_MAX_WINDOWS = 8


def source_to_edited(t, blocks, eps=1e-6):
    """Edited-timeline time of source time t, or None when t lies in a cut."""
    offset = 0.0
    for a, b in sorted((float(x["start_s"]), float(x["end_s"])) for x in blocks):
        if a - eps <= t <= b + eps:
            return offset + min(max(t, a), b) - a
        offset += b - a
    return None


def _kept_mid(row, blocks):
    """Edited time of the middle of the kept part of a lost word (None when no part of it is kept or timing unusable)."""
    s, e = row["source_start_s"], row["source_end_s"]
    if row.get("timing") != "aligned":
        return None
    best = None
    for b in blocks:
        lo, hi = max(s, float(b["start_s"])), min(e, float(b["end_s"]))
        if hi - lo > 0.001 and (best is None or hi - lo > best[1] - best[0]):
            best = (lo, hi)
    return None if best is None else source_to_edited((best[0] + best[1]) / 2, blocks)


SPLICE_PAD_S = 1.0        # wizard-os#1175: a removed word is listened for in this much edited audio on each side of its splice
SPLICE_MAX_WORDS = 4      # cuts removing at most this many words are word-level removals (a tag, a filler, a lead-in)
SPLICE_GLUE = {"and", "so", "but", "or", "the", "a", "an", "to", "of", "i", "it", "is"}  # ASR inserts these at a splice
SPLICE_MAX_WINDOWS = 8       # each is one short ASR stage job (DeFleur keeps at most 256 jobs, wizard-os#1108)


def removed_by_cut(words, cuts, forced=None):
    """[(cut, [word indexes])] for every cut that removes 1..SPLICE_MAX_WORDS words: a word belongs to the cut that holds
    its aligned middle, or to the word cut that named it (`forced`: {index: cut}, apply_cuts(remove_words=...))."""
    forced = forced or {}
    out = []
    for c in cuts:
        a, b = float(c["start_s"]), float(c["end_s"])
        idx = [i for i, w in enumerate(words) if _norm(w["word"]) and (forced.get(i) is c if i in forced
                                                                         else a <= (float(w["start"]) + float(w["end"])) / 2 <= b)]
        idx += [i for i, cut in forced.items() if cut is c and i not in idx]
        if 1 <= len(idx) <= SPLICE_MAX_WORDS:
            out.append((c, sorted(idx)))
    return out


def splice_windows(removals, blocks, edited_duration):
    """Edited-time windows [start, end] around the splices of word-level removals (merged, capped), each listing the
    removals it holds: [[start, end, [(cut, idx, splice_s)]]]. wizard-os#1175: a whole-edit ASR pass merges a short tag
    like "right?" into its neighbours; whisper over a short window around the splice still hears it."""
    rows = []
    for c, idx in removals:
        at = source_to_edited(float(c["end_s"]), blocks)
        if at is None:
            at = source_to_edited(float(c["start_s"]), blocks)
        if at is None:
            continue
        rows.append((max(0.0, at - SPLICE_PAD_S), min(float(edited_duration), at + SPLICE_PAD_S), (c, idx, round(at, 3))))
    wins = []
    for lo, hi, item in sorted(rows, key=lambda r: r[0]):
        if wins and lo <= wins[-1][1]:
            wins[-1][1] = max(wins[-1][1], hi)
            wins[-1][2].append(item)
        else:
            wins.append([lo, hi, [item]])
    return [[round(a, 3), round(b, 3), items] for a, b, items in wins[:SPLICE_MAX_WINDOWS]]


def splice_still_heard(window, words, kept, blocks, got_tokens):
    """Rows for removed words a short-window ASR pass still hears: a removed token heard more often in the window than
    the kept words placed in it say it should be. Same row shape as removed_still_heard, plus `basis`."""
    a, b, items = window
    heard = [t for t in map(_norm, got_tokens) if t]
    expected = []
    for k in kept:
        s, e = source_to_edited(float(k["start"]), blocks), source_to_edited(float(k["end"]), blocks)
        if s is not None and e is not None and e > a and s < b:  # any part of it in the window may be heard
            expected.append(_norm(k["word"]))
    out = []
    for c, idx, at in items:
        for tok in sorted({_norm(words[i]["word"]) for i in idx} - {""} - SPLICE_GLUE):
            if heard.count(tok) > expected.count(tok):
                out.append({"word": tok, "words": [idx[0], idx[-1]], "source_cut": [c["start_s"], c["end_s"]],
                            "edited_s": at, "basis": f"short-window re-check ({a:.2f}-{b:.2f} s of the edit)"})
                break
    return out


def splice_kept_missing(window, kept, blocks, got_tokens):
    """wizard-os#1244: the kept words right next to each word-level removal that the short-window pass does NOT hear.
    The whole-edit pass fills in a clipped word from context (trickster #4's "Because" was eaten by the cut of "right?"
    and "it that", yet the edit transcript still read "victim because we're" and the gate passed), so the closer listen
    decides. Only words of 3+ letters wholly inside the window and not ASR glue; rows shaped like words_lost_near_cuts."""
    a, b, items = window
    heard = [t for t in map(_norm, got_tokens) if t]
    placed = []
    for k in kept:
        s, e = source_to_edited(float(k["start"]), blocks), source_to_edited(float(k["end"]), blocks)
        if s is None and e is not None:   # a word the cut runs into: what is left of it starts at the splice
            s = e
        if e is None and s is not None:
            e = s
        if s is not None and e is not None and e > a and s < b:
            placed.append((k, s, e))
    expected = [_norm(k["word"]) for k, _s, _e in placed]
    out, seen = [], set()
    for c, _idx, _at in items:
        before = [p for p in placed if float(p[0]["end"]) <= float(c["start_s"]) + 0.05]
        after = [p for p in placed if float(p[0]["start"]) >= float(c["end_s"]) - 0.05]
        for k, s, e in ([before[-1]] if before else []) + ([after[0]] if after else []):
            tok = _norm(k["word"])
            if len(tok) < 3 or tok in SPLICE_GLUE or not (a <= s and e <= b) or k["index"] in seen:
                continue
            like = lambda h: h == tok or (len(h) >= 3 and difflib.SequenceMatcher(None, h, tok).ratio() >= 0.75)
            if sum(1 for h in heard if like(h)) < expected.count(tok):  # "victims" for "victim" is still heard
                seen.add(k["index"])
                out.append({"word": k["word"], "source_index": k["index"], "source_start_s": round(float(k["start"]), 3),
                            "source_end_s": round(float(k["end"]), 3), "near_cut": [c["start_s"], c["end_s"]],
                            "basis": f"not heard in the short-window re-check ({a:.2f}-{b:.2f} s of the edit)"})
    return out


def recheck_windows(lost_near, blocks, edited_duration):
    """Edited-time windows [start, end] for a focused second ASR opinion on near-cut lost words (merged, capped)."""
    wins = []
    for r in lost_near:
        t = _kept_mid(r, blocks)
        if t is None:
            continue
        lo, hi = max(0.0, t - RECHECK_PAD_S), min(float(edited_duration), t + RECHECK_PAD_S)
        if wins and lo <= wins[-1][1]:
            wins[-1][1] = max(wins[-1][1], hi)
        else:
            wins.append([lo, hi])
    return [[round(a, 3), round(b, 3)] for a, b in wins[:RECHECK_MAX_WINDOWS]]


def recheck_result(window, kept, blocks, got_tokens, lost_near):
    """Which near-cut lost words a focused ASR pass over `window` (edited time) hears in place. The kept words whose
    mapped span lies inside the window are aligned with the window transcript; a target counts as heard only when it is
    aligned to the same token at its own position (a common word heard elsewhere does not count)."""
    a, b = window
    exp = []
    for k in kept:
        if float(k["end"]) - float(k["start"]) < USABLE_WORD_S or not _norm(k["word"]):
            continue
        s, e = source_to_edited(float(k["start"]), blocks), source_to_edited(float(k["end"]), blocks)
        if s is not None and e is not None and a <= s and e <= b:
            exp.append(k)
    toks = [_norm(k["word"]) for k in exp]
    _, _, lost_pos = _diff_core(toks, [t for t in map(_norm, got_tokens) if t])
    present = {k["index"] for k in exp}
    missing = {exp[p]["index"] for p in lost_pos}
    return [r["source_index"] for r in lost_near if r.get("source_index") in present and r["source_index"] not in missing]


DELIVERY_CLUSTER_WORDS = 3   # this many lost words ...
DELIVERY_CLUSTER_S = 2.0     # ... within this many seconds of edited time look like an audio dropout, not ASR variance


def delivery_word_review(edited_words, final_tokens):
    """Edited-audio ASR vs final-video ASR. The final audio is the edited WAV re-encoded (its custody is proven by the
    source-region correlation check), so a few scattered lost words are ASR variance. Fail when more than
    max(3, 5% of words) are lost, or when DELIVERY_CLUSTER_WORDS lost words fall within DELIVERY_CLUSTER_S."""
    rows = [(t, w) for t, w in ((_norm(w["word"]), w) for w in edited_words) if t]
    (lost, added, f_src, f_final), variants, lost_pos = _diff_core([t for t, _ in rows], [t for t in map(_norm, final_tokens) if t])
    located = [{"word": rows[p][1]["word"], "edited_start_s": round(float(rows[p][1]["start"]), 3),
                "edited_end_s": round(float(rows[p][1]["end"]), 3)} for p in lost_pos]
    limit = max(3, int(0.05 * len(rows)))
    times = sorted(r["edited_start_s"] for r in located)
    cluster = next(([times[i], times[i + DELIVERY_CLUSTER_WORDS - 1]] for i in range(len(times) - DELIVERY_CLUSTER_WORDS + 1)
                    if times[i + DELIVERY_CLUSTER_WORDS - 1] - times[i] <= DELIVERY_CLUSTER_S), None)
    reason = ""
    if len(located) > limit:
        reason = f"{len(located)} words of the edited audio missing from the final video (limit {limit}: max(3, 5% of {len(rows)}))"
    elif cluster:
        reason = (f"{DELIVERY_CLUSTER_WORDS}+ lost words cluster within {DELIVERY_CLUSTER_S} s at edited "
                  f"{cluster[0]:.2f}-{cluster[1]:.2f} s (possible audio dropout)")
    return {"lost": lost, "added": added, "fillers_edited_only": f_src, "fillers_final_only": f_final, "variants": variants,
            "lost_located": located, "asr_variance": [] if reason else located, "fail": bool(reason), "reason": reason,
            "limit": limit, "basis": ("The final audio is the edited WAV re-encoded; custody is proven separately by source-region "
                                      "correlation. Scattered lost words are ASR variance; fail on more than max(3, 5%) lost or "
                                      f"{DELIVERY_CLUSTER_WORDS} within {DELIVERY_CLUSTER_S} s.")}


# ---------- caption spellings and recogniser names (wizard-os#1021) ----------
# The recogniser mishears names ("Pukwudgies" -> "PUG" "WUDGIES"). The editor passes {pattern: replacement}; a pattern is
# one or more words, "a|b" gives alternatives. Matching is on the joined, case- and punctuation-free words, so
# "pug wudgies" also matches "Pugwudgies" or "pug-wudgies", and a match may span two caption chunks: the words are fixed
# BEFORE James' caption_layer.py chunks them. Only caption words change; the delivery gate keeps comparing the raw
# edited-audio transcript with the final audio's transcript.

SPELLINGS_MAX = 200
SPELLING_WINDOW = 6          # at most this many recognised words fold into one replacement
VOCABULARY_MAX = 100
VOCABULARY_PROMPT_CHARS = 800  # whisper reads about the last 224 prompt tokens
_TRAIL = ".,;:!?"


def _printable(text):
    return all(c.isprintable() for c in text)


def parse_caption_spellings(value):
    """Validate a caption_spellings object; return rules [{pattern, keys, words}] (raises Rejected)."""
    if value is None:
        return []
    if not isinstance(value, dict) or not 1 <= len(value) <= SPELLINGS_MAX:
        raise Rejected(f"caption_spellings must be an object of 1-{SPELLINGS_MAX} \"heard words\": \"Right Spelling\" pairs")
    rules = []
    for pattern, replacement in value.items():
        if not isinstance(pattern, str) or not 1 <= len(pattern) <= 300 or not _printable(pattern):
            raise Rejected(f"caption_spellings pattern {str(pattern)[:40]!r} must be 1-300 printable characters")
        if not isinstance(replacement, str) or not 1 <= len(replacement.strip()) <= 80 or not _printable(replacement):
            raise Rejected(f"caption_spellings[{pattern!r}] must be the right spelling: 1-80 printable characters")
        words = replacement.split()
        if not 1 <= len(words) <= SPELLING_WINDOW or not any(_norm(w) for w in words):
            raise Rejected(f"caption_spellings[{pattern!r}] must be 1-{SPELLING_WINDOW} words with letters or digits")
        keys = set()
        for alt in pattern.split("|"):
            parts = [p for p in alt.split() if _norm(p)]
            if not 1 <= len(parts) <= SPELLING_WINDOW:
                raise Rejected(f"caption_spellings pattern {pattern!r}: each '|' alternative needs 1-{SPELLING_WINDOW} words")
            keys.add("".join(_norm(p) for p in parts))
        rules.append({"pattern": pattern, "keys": keys, "words": words})
    return rules


def apply_caption_spellings(words, rules):
    """Caption words [{word, start, end}] -> (fixed words, report). Longest match first; timings stay inside the matched
    span, ordered and positive, so caption_layer.py accepts them."""
    if not rules:
        return words, {"applied": [], "unmatched": []}
    out, applied, used, i = [], [], set(), 0
    while i < len(words):
        hit = None
        for n in range(min(SPELLING_WINDOW, len(words) - i), 0, -1):
            seg = words[i:i + n]
            if not _norm(seg[0]["word"]) or not _norm(seg[-1]["word"]):
                continue
            key = "".join(_norm(w["word"]) for w in seg)
            rule = next((r for r in rules if key in r["keys"]), None)
            if rule:
                hit = (n, rule)
                break
        if not hit:
            out.append(words[i])
            i += 1
            continue
        n, rule = hit
        seg, reps = words[i:i + n], list(rule["words"])
        trail = ""
        last = str(seg[-1]["word"]).rstrip()
        while last and last[-1] in _TRAIL:
            trail, last = last[-1] + trail, last[:-1]
        if trail and reps[-1][-1] not in _TRAIL:
            reps[-1] += trail
        start, end = float(seg[0]["start"]), float(seg[-1]["end"])
        if len(reps) == n:
            times = [(float(w["start"]), float(w["end"])) for w in seg]
        else:
            weights = [max(1, len(_norm(r))) for r in reps]
            total, acc, times = sum(weights), 0, []
            for k, wgt in enumerate(weights):
                a = start + (end - start) * acc / total
                acc += wgt
                b = end if k == len(weights) - 1 else start + (end - start) * acc / total
                times.append((a, b))
        prev = out[-1]["start"] if out else 0.0
        for r, (a, b) in zip(reps, times):
            a = max(round(a, 3), prev)
            b = max(round(b, 3), round(a + 0.001, 3))
            out.append({"word": r, "start": a, "end": b})
            prev = a
        applied.append({"heard": " ".join(str(w["word"]) for w in seg), "caption": " ".join(reps),
                        "edited_start_s": round(start, 3), "edited_end_s": round(end, 3), "pattern": rule["pattern"]})
        used.add(rule["pattern"])
        i += n
    return out, {"applied": applied, "unmatched": [r["pattern"] for r in rules if r["pattern"] not in used]}


def parse_vocabulary(value):
    """Names the recogniser should expect (project list + show list). Returns the cleaned list (raises Rejected)."""
    if value is None:
        return []
    if not isinstance(value, list) or not 1 <= len(value) <= VOCABULARY_MAX:
        raise Rejected(f"vocabulary must be a list of 1-{VOCABULARY_MAX} names or phrases")
    out = []
    for v in value:
        if not isinstance(v, str) or not 1 <= len(v.strip()) <= 60 or not _printable(v) or not _norm(v):
            raise Rejected("each vocabulary entry must be a name or phrase of 1-60 printable characters")
        if v.strip() not in out:
            out.append(v.strip())
    if len(vocabulary_prompt(out)) > VOCABULARY_PROMPT_CHARS:
        raise Rejected(f"vocabulary is too long for the recogniser (at most about {VOCABULARY_PROMPT_CHARS} characters)")
    return out


def vocabulary_prompt(vocabulary):
    """The recogniser prompt (whisper initial prompt) that hints these spellings."""
    return ("Names and terms: " + ", ".join(vocabulary) + ".") if vocabulary else ""


# ---------- caption text from a reference transcript (wizard-os#1128) ----------
# The burned captions come from a re-transcription of the EDITED audio by the box's small recogniser. Right at a splice it
# can mishear a short run ("coherent with the world" -> "IS IT COHERENT? WHAT'S THE WORLD") that the caller's own, better
# transcript of the same speech has right. render_final(options.caption_words) passes that transcript (source seconds);
# where the two disagree on a short run of words at the same time, the caption shows the reference words. Timing always
# stays the edited audio's; the delivery gate keeps comparing the raw edited-audio transcript with the final audio's.

CAPTION_WORDS_MAX = 6000
CAPTION_FIX_MAX = 6          # at most this many words on either side of one replaced run
CAPTION_FIX_SLACK_S = 0.6    # a reference run must sit this close in time to the run it replaces


def parse_caption_words(value):
    """Validate caption_words [{word, start_s, end_s}] (source seconds). Returns a cleaned list (raises Rejected)."""
    if value is None:
        return []
    if not isinstance(value, list) or not 1 <= len(value) <= CAPTION_WORDS_MAX:
        raise Rejected(f"caption_words must be a list of 1-{CAPTION_WORDS_MAX} {{word, start_s, end_s}} items (source seconds)")
    out, last = [], -1.0
    for w in value:
        if not isinstance(w, dict) or set(w) - {"word", "start_s", "end_s"} or not {"word", "start_s", "end_s"} <= set(w):
            raise Rejected("each caption_words item must be {word, start_s, end_s}")
        word, a, b = w["word"], w["start_s"], w["end_s"]
        if not isinstance(word, str) or not 1 <= len(word.strip()) <= 80 or not _printable(word):
            raise Rejected("each caption_words word must be 1-80 printable characters")
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v < 0 or v > 86400 for v in (a, b)) or b < a:
            raise Rejected("caption_words times must be seconds with 0 <= start_s <= end_s")
        if a < last - 0.5:
            raise Rejected("caption_words must be in time order")
        last = max(last, float(a))
        out.append({"word": word.strip(), "start_s": round(float(a), 3), "end_s": round(float(b), 3)})
    return out


def map_caption_words(ref, segments):
    """Reference words in source seconds -> the kept ones in edited seconds ({word, start, end}). A word is kept when its
    middle lies in a kept segment (segments: edit-map [{start_s, end_s, output_start}])."""
    out = []
    for w in ref:
        mid = (w["start_s"] + w["end_s"]) / 2
        seg = next((s for s in segments if float(s["start_s"]) <= mid < float(s["end_s"])), None)
        if seg is None:
            continue
        shift = float(seg["output_start"]) - float(seg["start_s"])
        a = max(float(seg["start_s"]), w["start_s"]) + shift
        b = min(float(seg["end_s"]), w["end_s"]) + shift
        out.append({"word": w["word"], "start": round(a, 3), "end": round(max(a, b), 3)})
    return out


def reconcile_caption_words(words, ref):
    """Caption words [{word, start, end}] (edited-audio ASR) + reference words in edited seconds -> (words, report).
    Where the two disagree on a short run (<= CAPTION_FIX_MAX words each side) at the same time, the reference words
    replace the heard ones inside the heard run's time span, and matching words take the reference's punctuation. Words only the recogniser heard, or only the reference has,
    are left as heard (no timing evidence to add one; a filler the cut kept stays)."""
    import difflib
    report = {"replaced": [], "reference_words": len(ref)}
    if not words or not ref:
        return words, report
    a = [_norm(w["word"]) for w in words]
    b = [_norm(w["word"]) for w in ref]
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        heard = words[i1:i2]
        if op == "equal":  # same words: the reference's punctuation ("coherent with", not "coherent? with"), heard timing
            out += [{**w, "word": r["word"]} if abs(float(r["start"]) - float(w["start"])) <= CAPTION_FIX_SLACK_S else w
                    for w, r in zip(heard, ref[j1:j2])]
            continue
        if op != "replace" or i2 - i1 > CAPTION_FIX_MAX or j2 - j1 > CAPTION_FIX_MAX:
            out += heard
            continue
        refs = ref[j1:j2]
        start, end = float(heard[0]["start"]), float(heard[-1]["end"])
        if not (float(refs[0]["start"]) >= start - CAPTION_FIX_SLACK_S and float(refs[-1]["end"]) <= end + CAPTION_FIX_SLACK_S):
            out += heard
            continue
        weights = [max(1, len(_norm(r["word"]))) for r in refs]
        total, acc = sum(weights), 0
        prev = out[-1]["start"] if out else 0.0
        for k, (r, wgt) in enumerate(zip(refs, weights)):
            t0 = start + (end - start) * acc / total
            acc += wgt
            t1 = end if k == len(refs) - 1 else start + (end - start) * acc / total
            t0 = max(round(t0, 3), prev)
            out.append({"word": r["word"], "start": t0, "end": max(round(t1, 3), round(t0 + 0.001, 3))})
            prev = t0
        report["replaced"].append({"heard": " ".join(str(w["word"]) for w in heard), "caption": " ".join(r["word"] for r in refs),
                                   "edited_start_s": round(start, 3), "edited_end_s": round(end, 3)})
    return out, report
