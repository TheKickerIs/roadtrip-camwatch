r"""Background daemon: watch your phone's GPS (via Home Assistant) and,
whenever you pass within range of a known traffic cam (dataset built by
bi_build_traffic_cam_coords.py), grab a permanent JPEG snapshot AND cut a
real +/-15s video clip from Blue Iris's continuous recording of that camera.

Blue Iris records each traffic cam continuously as rolling multi-hour .bvr
H264 files -- the JSON API's "trigger"/"cliplist" alert mechanism does NOT
reliably produce usable clips for cams like these (confirmed in the original
deployment: 0 alert clips ever recorded despite thousands of triggers). So
the real clip is cut directly from the .bvr file on disk instead.

.bvr files are raw H264 elementary streams with NO embedded timestamps, and
public DOT camera feeds are commonly variable-frame-rate (observed: local
fps drifting from ~21.6 near a segment's start to ~15.8 ninety minutes in),
so seeking by an assumed-fps synthetic PTS drifts badly over a long offset.
Instead of frame seeking, this uses byte-proportional slicing: two closely
spaced file-size samples give the CURRENT bytes/sec (a whole-segment average
was tried first and drifted 3-33s late as segments aged -- the local rate is
much closer to real), then that rate slices the byte range for the intended
wall-clock window and hands the fragment to ffmpeg fresh. This is an
approximation (assumes roughly steady bitrate over a few seconds), not
frame-accurate, so a safety margin is added on top of the requested pad.

Why also keep the JPEG + BI trigger: cheap, synchronous, gives an instant
artifact even if the clip step fails; the trigger is a best-effort no-op.

Runs forever, polls HA every POLL_SEC. Never crashes (per-iteration
try/except). Clip extraction runs in a background thread per event so it
never blocks the GPS poll loop. A small HTTP listener also runs alongside
the poll loop so an HA automation (see blueprints/) can trigger a capture
directly instead of only the internal poll.

Setup: copy config.example.json to config.json next to this script and fill
it in. See README.md.
"""
import sys
import os
import time
import json
import math
import hashlib
import socket
import secrets as pysecrets
import threading
import subprocess
import urllib.request
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(BASE_DIR, ".state")
CAPTURE_DIR = os.path.join(BASE_DIR, "captures")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
COORDS_PATH = os.path.join(STATE_DIR, "traffic_cam_coords.json")
COOLDOWN_PATH = os.path.join(STATE_DIR, "geotrigger_cooldown.json")
LOG_PATH = os.path.join(CAPTURE_DIR, "log.jsonl")
WEBHOOK_TOKEN_FILE = os.path.join(STATE_DIR, "webhook_token.txt")


def load_config():
    if not os.path.exists(CONFIG_PATH):
        print("[FATAL] no config.json next to this script -- copy config.example.json "
              "to config.json and fill it in (see README.md)")
        sys.exit(1)
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    required = ("bi_host", "bi_user", "bi_pass", "bi_record_dirs",
                "ha_base_url", "ha_token", "phone_entity", "ffmpeg_path")
    missing = [k for k in required if k not in cfg]
    if missing:
        print("[FATAL] config.json missing required keys: " + ", ".join(missing))
        sys.exit(1)
    return cfg


_CFG = load_config()
BI_HOST = _CFG["bi_host"]
BI_USER = _CFG["bi_user"]
BI_PASS = _CFG["bi_pass"]
BI_RECORD_DIRS = _CFG["bi_record_dirs"]
HA_BASE_URL = _CFG["ha_base_url"].rstrip("/")
HA_TOKEN = _CFG["ha_token"]
PHONE_ENTITY = _CFG["phone_entity"]
FFMPEG_PATH = _CFG["ffmpeg_path"]

THRESHOLD_MI = _CFG.get("threshold_mi", 0.10)  # ~160m — covers GPS jitter + cam offset from road centerline
COOLDOWN_SEC = _CFG.get("cooldown_sec", 20 * 60)  # don't re-capture the same cam for 20 min
POLL_SEC = _CFG.get("poll_sec", 20)
WEBHOOK_PORT = _CFG.get("webhook_port", 8813)

SINGLE_INSTANCE_PORT = 47821  # bound for the process lifetime; OS frees it on exit/crash
WEBHOOK_BIND_HOST = "0.0.0.0"

SEED_FPS = 21.6  # only used to give the sliced fragment synthetic PTS; not seek-critical
REQUESTED_PAD_SEC = _CFG.get("requested_pad_sec", 15)
SAFETY_MARGIN_SEC = _CFG.get("safety_margin_sec", 20)
TOTAL_PAD_SEC = REQUESTED_PAD_SEC + SAFETY_MARGIN_SEC
CLIP_WAIT_SEC = TOTAL_PAD_SEC + 10  # let the post-window land on disk before slicing


def acquire_single_instance_lock():
    """Bind a localhost port for the life of the process. Binding is atomic and
    the OS releases it automatically on exit or crash, so this needs no stale-lock
    cleanup unlike a PID/lock file. Multiple launch paths (a boot-trigger task, a
    daily-restart task, a manual run) can all safely stay registered/started —
    whichever gets here first wins and everyone else exits instead of racing on
    cooldown.json."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", SINGLE_INSTANCE_PORT))
    except OSError:
        print("[FATAL] another traffic_cam_geotrigger.py instance is already running "
              "(port " + str(SINGLE_INSTANCE_PORT) + " held) — exiting.")
        sys.exit(1)
    return s  # caller must keep a reference so the port stays held


def haversine_mi(lat1, lon1, lat2, lon2):
    R = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def ha_get_state(entity_id):
    req = urllib.request.Request(
        HA_BASE_URL + "/api/states/" + entity_id,
        headers={"Authorization": "Bearer " + HA_TOKEN, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


def bi_login():
    def req(session, payload):
        if session:
            payload["session"] = session
        body = json.dumps(payload).encode("utf-8")
        r = urllib.request.Request(
            BI_HOST + "/json", data=body, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(r, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    r1 = req(None, {"cmd": "login"})
    session = r1["session"]
    md5pw = hashlib.md5((BI_USER + ":" + session + ":" + BI_PASS).encode()).hexdigest()
    r2 = req(session, {"cmd": "login", "response": md5pw})
    if r2.get("result") != "success":
        raise RuntimeError("BI auth failed: " + str(r2))
    return session


def bi_trigger(session, cam_id):
    body = json.dumps({"cmd": "trigger", "camera": cam_id, "session": session}).encode("utf-8")
    r = urllib.request.Request(
        BI_HOST + "/json", data=body, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(r, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def bi_snapshot(session, cam_id, out_path):
    url = BI_HOST + "/image/" + cam_id + ".jpg?session=" + session
    urllib.request.urlretrieve(url, out_path)


def log_capture(entry):
    os.makedirs(CAPTURE_DIR, exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def find_segment_file(session, cam_id, event_epoch):
    body = json.dumps({"cmd": "cliplist", "camera": cam_id, "session": session}).encode("utf-8")
    req = urllib.request.Request(
        BI_HOST + "/json", data=body, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        r = json.loads(resp.read().decode("utf-8", errors="replace"))
    entries = r.get("data", [])
    covering = [e for e in entries if e.get("date", 0) <= event_epoch]
    if not covering:
        return None, None
    seg = max(covering, key=lambda e: e["date"])
    fname = seg.get("file")
    seg_start = seg.get("date")
    for d in BI_RECORD_DIRS:
        candidate = os.path.join(d, fname)
        if os.path.exists(candidate):
            return candidate, seg_start
    return None, None


def finalize_clip(cam_id, event_epoch, day_dir, base_name):
    try:
        time.sleep(CLIP_WAIT_SEC)
        session = bi_login()
        file_path, seg_start = find_segment_file(session, cam_id, event_epoch)
        if not file_path:
            print("[CLIP] no covering segment file found for " + cam_id)
            log_capture({
                "type": "clip", "cam_id": cam_id,
                "event_time": datetime.fromtimestamp(event_epoch, timezone.utc).astimezone().isoformat(),
                "source_segment": None, "clip": None, "success": False,
                "fail_reason": "no_covering_segment",
            })
            return

        elapsed_now = time.time() - seg_start
        filesize_a = os.path.getsize(file_path)
        if elapsed_now <= 0 or filesize_a <= 0:
            print("[CLIP] bad elapsed/filesize for " + file_path)
            log_capture({
                "type": "clip", "cam_id": cam_id,
                "event_time": datetime.fromtimestamp(event_epoch, timezone.utc).astimezone().isoformat(),
                "source_segment": file_path, "clip": None, "success": False,
                "fail_reason": "bad_elapsed_or_filesize",
            })
            return

        # Segments can run for hours and fps/bitrate drifts over that span, so a
        # whole-segment average bytes/sec increasingly overestimates the CURRENT
        # rate as the segment ages. Two closely-spaced samples give the actual
        # current rate instead of a stale whole-history one.
        time.sleep(3)
        filesize_b = os.path.getsize(file_path)
        recent_bytes_per_sec = (filesize_b - filesize_a) / 3.0
        filesize = filesize_b
        bytes_per_sec = recent_bytes_per_sec if recent_bytes_per_sec > 0 else filesize / elapsed_now

        start_sec = max(0.0, (event_epoch - TOTAL_PAD_SEC) - seg_start)
        window_sec = 2 * TOTAL_PAD_SEC
        start_byte = int(start_sec * bytes_per_sec)
        window_bytes = max(200000, int(window_sec * bytes_per_sec))

        with open(file_path, "rb") as f:
            f.seek(start_byte)
            chunk = f.read(window_bytes)

        raw_path = os.path.join(day_dir, base_name + ".h264")
        with open(raw_path, "wb") as f:
            f.write(chunk)

        out_path = os.path.join(day_dir, base_name + ".mp4")
        cmd = [
            FFMPEG_PATH, "-y", "-v", "error",
            "-r", str(SEED_FPS), "-i", raw_path,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            out_path,
        ]
        # Byte-sliced fragments routinely start mid-GOP, so ffmpeg logs PPS/macroblock
        # decode warnings even on a successful remux — expected noise, not a failure
        # signal, so it goes to a per-clip log file instead of the console.
        proc = subprocess.run(cmd, timeout=120, check=False, capture_output=True, text=True)
        if proc.stderr.strip():
            with open(os.path.join(day_dir, base_name + ".ffmpeg.log"), "w", encoding="utf-8") as f:
                f.write(proc.stderr)
        os.remove(raw_path)

        success = os.path.exists(out_path) and os.path.getsize(out_path) > 0
        if success:
            print("[CLIP] wrote " + out_path)
        else:
            print("[CLIP] ffmpeg produced no output for " + base_name)

        log_capture({
            "type": "clip", "cam_id": cam_id,
            "event_time": datetime.fromtimestamp(event_epoch, timezone.utc).astimezone().isoformat(),
            "source_segment": file_path, "clip": out_path if success else None,
            "success": success, "fail_reason": None if success else "ffmpeg_no_output",
        })
    except Exception as e:
        print("[CLIP][ERROR] " + cam_id + ": " + str(e))
        log_capture({
            "type": "clip", "cam_id": cam_id,
            "event_time": datetime.fromtimestamp(event_epoch, timezone.utc).astimezone().isoformat(),
            "source_segment": None, "clip": None, "success": False,
            "fail_reason": "exception: " + str(e),
        })


def capture_camera(cam_id, label=None, road=None, distance_mi=None, phone_lat=None, phone_lon=None):
    """Snapshot + BI trigger (sync) + clip cut (async) for one camera, plus the
    log.jsonl entry. This is the single shared path for producing a capture —
    the GPS-poll loop below calls it once threshold/cooldown says to; the HTTP
    webhook listener (for an HA Blueprint zone-entry trigger) calls it directly
    with just a cam_id, since distance/phone position are optional log context,
    not required inputs."""
    ts = datetime.now(timezone.utc).astimezone()
    stamp = ts.strftime("%Y-%m-%d")
    fname = ts.strftime("%H%M%S") + "_" + cam_id + ".jpg"
    day_dir = os.path.join(CAPTURE_DIR, stamp)
    os.makedirs(day_dir, exist_ok=True)
    out_path = os.path.join(day_dir, fname)

    try:
        session = bi_login()
        bi_snapshot(session, cam_id, out_path)
        bi_trigger(session, cam_id)
        captured = True
    except Exception as e:
        print("[ERROR] capture failed for " + cam_id + ": " + str(e))
        captured = False

    clip_base = ts.strftime("%H%M%S") + "_" + cam_id
    threading.Thread(
        target=finalize_clip,
        args=(cam_id, ts.timestamp(), day_dir, clip_base),
        daemon=True,
    ).start()

    entry = {
        "type": "capture", "time": ts.isoformat(), "cam_id": cam_id,
        "label": label, "road": road,
        "distance_mi": round(distance_mi, 4) if distance_mi is not None else None,
        "phone_lat": phone_lat, "phone_lon": phone_lon,
        "captured": captured, "snapshot": out_path if captured else None,
    }
    log_capture(entry)
    dist_str = (str(round(distance_mi, 4)) + "mi") if distance_mi is not None else "n/a"
    print("[CAPTURE] " + cam_id + " (" + str(label) + ") dist=" + dist_str + " -> " + out_path)
    return entry


def load_webhook_token():
    if not os.path.isfile(WEBHOOK_TOKEN_FILE):
        os.makedirs(os.path.dirname(WEBHOOK_TOKEN_FILE), exist_ok=True)
        tok = pysecrets.token_urlsafe(32)
        with open(WEBHOOK_TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(tok)
        print("[WEBHOOK] generated new token at " + WEBHOOK_TOKEN_FILE)
        return tok
    with open(WEBHOOK_TOKEN_FILE, "r", encoding="utf-8") as f:
        return f.read().strip()


def make_webhook_handler(coords, token):
    """POST /trigger/<cam_id> -> runs the same capture_camera() core the GPS-poll
    loop uses. This is what lets an HA automation (e.g. the zone_camera_trigger
    Blueprint) fire a capture directly instead of only the internal poll loop."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass  # capture_camera() already prints/logs; avoid duplicate console noise

        def _json(self, code, obj):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if not self.path.startswith("/trigger/"):
                self._json(404, {"error": "not found"})
                return
            if self.headers.get("X-Roadtrip-Token") != token:
                self._json(403, {"error": "bad token"})
                return
            cam_id = self.path[len("/trigger/"):].split("?")[0]
            c = coords.get(cam_id)
            if c is None:
                self._json(404, {"error": "unknown cam_id: " + cam_id})
                return
            entry = capture_camera(cam_id, label=c.get("label"), road=c.get("road"))
            self._json(200, {"status": "ok", "entry": entry})

    return Handler


def start_webhook_listener(coords):
    token = load_webhook_token()
    handler_cls = make_webhook_handler(coords, token)
    server = ThreadingHTTPServer((WEBHOOK_BIND_HOST, WEBHOOK_PORT), handler_cls)
    print("[WEBHOOK] listening on " + WEBHOOK_BIND_HOST + ":" + str(WEBHOOK_PORT) +
          " (token in " + WEBHOOK_TOKEN_FILE + ")")
    server.serve_forever()


def main():
    _lock_socket = acquire_single_instance_lock()  # noqa: F841 — kept alive for process lifetime

    coords = load_json(COORDS_PATH, {})
    if not coords:
        print("[FATAL] no traffic cam coords loaded from " + COORDS_PATH +
              " — see bi_build_traffic_cam_coords.py or fill it in by hand (see README)")
        return
    print("Loaded " + str(len(coords)) + " traffic cams. Polling every " + str(POLL_SEC) + "s.")

    threading.Thread(target=start_webhook_listener, args=(coords,), daemon=True).start()

    cooldowns = load_json(COOLDOWN_PATH, {})  # cam_id -> last-capture unix ts

    while True:
        try:
            now = time.time()
            state = ha_get_state(PHONE_ENTITY)
            attrs = state.get("attributes", {})
            lat = attrs.get("latitude")
            lon = attrs.get("longitude")
            if lat is None or lon is None:
                time.sleep(POLL_SEC)
                continue

            for cam_id, c in coords.items():
                dist = haversine_mi(lat, lon, c["lat"], c["lon"])
                if dist > THRESHOLD_MI:
                    continue
                last = cooldowns.get(cam_id, 0)
                if now - last < COOLDOWN_SEC:
                    # In range but suppressed — logged so the review tool can surface
                    # lingering-in-traffic false-positive patterns for tuning.
                    log_capture({
                        "type": "near_miss",
                        "time": datetime.now(timezone.utc).astimezone().isoformat(),
                        "cam_id": cam_id, "distance_mi": round(dist, 4), "reason": "cooldown",
                    })
                    continue

                cooldowns[cam_id] = now
                save_json(COOLDOWN_PATH, cooldowns)

                capture_camera(cam_id, label=c.get("label"), road=c.get("road"),
                                distance_mi=dist, phone_lat=lat, phone_lon=lon)

        except Exception as e:
            print("[ERROR] loop iteration failed: " + str(e))

        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
