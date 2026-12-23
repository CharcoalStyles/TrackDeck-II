import os

# main.py refuses to import without real-looking secrets. Test-only values,
# set before anything imports main; a developer's own environment wins.
os.environ.setdefault("API_TOKEN", "test-token")
os.environ.setdefault("DASHBOARD_PASSWORD", "test-dashboard-password")
os.environ.setdefault("SESSION_SECRET_KEY", "test-session-secret-key")

import freezegun

# freezegun walks every loaded module's attributes when a test freezes time,
# which trips transformers' lazy submodule imports (a NameError from an
# optional vision dependency) once anything has imported it.
freezegun.configure(extend_ignore_list=["transformers"])

import pytest

from utils import db


@pytest.fixture(autouse=True)
def app_db(monkeypatch, tmp_path):
    """Every test gets its own app.db path, so none can touch a real one.
    Nothing creates the file until a store's init_db() runs."""
    path = tmp_path / "app.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    return path
