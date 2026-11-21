import json
import os
import shutil

import pytest

from fastbot.cli import main


_FIXTURE = r"""
const { chromium } = require(process.env.FASTBOT_TEST_PLAYWRIGHT_DIR);
const mode = process.env.FASTBOT_TEST_CSDN_MODE;
exports.chromium = {
  async launch(options) {
    if (!options.headless) throw new Error('CSDN should use a headless browser');
    const browser = await chromium.launch(options);
    const newContext = browser.newContext.bind(browser);
    browser.newContext = async options => {
      const context = await newContext(options);
      await context.route('**/*', route => {
        const url = new URL(route.request().url());
        if (url.href === 'https://so.csdn.net/') {
          const target = mode === 'new-tab' ? 'target="_blank"' : '';
          return route.fulfill({ contentType: 'text/html; charset=utf-8', body: `
             <form action="/so/search" ${target}><input type="search" name="q"></form>` });
        }
        if (url.origin === 'https://so.csdn.net' && url.pathname === '/so/search'
            && url.searchParams.get('q') === 'Python 异步') {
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
      return context;
    };
    return browser;
  },
};
"""


@pytest.mark.parametrize("mode", ["same-tab", "new-tab", "verification"])
def test_search_csdn_cli_with_playwright(tmp_path, monkeypatch, capsys, mode):
    browser = os.getenv("FASTBOT_TEST_CHROMIUM_BIN")
    if not browser or not os.getenv("FASTBOT_TEST_PLAYWRIGHT_DIR") or not shutil.which("node"):
        pytest.skip("Set FASTBOT_TEST_PLAYWRIGHT_DIR and FASTBOT_TEST_CHROMIUM_BIN for the Playwright fixture")
    driver = tmp_path / "driver"
    driver.mkdir()
    (driver / "package.json").write_text('{"name":"playwright-core"}', encoding="utf-8")
    (driver / "index.js").write_text(_FIXTURE, encoding="utf-8")
    monkeypatch.setenv("FASTBOT_PLAYWRIGHT_DIR", str(driver))
    monkeypatch.setenv("FASTBOT_ATTENDED_BROWSER", browser)
    monkeypatch.setenv("FASTBOT_TEST_CSDN_MODE", mode)
    state = tmp_path / "state"
    arguments = ["--state-dir", str(state), "web", "search-csdn", "Python 异步"]
    if mode == "same-tab":
        arguments.extend(["--browser-executable", browser])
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
