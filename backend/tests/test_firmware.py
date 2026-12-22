import ctypes
import io
import json
import shutil
import subprocess
import zipfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import main
from agent.settings import settings
from routes import firmware as firmware_routes
from utils import firmware, settings_store

AUTH = {"auth": "test-token"}
COMPONENT = Path(__file__).resolve().parents[2] / "firmware" / "components" / "device_config"
SETTINGS = {
    "backend_url": "https://deck.example.com/",
    "networks": [{"ssid": "Home", "password": "correct horse"}],
}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("API_TOKEN", "test-token")
    monkeypatch.setattr(settings, "public_base_url", "https://deck.example.com/")
    monkeypatch.setattr(firmware, "FIRMWARE_DIST", tmp_path / "dist")
    monkeypatch.setattr(firmware, "CAN_DOWNLOAD", True)
    settings_store.init_db()
    return TestClient(main.app)  # not entered, so no scheduler or model calls start


def build_firmware():
    dist = firmware.FIRMWARE_DIST
    dist.mkdir()
    (dist / "app.bin").write_bytes(b"app")
    (dist / "manifest.json").write_text(
        json.dumps({"version": "1.2.3", "config_offset": 0x400000, "parts": [{"name": "app.bin", "offset": 0x10000}]})
    )


def test_needs_a_login(client):
    assert client.get("/admin/firmware").status_code == 401
    assert client.get("/admin/firmware/config.bin").status_code == 401
    assert client.get("/admin/firmware/parts/app.bin").status_code == 401
    assert client.put("/admin/firmware/settings", json=SETTINGS).status_code == 401


def test_nothing_built_or_saved_yet(client):
    info = client.get("/admin/firmware", headers=AUTH).json()
    assert info["version"] is None and info["parts"] == [] and info["networks"] == []
    assert info["backend_url"] == "https://deck.example.com"  # suggested from the public base URL
    assert client.get("/admin/firmware/config.bin", headers=AUTH).status_code == 409


def test_serves_only_the_files_in_the_manifest(client):
    build_firmware()
    (firmware.FIRMWARE_DIST / "other.bin").write_bytes(b"x")
    assert client.get("/admin/firmware", headers=AUTH).json()["version"] == "1.2.3"
    assert client.get("/admin/firmware/parts/app.bin", headers=AUTH).content == b"app"
    for name in ("other.bin", "manifest.json"):
        assert client.get(f"/admin/firmware/parts/{name}", headers=AUTH).status_code == 404


def test_download_replaces_the_local_build(client, monkeypatch):
    build_firmware()
    manifest = {"version": "2.0.0", "config_offset": 0x400000, "parts": [{"name": "app.bin", "offset": 0x10000}]}
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("manifest.json", json.dumps(manifest))
        z.writestr("app.bin", b"new")
    answers = [httpx.Response(200, content=archive.getvalue()), httpx.Response(404)]
    monkeypatch.setattr(
        firmware.httpx, "get", lambda url, **kw: setattr(r := answers.pop(0), "request", httpx.Request("GET", url)) or r
    )
    assert client.post("/admin/firmware/download", headers=AUTH).json()["version"] == "2.0.0"
    assert client.get("/admin/firmware/parts/app.bin", headers=AUTH).content == b"new"
    # Nothing published: say so and keep the build we have.
    missing = client.post("/admin/firmware/download", headers=AUTH)
    assert missing.status_code == 502 and "published" in missing.json()["detail"]
    assert client.get("/admin/firmware", headers=AUTH).json()["version"] == "2.0.0"
    monkeypatch.setattr(firmware, "CAN_DOWNLOAD", False)
    assert client.post("/admin/firmware/download", headers=AUTH).status_code == 409


def test_saved_secrets_stay_on_the_server(client):
    saved = client.put("/admin/firmware/settings", headers=AUTH, json=SETTINGS | {"api_token": "other-token"})
    assert saved.status_code == 200
    assert saved.json()["custom_token_set"] is True and saved.json()["networks"] == [{"ssid": "Home"}]
    assert "correct horse" not in saved.text and "other-token" not in saved.text

    # Leaving the password and token out keeps them, and a new network needs one.
    kept = {"backend_url": "http://10.0.0.5:8000", "networks": [{"ssid": "Home"}]}
    assert client.put("/admin/firmware/settings", headers=AUTH, json=kept).status_code == 200
    config = firmware.load_config()
    assert config.networks[0].password == "correct horse" and config.token() == "other-token"
    kept["networks"].append({"ssid": "Work"})
    refused = client.put("/admin/firmware/settings", headers=AUTH, json=kept)
    assert refused.status_code == 422 and "Work" in refused.json()["detail"]

    # A blank token goes back to this server's own.
    client.put("/admin/firmware/settings", headers=AUTH, json=SETTINGS | {"api_token": ""})
    assert firmware.load_config().token() == "test-token"


@pytest.mark.parametrize(
    "change",
    [
        {"backend_url": "deck.example.com"},
        {"backend_url": "http://localhost:8000"},
        {"backend_url": "https://" + "a" * 130},
        {"networks": []},
        {"networks": [{"ssid": "x" * 33, "password": "correct horse"}]},
        {"networks": [{"ssid": "Home", "password": "short"}]},
        {"networks": [{"ssid": f"n{i}", "password": "correct horse"} for i in range(9)]},
    ],
)
def test_rejects_settings_the_device_could_not_use(client, change):
    assert client.put("/admin/firmware/settings", headers=AUTH, json=SETTINGS | change).status_code == 422


def test_check_reports_a_refused_token(client, monkeypatch):
    seen = []

    def answer(request):
        seen.append((str(request.url), request.headers["auth"]))
        return httpx.Response(200 if request.headers["auth"] == "right" else 401)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        firmware_routes.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **kw)
    )
    client.put("/admin/firmware/settings", headers=AUTH, json=SETTINGS)
    refused = client.post("/admin/firmware/check", headers=AUTH).json()
    assert refused["ok"] is False and "refused the token" in refused["message"]
    client.put("/admin/firmware/settings", headers=AUTH, json=SETTINGS | {"api_token": "right"})
    assert client.post("/admin/firmware/check", headers=AUTH).json()["ok"] is True
    assert seen[0] == ("https://deck.example.com/admin/device", "test-token")


class _Network(ctypes.Structure):
    _fields_ = [("ssid", ctypes.c_char * 33), ("password", ctypes.c_char * 65)]


class _Config(ctypes.Structure):
    _fields_ = [
        ("backend_url", ctypes.c_char * 129),
        ("api_token", ctypes.c_char * 129),
        ("networks", _Network * firmware.MAX_NETWORKS),
        ("network_count", ctypes.c_size_t),
    ]


@pytest.mark.skipif(shutil.which("cc") is None, reason="needs a C compiler")
def test_the_firmware_reads_what_the_backend_writes(tmp_path):
    lib_path = tmp_path / "device_config.so"
    subprocess.run(
        ["cc", "-Wall", "-Wextra", "-Werror", "-shared", "-fPIC", "-o", lib_path, COMPONENT / "device_config.c"],
        check=True,
    )
    lib = ctypes.CDLL(str(lib_path))
    lib.device_config_parse.restype = ctypes.c_bool

    def parse(data: bytes):
        # As on the device: the start of the partition, the rest erased.
        data = data.ljust(1100, b"\xff")
        out = _Config()
        return out if lib.device_config_parse(data, ctypes.c_size_t(len(data)), ctypes.byref(out)) else None

    # Every field at its longest, so a buffer that shrinks on either side fails.
    longest = firmware.DeviceConfig(
        backend_url="https://" + "u" * (firmware.MAX_URL_BYTES - 8),
        api_token="t" * firmware.MAX_TOKEN_BYTES,
        networks=[
            firmware.WifiNetwork(ssid=f"é{i}".ljust(firmware.MAX_SSID_BYTES - 1, "s"), password="a" * 64)
            for i in range(firmware.MAX_NETWORKS)
        ],
    )
    data = firmware.encode_config(longest)
    parsed = parse(data)
    assert parsed.backend_url.decode() == longest.backend_url
    assert parsed.api_token.decode() == longest.api_token
    assert [
        (n.ssid.decode(), n.password.decode()) for n in parsed.networks[: parsed.network_count]
    ] == [(n.ssid, n.password) for n in longest.networks]

    damaged = bytearray(data)
    damaged[40] ^= 1
    assert parse(bytes(damaged)) is None
    assert parse(b"") is None  # never flashed
    assert parse(firmware.encode_config(firmware.DeviceConfig(backend_url="http://x", api_token="t"))) is None
