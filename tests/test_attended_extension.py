import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is required to run the offline extension fixture")
@pytest.mark.parametrize("scenario", [
    "normal", "duplicate", "offline", "busy", "lost-reply", "rejected", "offline-limit", "expired", "closed", "rebound",
])
def test_automatic_opened_receipt(scenario):
    fixture = Path(__file__).with_name("attended_extension_fixture.cjs")
    extension = fixture.parents[1] / "src" / "fastbot" / "attended_extension"
    subprocess.run(["node", str(fixture), str(extension), "--opened-fixture", scenario], check=True, timeout=10)
