# roadtrip-camwatch

Drive past a DOT traffic camera, get a JPEG snapshot and a real ~30-60s video
clip of the moment, automatically. Built against Blue Iris + Home Assistant
on Windows, watching 511NY's public traffic cameras in the Capital Region —
but the approach generalizes to any region with public DOT cameras you can
feed into Blue Iris and a phone that reports GPS to Home Assistant.

## How it works

`traffic_cam_geotrigger.py` polls your phone's `device_tracker` GPS position
via the Home Assistant REST API every 20s (configurable). When you come
within ~0.1mi (configurable) of a known camera, it:

1. Grabs an instant JPEG snapshot straight from Blue Iris's API (fast,
   synchronous, always attempted first — you get *something* even if the
   clip step below fails).
2. Fires Blue Iris's "trigger" alert as a best-effort no-op.
3. Kicks off clip extraction in a background thread so it never blocks the
   GPS poll loop.

### Why clip extraction doesn't use Blue Iris's own alert/clip API

Blue Iris records every traffic cam continuously as rolling multi-hour
`.bvr` H264 files. Its JSON API also has a "trigger"/"cliplist" alert
mechanism that sounds like the obvious way to get a clip — it isn't. In the
original deployment it reliably produced **zero usable clips** across
thousands of triggers. So this tool instead reads the raw `.bvr` recording
file directly off disk and cuts the clip itself.

### Why clip cutting is byte-proportional, not frame-accurate

`.bvr` files are raw H264 elementary streams with no embedded timestamps,
and public DOT camera feeds are commonly variable-frame-rate (observed: one
feed's fps drifted from ~21.6 near a recording segment's start down to
~15.8 ninety minutes in). Seeking by an assumed constant fps drifts badly
over a long offset into a multi-hour file.

Instead, the tool measures the *current* bytes/sec by sampling the growing
`.bvr` file's size twice, three seconds apart, right when it's about to cut
the clip — not a whole-segment average, which was tried first and drifted
3-33 seconds late as segments aged (the earlier a bitrate sample is taken
relative to a multi-hour recording, the less it reflects fps/bitrate *now*).
That local rate turns the desired wall-clock window into a byte range,
which is sliced straight out of the file and handed to ffmpeg fresh — no
seeking needed since the slice *is* the window.

This is an approximation, not frame-accurate, so a safety margin is padded
onto both sides of the requested window (`requested_pad_sec` +
`safety_margin_sec` in config.json).

### HA integration: two modes

**Poll mode (the daemon, default):** the script itself polls HA for GPS
every `poll_sec` and checks distance against every camera in your dataset.
Good for area-wide coverage once you've built a camera dataset (dozens of
cameras across a region).

**Webhook mode (for one or a few cameras, via HA Blueprint):** the daemon
also runs a small local HTTP listener (`webhook_port`, default 8813) with a
single endpoint, `POST /trigger/<cam_id>`, token-gated via a header. Import
`blueprints/automation/roadtrip-camwatch/zone_camera_trigger.yaml` into your
own HA, define an HA zone around a camera's location, and the blueprint
fires that webhook on zone entry — no camera dataset needed, just one zone
per camera. Both modes call the exact same underlying `capture_camera()`
function; they're complementary, not exclusive, though **don't run both for
the same camera** — you'll get it captured twice per pass.

### Resilience

- **Single-instance lock**: binds a fixed localhost port for the process's
  lifetime. If you (or a second Scheduled Task) start a second instance, it
  detects the port is already held and exits immediately instead of racing
  the first instance on the shared cooldown file. The OS releases the port
  automatically on exit or crash — no stale-lock cleanup needed.
- **Never crashes**: the GPS poll loop wraps each iteration in try/except.
- **Cooldown-suppressed near-misses are logged too** (`type: "near_miss"` in
  `captures/log.jsonl`), not silently dropped — useful for tuning (see
  below).

## Prerequisites

- **Home Assistant**, with your phone reporting GPS via a `device_tracker`
  entity (the Companion App does this natively) and a long-lived access
  token.
- **Blue Iris** NVR, with your traffic cameras already added and actively
  recording continuously (not just alert-triggered recording).
- **ffmpeg** on the machine running this script.
- **Python 3.10+**, stdlib only — no pip dependencies.
- Windows Task Scheduler (or your OS's equivalent) to run it persistently.
  Tested on Windows; the code itself has no Windows-only calls other than
  the paths you configure.

## Setup

1. `copy config.example.json config.json` and fill in your Blue Iris host/
   credentials, HA base URL + long-lived token, your phone's
   `device_tracker` entity ID, and your `ffmpeg.exe` path.
2. Get a camera dataset into `.state/traffic_cam_coords.json`. This repo
   ships the original 68-camera Capital Region NY (511NY) dataset as a
   working example — either use it as-is if you're in that area, or build
   your own (see below).
3. Run it: `python traffic_cam_geotrigger.py`
4. Wire it into your OS's task scheduler / init system to run at boot and
   stay running. On Windows:
   ```
   schtasks /create /tn "traffic-cam-geotrigger" /tr "\"C:\path\to\python.exe\" \"C:\path\to\traffic_cam_geotrigger.py\"" /sc onstart /ru "%USERNAME%"
   ```
   A daily restart trigger alongside the boot trigger is a reasonable extra
   safety net (covers "PC has been up for days without a reboot") — the
   single-instance lock makes that redundancy safe rather than racy.

### Building your own camera dataset

`bi_build_traffic_cam_coords.py` joins Blue Iris's enabled camera list
against your DOT's live traffic-map page to produce
`.state/traffic_cam_coords.json`. This is inherently a manual bootstrap:

1. Export Blue Iris's camera list (its JSON API's `camlist` command) to
   `.state/camlist_full.json`.
2. Save your state DOT's live traffic-camera map page HTML (the page that
   embeds per-camera id/lat/lon/label, usually in an inline `<script>`
   block) to `.state/dot_map.html`.
3. Run `python bi_build_traffic_cam_coords.py`.

The regex in that script (`CAM_PATTERN`) matches 511NY's specific embedded
JSON shape — other states' DOT map pages will need the pattern adjusted to
match their own markup.

## The review workflow

`roadtrip_review.py` exists because clips are video, which an LLM (or you,
skimming quickly) can't review directly — but it *can* look at still images.
The tool:

- Summarizes `captures/log.jsonl` into stats: capture/clip counts, clip
  success rate and failure reasons, near-miss (cooldown-suppressed) counts,
  distance distribution, all broken down per camera.
- Extracts a few evenly-spaced frames from each successful clip via ffmpeg
  into `captures/_review/<date>/`, with an `index.json` tying stats to
  frame paths.

```
python roadtrip_review.py            # today
python roadtrip_review.py 2026-07-24 # a specific day
python roadtrip_review.py --all      # everything
```

A genuinely useful trick during review: most traffic cameras burn their own
timestamp into the image. Comparing that burned-in timestamp against the
capture's logged event time is a real, concrete way to measure how well
clip alignment is actually working — not just whether ffmpeg produced a
file.

## Known limitations

- Clip timing is approximate, not frame-accurate (see above) — the safety
  margin exists because of this, not despite it.
- The shipped camera dataset is Capital Region NY (511NY) specific.
- `bi_build_traffic_cam_coords.py` requires manually-obtained inputs; it's
  not a one-command bootstrap for a new region.
- Windows-oriented (Task Scheduler examples, backslash paths in
  `config.example.json`) — the Python itself is portable, but you'll need
  to adapt the process-supervision step for other platforms.

## License

MIT — see LICENSE.
