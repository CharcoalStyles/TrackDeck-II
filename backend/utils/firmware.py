"""
utils/firmware.py
-----------------
The device firmware the dashboard flashes over USB (routes/firmware.py), and
the settings written next to it.

The firmware itself is generic and holds no secrets. The Docker image has its
own build. Local dev keeps one in firmware/dist: downloaded from GitHub, where
CI publishes main's, or built with firmware/build_web.sh. The device's own settings (server address,
token, wifi) go into a separate flash partition, encoded here and decoded by
firmware/components/device_config; change both together.
"""
from __future__ import annotations

import io
import json
import os
import struct
import zipfile
import zlib
from pathlib import Path

import httpx
from pydantic import BaseModel

from agent.settings import settings
from utils import settings_store

FIRMWARE_DIST = Path(
    os.environ.get("FIRMWARE_DIST") or Path(__file__).resolve().parent.parent.parent / "firmware" / "dist"
)

# Docker sets FIRMWARE_DIST to the build inside its image, which stays as it is.
CAN_DOWNLOAD = "FIRMWARE_DIST" not in os.environ
# Published by CI's publish-firmware job.
DOWNLOAD_URL = "https://github.com/CharcoalStyles/TrackDeck-II/releases/download/firmware-latest/firmware.zip"

# device_config.h's buffer sizes, less the terminating NUL.
MAX_URL_BYTES = 128
MAX_TOKEN_BYTES = 128
MAX_SSID_BYTES = 32
MAX_NETWORKS = 8

_SETTINGS_KEY = "device_flash_config"


class FirmwarePart(BaseModel):
    name: str
    offset: int


class Manifest(BaseModel):
    """manifest.json, written by firmware/package_web.py."""

    version: str
    config_offset: int
    parts: list[FirmwarePart]


class WifiNetwork(BaseModel):
    ssid: str
    password: str


class DeviceConfig(BaseModel):
    backend_url: str = ""
    # Blank means this server's own API_TOKEN. Set when the device talks to a
    # different server than the one flashing it (local dev flashing for the
    # real one).
    api_token: str = ""
    networks: list[WifiNetwork] = []

    def token(self) -> str:
        return self.api_token or os.environ["API_TOKEN"]


def load_manifest() -> Manifest | None:
    """None when no firmware has been built."""
    try:
        return Manifest.model_validate_json((FIRMWARE_DIST / "manifest.json").read_text())
    except FileNotFoundError:
        return None


def download() -> None:
    """Replace firmware/dist with the build CI published from main."""
    response = httpx.get(DOWNLOAD_URL, follow_redirects=True, timeout=60)
    response.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        raw_manifest = archive.read("manifest.json")
        files = {part.name: archive.read(part.name) for part in Manifest.model_validate_json(raw_manifest).parts}
    FIRMWARE_DIST.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (FIRMWARE_DIST / Path(name).name).write_bytes(data)
    (FIRMWARE_DIST / "manifest.json").write_bytes(raw_manifest)


def part_path(name: str) -> Path | None:
    """The file for one manifest part; None for any other name."""
    manifest = load_manifest()
    if manifest is None or name not in {part.name for part in manifest.parts}:
        return None
    return FIRMWARE_DIST / name


def load_config() -> DeviceConfig:
    saved = settings_store.load_all().get(_SETTINGS_KEY)
    if saved is None:
        return DeviceConfig(backend_url=settings.public_base_url.rstrip("/"))
    return DeviceConfig.model_validate_json(saved)


def save_config(config: DeviceConfig) -> None:
    settings_store.set_many({_SETTINGS_KEY: json.dumps(config.model_dump())})


def encode_config(config: DeviceConfig) -> bytes:
    """The config partition's contents (layout in device_config.h)."""
    strings = [config.backend_url, config.token()]
    for network in config.networks:
        strings += [network.ssid, network.password]
    payload = b"".join(s.encode() + b"\0" for s in strings)
    data = b"TDC1" + struct.pack("<II", len(payload), zlib.crc32(payload)) + payload
    return data + b"\xff" * (-len(data) % 4)  # flash writes are 4-byte aligned
