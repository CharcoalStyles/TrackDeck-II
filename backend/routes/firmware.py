"""
routes/firmware.py
------------------
Backs the Admin page's firmware card, which flashes the device from the
browser over USB (Web Serial). The browser fetches the firmware parts and the
encoded device settings from here and writes them itself; this server never
touches the device.
"""
from __future__ import annotations

import asyncio
import re
from typing import Annotated
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse
from pydantic import AfterValidator, BaseModel, Field

import auth
from utils import firmware

router = APIRouter(prefix="/admin/firmware", dependencies=[Depends(auth.require_session_or_token)])


def _backend_url(value: str) -> str:
    value = value.strip().rstrip("/")
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("The server address must start with http:// or https://")
    if parts.hostname in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("The device can’t reach “localhost”. Use the server’s name or network address.")
    if len(value.encode()) > firmware.MAX_URL_BYTES or "\0" in value:
        raise ValueError("The server address is too long.")
    return value


def _api_token(value: str) -> str:
    value = value.strip()
    if len(value.encode()) > firmware.MAX_TOKEN_BYTES or not value.isascii() or not value.isprintable():
        raise ValueError("That doesn’t look like a device token.")
    return value


def _ssid(value: str) -> str:
    if not value or len(value.encode()) > firmware.MAX_SSID_BYTES or "\0" in value:
        raise ValueError("A Wi-Fi name must be 1 to 32 characters.")
    return value


def _password(value: str) -> str:
    # WPA2's own limits; the firmware refuses anything weaker, open networks included.
    if not re.fullmatch(r"[ -~]{8,63}|[0-9A-Fa-f]{64}", value):
        raise ValueError("A Wi-Fi password must be 8 to 63 characters.")
    return value


class FirmwareNetwork(BaseModel):
    ssid: str


class FirmwareInfo(BaseModel):
    # None (and no parts) when no firmware has been built.
    version: str | None
    config_offset: int | None
    parts: list[firmware.FirmwarePart]
    # Whether /download can fetch a newer build (local dev, not Docker).
    can_download: bool
    backend_url: str
    # Whether a token for another server is saved. The token is never sent back.
    custom_token_set: bool
    # Passwords are never sent back.
    networks: list[FirmwareNetwork]


class NetworkUpdate(BaseModel):
    ssid: Annotated[str, AfterValidator(_ssid)]
    # Omitted or null keeps the password saved for this ssid.
    password: Annotated[str, AfterValidator(_password)] | None = None


class FirmwareSettingsUpdate(BaseModel):
    backend_url: Annotated[str, AfterValidator(_backend_url)]
    # Null keeps the saved one; "" goes back to this server's own API_TOKEN.
    api_token: Annotated[str, AfterValidator(_api_token)] | None = None
    networks: Annotated[list[NetworkUpdate], Field(min_length=1, max_length=firmware.MAX_NETWORKS)]


class ServerCheck(BaseModel):
    ok: bool
    message: str


def _info() -> FirmwareInfo:
    manifest = firmware.load_manifest()
    config = firmware.load_config()
    return FirmwareInfo(
        version=manifest.version if manifest else None,
        config_offset=manifest.config_offset if manifest else None,
        parts=manifest.parts if manifest else [],
        can_download=firmware.CAN_DOWNLOAD,
        backend_url=config.backend_url,
        custom_token_set=bool(config.api_token),
        networks=[FirmwareNetwork(ssid=n.ssid) for n in config.networks],
    )


@router.get("", response_model=FirmwareInfo)
async def get_firmware():
    return await asyncio.to_thread(_info)


@router.post("/download", response_model=FirmwareInfo)
async def download_firmware():
    if not firmware.CAN_DOWNLOAD:
        raise HTTPException(status_code=409, detail="This server uses the firmware built into its Docker image.")
    try:
        await asyncio.to_thread(firmware.download)
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            raise HTTPException(status_code=502, detail="GitHub hasn’t published a firmware build yet.")
        raise HTTPException(status_code=502, detail=f"GitHub answered with {e.response.status_code}.")
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Couldn’t reach GitHub: {e or type(e).__name__}")
    return await asyncio.to_thread(_info)


@router.put("/settings", response_model=FirmwareInfo)
async def save_firmware_settings(update: FirmwareSettingsUpdate):
    saved = await asyncio.to_thread(firmware.load_config)
    passwords = {n.ssid: n.password for n in saved.networks}
    networks = []
    for network in update.networks:
        password = network.password or passwords.get(network.ssid)
        if password is None:
            raise HTTPException(status_code=422, detail=f"Enter the password for “{network.ssid}”.")
        networks.append(firmware.WifiNetwork(ssid=network.ssid, password=password))
    config = firmware.DeviceConfig(
        backend_url=update.backend_url,
        api_token=saved.api_token if update.api_token is None else update.api_token,
        networks=networks,
    )
    await asyncio.to_thread(firmware.save_config, config)
    return await asyncio.to_thread(_info)


@router.post("/check", response_model=ServerCheck)
async def check_server():
    """Try the saved address and token the way the device will. A wrong token
    is otherwise invisible: the device just never syncs. Advisory only, since
    this server's view of the network isn't the device's."""
    config = await asyncio.to_thread(firmware.load_config)
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(f"{config.backend_url}/admin/device", headers={"auth": config.token()})
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        return ServerCheck(ok=False, message=f"Couldn’t reach {config.backend_url} from here: {e or type(e).__name__}")
    if response.status_code == 200:
        return ServerCheck(ok=True, message="The server answered and accepted the token.")
    if response.status_code == 401:
        return ServerCheck(
            ok=False,
            message="That server refused the token. If it isn’t this one, tick the box and paste the API_TOKEN "
            "from its .env file.",
        )
    return ServerCheck(ok=False, message=f"{config.backend_url} answered with {response.status_code}. Is it TrackDeck?")


@router.get("/parts/{name}", response_class=FileResponse)
async def get_part(name: str):
    path = await asyncio.to_thread(firmware.part_path, name)
    if path is None:
        raise HTTPException(status_code=404, detail="Unknown firmware file")
    # Same names from build to build, so never reuse a copy unchecked.
    return FileResponse(path, media_type="application/octet-stream", headers={"Cache-Control": "no-cache"})


@router.get("/config.bin", response_class=Response)
async def get_config():
    """The device's settings, ready to flash. Holds the wifi passwords."""
    config = await asyncio.to_thread(firmware.load_config)
    if not config.backend_url or not config.networks:
        raise HTTPException(status_code=409, detail="Save the device settings first.")
    return Response(
        firmware.encode_config(config),
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )
