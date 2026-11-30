import json
import os
from pathlib import Path
import shutil

import pytest

from deepheart.capabilities.browser import browser


NOTE = "https://www.xiaohongshu.com/explore/68e123abc456def123abc456"


def test_verified_xiaohongshu_result_keeps_note_link_only():
    evidence = {"title": "  一座桥的故事  ", "url": NOTE + "?xsec_token=a%2Bb%3D&xsec_source=pc_feed&tracking=drop#footer"}
    card = {"title": "一座桥的故事", "url": NOTE + "?xsec_token=a%2Bb%3D&xsec_source=pc_feed"}
    assert browser.verified_xiaohongshu_card(evidence) == card
    proof = {"status": "completed", "detail_status": "opened"}
    assert browser.verified_xiaohongshu_note({**proof, **evidence}) == {**proof, **card}
    with pytest.raises(ValueError):
        browser.verified_xiaohongshu_note({"status": "completed", **evidence})
    for uri in ("https://evil.test/", NOTE.replace(".com", ".com.evil.test"), NOTE + "/comments", NOTE.replace("www", "user@www")):
        with pytest.raises(ValueError):
            browser.verified_xiaohongshu_note({**proof, "title": "无效", "url": uri})


@pytest.mark.parametrize(("page_type", "status"), [
    ("feed", "completed"), ("tab", "completed"), ("different_title", "unavailable"), ("different_id", "unavailable"),
    ("restricted", "access_restricted"), ("login", "login_required"), ("verify", "verification_required"),
    ("manual_login", "completed"), ("cancel_login", "cancelled"),
    ("list", "completed"), ("list_restricted", "access_restricted"),
])
def test_read_official_page_with_real_playwright(tmp_path, monkeypatch, page_type, status):
    driver = os.getenv("DEEPHEART_TEST_PLAYWRIGHT_DIR") or os.getenv("DEEPHEART_PLAYWRIGHT_DIR")
    executable = os.getenv("DEEPHEART_TEST_CHROMIUM_BIN") or os.getenv("DEEPHEART_CHROMIUM_BIN")
    if not driver or not executable or not shutil.which("node"):
        pytest.skip("requires Playwright and Chromium")
    fixture = tmp_path / "driver"
    fixture.mkdir()
    (fixture / "package.json").write_text(json.dumps({"name": "playwright-core", "main": "index.cjs"}))
    (fixture / "index.cjs").write_text("""
const { chromium } = require(process.env.DEEPHEART_XHS_REAL_DRIVER);
const fs = require('node:fs');
exports.chromium = {
  async launchPersistentContext(profile, options) {
    const mode = process.env.DEEPHEART_XHS_FIXTURE;
    if (options.headless === ['manual_login', 'cancel_login'].includes(mode)) throw Error('Unexpected browser mode');
    // In CI the fixture renders the same official-login flow without opening a desktop window.
    const context = await chromium.launchPersistentContext(profile, {
      ...options, headless:true, proxy:{server:'http://127.0.0.1:1'}, args:['--disable-background-networking']
    });
    fs.writeFileSync(process.env.DEEPHEART_XHS_PROFILE_RECORD, profile);
    await context.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.origin !== 'https://www.xiaohongshu.com') return route.abort();
      const detail = '/explore/68e123abc456def123abc456';
      let body;
      if (url.pathname === '/explore') {
        if (mode === 'login') body = '<div role="dialog"><p>请先登录</p><p>扫码登录</p></div>';
        else if (mode === 'cancel_login') {
          body = '<div role="dialog">请先登录</div>';
          fs.writeFileSync(process.env.DEEPHEART_XHS_CANCEL_MARK, 'ready');
        } else if (mode === 'manual_login' && !url.search) {
          body = '<div role="dialog">扫码登录</div><script>setTimeout(() => location.assign("/explore?fixture=yes"),1100)</script>';
        }
        else if (mode === 'verify') body = '<h1>安全验证</h1>';
        else if (mode === 'list_restricted') body = '<h1>安全限制</h1>';
        else {
          const target = mode === 'tab' ? 'target="_blank"' : '';
          body = '<section class="note-item" style="display:none"><a href="/explore/aaaaaaaaaaaaaaaaaaaaaaaa">隐藏</a><span class="title">隐藏</span></section>'
            + '<section class="note-item"><a class="cover" ' + target + ' href="' + detail + '?xsec_token=sample">封面</a><a class="title">一座桥的故事</a></section>';
          if (mode === 'list') body += '<section class="note-item"><a href="' + detail + '">封面</a><h2>重复卡片</h2></section>'
            + '<section class="note-item"><a href="/explore/bbbbbbbbbbbbbbbbbbbbbbbb">封面</a><h2>第二篇笔记</h2></section>';
        }
      } else if (url.pathname === detail && mode === 'restricted') {
        body = '<script>location.replace("/website-login/error")</script>';
      } else if (url.pathname === '/website-login/error') {
        body = '<h1>安全限制</h1><p>IP at risk. Switch to a secure network and retry.</p><p>300012</p>';
      } else if (url.pathname === detail && mode === 'different_id') {
        body = '<script>location.replace("/explore/aaaaaaaaaaaaaaaaaaaaaaaa")</script>';
      } else if (url.pathname.startsWith('/explore/')) {
        if (mode === 'list') fs.writeFileSync(process.env.DEEPHEART_XHS_CANCEL_MARK, 'opened detail');
        body = '<div id="detail-title">' + (mode === 'different_title' ? '另一篇' : '一座桥的故事') + '</div>';
      } else return route.abort();
      return route.fulfill({contentType: 'text/html; charset=utf-8', body});
    });
    return context;
  }
};""", encoding="utf-8")
    monkeypatch.setenv("DEEPHEART_XHS_REAL_DRIVER", driver)
    monkeypatch.setenv("DEEPHEART_PLAYWRIGHT_DIR", str(fixture))
    monkeypatch.setenv("DEEPHEART_XHS_FIXTURE", page_type)
    profile_record = tmp_path / "profile-path.txt"
    monkeypatch.setenv("DEEPHEART_XHS_PROFILE_RECORD", str(profile_record))
    cancel_mark = tmp_path / "cancel"
    monkeypatch.setenv("DEEPHEART_XHS_CANCEL_MARK", str(cancel_mark))
    result = browser.read_xiaohongshu_note(
        tmp_path / "state", Path(executable), headed=page_type in ("manual_login", "cancel_login"),
        cancelled=cancel_mark.exists if page_type == "cancel_login" else None,
        **({"feed_limit": 2} if page_type.startswith("list") else {}),
    )
    assert result["status"] == status, result
    card = {"title": "一座桥的故事", "url": NOTE + "?xsec_token=sample"}
    if page_type == "list":
        assert not cancel_mark.exists()
        assert result == {"status": "completed", "cards": [
            card, {"title": "第二篇笔记", "url": "https://www.xiaohongshu.com/explore/bbbbbbbbbbbbbbbbbbbbbbbb"}]}
    elif status == "completed":
        assert result == {"status": "completed", "detail_status": "opened", **card}
    else:
        assert not result.get("title") and not result.get("url")
        if page_type in ("restricted", "different_title", "different_id"):
            assert result["observed_card"] == card
        if page_type == "restricted":
            assert result["reason_code"] == "300012"
    assert not Path(profile_record.read_text(encoding="utf-8")).exists()
