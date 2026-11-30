"""Opt-in actual Chromium acceptance. Both servers and databases are disposable."""
import os
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, closing
from pathlib import Path
from urllib.request import urlopen

import pytest


def _port():
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.skipif(not os.getenv("DEEPHEART_TEST_PLAYWRIGHT_DIR") or not os.getenv("DEEPHEART_TEST_BROWSER"),
                    reason="requires local Chromium and Playwright")
def test_three_real_browser_accounts_and_local_console(tmp_path):
    pytest.importorskip("django")
    public_port, local_port = _port(), _port()
    portal = f"http://localhost:{public_port}"
    local = f"http://127.0.0.1:{local_port}"
    env = {**os.environ, "DEEPHEART_COMMUNITY_URL": portal, "DEEPHEART_LOCAL_CONSOLE_URL": local,
           "DEEPHEART_COMMUNITY_STATE": str(tmp_path / "community")}
    with ExitStack() as stack:
        for args, url in [(["deepheart.entrypoints.community.server", "--port", str(public_port)], portal),
                          (["deepheart", "--state-dir", str(tmp_path / "console"), "ui", "--port", str(local_port)], local)]:
            process = subprocess.Popen([sys.executable, "-m", *args], env=env)
            def stop(p=process):
                p.terminate()
                p.wait(timeout=15)
            stack.callback(stop)
            for _ in range(150):
                assert process.poll() is None, "test server exited before becoming ready"
                try:
                    with urlopen(url, timeout=1) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(.2)
            else:
                pytest.fail("test server did not start")
        subprocess.run(["node", str(Path(__file__).with_name("community_browser.cjs")), portal, local],
                       env=env, check=True, timeout=150)
