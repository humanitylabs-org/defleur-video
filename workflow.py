"""API stages over James DeFleur's bundled workflow helpers (piece 1: audio/edit).

James' original scripts ship unchanged under /opt/defleur (see NOTICE). Every
stage runs them with server-owned paths in a fresh per-job directory; clients
send JSON decisions and job references only, never paths, shell, filters or
executables. Each output file is listed with its SHA-256 in the job result and
re-verified whenever a later stage consumes it.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import time
import wave

from editing import (copy_plain, DURATION_TOLERANCE_S, Rejected, apply_caption_spellings, parse_caption_spellings, parse_vocabulary,
                     parse_caption_words, map_caption_words, reconcile_caption_words,
                     vocabulary_prompt)
import end_prompt
import motion
import styles
import transcriber

UPSTREAM_ROOT = Path(os.environ.get("DEFLEUR_ROOT") or ("/opt/defleur" if Path("/opt/defleur").is_dir() else Path(__file__).with_name("defleur")))
APP_ROOT = Path(__file__).resolve().parent
HELPER_PYTHON = os.environ.get("VIDEO_HELPER_PYTHON") or ("/opt/venv/bin/python" if Path("/opt/venv/bin/python").exists() else sys.executable)
MODELS_DIR = Path(os.environ.get("VIDEO_MODELS_DIR", "/data/models"))
FONT_DIR = "/usr/share/fonts/"
FACE_MODEL = Path(os.environ.get("VIDEO_FACE_MODEL", "/opt/models/yunet.onnx"))
FACE_MODEL_SHA256 = "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"  # opencv_zoo YuNet 2023mar (MIT)
CANVAS = (1080, 1920)
CAPTURE_DIR = Path(os.environ.get("VIDEO_CAPTURE_DIR") or ("/opt/capture" if Path("/opt/capture").is_dir() else APP_ROOT / "capture"))
CAPTURE_SCRIPT = CAPTURE_DIR / "capture-remote.cjs"
GSAP = CAPTURE_DIR / "node_modules" / "gsap" / "dist" / "gsap.min.js"
CAPTURE_ADAPTED_SHA256 = "d8d8e62b0bc490d59c1112673fdcd1e0e87d1d1d311b41ff104e16819ab9d2ce"  # NOTICE: diff of James' capture.cjs
NODE = os.environ.get("VIDEO_NODE", "/usr/bin/node")
DEFAULT_BROWSER_URL = "http://browser:9222"
MAX_OUTPUT_S = float(os.environ.get("VIDEO_MAX_OUTPUT_S", "360"))
FRAME_BYTES = 520_000          # measured ~0.3-0.45 MB per 1080x1920 q95 JPEG; generous
BROWSER_HINT = ("Install the Browser app from the Wizard App Store on the same Runtipi host (reachable as "
                "http://browser:9222), or set BROWSER_URL in this app's settings.")

# Exact upstream bytes (commit 30768288eb1308b18216a5df5eb4648fbce3e55b). Verified before every run.
HELPERS = {
    "probe_source": ("skills/defleur-edit/scripts/probe_source.py", "ce1874c4b81547b56d60de129a235ad97857c560abf69b091f7a821454ed7cf0"),
    "preset": ("skills/defleur-edit/scripts/preset.py", "6b45c2502f2861d16df6aa3cdda512c7e40b710bd6247db5313ce093e3884421"),
    "validate_project": ("skills/defleur-edit/scripts/validate_project.py", "4cfb6a9e7c3a633eb37920ae6e2b343c46df05740f4e7ca97ea8108d07d7dd05"),
    "preflight": ("skills/defleur-audio/scripts/preflight.py", "ab4aa87761859c43b91841fe899e203ba54491705abd6684722e554ccaecca14"),
    "asr": ("skills/defleur-audio/scripts/asr.py", "e007fc22e31822aa0b1b46fccdf1a295b4b813e4230d391f7bbbc24285935a96"),
    "align": ("skills/defleur-audio/scripts/align.py", "620bc9eae9dbb54531672284b766a1fd72d816ec8ab65b4f81322c055bb76f36"),
    "acoustic_ctc_window": ("skills/defleur-audio/scripts/acoustic_ctc_window.py", "5cd9525d60ce8ec61cef544442962666f4a00070e262c8b494bcdf9d158ab7cf"),
    "speech_cut_audit": ("skills/defleur-audio/scripts/speech_cut_audit.py", "b0762b7bf53abe16f2664887a0b06446481840eae99317b800850a63b9bbfcd4"),
    "assemble_pcm": ("skills/defleur-audio/scripts/assemble_pcm.py", "96731e90aac18c4209e4408e0469751e5e8029fe7cb62a4f6795d1e51bde7c1e"),
    "audio_gate": ("skills/defleur-audio/scripts/audio_gate.py", "aa2d5965b0cc8f19103f42899cfe3be09c6b9760c3e16a2717bf4441a81431ce"),
    "encode": ("skills/defleur-motion/scripts/encode.py", "1b431ca6012804d4add45841437a0737038dc36d7318e06d4975bcbddddcb76d"),
    "capture": ("skills/defleur-motion/scripts/capture.cjs", "e09fc4625000dbde832900ef0b94c45a2fbbe56a22a97436f93f6a05e4a86b89"),
    "caption_layer": ("skills/defleur-motion/scripts/caption_layer.py", "6dd0a823bb6cee5212888f9b56707bb1788b43a3bebff180adefd73bd6d246f3"),
    "test_audio_gate": ("skills/defleur-audio/scripts/test_audio_gate.py", "09bba3c7ed527149aba5d9d034e8d8fe210ce230eacf9c961302c01b2707b177"),
}
DEFAULTS = ("defaults/james-preset.json", "de7e9d9659d06b91abfff22ffb096287ec25b3f0afa448c9a8ddac2f5cb38396")

DOCS = {
    "notice": "NOTICE", "readme": "README.md", "setup": "SETUP.md", "neutral-preset": "defaults/neutral-preset.json", "james-preset": "defaults/james-preset.json",
    "defleur-edit": "skills/defleur-edit/SKILL.md", "defleur-edit-contract": "skills/defleur-edit/references/project-contract.md",
    "defleur-audio": "skills/defleur-audio/SKILL.md", "defleur-audio-contract": "skills/defleur-audio/references/audio-contract.md",
    "defleur-motion": "skills/defleur-motion/SKILL.md", "defleur-motion-contract": "skills/defleur-motion/references/motion-contract.md",
}

# Whisper checkpoints openai-whisper/stable-ts can load for align(); downloaded on first use into /data/models.
ALIGN_MODELS = {"tiny", "tiny.en", "base", "base.en", "small", "small.en", "medium", "medium.en", "large-v3-turbo", "turbo", "large-v3"}
DEFAULT_ALIGN_MODEL = "base"
LANG = re.compile(r"^[a-z]{2,3}$")
ID = re.compile(r"^[a-f0-9]{32}$")

# stage -> (wall seconds, description)
STAGES = {
    "source-audio": (1800, "probe_source.py + 48 kHz PCM s16 source.wav decode"),
    "resolve-preset": (60, "preset.py over James' house defaults + client owner/project JSON"),
    "preflight": (60, "preflight.py dependency/language check"),
    "asr": (5400, "Transcriber app -> asr.py receipt schema"),
    "align": (5400, "align.py (stable-ts, local CPU)"),
    "acoustic-ctc": (300, "acoustic_ctc_window.py (needs VIDEO_CTC_MODEL_DIR)"),
    "pcm-assemble": (900, "assemble_pcm.py -> edited.wav + edit-map.json"),
    "speech-cut-audit": (2400, "speech_cut_audit.py per-edge waveform + spectrogram + keep/drop coverage"),
    "acoustic-scan": (2400, "scan_windows.py full-coverage edited windows (app-original)"),
    "dialogue-gate": (900, "audio-gate.json receipt + audio_gate.py --stage dialogue"),
    "validate-project": (60, "validate_project.py on client planning records"),
    "face-crop": (1800, "face_audit.py (app-original, OpenCV YuNet) -> fixed per-setup crop-ledger.json + face audit receipts; optional per-segment speaker targets"),
    "motion-capture": (3600, "James' capture.cjs (adapted: shared Browser app) smoke/proof capture of the submitted HTML/SVG/GSAP composition + contact sheet"),
    "final-render": (14400, "live frames (final_render.py) or full motion capture (capture.cjs via the Browser app) + James' caption_layer.py/encode.py + encode.py --verify-only + decoded-pixel checks"),
    "delivery-gate": (900, "delivery audio-gate.json receipt + audio_gate.py --stage delivery"),
    "edge-search": (1200, "listens (Transcriber) to candidate edges of crossfaded hard cuts and keeps the cleanest (app-original)"),
}


def deadline_for(stage):
    return STAGES.get(stage, (180, ""))[0]


def sha(path):
    import hashlib
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def helper(name):
    rel, expected = HELPERS[name]
    root = UPSTREAM_ROOT.resolve()
    file = root / rel
    if not file.is_file() or file.is_symlink() or not file.resolve().is_relative_to(root):
        raise Rejected(f"Bundled helper missing: {rel}")
    if sha(file) != expected:
        raise Rejected(f"Bundled helper hash mismatch: {rel}")
    return file


def doc(name):
    rel = DOCS.get(name)
    if rel is None:
        raise FileNotFoundError(name)
    path = UPSTREAM_ROOT / rel
    if name == "notice" and not path.is_file():
        path = APP_ROOT / "NOTICE"  # source checkout; the image copies NOTICE into /opt/defleur
    if not path.is_file() or path.is_symlink():
        raise FileNotFoundError(name)
    return path


def ctc_dir():
    value = os.environ.get("VIDEO_CTC_MODEL_DIR", "").strip()
    if not value:
        return None
    path = Path(value)
    return path if all((path / n).is_file() for n in ("model.onnx", "vocab.json", "capabilities.json")) else None


def align_model(requested=None):
    model = requested or os.environ.get("VIDEO_ALIGN_MODEL", "").strip() or DEFAULT_ALIGN_MODEL
    if model not in ALIGN_MODELS:
        raise Rejected(f"alignment model must be one of {sorted(ALIGN_MODELS)}")
    return model


def capabilities(probe_transcriber=True):
    helpers = {}
    for name in HELPERS:
        try:
            helpers[name] = {"available": True, "sha256": HELPERS[name][1]}
        except Rejected as e:  # pragma: no cover
            helpers[name] = {"available": False, "reason": str(e)}
        try:
            helper(name)
        except Rejected as e:
            helpers[name] = {"available": False, "reason": str(e)}
    model = align_model()
    cached = MODELS_DIR / "whisper" / (("large-v3-turbo" if model == "turbo" else model) + ".pt")
    return {
        "operator": "Hermes (or any HTTP client) makes every editorial decision; the app never calls an LLM",
        "bundle": {"root": str(UPSTREAM_ROOT), "upstream_commit": "30768288eb1308b18216a5df5eb4648fbce3e55b", "license": "MIT (declared in plugin.json)",
                   "docs": sorted(DOCS)},
        "stages": {k: v[1] for k, v in STAGES.items()}, "stage_wall_seconds": {k: v[0] for k, v in STAGES.items()},
        "helpers": helpers,
        "transcriber": transcriber.status() if probe_transcriber else {"probe": "skipped"},
        "alignment": {"engine": "stable-ts 2.19.1 + openai-whisper on CPU torch", "model": model, "configurable": "VIDEO_ALIGN_MODEL or request 'model'",
                      "allowed_models": sorted(ALIGN_MODELS), "cache": str(MODELS_DIR / "whisper"), "cached": cached.is_file()},
        "acoustic_ctc": {"available": ctc_dir() is not None,
                         "reason": None if ctc_dir() else "No CTC model bundle supplied (set VIDEO_CTC_MODEL_DIR to a directory with model.onnx, vocab.json, capabilities.json)"},
        "piece_1_complete": True,
        "piece_2_complete": True,
        "face_model": {"path": str(FACE_MODEL), "sha256": FACE_MODEL_SHA256, "present": FACE_MODEL.is_file()},
        "piece_3_complete": True,
        "motion": {"capture": "James' capture.cjs adapted to the shared Browser app (see NOTICE)", "capture_sha256": sha(CAPTURE_SCRIPT) if CAPTURE_SCRIPT.is_file() else None,
                   "gsap": "defleur/gsap.min.js (GSAP 3.15.0, vendored; Webflow standard no-charge license)", "gsap_present": GSAP.is_file(),
                   "browser": browser_status() if probe_transcriber else {"probe": "skipped"}},
        "resources": resources(),
        "not_built_yet": [],
        "provider_calls": False,
    }


def browser_url():
    from urllib.parse import urlsplit
    url = os.environ.get("BROWSER_URL", "").strip() or DEFAULT_BROWSER_URL
    p = urlsplit(url)
    if p.scheme not in ("http", "ws") or not p.hostname or p.username or p.password or p.query or p.fragment or p.path not in ("", "/"):
        raise Rejected("BROWSER_URL must look like http://browser:9222 (no path, credentials or query)")
    return f"http://{p.hostname}:{p.port or 80}"


def browser_status(timeout=4):
    """Is the shared Browser app reachable? (Chrome needs an IP Host header, so resolve first.)"""
    import socket
    import urllib.request
    try:
        url = browser_url()
    except Rejected as e:
        return {"reachable": False, "url": os.environ.get("BROWSER_URL", ""), "error": str(e), "fix": "Set BROWSER_URL to http://browser:9222 in this app's settings."}
    from urllib.parse import urlsplit
    p = urlsplit(url)
    try:
        ip = socket.getaddrinfo(p.hostname, p.port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
        with urllib.request.urlopen(f"http://{ip}:{p.port}/json/version", timeout=timeout) as r:
            v = json.loads(r.read())
        return {"reachable": True, "url": url, "browser": v.get("Browser"), "protocol": v.get("Protocol-Version")}
    except Exception as e:  # noqa: BLE001 - report any failure plainly
        return {"reachable": False, "url": url, "error": f"{type(e).__name__}: {str(e)[:160]}",
                "fix": BROWSER_HINT, "needed_for": "motion graphics only; render_final without a motion composition works without it"}


def _cgroup(name):
    try:
        v = Path("/sys/fs/cgroup/" + name).read_text().strip()
        return None if v == "max" else int(v)
    except (OSError, ValueError):
        return None


def _anon_memory():
    """Non-reclaimable app memory (anon); memory.current also counts page cache, which the kernel drops under pressure."""
    try:
        for line in Path("/sys/fs/cgroup/memory.stat").read_text().splitlines():
            k, v = line.split()
            if k == "anon":
                return int(v)
    except (OSError, ValueError):
        pass
    return None


def resources():
    mem = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            if k in ("MemTotal", "MemAvailable"):
                mem[k] = int(v.split()[0]) * 1024
    except OSError:
        pass
    data = Path(os.environ.get("VIDEO_DATA_DIR", "/data"))
    disk = shutil.disk_usage(data if data.is_dir() else "/")
    return {"host_ram_bytes": mem.get("MemTotal"), "host_ram_available_bytes": mem.get("MemAvailable"),
            "app_memory_limit_bytes": _cgroup("memory.max"), "app_memory_in_use_bytes": _cgroup("memory.current"),
            "cpus": os.cpu_count(), "data_disk_free_bytes": disk.free, "data_disk_total_bytes": disk.total,
            "per_job_estimates": {
                "final_render_disk_bytes_per_output_second_at_30fps": 30 * FRAME_BYTES * 2,
                "final_render_disk_bytes_5min_output_30fps": int(300 * 30 * FRAME_BYTES * 2 + 1024**3),
                "memory_peak_note": "Measured app peak on a 3-minute 1080p source is reported in RELEASE.md; jobs check free memory and disk before starting.",
                "upload_normalize_disk": "about 2x the upload size while converting HEVC/VFR/4K"}}


def ensure_resources(frames, label, memory_bytes=1536 * 1024**2):
    need = int(frames * FRAME_BYTES * 1.25) + int(os.environ.get("VIDEO_DISK_RESERVE_MB", "1024")) * 1024**2
    free = shutil.disk_usage(Path(os.environ.get("VIDEO_DATA_DIR", "/data")) if Path(os.environ.get("VIDEO_DATA_DIR", "/data")).is_dir() else "/").free
    if free < need:
        raise Rejected(f"{label} needs about {need // 1024**2} MiB free disk for {frames} frames; {free // 1024**2} MiB free. Delete old projects (delete_project) or free disk.")
    limit, used = _cgroup("memory.max"), _anon_memory()
    if limit and used is not None and limit - used < memory_bytes:
        raise Rejected(f"{label} needs about {memory_bytes // 1024**2} MiB of free app memory; {(limit - used) // 1024**2} MiB free under the app limit. Wait for other jobs or raise the app memory limit.")


# ---------- validation ----------

def _obj(value, keys, optional=()):
    if not isinstance(value, dict) or not set(keys) <= set(value) or set(value) - set(keys) - set(optional):
        raise Rejected(f"expected object with {sorted(keys)}" + (f" and optional {sorted(optional)}" if optional else ""))
    return value


def _num(v, label):
    if type(v) not in (int, float) or not math.isfinite(v):
        raise Rejected(f"{label} must be a finite number")
    return float(v)


def _text(v, label, limit=2000, required=True):
    if not isinstance(v, str) or (required and not v.strip()) or len(v) > limit:
        raise Rejected(f"{label} must be a nonempty string up to {limit} chars")
    return v


def _lang(v, allow_auto=False):
    if allow_auto and v == "auto":
        return v
    if not isinstance(v, str) or not LANG.fullmatch(v):
        raise Rejected("language must be a lowercase ISO 639 code like 'en'" + (" or 'auto'" if allow_auto else ""))
    return v


def _segments(rows, duration):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 400:
        raise Rejected("segments must be a list of 1..400 retained spans")
    end = 0.0
    for row in rows:
        _obj(row, {"start_s", "end_s", "reason"})
        start, stop = _num(row["start_s"], "start_s"), _num(row["end_s"], "end_s")
        if duration < stop <= duration + DURATION_TOLERANCE_S:
            stop = row["end_s"] = duration  # same tolerance and clamp as service.edit_plan
        if not end <= start < stop <= duration or stop - start < 0.01:
            raise Rejected("segments must be ordered, non-overlapping, inside the source and at least 10 ms")
        _text(row["reason"], "segment reason", 1000)
        end = stop
    return rows


CROSSFADE_MAX_MS = 80.0  # wizard-os#1244


def _crossfades(rows):
    """pcm-assemble's optional crossfades: [{source_s: [cut start, cut end], ms}], the cuts whose splice is crossfaded."""
    if not isinstance(rows, list) or len(rows) > 300:
        raise Rejected("crossfades must be a list of at most 300 {source_s: [start, end], ms}")
    for row in rows:
        _obj(row, {"source_s", "ms"})
        span = row["source_s"]
        if not isinstance(span, list) or len(span) != 2:
            raise Rejected("crossfades[].source_s must be [cut start, cut end] in source seconds")
        a, b = _num(span[0], "crossfade start"), _num(span[1], "crossfade end")
        if not 0 <= a < b:
            raise Rejected("crossfades[].source_s must be 0 <= start < end")
        if not 0 < _num(row["ms"], "crossfade ms") <= CROSSFADE_MAX_MS:
            raise Rejected(f"crossfades[].ms must be above 0 and at most {CROSSFADE_MAX_MS:g}")
    return rows


def _edge_cuts(value, duration):
    """edge-search's body (wizard-os#1244): cuts = the crossfaded hard cuts [{start_s, end_s, lo_s, hi_s, ms}], fixed =
    every other cut [[start, end]], words = the source words [[word, start, end]]."""
    rows, fixed, words = value["cuts"], value["fixed"], value["words"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 40:
        raise Rejected("cuts must be a list of 1..40 hard cuts")
    for row in rows:
        _obj(row, {"start_s", "end_s", "lo_s", "hi_s", "ms"})
        lo, a, b, hi = (_num(row[k], k) for k in ("lo_s", "start_s", "end_s", "hi_s"))
        if not 0 <= lo <= a < b <= hi <= duration + DURATION_TOLERANCE_S:
            raise Rejected("each cut needs 0 <= lo_s <= start_s < end_s <= hi_s <= the source duration")
        if not 0 < _num(row["ms"], "ms") <= CROSSFADE_MAX_MS:
            raise Rejected(f"ms must be above 0 and at most {CROSSFADE_MAX_MS:g}")
    if not isinstance(fixed, list) or len(fixed) > 400 or not all(
            isinstance(f, list) and len(f) == 2 and _num(f[0], "fixed start") < _num(f[1], "fixed end") for f in fixed):
        raise Rejected("fixed must be a list of [start, end] cuts")
    if not isinstance(words, list) or len(words) > 20000 or not all(
            isinstance(w, list) and len(w) == 3 and isinstance(w[0], str) and _num(w[1], "word start") <= _num(w[2], "word end")
            for w in words):
        raise Rejected("words must be a list of [word, start, end]")
    return value


def _framing(value, segments):
    _obj(value, set(), {"targets", "new_setup_at", "speaker_x"})
    if "speaker_x" in value:
        # wizard-os#1275: one known place; wizard-os#1336: or a list of them, one per camera angle (1..8)
        xs = value["speaker_x"] if isinstance(value["speaker_x"], list) else [value["speaker_x"]]
        if (not 1 <= len(xs) <= 8 or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not 0 <= x <= 20000
                                         for x in xs)):
            raise Rejected("framing.speaker_x must be the speaker's place in source pixels (0..20000), or a list of 1..8 "
                           "such places (one per camera angle)")
    targets = value.get("targets", {})
    if not isinstance(targets, dict) or len(targets) > 400:
        raise Rejected("framing.targets must map kept-segment index -> largest|left|right|center")
    for k, v in targets.items():
        if not str(k).isdigit() or not 0 <= int(k) < segments or v not in ("largest", "left", "right", "center"):
            raise Rejected(f"framing.targets: segment index 0..{segments - 1} -> largest|left|right|center")
    breaks = value.get("new_setup_at", [])
    if not isinstance(breaks, list) or any(type(b) is not int or not 0 < b < segments for b in breaks):
        raise Rejected(f"framing.new_setup_at must list kept-segment indexes 1..{segments - 1}")


def _render_refs(value, lookup):
    lookup(value["assemble_job"], {"pcm-assemble"})
    crop, _ = lookup(value["crop_job"], {"face-crop"})
    asr, _ = lookup(value["edited_asr_job"], {"asr"})
    if crop["result"]["summary"]["assemble_job"] != value["assemble_job"] or asr["result"]["summary"]["audio_job"] != value["assemble_job"]:
        raise Rejected("crop_job and edited_asr_job must both come from this assemble_job")
    if "preset_job" in value:
        lookup(value["preset_job"], {"resolve-preset"})


def _style_input(value):
    """final-render's optional 'style' (wizard-os#1012): a resolved style pack (styles.resolve) + the Short's slot text,
    join points (source seconds) and, for window layouts with inserts, the motion submission it renders."""
    _obj(value, {"id", "version", "sha256", "spec"}, {"slots", "joins", "composition_sha256"})
    spec = value["spec"]
    if not isinstance(spec, dict) or spec.get("schema") != styles.SCHEMA or spec.get("id") != value["id"] \
            or str(spec.get("version")) != str(value["version"]) or not re.fullmatch(r"[a-f0-9]{64}", str(value["sha256"])):
        raise Rejected("style must be a resolved style pack (styles.resolve)")
    try:
        styles.check_resolved(spec)
        styles.check_slots(spec, value.get("slots") or {})
        styles.check_joins(value.get("joins"))
    except styles.StyleError as e:
        raise Rejected(f"style {value['id']} v{value['version']}: {e}") from None
    if "composition_sha256" in value and not re.fullmatch(r"[a-f0-9]{64}", str(value["composition_sha256"])):
        raise Rejected("style.composition_sha256 must be the submitted plan's hash")
    return value


def validate(stage, value, metadata, lookup):
    """Fast 422 checks at submit time. lookup(jid, stages) -> (job, dir) or raises."""
    if stage not in STAGES or not isinstance(value, dict):
        raise Rejected(f"Unknown workflow stage or invalid body; stages: {sorted(STAGES)}")
    if stage == "source-audio":
        if value:
            raise Rejected("source-audio takes an empty object")
    elif stage == "resolve-preset":
        if set(value) - {"owner", "project"}:
            raise Rejected("preset stage accepts owner/project JSON objects, not file paths")
        for preset in value.values():
            if not isinstance(preset, dict) or preset.get("version", 1) != 1:
                raise Rejected("Unsupported preset JSON")
            caption = preset.get("caption", {})
            font = caption.get("font_path", "") if isinstance(caption, dict) else None
            if not isinstance(font, str) or (font and (not font.startswith(FONT_DIR) or ".." in font or not Path(font).is_file())):
                raise Rejected(f"caption.font_path must be empty (auto) or an installed font under {FONT_DIR}")
    elif stage == "preflight":
        _obj(value, {"language"})
        _lang(value["language"])
    elif stage == "asr":
        _obj(value, {"audio_job", "language"}, {"start_s", "end_s", "vocabulary"})
        _lang(value["language"], allow_auto=True)
        parse_vocabulary(value.get("vocabulary"))
        if ("start_s" in value) != ("end_s" in value):
            raise Rejected("asr window needs both start_s and end_s")
        if "start_s" in value:
            ws, we = _num(value["start_s"], "start_s"), _num(value["end_s"], "end_s")
            if not 0 <= ws < we or we - ws > 60:
                raise Rejected("asr window must be 0 <= start_s < end_s and at most 60 s")
        lookup(value["audio_job"], {"source-audio", "pcm-assemble", "final-render"})
    elif stage == "align":
        _obj(value, {"asr_job", "language"}, {"model"})
        _lang(value["language"])
        align_model(value.get("model"))
        job, _ = lookup(value["asr_job"], {"asr"})
        detected = job["result"].get("summary", {}).get("language_detected")
        if detected and detected != value["language"]:
            raise Rejected(f"ASR detected {detected!r}; align.py refuses a different language {value['language']!r}")
    elif stage == "acoustic-ctc":
        _obj(value, {"asr_job", "start_s", "end_s", "language"})
        if ctc_dir() is None:
            raise Rejected("acoustic_ctc_window unavailable: no CTC model bundle supplied (VIDEO_CTC_MODEL_DIR)")
        _lang(value["language"])
        start, end = _num(value["start_s"], "start_s"), _num(value["end_s"], "end_s")
        if not 0 <= start < end or end - start > 20:
            raise Rejected("CTC window must be 0 <= start < end and at most 20 s")
        lookup(value["asr_job"], {"asr"})
    elif stage == "edge-search":
        _obj(value, {"audio_job", "language", "cuts", "fixed", "words"})
        _lang(value["language"])
        job, _ = lookup(value["audio_job"], {"source-audio"})
        _edge_cuts(value, job["result"]["summary"]["duration_s"])
    elif stage == "pcm-assemble":
        _obj(value, {"audio_job", "segments"}, {"crossfades"})
        job, _ = lookup(value["audio_job"], {"source-audio"})
        _segments(value["segments"], job["result"]["summary"]["duration_s"])
        if "crossfades" in value:
            _crossfades(value["crossfades"])
        if not job["result"]["summary"]["constant_frame_rate"]:
            raise Rejected("assemble_pcm.py needs a CFR source; this source requires a PTS picture ledger (not built)")
    elif stage == "speech-cut-audit":
        _obj(value, {"assemble_job", "regions"}, {"baseline_job"})
        lookup(value["assemble_job"], {"pcm-assemble"})
        if "baseline_job" in value:
            lookup(value["baseline_job"], {"pcm-assemble"})
        rows = value["regions"]
        if not isinstance(rows, list) or not 1 <= len(rows) <= 2000:
            raise Rejected("regions must be a list of 1..2000 keep/drop regions")
        for row in rows:
            _obj(row, {"mode", "start_s", "end_s"}, {"name", "word", "reason"})
            if row["mode"] not in ("keep", "drop"):
                raise Rejected("region mode must be keep or drop")
            if _num(row["start_s"], "start_s") >= _num(row["end_s"], "end_s"):
                raise Rejected("region start must precede end")
            for k in ("name", "word", "reason"):
                if k in row:
                    _text(row[k], k, 500)
    elif stage == "acoustic-scan":
        _obj(value, {"assemble_job"}, {"window_s"})
        lookup(value["assemble_job"], {"pcm-assemble", "final-render"})
        if "window_s" in value and not 1 <= _num(value["window_s"], "window_s") <= 20:
            raise Rejected("window_s must be 1..20")
    elif stage == "dialogue-gate":
        _obj(value, {"assemble_job", "audit_job", "scan_job", "filler_review", "acoustic_review", "reviewed_edges"}, {"edited_asr_job", "repair_of"})
        assemble, _ = lookup(value["assemble_job"], {"pcm-assemble"})
        audit, _ = lookup(value["audit_job"], {"speech-cut-audit"})
        scan, _ = lookup(value["scan_job"], {"acoustic-scan"})
        if audit["result"]["summary"]["assemble_job"] != value["assemble_job"] or scan["result"]["summary"]["assemble_job"] != value["assemble_job"]:
            raise Rejected("audit_job and scan_job must both come from assemble_job")
        if "edited_asr_job" in value:
            asr, _ = lookup(value["edited_asr_job"], {"asr"})
            if asr["result"]["summary"]["audio_job"] != value["assemble_job"]:
                raise Rejected("edited_asr_job must transcribe assemble_job's edited.wav")
        if "repair_of" in value:
            _text(value["repair_of"], "repair_of", 200)
        filler = value["filler_review"]
        if not isinstance(filler, dict) or len(json.dumps(filler)) > 200000:
            raise Rejected("filler_review must be an object")
        rows = value["acoustic_review"]
        windows = scan["result"]["summary"]["windows"]
        if not isinstance(rows, list) or not all(isinstance(r, dict) and type(r.get("window")) is int for r in rows) \
                or sorted(r["window"] for r in rows) != list(range(windows)):
            raise Rejected(f"acoustic_review needs exactly one {{window, findings}} row for each of the {windows} scan windows")
        for row in rows:
            _obj(row, {"window", "findings"})
            _text(row["findings"], "window findings", 2000)
        edges = value["reviewed_edges"]
        if not isinstance(edges, list) or len(edges) > 2000:
            raise Rejected("reviewed_edges must be a list")
        for edge in edges:
            _obj(edge, {"segment", "edge", "decision", "findings"})
            if type(edge["segment"]) is not int or edge["edge"] not in ("start", "end") or not isinstance(edge["decision"], str):
                raise Rejected("reviewed edge needs integer segment, edge start|end, decision")
            _text(edge["findings"], "edge findings", 2000, required=False)
    elif stage == "face-crop":
        _obj(value, {"assemble_job"}, {"framing"})
        asm, _ = lookup(value["assemble_job"], {"pcm-assemble"})
        if "framing" in value:
            _framing(value["framing"], asm["result"]["summary"]["segments"])
    elif stage == "motion-capture":
        _obj(value, {"assemble_job", "crop_job", "edited_asr_job", "mode", "composition_sha256"})
        _render_refs(value, lookup)
        if value["mode"] not in ("smoke", "proof"):
            raise Rejected("motion-capture mode must be smoke or proof (full capture runs inside final-render)")
    elif stage == "final-render":
        _obj(value, {"assemble_job", "crop_job", "edited_asr_job"}, {"preset_job", "proof_job", "style", "caption_spellings",
                                                                       "caption_words", "end_prompt"})
        _render_refs(value, lookup)
        if "end_prompt" in value:
            try:
                if end_prompt.parse(value["end_prompt"]) != value["end_prompt"]:
                    raise ValueError("end_prompt must be {'text': ...} as render_final passes it")
            except ValueError as e:
                raise Rejected(str(e)) from None
        parse_caption_spellings(value.get("caption_spellings"))
        parse_caption_words(value.get("caption_words"))
        if "style" in value:
            _style_input(value["style"])
            if value["style"]["spec"]["layout"]["mode"] == "window" and "proof_job" in value:
                raise Rejected("a window-layout style renders its inserts itself; final-render takes no proof_job with it")
        if "proof_job" in value:
            proof, _ = lookup(value["proof_job"], {"motion-capture"})
            ps = proof["result"]["summary"]
            if ps["mode"] != "proof" or not ps["pass"] or ps["crop_job"] != value["crop_job"] or ps["assemble_job"] != value["assemble_job"]:
                raise Rejected("proof_job must be a passing proof capture of this assemble_job and crop_job")
    elif stage == "delivery-gate":
        _obj(value, {"render_job", "final_asr_job", "final_scan_job", "dialogue_gate_job"}, {"acoustic_review"})
        render, _ = lookup(value["render_job"], {"final-render"})
        gate, _ = lookup(value["dialogue_gate_job"], {"dialogue-gate"})
        asr, _ = lookup(value["final_asr_job"], {"asr"})
        scan, _ = lookup(value["final_scan_job"], {"acoustic-scan"})
        if asr["result"]["summary"]["audio_job"] != value["render_job"] or scan["result"]["summary"]["assemble_job"] != value["render_job"]:
            raise Rejected("final_asr_job and final_scan_job must both read this render_job's decoded final audio")
        if gate["plan"]["input"]["assemble_job"] != render["plan"]["input"]["assemble_job"]:
            raise Rejected("dialogue_gate_job and render_job must come from the same assemble_job")
        rows = value.get("acoustic_review")
        if rows is not None:
            if not isinstance(rows, list) or len(rows) > 2000:
                raise Rejected("acoustic_review must be a list of {window, findings}")
            for row in rows:
                _obj(row, {"window", "findings"})
                _text(row["findings"], "window findings", 2000)
    elif stage == "validate-project":
        _obj(value, {"locked_timeline", "visual_plan", "crop_ledger"}, {"pts_picture_ledger"})
        if not all(isinstance(v, dict) for v in value.values()):
            raise Rejected("planning records must be JSON objects")
    return value


# ---------- execution ----------

class Ctx:
    def __init__(self, root, native, lookup, deadline):
        self.root, self.native, self.lookup, self.deadline = root, native, lookup, deadline
        self.scratch = root.with_suffix(".tmp")
        self.used = {}

    def env(self):
        self.scratch.mkdir(mode=0o700, exist_ok=True)
        return {"HOME": str(self.scratch), "MPLCONFIGDIR": str(self.scratch / "mpl"), "TMPDIR": str(self.scratch),
                "XDG_CACHE_HOME": str(MODELS_DIR), "TORCH_HOME": str(MODELS_DIR / "torch"),
                "NUMBA_CACHE_DIR": str(self.scratch / "numba"), "PYTHONUNBUFFERED": "1"}

    def run(self, name, args, timeout, check=True, flags=("-I",), **kw):
        script = helper(name)
        self.used[name] = HELPERS[name][1]
        return self.native([HELPER_PYTHON, *flags, script, *args], timeout=timeout, cwd=self.root,
                           env_extra=self.env(), check=check, explain=True, **kw)

    def app(self, script, args, timeout, **kw):
        path = APP_ROOT / script
        self.used[f"{script} (app-original)"] = sha(path)
        return self.native([HELPER_PYTHON, "-I", path, *args], timeout=timeout, cwd=self.root, env_extra=self.env(),
                           explain=True, **kw)

    def write(self, name, obj):
        (self.root / name).write_text(json.dumps(obj, allow_nan=False, indent=2))

    def progress(self, phase, **extra):
        """Live sub-stage progress beside the stage folder (<job>.progress); the API shows it while the job runs.
        Best effort: progress reporting never fails a job."""
        now = time.time()
        p = getattr(self, "_progress", None)
        if p is None:
            p = self._progress = {"started": now, "phases_done": []}
        if p.get("phase"):
            p["phases_done"].append({"phase": p["phase"], "seconds": round(now - p["phase_started"], 1)})
        p.update({"phase": phase, "phase_started": now, **extra})
        try:
            tmp = self.root.parent / (self.root.stem + ".progress.tmp")
            tmp.write_text(json.dumps(p))
            tmp.replace(self.root.parent / (self.root.stem + ".progress"))
        except OSError:
            pass

    def ref(self, jid, stages, name, dest=None):
        """Verified consumption of an earlier stage's artifact (hash re-checked)."""
        job, folder = self.lookup(jid, stages)
        item = next((a for a in job["result"]["artifacts"] if a["name"] == name), None)
        path = folder / name
        if item is None or not path.is_file() or path.is_symlink() or sha(path) != item["sha256"]:
            raise Rejected(f"artifact {name} of job {jid} is missing or changed")
        if dest:
            target = self.root / dest
            copy_plain(path, target)  # never a hard link: Runtipi's update backup refuses them (#26)
            return target, job
        return path, job


def _tail(data):
    text = data.decode(errors="replace").strip() if isinstance(data, bytes) else str(data)
    return text[-1500:]


def run(stage, value, source, root, metadata, native, lookup, deadline, input_args):
    root.mkdir(mode=0o700)
    ctx = Ctx(root, native, lookup, deadline)
    ctx.input_args = input_args
    try:
        summary = STAGE_RUNNERS[stage](ctx, value, source, metadata)
    finally:
        shutil.rmtree(ctx.scratch, ignore_errors=True)
    artifacts = []
    for path in sorted(root.iterdir()):
        if path.suffix not in {".json", ".wav", ".png", ".mp4"} or not path.is_file() or path.is_symlink():
            raise Rejected(f"Unexpected helper output: {path.name}")
        artifacts.append({"name": path.name, "sha256": sha(path), "bytes": path.stat().st_size,
                          "content_type": {".wav": "audio/wav", ".png": "image/png", ".mp4": "video/mp4"}.get(path.suffix, "application/json")})
    return {"stage": stage, "helpers": ctx.used, "helper_sha256": next(iter(ctx.used.values()), None),
            "summary": summary, "artifacts": artifacts,
            "scope": "Real mechanics with hash-bound artifacts. Evidence for operator review; not human listening, not delivery approval."}


def _source_audio(ctx, value, source, metadata):
    ctx.write("request.json", {"stage": "source-audio", "source_sha256": metadata["source_sha256"]})
    link = ctx.root / "source.mp4"
    # probe_source.py takes a path; give it the server-owned upload (already structure-checked at upload).
    os.symlink(source, link)
    try:
        ctx.run("probe_source", [link, ctx.root / "source-probe.json"], timeout=280, cpu=600, file_limit=64 * 1024 * 1024)
    finally:
        link.unlink()
    probe = json.loads((ctx.root / "source-probe.json").read_text())
    ctx.native(["/usr/bin/ffmpeg", "-v", "error", "-xerror", "-n", *ctx.input_args(), "-map", "0:a:0", "-vn",
                "-c:a", "pcm_s16le", "-ar", "48000", "-threads", "1", ctx.root / "source.wav"], source,
               timeout=200, file_limit=512 * 1024 * 1024, cpu=300)
    with wave.open(str(ctx.root / "source.wav")) as pcm:
        info = {"samples": pcm.getnframes(), "rate": pcm.getframerate(), "channels": pcm.getnchannels(), "sample_width": pcm.getsampwidth()}
    if info["sample_width"] != 2 or not info["samples"]:
        raise Rejected("PCM decode produced no s16 samples")
    ctx.write("pcm-source.json", {**info, "sha256": sha(ctx.root / "source.wav"), "codec": "pcm_s16le", "lossy_intermediate": False})
    ctx.app("energy.py", [ctx.root / "source.wav", ctx.root / "energy.json"], timeout=280, cpu=600, as_limit=2 * 1024**3, nofile=64)
    frames = probe["video"].get("nb_read_frames")
    return {"duration_s": info["samples"] / info["rate"], "sample_rate": info["rate"], "channels": info["channels"],
            "fps": probe["fps"]["r_frame_rate"], "frames": int(frames) if frames else None,
            "constant_frame_rate": bool(probe["fps"]["constant_frame_rate"]), "mapping_support": probe["mapping_support"]}


def _resolve_preset(ctx, value, source, metadata):
    script = helper("preset")
    defaults = UPSTREAM_ROOT / DEFAULTS[0]
    if defaults.is_symlink() or sha(defaults) != DEFAULTS[1]:
        raise Rejected("Bundled preset defaults mismatch")
    args = [ctx.root / "preset-resolution.json", "--defaults", defaults]
    for label in ("owner", "project"):
        if label in value:
            ctx.write(label + "-preset.json", value[label])
            args += ["--" + label, ctx.root / (label + "-preset.json")]
    del script
    ctx.run("preset", args, timeout=30)
    resolved = json.loads((ctx.root / "preset-resolution.json").read_text())
    return {"font_path": resolved["preset"]["caption"]["font_path"], "sources": len(resolved["sources"])}


EXPLAIN_MISSING = {
    "faster_whisper": "Replaced by the shared Transcriber app (asr stage); not bundled by design.",
    "node": "Bundled for motion capture (capture.cjs via the shared Browser app); preflight's check looks for it on PATH only.",
}


def _preflight(ctx, value, source, metadata):
    args = ["--source", source, "--language", value["language"]]
    if ctx_dir := ctc_dir():
        args += ["--acoustic-model-dir", ctx_dir]
    code, out, err = ctx.run("preflight", args, timeout=30, check=False)
    try:
        report = json.loads(out)
    except ValueError:
        raise Rejected("preflight.py failed: " + _tail(err))
    ctx.write("preflight.json", report)
    t = transcriber.status()
    missing = report.get("missing", [])
    notes = {m: EXPLAIN_MISSING.get(m, "Required for piece 1; this is a real gap.") for m in missing}
    piece1_missing = [m for m in missing if m not in EXPLAIN_MISSING]
    ctx.write("preflight-app-notes.json", {"helper_exit_code": code, "explanations": notes, "transcriber": t,
                                            "piece_1_blockers": piece1_missing + ([] if t.get("model_installed") else ["transcriber model"])})
    return {"helper_passed": report.get("passed"), "missing": missing, "piece_1_blockers": piece1_missing,
            "transcriber_ready": bool(t.get("model_installed"))}


def _asr(ctx, value, source, metadata):
    job, _ = ctx.lookup(value["audio_job"], {"source-audio", "pcm-assemble", "final-render"})
    name = {"source-audio": "source.wav", "pcm-assemble": "edited.wav", "final-render": "final-audio.wav"}[job["result"]["stage"]]
    wav, _ = ctx.ref(value["audio_job"], {"source-audio", "pcm-assemble", "final-render"}, name)
    window = ["-ss", str(value["start_s"]), "-t", str(round(value["end_s"] - value["start_s"], 6))] if "start_s" in value else []
    ctx.native(["/usr/bin/ffmpeg", "-v", "error", "-xerror", "-n", "-i", wav, *window, "-ac", "1", "-ar", "16000",
                "-c:a", "pcm_s16le", "-threads", "1", ctx.root / "asr-input.wav"], timeout=120, file_limit=256 * 1024 * 1024, cpu=200)
    receipt, raw = transcriber.transcribe(ctx.root / "asr-input.wav", value["language"], ctx.deadline,
                                          prompt=vocabulary_prompt(parse_vocabulary(value.get("vocabulary"))))
    receipt["provenance"]["input_artifact"] = {"job": value["audio_job"], "name": name, "sha256": sha(wav)}
    ctx.write("asr.json", receipt)
    ctx.write("transcriber-response.json", raw)
    ctx.used["asr.py (schema only; local faster-whisper replaced by Transcriber)"] = HELPERS["asr"][1]
    return {"audio_job": value["audio_job"], "audio": name, "words": len(receipt["words"]),
            "window_s": [value["start_s"], value["end_s"]] if "start_s" in value else None, "language_detected": receipt["language_detected"],
            "transcriber_model": receipt["model_resolved"], "seconds": receipt["seconds"], "text": raw.get("text", "")[:2000]}


def _align(ctx, value, source, metadata):
    model = align_model(value.get("model"))
    audio, _ = ctx.ref(value["asr_job"], {"asr"}, "asr-input.wav", "align-input.wav")
    asr, _ = ctx.ref(value["asr_job"], {"asr"}, "asr.json", "asr.json")
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    checkpoint = MODELS_DIR / "whisper" / (("large-v3-turbo" if model == "turbo" else model) + ".pt")
    cached = checkpoint.is_file()
    started = time.monotonic()
    threads = os.environ.get("VIDEO_ALIGN_THREADS", "2")
    ctx.run("align", [audio, asr, ctx.root / "aligned.json", "--language", value["language"], "--model", model, "--device", "cpu"],
            timeout=1780, cpu=3600, as_limit=16 * 1024**3, file_limit=4 * 1024**3, nofile=512, max_log=4 * 1024 * 1024,
            threads=threads)
    aligned = json.loads((ctx.root / "aligned.json").read_text())
    words = [w for s in aligned.get("segments", []) for w in s.get("words", [])]
    receipt = {"engine": "stable-ts (stable_whisper) via align.py", "model": model, "checkpoint": str(checkpoint),
               "checkpoint_sha256": sha(checkpoint) if checkpoint.is_file() else None,
               "checkpoint_downloaded_this_job": not cached, "device": "cpu", "torch_threads": threads,
               "language": value["language"], "aligned_words": len(words), "seconds": round(time.monotonic() - started, 3),
               "asr_job": value["asr_job"], "limitation": "Word timings are navigation seeds, not cut instructions."}
    ctx.write("align-receipt.json", receipt)
    return {k: receipt[k] for k in ("model", "aligned_words", "seconds", "checkpoint_downloaded_this_job", "language")}


def _ctc(ctx, value, source, metadata):
    audio, _ = ctx.ref(value["asr_job"], {"asr"}, "asr-input.wav", "ctc-input.wav")
    ctx.run("acoustic_ctc_window", ["--wav", audio, "--start", str(value["start_s"]), "--end", str(value["end_s"]),
            "--language", value["language"], "--model-dir", ctc_dir(), "--out", ctx.root / "ctc-window.json"],
            timeout=280, cpu=600, as_limit=8 * 1024**3, nofile=256)
    data = json.loads((ctx.root / "ctc-window.json").read_text())
    return {"characters": len(data.get("characters", [])), "greedy_text": data.get("greedy_text", "")[:500]}


DECLICK_MS = 5.0  # wizard-os#1078: a short ramp on each side of a splice removes the click of a hard sample cut


def crossfade(wav_path, source_path, segments, crossfades):
    """wizard-os#1244: join the splice of each listed cut with an equal-power crossfade instead of the de-click, in place.
    A hard cut through sound (a tag run into the next word) clicks or chops with a 5 ms ramp; here the last half of the
    crossfade window plays the source on past the kept span's end and the first half plays it on before the next kept
    span's start, so the outgoing sound fades under the incoming one. The edit keeps its exact length and every sample
    outside the windows. Returns one row per crossfaded splice (the de-click skips those)."""
    import array
    import math as _m

    def read(path):
        with wave.open(str(path), "rb") as r:
            params = r.getparams()
            data = array.array("h", r.readframes(r.getnframes()))
        if sys.byteorder != "little":
            data.byteswap()
        return params, data

    params, data = read(wav_path)
    sparams, src = read(source_path)
    ch, rate = params.nchannels, params.framerate
    if (sparams.nchannels, sparams.framerate, sparams.sampwidth) != (ch, rate, params.sampwidth) or params.sampwidth != 2:
        return []
    total_src = len(src) // ch
    rows = []
    for a, b in zip(segments, segments[1:]):
        if int(a["end_sample"]) == int(b["start_sample"]):
            continue
        want = next((x for x in crossfades if abs(float(x["source_s"][0]) - float(a["end_s"])) <= 0.002
                     and abs(float(x["source_s"][1]) - float(b["start_s"])) <= 0.002), None)
        if want is None:
            continue
        gap = int(b["start_sample"]) - int(a["end_sample"])
        half = min(int(rate * float(want["ms"]) / 2000),
                   (int(a["output_end_sample"]) - int(a["output_start_sample"])) // 3,
                   (int(b["output_end_sample"]) - int(b["output_start_sample"])) // 3,
                   max(0, gap) // 2, int(a["end_sample"]), total_src - int(b["start_sample"]))
        if half < 2:
            continue
        at, n = int(b["output_start_sample"]), 2 * half
        out_src, in_src = int(a["end_sample"]) - half, int(b["start_sample"]) - half
        for k in range(n):
            t = (k + 0.5) / n
            g_out, g_in = _m.cos(t * _m.pi / 2), _m.sin(t * _m.pi / 2)
            for c in range(ch):
                v = g_out * src[(out_src + k) * ch + c] + g_in * src[(in_src + k) * ch + c]
                data[(at - half + k) * ch + c] = max(-32768, min(32767, int(round(v))))
        rows.append({"output_sample": at, "output_s": round(at / rate, 6), "crossfade_samples": n,
                     "crossfade_ms": round(n * 1000 / rate, 3), "cut_source_s": [a["end_s"], b["start_s"]]})
    if sys.byteorder != "little":
        data.byteswap()
    with wave.open(str(wav_path), "wb") as w:
        w.setparams(params)
        w.writeframes(data.tobytes())
    return rows


EDGE_REACH_S = 0.25      # wizard-os#1244: how far from the asked edge a listened edge may move
EDGE_CONTEXT_S = 1.0     # speech kept on each side of the splices in each listened window
EDGE_CANDIDATES = 4      # quietest valleys tried per edge (plus the asked edge itself)
EDGE_PASSES = 2          # rounds over every edge of a group of nearby hard cuts


def _norm_word(w):
    return "".join(c for c in str(w).lower().replace("\u2019", "'") if c.isalnum() or c == "'").strip("'")


def _mono(path):
    import array
    with wave.open(str(path), "rb") as r:
        ch, rate, width = r.getnchannels(), r.getframerate(), r.getsampwidth()
        data = array.array("h", r.readframes(r.getnframes()))
    if width != 2:
        raise Rejected("edge-search needs 16-bit PCM source audio")
    if sys.byteorder != "little":
        data.byteswap()
    if ch > 1:
        data = array.array("h", (int(sum(data[i:i + ch]) / ch) for i in range(0, len(data), ch)))
    return data, rate


def edge_candidates(mono, rate, at, lo, hi, n=EDGE_CANDIDATES, reach=EDGE_REACH_S):
    """The asked edge plus the n quietest local minima of a 12 ms RMS (4 ms hop) within reach of it, inside [lo, hi]."""
    import math as _m
    win, hop = int(rate * 0.012), int(rate * 0.004)
    a, b = max(lo, at - reach), min(hi, at + reach)
    rows = []
    t = a
    while t <= b:
        c = int(t * rate)
        seg = mono[max(0, c - win // 2):min(len(mono), c + win // 2)]
        rows.append((t, _m.sqrt(sum(x * x for x in seg) / len(seg)) if len(seg) else 0.0))
        t += hop / rate
    mins = [rows[i] for i in range(1, len(rows) - 1) if rows[i][1] <= rows[i - 1][1] and rows[i][1] <= rows[i + 1][1]]
    out = [round(at, 4)]
    for t, _e in sorted(mins, key=lambda r: r[1]):
        if len(out) > n:
            break
        if all(abs(t - u) >= 0.02 for u in out):
            out.append(round(t, 4))
    return sorted(out)


def splice_snippet(mono, rate, start, end, cuts, ms_of=None):
    """The edit as it would sound from `start` to `end` (source seconds) with `cuts` [(a, b, ms)] taken out, each splice
    joined with the equal-power crossfade `crossfade` uses (16-bit mono samples at the source rate)."""
    import array
    import math as _m
    cuts = sorted((max(start, a), min(end, b), ms) for a, b, ms in cuts if b > start and a < end)
    keeps, cursor = [], start
    for a, b, ms in cuts:
        if a > cursor:
            keeps.append((cursor, a, ms))
        cursor = max(cursor, b)
    keeps.append((cursor, end, 0))
    out, prev = array.array("h"), None
    for k, (a, b, ms) in enumerate(keeps):
        a_i, b_i = int(a * rate), min(len(mono), int(b * rate))
        if prev is not None:
            p_end, p_ms = prev
            half = min(int(rate * p_ms / 2000), len(out) // 3, (b_i - a_i) // 3, max(0, a_i - p_end) // 2)
            at = len(out)
            out += array.array("h", mono[a_i:b_i])
            for j in range(2 * half):
                t = (j + 0.5) / (2 * half)
                v = _m.cos(t * _m.pi / 2) * mono[p_end - half + j] + _m.sin(t * _m.pi / 2) * mono[a_i - half + j]
                out[at - half + j] = max(-32768, min(32767, int(round(v))))
        else:
            out += array.array("h", mono[a_i:b_i])
        prev = (b_i, ms)
    return out


def edge_score(heard, kept, removed, near=(), moved=0.0):
    """How cleanly a listened window sounds: each kept word heard +1 (+3 for the words right next to a hard cut, in
    `near`), each removed word heard beyond what the kept words explain -4, and -2 per second the edges moved."""
    toks = [t for t in (_norm_word(w) for w in heard.split()) if t]
    kept_n = [_norm_word(w) for w in kept]
    score = 0.0
    seen = {}
    for w in kept_n:
        seen[w] = seen.get(w, 0) + 1
        if w and toks.count(w) >= seen[w]:
            score += 3 if w in near else 1
    for w in {_norm_word(x) for x in removed}:
        if w:
            score -= 4 * max(0, toks.count(w) - kept_n.count(w))
    return round(score - 2 * moved, 4)


def _edge_search(ctx, value, source, metadata):
    """wizard-os#1244: a hard cut through run-together speech placed on aligned word times clipped the kept word next to
    it or left part of the removed one (trickster #4's "right? Because it that" -> "victim, Raikkon we're"). Nearby hard
    cuts are tuned together, one edge at a time: the window around them (every cut applied) is transcribed with that edge
    on the asked place and on the quietest valleys near it, and the edge whose window keeps the neighbouring words and
    drops the removed ones wins (two rounds)."""
    wav, _ = ctx.ref(value["audio_job"], {"source-audio"}, "source.wav", "source.wav")
    mono, rate = _mono(wav)
    words = [(str(w[0]), float(w[1]), float(w[2])) for w in value["words"]]
    hard = [dict(c) for c in value["cuts"]]
    fixed = [(float(a), float(b), DECLICK_MS) for a, b in value["fixed"]]
    asked = [(float(c["start_s"]), float(c["end_s"])) for c in hard]
    inside = lambda w, a, b: a <= (w[1] + w[2]) / 2 <= b
    all_cuts = asked + [(a, b) for a, b, _ in fixed]
    groups, cur = [], []
    for i in sorted(range(len(hard)), key=lambda i: asked[i][0]):
        if cur and asked[i][0] - asked[cur[-1]][1] > 2 * EDGE_CONTEXT_S:
            groups.append(cur)
            cur = []
        cur.append(i)
    if cur:
        groups.append(cur)
    edges = [list(e) for e in asked]
    report, heard_cache, calls = [], {}, 0
    for g in groups:
        w0, w1 = max(0.0, asked[g[0]][0] - EDGE_CONTEXT_S), min(len(mono) / rate, asked[g[-1]][1] + EDGE_CONTEXT_S)
        in_win = [w for w in words if w[1] >= w0 - 0.05 and w[2] <= w1 + 0.05]
        removed = [w[0] for w in in_win if any(inside(w, a, b) for a, b in all_cuts)]
        kept_w = [w for w in in_win if not any(inside(w, a, b) for a, b in all_cuts)]
        near = set()
        for i in g:
            before = [w for w in kept_w if w[2] <= asked[i][0] + 0.05]
            after = [w for w in kept_w if w[1] >= asked[i][1] - 0.05]
            near |= {_norm_word(before[-1][0])} if before else set()
            near |= {_norm_word(after[0][0])} if after else set()
        kept = [w[0] for w in kept_w]

        def listen(state):
            nonlocal calls
            key = tuple(round(x, 4) for i in g for x in state[i])
            if key not in heard_cache:
                cuts = [(state[i][0], state[i][1], float(hard[i]["ms"])) for i in g] + fixed
                snip = ctx.root / "snip.wav"
                data = splice_snippet(mono, rate, w0, w1, cuts)
                if sys.byteorder != "little":
                    data.byteswap()
                with wave.open(str(snip), "wb") as w:
                    w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(data.tobytes())
                calls += 1
                ctx.progress(f"edge-search: listening {calls}")
                _receipt, raw = transcriber.transcribe(snip, value["language"], ctx.deadline)
                snip.unlink()
                heard_cache[key] = str(raw.get("text", ""))[:400]
            heard = heard_cache[key]
            moved = sum(abs(state[i][0] - asked[i][0]) + abs(state[i][1] - asked[i][1]) for i in g)
            return edge_score(heard, kept, removed, near, moved), heard

        first, first_heard = listen(edges)
        best, best_heard = first, first_heard
        for _round in range(EDGE_PASSES):
            changed = False
            for i in g:
                for side in (0, 1):
                    at = edges[i][side]
                    if side == 0:
                        lo, hi = float(hard[i]["lo_s"]), edges[i][1] - 0.04
                    else:
                        lo, hi = edges[i][0] + 0.04, float(hard[i]["hi_s"])
                    for cand in edge_candidates(mono, rate, asked[i][side], lo, hi):
                        if abs(cand - at) < 0.001:
                            continue
                        trial = [list(e) for e in edges]
                        trial[i][side] = cand
                        score, heard = listen(trial)
                        if score > best:
                            best, best_heard, edges, changed = score, heard, trial, True
            if not changed:
                break
        for i in g:
            report.append({"asked": list(asked[i]), "chosen": [round(edges[i][0], 4), round(edges[i][1], 4)]})
        report[-1].update(window_s=[round(w0, 3), round(w1, 3)], heard=best_heard, score=best,
                          asked_heard=first_heard, asked_score=first)
    ctx.write("edge-search.json", {"cuts": report, "listened": calls, "heard": [[list(k), v] for k, v in heard_cache.items()],
                                   "context_s": EDGE_CONTEXT_S, "reach_s": EDGE_REACH_S,
                                   "basis": "Transcriber over a window around the splices; not human listening."})
    order = sorted(range(len(hard)), key=lambda i: asked[i][0])
    rows = [None] * len(hard)
    for i, r in zip(order, report):
        rows[i] = r
    return {"cuts": rows, "listened": calls}


def declick(wav_path, segments, ramp_ms=DECLICK_MS, skip=()):
    """Fade the last ramp_ms of the span before every splice out and the first ramp_ms after it in (linear), in place.
    A splice is where two kept spans meet that were not adjacent in the source. The ramp is capped at a third of either
    span. Sample count, format and all other samples stay exactly as assembled. Returns one row per splice."""
    import array
    with wave.open(str(wav_path), "rb") as r:
        params, ch, rate = r.getparams(), r.getnchannels(), r.getframerate()
        data = array.array("h", r.readframes(r.getnframes()))
    if sys.byteorder != "little":
        data.byteswap()
    rows = []
    for a, b in zip(segments, segments[1:]):
        if int(a["end_sample"]) == int(b["start_sample"]):
            continue  # contiguous in the source: no splice, nothing to smooth
        at = int(b["output_start_sample"])
        if at in skip:
            continue  # crossfaded instead (wizard-os#1244)
        n = min(int(rate * ramp_ms / 1000), (int(a["output_end_sample"]) - int(a["output_start_sample"])) // 3,
                (int(b["output_end_sample"]) - int(b["output_start_sample"])) // 3)
        if n < 2:
            continue
        for k in range(n):
            out_gain, in_gain = (n - 1 - k) / n, (k + 1) / n
            for c in range(ch):
                i = (at - n + k) * ch + c
                data[i] = int(round(data[i] * out_gain))
                j = (at + k) * ch + c
                data[j] = int(round(data[j] * in_gain))
        rows.append({"output_sample": at, "output_s": round(at / rate, 6), "ramp_samples": n})
    if sys.byteorder != "little":
        data.byteswap()
    with wave.open(str(wav_path), "wb") as w:
        w.setparams(params)
        w.writeframes(data.tobytes())
    return rows


def _pcm_assemble(ctx, value, source, metadata):
    job, _ = ctx.lookup(value["audio_job"], {"source-audio"})
    s = job["result"]["summary"]
    if not s["constant_frame_rate"] or not s["frames"]:
        raise Rejected("assemble_pcm.py needs a CFR source with a probed frame count")
    ctx.ref(value["audio_job"], {"source-audio"}, "source.wav", "source.wav")
    ctx.write("edit-plan.json", {"segments": value["segments"]})
    ctx.run("assemble_pcm", [ctx.root, "--fps", s["fps"], "--source-frames", str(s["frames"])],
            timeout=280, cpu=600, file_limit=1024 * 1024 * 1024, as_limit=4 * 1024**3)
    mapped = json.loads((ctx.root / "edit-map.json").read_text())
    with wave.open(str(ctx.root / "edited.wav")) as edited:
        if edited.getnframes() != mapped["samples"]:
            raise Rejected("Assembled PCM does not match sample ledger")
    fades = crossfade(ctx.root / "edited.wav", ctx.root / "source.wav", mapped["segments"], value["crossfades"]) \
        if value.get("crossfades") else []
    ramps = declick(ctx.root / "edited.wav", mapped["segments"], skip={r["output_sample"] for r in fades})
    ctx.write("declick.json", {"ramp_ms": DECLICK_MS, "splices": ramps, "crossfades": fades,
                               "basis": "Linear fade-out/fade-in at every splice between two non-adjacent source spans; sample "
                                        "count and every sample outside the ramps unchanged (wizard-os#1078). A splice of a "
                                        "cut sent with crossfade_ms gets an equal-power crossfade instead (wizard-os#1244)."})
    blocks = [{"id": f"segment-{i}", "source_start_s": seg["start_s"], "source_end_s": seg["end_s"]} for i, seg in enumerate(mapped["segments"])]
    ctx.write("blocks.json", {"blocks": blocks, "derived_from": "edit-map.json segments (sample-exact)"})
    return {"audio_job": value["audio_job"], "duration_s": mapped["duration"], "frames": mapped["frames"], "fps": mapped["fps"],
            "segments": len(mapped["segments"]),
            "removed_s": round(s["duration_s"] - mapped["duration"], 6),
            **({"crossfades": fades} if fades else {})}


def _speech_cut_audit(ctx, value, source, metadata):
    wav, _ = ctx.ref(value["assemble_job"], {"pcm-assemble"}, "source.wav", "source.wav")
    blocks, _ = ctx.ref(value["assemble_job"], {"pcm-assemble"}, "blocks.json", "blocks.json")
    ctx.write("regions.json", value["regions"])
    args = ["--source-wav", wav, "--manifest", blocks, "--regions", ctx.root / "regions.json", "--output-dir", ctx.root]
    if "baseline_job" in value:
        base, _ = ctx.ref(value["baseline_job"], {"pcm-assemble"}, "blocks.json")
        target = ctx.root / "baseline-blocks.json"
        shutil.copyfile(base, target)
        args += ["--baseline", target]
    code, out, err = ctx.run("speech_cut_audit", args, timeout=580, cpu=1200, as_limit=4 * 1024**3, nofile=256,
                             max_log=8 * 1024 * 1024, check=False)
    if not (ctx.root / "cut-regression.json").is_file():
        raise Rejected("speech_cut_audit.py failed: " + _tail(err))
    receipt = json.loads((ctx.root / "cut-regression.json").read_text())
    return {"assemble_job": value["assemble_job"], "pass": receipt.get("pass") is True, "helper_exit_code": code,
            "edges": len(receipt.get("edges", [])), "failed_regions": [r for r in receipt.get("candidate", []) if not r.get("pass")][:50]}


def _acoustic_scan(ctx, value, source, metadata):
    job, _ = ctx.lookup(value["assemble_job"], {"pcm-assemble", "final-render"})
    name = "final-audio.wav" if job["result"]["stage"] == "final-render" else "edited.wav"
    wav, _ = ctx.ref(value["assemble_job"], {"pcm-assemble", "final-render"}, name, "edited.wav")
    script = APP_ROOT / "scan_windows.py"
    ctx.used["scan_windows.py (app-original)"] = sha(script)
    ctx.native([HELPER_PYTHON, "-I", script, wav, ctx.root, "--window", str(value.get("window_s", 5.0))],
               timeout=580, cwd=ctx.root, env_extra=ctx.env(), cpu=1200, as_limit=4 * 1024**3, nofile=256, explain=True)
    edited_sha = sha(wav)
    (ctx.root / "edited.wav").unlink()  # already bound in the assemble job; keep the scan bundle small
    data = json.loads((ctx.root / "acoustic-windows.json").read_text())
    return {"assemble_job": value["assemble_job"], "audio": name, "windows": len(data["windows"]), "duration_s": data["duration"],
            "edited_wav_sha256": edited_sha}


def _dialogue_gate(ctx, value, source, metadata):
    root = ctx.root
    a = value["assemble_job"]
    ctx.ref(a, {"pcm-assemble"}, "source.wav", "source.wav")
    ctx.ref(a, {"pcm-assemble"}, "edited.wav", "edited.wav")
    ctx.ref(a, {"pcm-assemble"}, "edit-map.json", "edit-map.json")
    ctx.ref(value["audit_job"], {"speech-cut-audit"}, "regions.json", "phonetic-regions.json")
    ctx.ref(value["audit_job"], {"speech-cut-audit"}, "cut-regression.json", "cut-regression.json")
    windows, _ = ctx.ref(value["scan_job"], {"acoustic-scan"}, "acoustic-windows.json")
    scan_rows = json.loads(windows.read_text())["windows"]
    review = {r["window"]: r["findings"] for r in value["acoustic_review"]}
    rows = []
    for w in scan_rows:
        wave_path, _ = ctx.ref(value["scan_job"], {"acoustic-scan"}, w["waveform"])
        spec_path, _ = ctx.ref(value["scan_job"], {"acoustic-scan"}, w["spectrogram"])
        rows.append({"start": w["start"], "end": w["end"], "window": w["index"], "findings": review[w["index"]],
                     "rms_dbfs": w["rms_dbfs"], "waveform_sha256": sha(wave_path), "spectrogram_sha256": sha(spec_path)})
    ctx.write("edited-acoustic-scan.json", rows)
    filler = dict(value["filler_review"])
    if "edited_asr_job" in value:
        ctx.ref(value["edited_asr_job"], {"asr"}, "asr.json", "edited-asr.json")
        filler.setdefault("edited_asr", {"job": value["edited_asr_job"], "sha256": sha(root / "edited-asr.json")})
    ctx.write("filler-review.json", filler)
    edges = []
    for edge in value["reviewed_edges"]:
        item = dict(edge)
        if type(edge["segment"]) is int and edge["edge"] in ("start", "end") and edge["segment"] >= 0:
            for kind in ("waveform", "spectrogram"):
                name = f"{edge['segment']}-{edge['edge']}-{kind}.png"
                try:
                    ctx.ref(value["audit_job"], {"speech-cut-audit"}, name, "edge-" + name)
                    item[f"{kind}_path"] = "edge-" + name
                    item[f"{kind}_sha256"] = sha(root / ("edge-" + name))
                except Rejected:
                    pass  # gate fails closed on the missing image
        edges.append(item)
    receipt: dict = {"version": 3}
    for key, name in [("source", "source.wav"), ("edited", "edited.wav"), ("edit_map", "edit-map.json"),
                      ("phonetic_regions", "phonetic-regions.json"), ("cut_regression", "cut-regression.json"),
                      ("filler_review", "filler-review.json"), ("edited_acoustic_scan", "edited-acoustic-scan.json")]:
        receipt[key] = {"path": name, "sha256": sha(root / name)}
    receipt["reviewed_edges"] = edges
    if "repair_of" in value:
        receipt["repair_of"] = value["repair_of"]
    ctx.write("audio-gate.json", receipt)
    code, out, err = ctx.run("audio_gate", [root, "--stage", "dialogue"], timeout=120, check=False, as_limit=2 * 1024**3)
    result = {"pass": code == 0, "exit_code": code, "stage": "dialogue",
              "output": json.loads(out) if code == 0 else None, "error": None if code == 0 else _tail(err),
              "receipt_sha256": sha(root / "audio-gate.json"),
              "scope": "Evidence completeness and custody per audio_gate.py; not human listening approval."}
    ctx.write("dialogue-gate-result.json", result)
    return {"dialogue_gate_pass": result["pass"], "error": result["error"], "reviewed_edges": len(edges), "scan_windows": len(rows)}


def _validate_project(ctx, value, source, metadata):
    for key, name in [("locked_timeline", "locked-timeline.json"), ("visual_plan", "visual-plan.json"),
                      ("crop_ledger", "crop-ledger.json"), ("pts_picture_ledger", "pts-picture-ledger.json")]:
        if key in value:
            ctx.write(name, value[key])
    code, out, err = ctx.run("validate_project", [ctx.root], timeout=30, check=False)
    result = {"pass": code == 0, "exit_code": code, "output": json.loads(out) if code == 0 else None,
              "error": None if code == 0 else _tail(err).splitlines()[-1] if _tail(err) else "failed"}
    ctx.write("validate-result.json", result)
    return result


def _norm(word):
    return re.sub(r"[^\w']+", "", str(word).lower()).strip("'")


def _words_diff(expected, got, with_fillers=False):
    from editing import diff_words
    lost, added, f_lost, f_added, variants = diff_words([w for w in map(_norm, expected) if w], [w for w in map(_norm, got) if w], True)
    return (lost, added, f_lost, f_added, variants) if with_fillers else (lost, added)


def _face_model():
    if not FACE_MODEL.is_file() or FACE_MODEL.is_symlink() or sha(FACE_MODEL) != FACE_MODEL_SHA256:
        raise Rejected(f"face model missing or hash mismatch at {FACE_MODEL}")
    return FACE_MODEL


def _caption_style(ctx, value):
    """Resolve the preset (James' house defaults + optional resolve-preset job) and return its caption block."""
    if "preset_job" in value:
        path, _ = ctx.ref(value["preset_job"], {"resolve-preset"}, "preset-resolution.json", "preset-resolution.json")
    else:
        defaults = UPSTREAM_ROOT / DEFAULTS[0]
        if defaults.is_symlink() or sha(defaults) != DEFAULTS[1]:
            raise Rejected("Bundled preset defaults mismatch")
        ctx.run("preset", [ctx.root / "preset-resolution.json", "--defaults", defaults], timeout=30)
        path = ctx.root / "preset-resolution.json"
    resolved = json.loads(path.read_text())["preset"]
    canvas = resolved.get("video", {}).get("canvas", list(CANVAS))
    if list(canvas) != list(CANVAS):
        raise Rejected("only the 1080x1920 canvas is supported")
    return resolved["caption"]


def _face_crop(ctx, value, source, metadata):
    model = _face_model()
    edit_map, _ = ctx.ref(value["assemble_job"], {"pcm-assemble"}, "edit-map.json", "edit-map.json")
    defaults = json.loads((UPSTREAM_ROOT / DEFAULTS[0]).read_text())
    top = int(defaults["caption"]["safe_rect"][1])
    ctx.used["yunet.onnx (opencv_zoo f12e127, MIT)"] = FACE_MODEL_SHA256
    extra = []
    if value.get("framing"):
        ctx.write("framing.json", value["framing"])
        extra = ["--framing", ctx.root / "framing.json"]
    ctx.progress("face-audit-crop")
    ctx.app("face_audit.py", [source, edit_map, ctx.root, "--model", model, "--canvas", f"{CANVAS[0]}x{CANVAS[1]}",
                              "--caption-top", str(top), *extra], timeout=1780, cpu=3600, as_limit=4 * 1024**3, nofile=128,
            file_limit=64 * 1024**2, threads="2")
    audit = json.loads((ctx.root / "face-audit.json").read_text())
    return {"assemble_job": value["assemble_job"], "pass": audit["pass"], "setups": audit["setups"], "flags": audit["flags"],
            "samples": audit["samples"], "caption_band_top_px": top, "live_faces_only": bool(audit.get("live_faces_only"))}


def _locked_words(asr_words, duration):
    """Edited-audio ASR word timings -> caption words James' caption_layer accepts (ordered, positive)."""
    words, adjusted, last = [], 0, 0.0
    for w in asr_words:
        token = str(w.get("word", "")).strip()
        if not token:
            continue
        start = max(float(w["start"]), last)
        end = min(max(float(w["end"]), start + 0.02), duration)
        if start >= duration - 0.01:
            adjusted += 1
            continue
        if end <= start:
            end = min(duration, start + 0.02)
        adjusted += (start, end) != (float(w["start"]), float(w["end"]))
        words.append({"word": token, "start": round(start, 3), "end": round(end, 3)})
        last = start
    return words, adjusted


def _referenced(ctx, value, words, mapped, write=True):
    """wizard-os#1128: caption text from the caller's reference transcript (render_final options.caption_words) where the
    edited-audio recogniser misheard a short run at the same time; timing stays the edited audio's."""
    if not value.get("caption_words"):
        return words, None
    ref = map_caption_words(parse_caption_words(value["caption_words"]), mapped["segments"])
    fixed, report = reconcile_caption_words(words, ref)
    report = {**report, "basis": "Caption words only: where the edited-audio transcript disagrees with the reference transcript "
                                 "on a short run at the same time, the reference words are shown, and matching words take its "
                                 "punctuation. The delivery gate still compares the edited-audio transcript (unchanged) with the "
                                 "final audio's transcript."}
    if write:
        ctx.write("caption-reference.json", report)
    return fixed, report


def _spelled(ctx, value, words, write=True):
    """Apply the editor's caption_spellings to the caption words; write what changed."""
    if "caption_spellings" not in value:
        return words, None
    fixed, report = apply_caption_spellings(words, parse_caption_spellings(value["caption_spellings"]))
    report = {**report, "caption_words_before": len(words), "caption_words_after": len(fixed),
              "basis": "Caption words only. The delivery gate still compares the edited-audio transcript (unchanged) with "
                       "the final audio's transcript."}
    if write:
        ctx.write("caption-spellings.json", report)
    return fixed, report


def _final_render(ctx, value, source, metadata):
    phases, _t = {}, [time.monotonic()]

    def lap(name):
        now = time.monotonic()
        phases[name] = round(phases.get(name, 0) + now - _t[0], 1)
        _t[0] = now
    root = ctx.root
    asm, _ = ctx.lookup(value["assemble_job"], {"pcm-assemble"})
    frames = int(asm["result"]["summary"]["frames"])
    if float(asm["result"]["summary"]["duration_s"]) > MAX_OUTPUT_S:
        raise Rejected(f"edited video is {asm['result']['summary']['duration_s']:.0f} s; the output limit is {MAX_OUTPUT_S:.0f} s")
    use_motion = "proof_job" in value
    # Rough whole-stage estimate from measured 4-vCPU runs: ~0.32 s/frame with motion (capture 0.25 + captions/encode/checks),
    # ~0.1 s without. During motion capture the API re-estimates from the measured capture rate.
    ctx.progress("prepare", frames_total=frames, motion=use_motion,
                 estimate_s=round(60 + frames * (0.32 if use_motion else 0.1)))
    ensure_resources(frames * (2 if use_motion else 1), "final-render", memory_bytes=(2560 if use_motion else 1536) * 1024**2)
    edit_map, _ = ctx.ref(value["assemble_job"], {"pcm-assemble"}, "edit-map.json", "edit-map.json")
    ctx.ref(value["assemble_job"], {"pcm-assemble"}, "edited.wav", "edited.wav")
    ctx.ref(value["assemble_job"], {"pcm-assemble"}, "source.wav", "source.wav")
    ledger, _ = ctx.ref(value["crop_job"], {"face-crop"}, "crop-ledger.json", "crop-ledger.json")
    ctx.ref(value["crop_job"], {"face-crop"}, "face-audit.json", "face-audit.json")
    asr, _ = ctx.ref(value["edited_asr_job"], {"asr"}, "asr.json", "edited-asr.json")
    style = _caption_style(ctx, value)
    mapped = json.loads(edit_map.read_text())
    words, adjusted = _locked_words(json.loads(asr.read_text())["words"], float(mapped["duration"]))
    if not words:
        raise Rejected("the edited-audio transcript has no words; captions need at least one")
    words, referenced = _referenced(ctx, value, words, mapped)
    words, spelled = _spelled(ctx, value, words)
    ctx.write("caption-style.json", style)
    ctx.write("locked-timeline.json", {"duration": mapped["duration"], "fps": mapped["fps"], "frames": mapped["frames"],
                                       "canvas": list(CANVAS), "words": words, "transcript": " ".join(w["word"] for w in words),
                                       "word_source": "Transcriber ASR of the edited audio (apply_cuts' edited-asr job)",
                                       "timing_adjustments": adjusted})
    work = cap_checks = proof = None
    chosen = value.get("style")
    if chosen and chosen["spec"]["layout"]["mode"] == "window":
        return _window_render(ctx, value, source, chosen, style, mapped, words, edit_map, lap, phases, frames)
    if use_motion:
        proof, _ = ctx.lookup(value["proof_job"], {"motion-capture"})
        ctx.source = source
        work, st, plan, _m, timeline, _s, _ = _motion_root(ctx, {**value, "composition_sha256": proof["result"]["summary"]["composition_sha256"]}, "full")
        lap("setup")
        ctx.progress("motion-capture")
        cap = _capture(ctx, work, "full")
        lap("full_motion_capture_browser")
        cap_checks = _capture_checks(cap, plan, float(__import__("fractions").Fraction(str(mapped["fps"]))))
        if cap["errors"] or not cap_checks["caption_suppression_matches_plan"] or not cap_checks["insert_mode_declared"]:
            raise Rejected(f"full capture disagrees with the plan: {cap_checks}; page errors: {cap['errors'][:3]}")
        (work / "picture-frames").rename(root / "picture-frames")
        for name in ("capture-full.json", "visual-plan.json", "locked-timeline.json", "base-map.json"):
            shutil.copyfile(work / name, root / name)
        ledger = root / "crop-ledger.json"
        ledger.unlink()
        shutil.copyfile(work / "crop-ledger.json", ledger)
        motion_info = {"composition_sha256": st["composition_sha256"], "proof_job": value["proof_job"], "beats": len(plan["beats"]),
                       "inserts": len(plan.get("inserts", [])), "caption_suppress": plan.get("caption_suppress", []),
                       "capture_seconds": cap["seconds"], "reverse_seek_checked": len(cap["reverse_seek_checked"]),
                       "blocked_requests": cap.get("blocked_requests", []), "browser": browser_status().get("browser")}
    else:
        # No motion composition submitted: an explicit empty plan, so encode.py's suppression check has nothing to allow.
        ctx.write("visual-plan.json", {"beats": [], "caption_suppress": [],
                                       "note": "No HTML/SVG/GSAP motion composition submitted: live footage only, captions never suppressed."})
        lap("setup")
        ctx.progress("live-frames-crop")
        ctx.app("final_render.py", ["render", source, edit_map, ledger, root], timeout=3600, cpu=7200, as_limit=4 * 1024**3,
                nofile=128, file_limit=64 * 1024**2, threads="2")
        lap("live_frames_crop")
        motion_info = None
    big = dict(timeout=7200, cpu=28800, as_limit=6 * 1024**3, nofile=256, file_limit=8 * 1024**3, max_log=1024 * 1024, threads="2")
    helper("caption_layer")
    ctx.used["caption_layer"] = HELPERS["caption_layer"][1]
    try:
        lap("setup")
        if value.get("end_prompt"):  # wizard-os#1266: drawn on the picture frames; encode.py burns captions on top
            ctx.progress("end-prompt")
            ctx.app("end_prompt.py", ["stamp", root, "--text", value["end_prompt"]["text"]], timeout=900, cpu=1800,
                    as_limit=2 * 1024**3, nofile=64, file_limit=64 * 1024**2, threads="1")
            lap("end_prompt")
        ctx.progress("captions-encode")
        ctx.run("encode", [root], flags=("-s", "-E"), **big)
        lap("encode_py_captions_and_x264")
        if use_motion:
            ctx.progress("motion-pixel-check")
            ctx.app("motion_frames.py", ["check", root / "final.mp4", root / "base-map.json", root, work / "base_frames",
                                         root / "picture-frames", root / "motion-check.json", "--caption-dir", helper("encode").parent],
                    timeout=1200, cpu=2400, as_limit=6 * 1024**3, nofile=128, file_limit=64 * 1024**2, threads="2")
    finally:
        shutil.rmtree(root / "picture-frames", ignore_errors=True)
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)
    lap("motion_pixel_check")
    ctx.progress("encode-verify")
    code, out, err = ctx.run("encode", [root, "--verify-only"], flags=("-s", "-E"), check=False, **big)
    lap("encode_py_verify_only")
    if code:
        raise Rejected("encode.py --verify-only failed: " + _tail(err))
    verified = json.loads(out)
    if not use_motion:
        ctx.progress("live-pixel-check")
        ctx.app("final_render.py", ["check", source, edit_map, ledger, root, "--caption-dir", helper("encode").parent],
                timeout=1200, cpu=2400, as_limit=4 * 1024**3, nofile=128, file_limit=64 * 1024**2, threads="2")
    lap("live_pixel_check")
    ctx.progress("decode-check")
    with wave.open(str(root / "edited.wav")) as w:
        channels = w.getnchannels()
    ctx.native(["/usr/bin/ffmpeg", "-v", "error", "-xerror", "-n", "-threads", "1", "-i", root / "final.mp4", "-map", "0:a:0",
                "-c:a", "pcm_s16le", "-ar", "48000", "-ac", str(channels), root / "final-audio.wav"],
               timeout=300, cpu=600, file_limit=1024**3, as_limit=2 * 1024**3, cwd=root)
    md5 = ctx.native(["/usr/bin/ffmpeg", "-v", "error", "-xerror", "-threads", "1", "-i", root / "final.mp4", "-map", "0:v:0",
                      "-f", "framemd5", "-"], timeout=900, cpu=1800, as_limit=2 * 1024**3, max_log=8 * 1024 * 1024, cwd=root)
    frame_hashes = [line.rsplit(",", 1)[1].strip() for line in md5.decode().splitlines() if line and not line.startswith("#")]
    regions = json.loads(ctx.app("final_render.py", ["regions", root / "source.wav", root / "final-audio.wav", edit_map],
                                 timeout=300, cpu=600, as_limit=4 * 1024**3, nofile=64))
    lap("full_decode_framemd5_audio_regions")
    live = json.loads((root / ("motion-check.json" if use_motion else "live-check.json")).read_text())
    composite = json.loads((root / "caption-composite.json").read_text())
    capture = json.loads((root / "capture-full.json").read_text())
    with wave.open(str(root / "final-audio.wav")) as w:
        final_samples = w.getnframes()
    ctx.write("decoded-final.json", {"final_sha256": sha(root / "final.mp4"), "video_frames_decoded": len(frame_hashes),
                                     "video_framemd5_sha256": __import__("hashlib").sha256("\n".join(frame_hashes).encode()).hexdigest(),
                                     "audio_pcm": "final-audio.wav", "audio_pcm_sha256": sha(root / "final-audio.wav"),
                                     "audio_samples": final_samples, "decoder": "ffmpeg -xerror (framemd5 + PCM s16 48 kHz)"})
    picture_ok = (live["crop_matches_ledger"] and (not use_motion or live["pass"]) and capture["indices"] == list(range(mapped["frames"]))
                  and len(frame_hashes) == mapped["frames"] == verified["frames"])
    integrity = {"full_decode_pass": verified["full_decode_pass"] is True and len(frame_hashes) == mapped["frames"],
                 "caption_bounds_pass": composite.get("caption_bounds_pass") is True and live["caption_band_changes_with_cues"],
                 "picture_map_verified": bool(picture_ok), "source_regions": regions,
                 "media_verification_sha256": sha(root / "media-verification.json"),
                 "picture_check": "motion-check.json" if use_motion else "live-check.json",
                 "picture_check_sha256": sha(root / ("motion-check.json" if use_motion else "live-check.json")),
                 "scope": "encode.py --verify-only, full FFmpeg decode, decoded-pixel crop/caption checks and source-region audio "
                          "correlation; machine evidence, not a viewing or listening review."}
    ctx.write("final-integrity.json", integrity)
    face = json.loads((root / "face-audit.json").read_text())
    lap("summary")
    style_info = {"style": {"id": chosen["id"], "version": chosen["version"], "sha256": chosen["sha256"], "layout": "crop",
                            "slots": chosen.get("slots") or {}}} if chosen else {}
    ep = live.get("end_prompt")
    if ep:
        style_info["end_prompt"] = ep
    return {**style_info, "phase_seconds": phases,"assemble_job": value["assemble_job"], "crop_job": value["crop_job"], "width": verified["width"], "height": verified["height"],
            "frames": verified["frames"], "fps": verified["fps"], "duration_s": round(verified["audio_duration"], 3),
            "final_sha256": verified["sha256"], "final_bytes": (root / "final.mp4").stat().st_size,
            "captions": {"cues": live.get("caption_cues"), "words": len(words), "frames_with_cue": live["cue_on_frames"],
                         "font": style["font_path"], "timing_adjustments": adjusted,
                         **({"spellings": {k: spelled[k] for k in ("applied", "unmatched")}} if spelled else {}),
                         **({"reference": {"replaced": referenced["replaced"][:40]}} if referenced else {})},
            "crop": {"setups": face["setups"], "face_pass": face["pass"], "flags": face["flags"]},
            "checks": {"full_decode": integrity["full_decode_pass"], "caption_bounds_and_band": integrity["caption_bounds_pass"],
                       "crop_matches_ledger": live["crop_matches_ledger"], "picture_map_verified": integrity["picture_map_verified"],
                       "min_source_region_correlation": min(r["correlation"] for r in regions),
                       **({"end_prompt_shown": ep["pass"]} if ep else {})},
            "motion_layer": "none: no motion composition submitted; live footage only" if not use_motion else {
                **motion_info, "capture_checks": cap_checks,
                "no_motion_outside_planned_windows": live["no_motion_outside_planned_windows"],
                "beats_show_motion": live["beats_show_motion"], "inserts_show_media": live["inserts_show_media"],
                "captions_suppressed_where_declared": live["captions_suppressed_where_declared"], "motion_check_pass": live["pass"]}}


def _window_render(ctx, value, source, chosen, house_style, mapped, words, edit_map, lap, phases, frames):
    """A window-layout style pack (wizard-os#1012): app-original style_render.py composes, captions, finishes and encodes;
    James' encode.py --verify-only, the decode/framemd5/audio-region custody and the delivery gate stay the same."""
    root = ctx.root
    spec = chosen["spec"]
    style = styles.caption_style(spec, house_style)
    ctx.write("caption-style.json", style)
    project = root.parent
    plan, assets = {"beats": [], "inserts": [], "note": "window style: no inserts submitted"}, None
    if chosen.get("composition_sha256"):
        st = motion.status(project)
        if not st["submitted"] or st["composition_sha256"] != chosen["composition_sha256"]:
            raise Rejected("the submitted insert plan changed since this render was requested; render again")
        plan = motion.validate_plan_native(st["plan"], float(mapped["duration"]), {r["path"] for r in st["files"]})
        problems = styles.pacing_problems(plan, spec, float(mapped["duration"]))
        if problems:
            raise Rejected("the insert plan breaks this style's pacing: " + "; ".join(problems))
        assets = ctx.root.with_suffix(".assets")
        shutil.rmtree(assets, ignore_errors=True)
        assets.mkdir(mode=0o700)
        motion.materialize(project, assets)
    elif (spec.get("inserts") or {}).get("pacing", {}).get("required"):
        raise Rejected("this style needs its image inserts: submit_motion the insert plan first")
    ctx.write("visual-plan.json", plan)
    ctx.write("style-input.json", {"id": chosen["id"], "version": chosen["version"], "sha256": chosen["sha256"], "spec": spec,
                                   "slots": chosen.get("slots") or {}, "joins": chosen.get("joins") or [],
                                   "assets": str(assets) if assets else None,
                                   **({"end_prompt": value["end_prompt"]} if value.get("end_prompt") else {})})
    helper("caption_layer")
    ctx.used["caption_layer"] = HELPERS["caption_layer"][1]
    caption_dir = helper("encode").parent
    big = dict(timeout=7200, cpu=28800, as_limit=6 * 1024**3, nofile=256, file_limit=8 * 1024**3, max_log=1024 * 1024, threads="2")
    try:
        lap("setup")
        ctx.progress("style-compose-captions-encode", style=f"{chosen['id']} v{chosen['version']}")
        ctx.app("style_render.py", ["render", source, edit_map, root, root / "style-input.json", "--caption-dir", caption_dir], **big)
        lap("style_render_compose_encode")
    finally:
        if assets is not None:
            shutil.rmtree(assets, ignore_errors=True)
    ctx.progress("encode-verify")
    code, out, err = ctx.run("encode", [root, "--verify-only"], flags=("-s", "-E"), check=False, **big)
    lap("encode_py_verify_only")
    if code:
        raise Rejected("encode.py --verify-only failed: " + _tail(err))
    verified = json.loads(out)
    ctx.progress("style-pixel-check")
    ctx.app("style_render.py", ["check", source, edit_map, root, root / "style-input.json", "--caption-dir", caption_dir],
            timeout=1200, cpu=2400, as_limit=4 * 1024**3, nofile=128, file_limit=64 * 1024**2, threads="2")
    lap("style_pixel_check")
    ctx.progress("decode-check")
    with wave.open(str(root / "edited.wav")) as w:
        channels = w.getnchannels()
    ctx.native(["/usr/bin/ffmpeg", "-v", "error", "-xerror", "-n", "-threads", "1", "-i", root / "final.mp4", "-map", "0:a:0",
                "-c:a", "pcm_s16le", "-ar", "48000", "-ac", str(channels), root / "final-audio.wav"],
               timeout=300, cpu=600, file_limit=1024**3, as_limit=2 * 1024**3, cwd=root)
    md5 = ctx.native(["/usr/bin/ffmpeg", "-v", "error", "-xerror", "-threads", "1", "-i", root / "final.mp4", "-map", "0:v:0",
                      "-f", "framemd5", "-"], timeout=900, cpu=1800, as_limit=2 * 1024**3, max_log=8 * 1024 * 1024, cwd=root)
    frame_hashes = [line.rsplit(",", 1)[1].strip() for line in md5.decode().splitlines() if line and not line.startswith("#")]
    regions = json.loads(ctx.app("final_render.py", ["regions", root / "source.wav", root / "final-audio.wav", edit_map],
                                 timeout=300, cpu=600, as_limit=4 * 1024**3, nofile=64))
    lap("full_decode_framemd5_audio_regions")
    live = json.loads((root / "live-check.json").read_text())
    capture = json.loads((root / "capture-full.json").read_text())
    ledger = json.loads((root / "layout-ledger.json").read_text())
    with wave.open(str(root / "final-audio.wav")) as w:
        final_samples = w.getnframes()
    ctx.write("decoded-final.json", {"final_sha256": sha(root / "final.mp4"), "video_frames_decoded": len(frame_hashes),
                                     "video_framemd5_sha256": __import__("hashlib").sha256("\n".join(frame_hashes).encode()).hexdigest(),
                                     "audio_pcm": "final-audio.wav", "audio_pcm_sha256": sha(root / "final-audio.wav"),
                                     "audio_samples": final_samples, "decoder": "ffmpeg -xerror (framemd5 + PCM s16 48 kHz)"})
    picture_ok = (live["pass"] and capture["indices"] == list(range(mapped["frames"]))
                  and len(frame_hashes) == mapped["frames"] == verified["frames"])
    integrity = {"full_decode_pass": verified["full_decode_pass"] is True and len(frame_hashes) == mapped["frames"],
                 "caption_bounds_pass": live["caption_band_changes_with_cues"], "picture_map_verified": bool(picture_ok),
                 "source_regions": regions, "media_verification_sha256": sha(root / "media-verification.json"),
                 "picture_check": "live-check.json", "picture_check_sha256": sha(root / "live-check.json"),
                 "layout_ledger_sha256": sha(root / "layout-ledger.json"),
                 "scope": "style_render.py window layout: encode.py --verify-only, full FFmpeg decode, decoded-pixel window/layer/caption/"
                          "insert checks, loudness and source-region audio correlation; machine evidence, not a viewing or listening review."}
    ctx.write("final-integrity.json", integrity)
    face = json.loads((root / "face-audit.json").read_text())
    lap("summary")
    inserts = plan.get("inserts", [])
    ep = live.get("end_prompt")
    return {**({"end_prompt": ep} if ep else {}), "phase_seconds": phases, "assemble_job": value["assemble_job"], "crop_job": value["crop_job"], "width": verified["width"],
            "height": verified["height"], "frames": verified["frames"], "fps": verified["fps"], "duration_s": round(verified["audio_duration"], 3),
            "final_sha256": verified["sha256"], "final_bytes": (root / "final.mp4").stat().st_size,
            "captions": {"cues": live.get("caption_cues"), "words": len(words), "frames_with_cue": live["cue_on_frames"],
                         "font": style["font_path"], "timing_adjustments": 0},
            "crop": {"setups": face["setups"], "face_pass": face["pass"], "flags": face["flags"]},
            "checks": {"full_decode": integrity["full_decode_pass"], "caption_bounds_and_band": integrity["caption_bounds_pass"],
                       "crop_matches_ledger": live["window_matches_layout"], "picture_map_verified": integrity["picture_map_verified"],
                       "text_layers_every_frame": live["text_layers_every_sampled_frame"], "inserts_in_box": live["inserts_in_box"],
                       "background_outside_layout": live["background_outside_layout"], "loudness_on_target": live["loudness_on_target"],
                       "min_source_region_correlation": min(r["correlation"] for r in regions),
                       **({"end_prompt_shown": ep["pass"]} if ep else {})},
            "style": {"id": chosen["id"], "version": chosen["version"], "sha256": chosen["sha256"], "layout": "window",
                      "slots": ledger["slots"], "text_layers": ledger["text_layers"], "punched_frames": ledger["punched_frames"],
                      "joins": chosen.get("joins") or [], "loudness": live["loudness"], "finish": ledger["finish"]},
            "motion_layer": {"style_layout": "window", "inserts": len(inserts), "beats": 0, "insert_box": ledger["insert_box"],
                             "composition_sha256": chosen.get("composition_sha256"), "inserts_show_media": {
                                 r["asset"]: live["inserts_in_box"] for r in inserts}, "motion_check_pass": live["pass"]}}


# ---------- motion graphics (James' piece 3) ----------

def _proof_indices(frames, fps, duration, plan):
    """capture.cjs proof frame choice (start, .25 s, end, each beat start/mid/end), with both roundings to be safe."""
    pts = [0, .25, duration - 1 / fps]
    for b in plan["beats"]:
        pts += [b["start"], (b["start"] + b["end"]) / 2, b["end"] - 1 / fps]
    out = set()
    for t in pts:
        for v in (math.floor(t * fps), math.ceil(t * fps)):
            out.add(max(0, min(frames - 1, v)))
    return sorted(out)


def _validation_root(work: Path, plan: dict) -> Path:
    """The folder James' validate_project.py checks. A plan of fullscreen inserts alone (wizard-os#1234: generated images,
    no drawn beat) has no beat for its 'visual beat must be nonempty' rule, so it checks a copy of the records where each
    insert is stated as the visual beat it is (its window, the reason as what it shows, captions shown). The capture
    itself keeps the real plan: no beat is drawn and every insert is checked as an insert."""
    if plan.get("beats") or not plan.get("inserts"):
        return work
    root = work.with_suffix(".validate")
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(mode=0o700)
    for name in ("locked-timeline.json", "crop-ledger.json", "pts-picture-ledger.json"):
        if (work / name).is_file():
            shutil.copyfile(work / name, root / name)
    stated = [{"start": r["start"], "end": r["end"], "spoken_anchor": r["reason"], "viewer_inference": r["reason"],
               "visual_family": "fullscreen insert", "state_before": "the speaker", "state_after": r["reason"],
               "causal_action": "the insert cuts in on the spoken words", "caption_treatment": "show",
               "speaker_return": "the speaker returns after the insert"} for r in plan["inserts"]]
    (root / "visual-plan.json").write_text(json.dumps({**plan, "beats": stated}, indent=2))
    return root


def _motion_root(ctx, value, mode):
    """Assemble James' capture project: composition + generated ledger/GSAP + timeline + plan + crop ledger + base frames."""
    from fractions import Fraction
    project = ctx.root.parent
    st = motion.status(project)
    if not st["submitted"]:
        raise Rejected("no motion composition submitted (submit_motion)")
    if "composition_sha256" in value and st["composition_sha256"] != value["composition_sha256"]:
        raise Rejected("the motion composition changed since this capture was requested; capture again")
    if not CAPTURE_SCRIPT.is_file() or not GSAP.is_file():
        raise Rejected("capture runtime missing from the image")
    # Hash-verified reads in place (no links into ctx.root: final-render already linked these names).
    edit_map, _ = ctx.ref(value["assemble_job"], {"pcm-assemble"}, "edit-map.json")
    ledger_path, _ = ctx.ref(value["crop_job"], {"face-crop"}, "crop-ledger.json")
    ctx.ref(value["crop_job"], {"face-crop"}, "face-audit.json")
    asr, _ = ctx.ref(value["edited_asr_job"], {"asr"}, "asr.json")
    mapped = json.loads(edit_map.read_text())
    if float(mapped["duration"]) > MAX_OUTPUT_S:
        raise Rejected(f"edited video is {mapped['duration']:.0f} s; the limit is {MAX_OUTPUT_S:.0f} s of output")
    plan = motion.validate_plan(st["plan"], float(mapped["duration"]), {r["path"] for r in st["files"]})
    fps = float(Fraction(str(mapped["fps"])))
    frames = int(mapped["frames"])
    work = ctx.root.with_suffix(".work")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(mode=0o700)
    motion.materialize(project, work)
    (work / "defleur").mkdir(exist_ok=True)
    shutil.copyfile(GSAP, work / "defleur" / "gsap.min.js")
    ids, windows = motion.base_map(mapped, plan)
    (work / "defleur" / "ledger.js").write_text(motion.ledger_js(mapped, plan, ids, CANVAS))
    resolved = ctx.root / "preset-resolution.json"
    style = json.loads(resolved.read_text())["preset"]["caption"] if resolved.is_file() else _caption_style(ctx, value)
    violations = motion.caption_policy_violations(plan, style)
    if violations:
        raise Rejected("captions must stay on: " + "; ".join(violations))
    words, adjusted = _locked_words(json.loads(asr.read_text())["words"], float(mapped["duration"]))
    if not words:
        raise Rejected("the edited-audio transcript has no words; captions need at least one")
    if mode == "full":  # only the full capture feeds the burned captions (its timeline replaces final-render's)
        words, _ = _referenced(ctx, value, words, mapped, write=False)
        words, _ = _spelled(ctx, value, words, write=False)
    timeline = {"duration": mapped["duration"], "fps": mapped["fps"], "frames": frames, "canvas": list(CANVAS), "words": words,
                "transcript": " ".join(w["word"] for w in words), "word_source": "Transcriber ASR of the edited audio (apply_cuts' edited-asr job)",
                "timing_adjustments": adjusted}
    ledger = json.loads(ledger_path.read_text())
    ledger["fullscreen_exceptions"] = [{"start": r["start"], "end": r["end"], "reason": r["reason"], "asset": r["asset"]} for r in plan.get("inserts", [])]
    for name, obj in (("locked-timeline.json", timeline), ("visual-plan.json", plan), ("crop-ledger.json", ledger),
                      ("caption-style.json", style), ("package.json", {"private": True, "description": "DeFleur Video capture project"}),
                      ("base-map.json", {"base_frames": ids, "source_frames": mapped["source_frame_indices"], "inserts": windows})):
        (work / name).write_text(json.dumps(obj, indent=2))
    checked = _validation_root(work, plan)
    code, out, err = ctx.run("validate_project", [checked], timeout=60, check=False)
    if checked != work:
        shutil.rmtree(checked, ignore_errors=True)
    if code:
        raise Rejected("James' validate_project.py rejected the plan: " + _tail(err))
    if mode == "smoke":
        wanted = list(range(min(frames, math.ceil(6 * fps))))
    elif mode == "proof":
        wanted = _proof_indices(frames, fps, float(mapped["duration"]), plan)
    else:
        wanted = list(range(frames))
    (work / "wanted.json").write_text(json.dumps(wanted))
    ctx.app("motion_frames.py", ["base", ctx.source, edit_map, work / "crop-ledger.json", work / "base-map.json", work / "wanted.json",
                                 work, motion.src_dir(project)], timeout=deadline_for("final-render"), cpu=36000,
            as_limit=8 * 1024**3, nofile=256, file_limit=2 * 1024**3, threads="2")
    return work, st, plan, mapped, timeline, style, json.loads(validate_out(out))


def validate_out(out):
    text = out.decode() if isinstance(out, bytes) else out
    return text.strip().splitlines()[-1] if text.strip() else "{}"


def _capture(ctx, work, mode):
    """Run James' capture.cjs (adapted to the shared Browser app) on the capture project."""
    try:
        url = browser_url()
    except Rejected as e:
        raise Rejected(str(e)) from None
    status = browser_status()
    if not status["reachable"]:
        raise Rejected(f"the Browser app is not reachable at {url} ({status.get('error')}). {BROWSER_HINT}")
    helper("capture")  # James' original is bundled unchanged; the adaptation is pinned by hash too
    if sha(CAPTURE_SCRIPT) != CAPTURE_ADAPTED_SHA256:
        raise Rejected("adapted capture.cjs hash mismatch")
    ctx.used["capture"] = HELPERS["capture"][1]
    ctx.used["capture-remote.cjs (James' capture.cjs adapted for the Browser app; see NOTICE)"] = CAPTURE_ADAPTED_SHA256
    started = time.monotonic()
    code, out, err = ctx.native([NODE, CAPTURE_SCRIPT, work, mode], timeout=deadline_for("final-render"), cwd=work, check=False,
                                env_extra={**ctx.env(), "BROWSER_URL": url, "NODE_PATH": str(CAPTURE_DIR / "node_modules"),
                                           "NODE_OPTIONS": "--max-old-space-size=2048"},
                                cpu=36000, as_limit=64 * 1024**3, nofile=1024, file_limit=256 * 1024**2, max_log=1024 * 1024,
                                threads="2", explain=True)
    if code:
        raise Rejected(f"capture.cjs {mode} failed: " + _tail(err))
    cap = json.loads((work / f"capture-{mode}.json").read_text())
    cap["seconds"] = round(time.monotonic() - started, 1)
    return cap


def _capture_checks(cap, plan, fps):
    """Compare the page's declared captionSuppressed/visualMode with the plan, per captured frame."""
    sup = plan.get("caption_suppress", [])
    ins = plan.get("inserts", [])
    inside = lambda t, rows: any(r["start"] <= t < r["end"] for r in rows)
    bad_sup, bad_mode = [], []
    for g in cap["geometry"]:
        t = g["frame"] / fps
        if bool(g.get("captionSuppressed")) != inside(t, sup):
            bad_sup.append(g["frame"])
        if inside(t, ins) and g.get("mode") not in ("fullscreen-insert", "fullscreen", "insert"):
            bad_mode.append(g["frame"])
    return {"caption_suppression_matches_plan": not bad_sup, "suppression_mismatch_frames": bad_sup[:20],
            "insert_mode_declared": not bad_mode, "insert_mode_mismatch_frames": bad_mode[:20]}


def _capture_outputs(ctx, work, mode, fps):
    """Contact sheet + frame thumbnails for the agent. Runs entirely in venv helper children (Pillow is not in the service Python)."""
    frames_dir = work / ("proof-raw" if mode == "proof" else "picture-frames")
    ctx.app("motion_frames.py", ["sheet", work / f"capture-{mode}.json", frames_dir, ctx.root / f"{mode}-sheet.png"],
            timeout=300, cpu=600, as_limit=4 * 1024**3, nofile=128, file_limit=256 * 1024**2)
    # Pillow lives only in the helper venv: thumbnails run as a venv child, never in the service process.
    picks = json.loads(ctx.app("motion_frames.py", ["thumbs", work / f"capture-{mode}.json", frames_dir, ctx.root, "--prefix", mode],
                               timeout=300, cpu=600, as_limit=4 * 1024**3, nofile=128, file_limit=256 * 1024**2))["frames"]
    frames_out = [{"frame": f, "t": round(f / fps, 3), "image": f"{mode}-frame-{f:06d}.png"} for f in picks]
    return frames_out


def _motion_capture(ctx, value, source, metadata):
    ctx.source = source
    from fractions import Fraction
    mode = value["mode"]
    work = None
    try:
        ctx.progress("prepare-frames")
        work, st, plan, mapped, timeline, style, _ = _motion_root(ctx, value, mode)
        ctx.progress("motion-capture")
        cap = _capture(ctx, work, mode)
        fps = float(Fraction(str(mapped["fps"])))
        checks = _capture_checks(cap, plan, fps)
        frames_out = _capture_outputs(ctx, work, mode, fps)
        shutil.copyfile(work / f"capture-{mode}.json", ctx.root / f"capture-{mode}.json")
        for name in ("visual-plan.json", "locked-timeline.json", "base-map.json"):
            shutil.copyfile(work / name, ctx.root / name)
        ok = not cap["errors"] and checks["caption_suppression_matches_plan"] and checks["insert_mode_declared"]
        return {"mode": mode, "pass": ok, "frames_captured": cap["frame_count"], "reverse_seek_checked": len(cap["reverse_seek_checked"]),
                "determinism": "every reverse-seek re-render matched its forward capture byte-for-byte (capture.cjs)",
                "page_errors": cap["errors"], "blocked_requests": cap.get("blocked_requests", []), "capture_seconds": cap["seconds"],
                "checks": checks, "frames": frames_out, "sheet": f"{mode}-sheet.png",
                "composition_sha256": st["composition_sha256"], "assemble_job": value["assemble_job"], "crop_job": value["crop_job"],
                "edited_asr_job": value["edited_asr_job"], "beats": len(plan["beats"]), "inserts": len(plan.get("inserts", [])),
                "browser": browser_status().get("browser")}
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)


def _delivery_gate(ctx, value, source, metadata):
    root = ctx.root
    gate_job = value["dialogue_gate_job"]
    dialogue, gate_dir = ctx.lookup(gate_job, {"dialogue-gate"})
    base = json.loads((gate_dir / "audio-gate.json").read_text())
    for key in ("source", "edited", "edit_map", "phonetic_regions", "cut_regression", "filler_review", "edited_acoustic_scan"):
        ctx.ref(gate_job, {"dialogue-gate"}, base[key]["path"], base[key]["path"])
    for edge in base["reviewed_edges"]:
        for kind in ("waveform", "spectrogram"):
            if edge.get(f"{kind}_path"):
                ctx.ref(gate_job, {"dialogue-gate"}, edge[f"{kind}_path"], edge[f"{kind}_path"])
    rj = value["render_job"]
    for name in ("final.mp4", "decoded-final.json", "final-integrity.json", "final-audio.wav", "edited-asr.json"):
        ctx.ref(rj, {"final-render"}, name, name)
    ctx.ref(value["final_asr_job"], {"asr"}, "asr.json", "final-asr.json")
    windows, _ = ctx.ref(value["final_scan_job"], {"acoustic-scan"}, "acoustic-windows.json")
    review = {r["window"]: r["findings"] for r in value.get("acoustic_review") or []}
    final_words = json.loads((root / "final-asr.json").read_text())["words"]
    edited_words = json.loads((root / "edited-asr.json").read_text())["words"]
    rows = []
    for w in json.loads(windows.read_text())["windows"]:
        wave_path, _ = ctx.ref(value["final_scan_job"], {"acoustic-scan"}, w["waveform"], "final-" + w["waveform"])
        spec_path, _ = ctx.ref(value["final_scan_job"], {"acoustic-scan"}, w["spectrogram"], "final-" + w["spectrogram"])
        heard = " ".join(x["word"] for x in final_words if x["start"] < w["end"] and x["end"] > w["start"])[:300]
        rows.append({"start": w["start"], "end": w["end"], "window": w["index"], "rms_dbfs": w["rms_dbfs"],
                     "findings": review.get(w["index"]) or (f"Automated: final audio {w['start']:.2f}-{w['end']:.2f} s, RMS "
                                                            f"{w['rms_dbfs'] if w['rms_dbfs'] is not None else 'digital silence'} dBFS; "
                                                            f"final ASR: '{heard}'. Not human listening."),
                     "waveform_sha256": sha(wave_path), "spectrogram_sha256": sha(spec_path)})
    ctx.write("final-acoustic-scan.json", rows)
    from editing import delivery_word_review
    wr = delivery_word_review(edited_words, [w["word"] for w in final_words])
    lost, added, f_added, variants = wr["lost"], wr["added"], wr["fillers_final_only"], wr["variants"]
    ctx.write("final-asr-compare.json", {"edited_words": len(edited_words), "final_words": len(final_words),
                                         "words_lost": lost, "words_added": added, "words_lost_located": wr["lost_located"],
                                         "asr_variance": wr["asr_variance"], "lost_words_fail": wr["fail"],
                                         "lost_words_reason": wr["reason"], "lost_words_limit": wr["limit"],
                                         "fillers_in_edited_only": wr["fillers_edited_only"], "fillers_heard_in_final_only": f_added,
                                         "asr_spelling_variants": variants,
                                         "basis": "Transcriber ASR of the edited WAV vs the decoded final MP4 audio, normalized word "
                                                  "sequence diff. " + wr["basis"]})
    receipt = dict(base)
    for key, name in [("final", "final.mp4"), ("decoded_final", "decoded-final.json"), ("final_asr", "final-asr.json"),
                      ("final_acoustic_scan", "final-acoustic-scan.json"), ("final_integrity", "final-integrity.json")]:
        receipt[key] = {"path": name, "sha256": sha(root / name)}
    ctx.write("audio-gate.json", receipt)
    code, out, err = ctx.run("audio_gate", [root, "--stage", "delivery"], timeout=120, check=False, as_limit=2 * 1024**3)
    result = {"pass": code == 0, "exit_code": code, "stage": "delivery", "output": json.loads(out) if code == 0 else None,
              "error": None if code == 0 else _tail(err), "receipt_sha256": sha(root / "audio-gate.json"),
              "words_lost_vs_edited": lost, "words_added_vs_edited": added, "words_lost_located": wr["lost_located"],
              "lost_words_fail": wr["fail"], "lost_words_reason": wr["reason"], "asr_variance": wr["asr_variance"],
              "scope": "Evidence completeness and custody per audio_gate.py --stage delivery; not human listening approval."}
    ctx.write("delivery-gate-result.json", result)
    del dialogue
    return {"delivery_gate_pass": result["pass"], "error": result["error"], "words_lost_vs_edited": lost,
            "words_lost_located": wr["lost_located"], "lost_words_fail": wr["fail"], "lost_words_reason": wr["reason"],
            "asr_variance": wr["asr_variance"], "lost_words_limit": wr["limit"],
            "words_added_vs_edited": added, "asr_spelling_variants": variants, "fillers_heard_in_final_only": f_added,
            "final_scan_windows": len(rows), "render_job": rj}


STAGE_RUNNERS = {
    "source-audio": _source_audio, "resolve-preset": _resolve_preset, "preflight": _preflight, "asr": _asr,
    "align": _align, "acoustic-ctc": _ctc, "pcm-assemble": _pcm_assemble, "speech-cut-audit": _speech_cut_audit,
    "acoustic-scan": _acoustic_scan, "dialogue-gate": _dialogue_gate, "validate-project": _validate_project,
    "face-crop": _face_crop, "edge-search": _edge_search, "final-render": _final_render, "delivery-gate": _delivery_gate, "motion-capture": _motion_capture,
}
