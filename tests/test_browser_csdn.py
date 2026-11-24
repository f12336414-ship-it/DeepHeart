import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from deepheart.capabilities.browser import browser as browser_service
from deepheart.entrypoints.cli import main


_FIXTURE = r"""
const fs = require('node:fs');
const { setTimeout: delay } = require('node:timers/promises');
const { chromium } = require(process.env.DEEPHEART_TEST_PLAYWRIGHT_DIR);
const mode = process.env.DEEPHEART_TEST_CSDN_MODE;
exports.chromium = {
  async launchPersistentContext(profile, options) {
    if (!options.headless) throw new Error('CSDN should use a headless browser');
    const context = await chromium.launchPersistentContext(profile, {
      ...options, proxy: {server: 'http://127.0.0.1:1'},
      args: ['--disable-background-networking', '--disable-component-update', '--disable-sync'],
    });
    await context.route('**/*', async route => {
        const url = new URL(route.request().url());
        if (url.href === 'https://so.csdn.net/') {
          const release = process.env.DEEPHEART_TEST_CSDN_RELEASE;
          if (release) {
            const deadline = Date.now() + 20000;
            while (!fs.existsSync(release) && Date.now() < deadline && context.pages().length) await delay(30);
          }
          const target = mode === 'new-tab' ? 'target="_blank"' : '';
          return route.fulfill({ contentType: 'text/html; charset=utf-8', body: `
             <form action="/so/search" ${target}><input type="search" name="q"></form>` }).catch(() => {});
        }
        if (url.origin === 'https://so.csdn.net' && url.pathname === '/so/search'
            && url.searchParams.get('q') === 'Python 异步') {
          const submitted = process.env.DEEPHEART_TEST_CSDN_SUBMITTED;
          if (submitted) fs.writeFileSync(submitted, 'submitted');
          return route.fulfill({ contentType: 'text/html; charset=utf-8', body: `
             <h2><a href="https://blog.csdn.net.example.test/a/article/details/12">Wrong domain</a></h2>
             <h2><a href="https://blog.csdn.net/demo/article/details/34?from=search">Actual result title</a></h2>` });
        }
        if (url.href === 'https://blog.csdn.net/demo/article/details/34?from=search') {
          const body = mode === 'verification' ? '<title>安全验证</title>' : '<h1>可见文章标题</h1>';
          return route.fulfill({ contentType: 'text/html; charset=utf-8', body });
        }
        return route.abort();
    });
    const ready = process.env.DEEPHEART_TEST_CSDN_READY;
    if (ready) {
      fs.writeFileSync(`${ready}.pending`, JSON.stringify({ profile }));
      fs.renameSync(`${ready}.pending`, ready);
    }
    if (mode === 'driver-crash') process.kill(process.pid, 'SIGKILL');
    if (mode === 'hang') await new Promise(() => {});
    return context;
  },
};
"""


@pytest.fixture
def csdn_browser(tmp_path, monkeypatch):
    browser = os.getenv("DEEPHEART_TEST_CHROMIUM_BIN")
    if not browser or not os.getenv("DEEPHEART_TEST_PLAYWRIGHT_DIR") or not shutil.which("node"):
        pytest.skip("Set DEEPHEART_TEST_PLAYWRIGHT_DIR and DEEPHEART_TEST_CHROMIUM_BIN for the Playwright fixture")
    driver = tmp_path / "driver"
    driver.mkdir()
    (driver / "package.json").write_text('{"name":"playwright-core"}', encoding="utf-8")
    (driver / "index.js").write_text(_FIXTURE, encoding="utf-8")
    monkeypatch.setenv("DEEPHEART_PLAYWRIGHT_DIR", str(driver))
    monkeypatch.setenv("DEEPHEART_ATTENDED_BROWSER", browser)
    return browser


def _search_command(state):
    return ["--state-dir", str(state), "web", "search-csdn", "Python 异步"]


@pytest.mark.parametrize("mode", ["same-tab", "new-tab", "verification"])
def test_search_csdn_cli_with_playwright(tmp_path, monkeypatch, capsys, csdn_browser, mode):
    monkeypatch.setenv("DEEPHEART_TEST_CSDN_MODE", mode)
    state = tmp_path / "state"
    arguments = _search_command(state)
    if mode == "same-tab":
        arguments.extend(["--browser-executable", csdn_browser])
    assert main(arguments) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["query"] == "Python 异步" and result["status"] == "completed"
    assert result["url"] == "https://blog.csdn.net/demo/article/details/34"
    if mode == "verification":
        assert result["title"] == "Actual result title"
        assert result["article_status"] == "verification_required" and result["source"] == "search_result"
    else:
        assert result["title"] == "可见文章标题"
        assert result["article_status"] == "opened" and result["source"] == "article_h1"


def _wait_for(condition, *, timeout=12):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert condition()


def _browser_run(state, work):
    work.mkdir()
    ready, release, submitted = (work / name for name in ("ready", "release", "submitted"))
    env = {**os.environ, "DEEPHEART_TEST_CSDN_MODE": "same-tab", "DEEPHEART_TEST_CSDN_READY": str(ready),
           "DEEPHEART_TEST_CSDN_RELEASE": str(release), "DEEPHEART_TEST_CSDN_SUBMITTED": str(submitted)}
    process = subprocess.Popen([sys.executable, "-I", "-m", "deepheart", *_search_command(state)],
                               env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
    return process, ready, release, submitted


def test_controller_death_stops_search_and_leaves_active_neighbor_intact(tmp_path, csdn_browser):
    state = tmp_path / "state"
    first, first_ready, first_release, first_submitted = _browser_run(state, tmp_path / "first")
    neighbor, neighbor_ready, neighbor_release, neighbor_submitted = _browser_run(state, tmp_path / "neighbor")
    try:
        _wait_for(lambda: first_ready.is_file() and neighbor_ready.is_file())
        first_profile = Path(json.loads(first_ready.read_text(encoding="utf-8"))["profile"])
        neighbor_profile = Path(json.loads(neighbor_ready.read_text(encoding="utf-8"))["profile"])
        assert first_profile.is_dir() and neighbor_profile.is_dir() and first_profile != neighbor_profile
        first.kill()
        first.communicate(timeout=5)
        _wait_for(lambda: not first_profile.parent.exists(), timeout=7)
        assert neighbor.poll() is None and neighbor_profile.is_dir()
        first_release.touch()
        assert not first_submitted.exists()
        neighbor_release.touch()
        out, err = neighbor.communicate(timeout=12)
        assert neighbor.returncode == 0, err
        assert json.loads(out)["title"] == "可见文章标题" and neighbor_submitted.is_file()
        assert not neighbor_profile.parent.exists()
    finally:
        for process, release in ((first, first_release), (neighbor, neighbor_release)):
            release.touch()
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)


@pytest.mark.parametrize(("mode", "status"), [("driver-crash", "unavailable"), ("hang", "expired")])
def test_failed_driver_cleans_owned_browser_and_search_can_retry(tmp_path, monkeypatch, capsys, csdn_browser, mode, status):
    state, ready = tmp_path / "state", tmp_path / "ready"
    monkeypatch.setenv("DEEPHEART_TEST_CSDN_READY", str(ready))
    monkeypatch.setenv("DEEPHEART_TEST_CSDN_MODE", mode)
    with monkeypatch.context() as patch:
        if mode == "hang":
            patch.setattr(browser_service, "_CSDN_RUN_SECONDS", 8)
        assert main(_search_command(state)) == 1
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["status"] == status and "cleanup_pending" not in result
    assert not captured.err
    profile = Path(json.loads(ready.read_text(encoding="utf-8"))["profile"])
    assert not profile.parent.exists()
    monkeypatch.setenv("DEEPHEART_TEST_CSDN_MODE", "same-tab")
    assert main(_search_command(state)) == 0
    assert json.loads(capsys.readouterr().out)["title"] == "可见文章标题"


def test_csdn_url_allowlist_and_route_filter():
    script_file = Path(browser_service.__file__).with_name("csdn_search.cjs")
    source = script_file.read_text(encoding="utf-8")
    check = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const match = src.match(/function isAllowedCsdnUrl[\s\S]*?\n\}/);
assert.ok(match);
const isAllowedCsdnUrl = vm.runInNewContext(`(${match[0]})`, { URL });
assert.equal(isAllowedCsdnUrl('https://so.csdn.net/so/search?q=x'), true);
assert.equal(isAllowedCsdnUrl('https://blog.csdn.net/user/article/details/1'), true);
assert.equal(isAllowedCsdnUrl('https://img-home.csdnimg.cn/a.png'), true);
assert.equal(isAllowedCsdnUrl('http://blog.csdn.net/user/article/details/1'), false);
assert.equal(isAllowedCsdnUrl('https://evil.example.com/blog.csdn.net'), false);
assert.equal(isAllowedCsdnUrl('https://u:p@blog.csdn.net/a'), false);
assert.equal(isAllowedCsdnUrl('https://blog.csdn.net:8443/a'), false);
"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to verify CSDN URL allowlist logic")
    subprocess.run([node, "-e", check, str(script_file)], check=True, timeout=10)
