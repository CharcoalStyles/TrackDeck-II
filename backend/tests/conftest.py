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
