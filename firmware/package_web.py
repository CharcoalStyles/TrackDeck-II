#!/usr/bin/env python3
"""Collect a finished `idf.py build` into dist/, the folder the backend serves
to the dashboard's firmware card (backend/utils/firmware.py). Run by the root
Dockerfile's firmware stage; build_web.sh is the way to run it by hand.
"""
import csv
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / "build"
DIST = ROOT / "dist"

# dist/ is handed to whoever opens the dashboard, so it must never carry
# someone's compiled-in wifi password.
if (ROOT / "main" / "secrets.h").exists():
    sys.exit("error: main/secrets.h would be compiled into this build. Use ./build_web.sh, which leaves it out.")

version = re.search(r'#define FIRMWARE_VERSION "([^"]+)"', (ROOT / "main" / "adhi-firmware.cpp").read_text()).group(1)
rows = csv.reader(line for line in (ROOT / "partitions.csv").read_text().splitlines() if not line.startswith("#"))
config_offset = next(int(row[3], 16) for row in rows if row[0].strip() == "config")
flash_files = json.loads((BUILD / "flasher_args.json").read_text())["flash_files"]

shutil.rmtree(DIST, ignore_errors=True)
DIST.mkdir()
parts = []
for offset, path in sorted(flash_files.items(), key=lambda item: int(item[0], 16)):
    source = BUILD / path
    shutil.copy(source, DIST / source.name)
    parts.append({"name": source.name, "offset": int(offset, 16)})

manifest = {"version": version, "config_offset": config_offset, "parts": parts}
(DIST / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
print(json.dumps(manifest))
