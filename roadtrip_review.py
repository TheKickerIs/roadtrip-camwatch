r"""Review tool for roadtrip captures.

Claude (or you) can look at image files directly but not video, so this
summarizes captures/log.jsonl into stats (capture/clip/near-miss counts,
per-camera breakdown, distance distribution, clip failure reasons) and
extracts a few evenly-spaced frames per successful clip via ffmpeg into a
scratch review folder with an index — turning "open every file by hand"
into "read one stats block + a handful of images."

Usage:
    python roadtrip_review.py [YYYY-MM-DD | --all] [--frames N]

    (no args)        -> today's date
    YYYY-MM-DD        -> that day only
    --all             -> every entry in log.jsonl
    --frames N        -> frames per clip to extract (default 3)
"""
import sys
import os
import re
import json
import subprocess
from collections import defaultdict
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CAPTURE_DIR = os.path.join(BASE_DIR, "captures")
LOG_PATH = os.path.join(CAPTURE_DIR, "log.jsonl")
REVIEW_DIR = os.path.join(CAPTURE_DIR, "_review")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")


def ffmpeg_path():
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
        if "ffmpeg_path" in cfg:
            return cfg["ffmpeg_path"]
    return "ffmpeg"  # fall back to PATH


FFMPEG_PATH = ffmpeg_path()


def load_entries(date_filter):
    entries = []
    if not os.path.exists(LOG_PATH):
        return entries
    with open(LOG_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except Exception:
                continue
            ts = e.get("time") or e.get("event_time") or ""
            if date_filter and not ts.startswith(date_filter):
                continue
            entries.append(e)
    return entries


def build_stats(entries):
    captures = [e for e in entries if e.get("type") in (None, "capture")]
    clips = [e for e in entries if e.get("type") == "clip"]
    near_misses = [e for e in entries if e.get("type") == "near_miss"]

    stats = {
        "capture_count": len(captures),
        "clip_count": len(clips),
        "clip_success_count": sum(1 for c in clips if c.get("success")),
        "near_miss_count": len(near_misses),
    }
    stats["clip_success_rate"] = (
        round(stats["clip_success_count"] / stats["clip_count"], 3) if clips else None
    )

    per_cam = defaultdict(lambda: {"captures": 0, "clips_ok": 0, "clips_fail": 0, "near_misses": 0})
    for c in captures:
        per_cam[c["cam_id"]]["captures"] += 1
    for c in clips:
        per_cam[c["cam_id"]]["clips_ok" if c.get("success") else "clips_fail"] += 1
    for n in near_misses:
        per_cam[n["cam_id"]]["near_misses"] += 1
    stats["per_camera"] = dict(per_cam)

    fail_reasons = defaultdict(int)
    for c in clips:
        if not c.get("success"):
            fail_reasons[c.get("fail_reason") or "unknown"] += 1
    stats["clip_fail_reasons"] = dict(fail_reasons)

    dists = [c["distance_mi"] for c in captures if c.get("distance_mi") is not None]
    if dists:
        stats["distance_min"] = min(dists)
        stats["distance_max"] = max(dists)
        stats["distance_avg"] = round(sum(dists) / len(dists), 4)

    return stats


def probe_duration(clip_path):
    proc = subprocess.run([FFMPEG_PATH, "-i", clip_path], capture_output=True, text=True, timeout=30)
    m = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", proc.stderr)
    if not m:
        return None
    h, mnt, s = m.groups()
    return int(h) * 3600 + int(mnt) * 60 + float(s)


def extract_frames(clip_path, out_prefix, n=3):
    duration = probe_duration(clip_path)
    if not duration or duration <= 0:
        return []
    frame_paths = []
    for i in range(n):
        t = duration * (i + 0.5) / n
        out_path = out_prefix + "_f" + str(i) + ".jpg"
        cmd = [FFMPEG_PATH, "-y", "-v", "error", "-ss", str(t), "-i", clip_path, "-frames:v", "1", out_path]
        subprocess.run(cmd, timeout=30, check=False)
        if os.path.exists(out_path):
            frame_paths.append(out_path)
    return frame_paths


def main():
    args = sys.argv[1:]
    date_filter = datetime.now().strftime("%Y-%m-%d")
    n_frames = 3

    if "--all" in args:
        date_filter = None
    else:
        for a in args:
            if re.match(r"^\d{4}-\d{2}-\d{2}$", a):
                date_filter = a
    if "--frames" in args:
        idx = args.index("--frames")
        n_frames = int(args[idx + 1])

    entries = load_entries(date_filter)
    label = date_filter or "all"
    if not entries:
        print("No log entries found for " + label + ".")
        return

    stats = build_stats(entries)

    review_subdir = os.path.join(REVIEW_DIR, label)
    os.makedirs(review_subdir, exist_ok=True)

    index = {"date": label, "stats": stats, "clips": []}
    clips = [e for e in entries if e.get("type") == "clip" and e.get("success") and e.get("clip")]
    for c in clips:
        clip_path = c["clip"]
        if not os.path.exists(clip_path):
            continue
        base = os.path.splitext(os.path.basename(clip_path))[0]
        prefix = os.path.join(review_subdir, base)
        frames = extract_frames(clip_path, prefix, n=n_frames)
        index["clips"].append({
            "cam_id": c["cam_id"],
            "event_time": c["event_time"],
            "clip": clip_path,
            "frames": frames,
        })

    index_path = os.path.join(review_subdir, "index.json")
    with open(index_path, "w", encoding="utf-8") as f:
        json.dump(index, f, indent=2)

    print("=== Roadtrip review: " + label + " ===")
    print("Captures: " + str(stats["capture_count"]))
    print("Clips: " + str(stats["clip_count"]) + " (" + str(stats["clip_success_count"]) + " ok, rate=" +
          str(stats["clip_success_rate"]) + ")")
    print("Near-misses (in-range but cooldown-suppressed): " + str(stats["near_miss_count"]))
    if stats["clip_fail_reasons"]:
        print("Clip failure reasons: " + json.dumps(stats["clip_fail_reasons"]))
    if "distance_avg" in stats:
        print("Distance mi: min=" + str(stats["distance_min"]) + " avg=" + str(stats["distance_avg"]) +
              " max=" + str(stats["distance_max"]))
    print("Per-camera:")
    for cam_id, s in sorted(stats["per_camera"].items()):
        print("  " + cam_id + ": captures=" + str(s["captures"]) + " clips_ok=" + str(s["clips_ok"]) +
              " clips_fail=" + str(s["clips_fail"]) + " near_misses=" + str(s["near_misses"]))
    print("Extracted frames for " + str(len(index["clips"])) + " clips -> " + review_subdir)
    print("Index: " + index_path)


if __name__ == "__main__":
    main()
