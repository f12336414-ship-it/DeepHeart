"""Run the existing offline relay fixture, then read its result through the CLI."""

import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


with TemporaryDirectory(prefix="fb-blog-") as directory:
    root = Path(directory)
    case = "tests/test_relay.py::test_relay_restarts_with_fresh_reviewer_then_returns_to_coder_session"
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", case, "--basetemp", str(root / "t")],
        check=True,
    )
    # pytest chooses a fresh directory for the case. Find its saved task.
    state = next((root / "t").rglob("checkpoints.sqlite")).parent
    cli = [sys.executable, "-m", "deepheart", "--state-dir", str(state)]
    report = json.loads(subprocess.check_output([*cli, "status", "relay"]))
    for hop in report["trace"]:
        print(hop["role"], hop["outcome"])
    print(report["status"], report["last_test_returncode"])

    patch = root / "answer.patch"
    subprocess.run([*cli, "export", "relay", "--output", str(patch)], check=True)
    repo = state.parent / "source repository"
    subprocess.run(["git", "apply", "--check", str(patch)], cwd=repo, check=True)
    print(patch.read_text(encoding="utf-8"))
