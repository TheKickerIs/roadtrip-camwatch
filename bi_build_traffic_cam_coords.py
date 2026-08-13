"""One-off: build a static lat/lon dataset for every traffic cam currently
enabled in Blue Iris, by joining BI's camlist (optionValue = BI short name)
against your state DOT's live traffic-map dataset (id = same short name,
e.g. R1084 for 511NY).

This is inherently a manual bootstrapping step, not something this script can
do unattended for an arbitrary region: you need (1) an export of BI's camera
list and (2) a saved copy of your DOT's live map HTML containing per-camera
lat/lon. See README.md "Building your own camera dataset" for how to get
both for 511NY; other states' DOT camera map pages will need the same idea
but a different HTML pattern (adjust CAM_PATTERN below to match).

Output: .state/traffic_cam_coords.json
    { "R1084": {"lat":.., "lon":.., "road":.., "label":..}, ... }

Re-run this if the traffic cam group in BI changes (cams added/removed).
"""
import os
import re
import sys
import json

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(BASE_DIR, ".state")
CAMLIST_PATH = os.path.join(STATE_DIR, "camlist_full.json")  # BI's /json cmd=camlist dump
MAP_HTML_PATH = os.path.join(STATE_DIR, "dot_map.html")  # your DOT's saved live-map page
OUT_PATH = os.path.join(STATE_DIR, "traffic_cam_coords.json")

# Group/folder labels in BI's camlist that aren't real cameras — adjust to
# match your own BI camera group names.
GROUP_NAMES = {"index", "@index"}

# Matches 511NY's embedded per-camera JSON blobs, e.g.:
#   {"id":"R1084","road":"US 9 & 20","lat":42.637,"lon":-73.748,"label":"..."}
# Other DOT map pages will need a different pattern.
CAM_PATTERN = re.compile(
    r'\{"id":"(?P<id>[A-Z0-9]+)","road":"(?P<road>[^"]*)","lat":(?P<lat>-?\d+\.?\d*),'
    r'"lon":(?P<lon>-?\d+\.?\d*),"label":"(?P<label>[^"]*)"'
)


def main():
    if not os.path.exists(CAMLIST_PATH):
        print("[FATAL] missing " + CAMLIST_PATH + " — export BI's camera list first (see README)")
        return
    if not os.path.exists(MAP_HTML_PATH):
        print("[FATAL] missing " + MAP_HTML_PATH + " — save your DOT's live map HTML first (see README)")
        return

    with open(CAMLIST_PATH, "r", encoding="utf-8") as f:
        camlist = json.load(f)

    bi_cams = {
        c["optionValue"] for c in camlist
        if c.get("optionValue") not in GROUP_NAMES and c.get("isEnabled")
    }
    print("BI-enabled real cams: " + str(len(bi_cams)))

    with open(MAP_HTML_PATH, "r", encoding="utf-8") as f:
        content = f.read()

    coords = {}
    for m in CAM_PATTERN.finditer(content):
        cid = m.group("id")
        if cid in bi_cams:
            coords[cid] = {
                "lat": float(m.group("lat")),
                "lon": float(m.group("lon")),
                "road": m.group("road"),
                "label": m.group("label"),
            }

    print("Matched with coords: " + str(len(coords)))
    missing = sorted(bi_cams - set(coords.keys()))
    if missing:
        print("No coords found for " + str(len(missing)) + " BI cams:")
        for cid in missing:
            print("  " + cid)

    os.makedirs(STATE_DIR, exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(coords, f, indent=2)
    print("Wrote " + OUT_PATH)


if __name__ == "__main__":
    main()
