#!/usr/bin/env node
'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const crypto = require('node:crypto');
const { setTimeout: delay } = require('node:timers/promises');

const DEFAULT_UA =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';

function parseArgs(argv) {
  const args = {
    mode: 'check',
    title: '',
    content: '',
    contentFile: '',
    tags: '',
    summary: '',
    url: '',
    articleId: '',
    comment: '',
    limit: 10,
    minChars: 0,
    dryRun: false,
    force: false,
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--mode' && argv[i + 1]) args.mode = String(argv[++i]).trim();
    else if (a === '--title' && argv[i + 1] !== undefined) args.title = String(argv[++i]);
    else if (a === '--content' && argv[i + 1] !== undefined) args.content = String(argv[++i]);
    else if (a === '--content-file' && argv[i + 1]) args.contentFile = String(argv[++i]);
    else if (a === '--tags' && argv[i + 1] !== undefined) args.tags = String(argv[++i]);
    else if (a === '--summary' && argv[i + 1] !== undefined) args.summary = String(argv[++i]);
    else if (a === '--url' && argv[i + 1]) args.url = String(argv[++i]);
    else if (a === '--article-id' && argv[i + 1]) args.articleId = String(argv[++i]);
    else if (a === '--comment' && argv[i + 1] !== undefined) args.comment = String(argv[++i]);
    else if (a === '--limit' && argv[i + 1]) args.limit = Math.max(1, Math.min(30, Number(argv[++i]) || 10));
    else if (a === '--min-chars' && argv[i + 1]) args.minChars = Math.max(0, Number(argv[++i]) || 0);
    else if (a === '--dry-run') args.dryRun = true;
    else if (a === '--force') args.force = true;
  }
  return args;
}

function normalizeTags(rawTags) {
  const items = String(rawTags || '')
    .split(/[,，、\n]+/)
    .map(s => s.trim())
    .filter(Boolean);
  const uniq = [];
  for (const it of items) {
    if (!uniq.includes(it)) uniq.push(it);
    if (uniq.length >= 3) break;
  }
  return uniq.length > 0 ? uniq : ['LangChain', 'AI Agent', 'Python'];
}

function extractArticleId(urlOrId) {
  const raw = String(urlOrId || '').trim();
  if (/^\d{5,}$/.test(raw)) return raw;
  const m =
    raw.match(/\/article\/details\/(\d+)/) ||
    raw.match(/\/creation\/success\/(\d+)/) ||
    raw.match(/[?&]articleId=(\d+)/);
  return m ? m[1] : '';
}

function detectCaptchaResponse(status, url, bodyText) {
  if (Number(status) === 521) return true;
  if (/cdn_cgi_bs_captcha/i.test(String(url || ''))) return true;
  if (/请进行安全验证|Security Verification|cdn_cgi_bs_captcha/i.test(String(bodyText || ''))) return true;
  return false;
}

function checkMarkdownFormatting(markdown, stats) {
  const normalized = String(markdown || '').replace(/\r\n?/g, '\n').trim();
  const expectedLines = normalized
    .split('\n')
    .filter(l => l.trim().length > 0).length;
  const withoutCode = normalized.replace(/```[\s\S]*?```/g, '');
  const hasHeadings = /^\s*#{2,3}\s+/m.test(withoutCode);
  const hasTables = /\|[\s:-]*---+/m.test(withoutCode);
  const hasCodeBlocks = /^\s*```/m.test(normalized);
  const hasLists = /^\s*(?:[-*+]|\d+\.)\s+/m.test(withoutCode);

  const s = stats || {};
  const preLines = Number(s.preLines || 0);
  const headingTotal = Number(s.h2Count || 0) + Number(s.h3Count || 0);
  const tableCount = Number(s.tableCount || 0);
  const codeBlockCount = Number(s.codeBlockCount || 0);
  const listCount = Number(s.listCount || 0);

  if (expectedLines >= 5 && preLines < Math.ceil(expectedLines * 0.6)) {
    return {
      ok: false,
      reason: `编辑器实际非空行数仅 ${preLines}/${expectedLines}，疑似换行丢失`,
    };
  }
  if (hasHeadings && headingTotal === 0) {
    return { ok: false, reason: '正文包含二级/三级标题但预览区未渲染出 h2/h3 节点' };
  }
  if (hasTables && tableCount === 0) {
    return { ok: false, reason: '正文包含 Markdown 表格但预览区未渲染出 table 节点' };
  }
  if (hasCodeBlocks && codeBlockCount === 0) {
    return { ok: false, reason: '正文包含围栏代码块但预览区未渲染出 pre/code 节点' };
  }
  if (hasLists && listCount === 0) {
    return { ok: false, reason: '正文包含列表但预览区未渲染出 ul/ol 节点' };
  }
  return { ok: true };
}

function contentHash(title, content) {
  return crypto
    .createHash('sha256')
    .update(`${String(title || '').trim()}\n---\n${String(content || '').trim()}`)
    .digest('hex');
}

function loadContent(args) {
  if (args.contentFile) {
    return fs.readFileSync(args.contentFile, 'utf8');
  }
  const raw = String(args.content || '');
  if (!raw.includes('\n') && raw.includes('\\n')) {
    return raw.replace(/\\r\\n/g, '\n').replace(/\\n/g, '\n').replace(/\\t/g, '\t');
  }
  return raw;
}

function parseCompactCnNumber(raw) {
  const s = String(raw || '').replace(/,/g, '').trim();
  const m = s.match(/(\d+(?:\.\d+)?)\s*([万wW千kK])?/);
  if (!m) return 0;
  let val = Number(m[1] || 0);
  const unit = m[2] || '';
  if (unit === '万' || unit.toLowerCase() === 'w') val *= 10000;
  else if (unit === '千' || unit.toLowerCase() === 'k') val *= 1000;
  return Math.round(val);
}

function parseProfileStats(statItems, handle, recentArticles) {
  const items = Array.isArray(statItems) ? statItems.map(s => String(s || '').trim()).filter(Boolean) : [];
  let totalViews = 0;
  let samplePosts = 0;
  let followers = 0;
  let following = 0;
  let likes = 0;
  let comments = 0;
  let collects = 0;

  for (let i = 0; i < items.length; i++) {
    const cur = items[i];
    const prev = i > 0 ? items[i - 1] : '';
    if (/^总访问量$/.test(cur) && /\d/.test(prev)) totalViews = parseCompactCnNumber(prev);
    else if (/^原创$/.test(cur) && /\d/.test(prev)) samplePosts = parseCompactCnNumber(prev);
    else if (/^粉丝$/.test(cur) && /\d/.test(prev)) followers = parseCompactCnNumber(prev);
    else if (/^关注$/.test(cur) && /\d/.test(prev)) following = parseCompactCnNumber(prev);
    else if (/点赞/.test(cur)) likes = parseCompactCnNumber(cur);
    else if (/评论/.test(cur)) comments = parseCompactCnNumber(cur);
    else if (/收藏/.test(cur)) collects = parseCompactCnNumber(cur);
  }
  const articles = Array.isArray(recentArticles) ? recentArticles : [];
  if (samplePosts === 0 && articles.length > 0) samplePosts = articles.length;
  const totalEngagements = likes + comments + collects;
  const avgViews = samplePosts > 0 ? Number((totalViews / samplePosts).toFixed(1)) : 0;
  return {
    ok: true,
    mode: 'profile',
    channel: 'csdn',
    handle: String(handle || ''),
    logged_in: true,
    metrics: {
      followers,
      following,
      sample_posts: samplePosts,
      total_views: totalViews,
      avg_views: avgViews,
      total_engagements: totalEngagements,
      likes,
      comments,
      collects,
    },
    recent_articles: articles,
  };
}

function validateDryRun(args) {
  const supported = ['check', 'articles', 'drafts', 'profile', 'draft', 'publish', 'publish_draft', 'comment'];
  if (!supported.includes(args.mode)) {
    return { ok: false, error: `Unsupported mode: ${args.mode}` };
  }
  if (args.mode === 'publish_draft') {
    const aid = extractArticleId(args.articleId || args.url);
    if (!aid) {
      return { ok: false, error: 'publish_draft 模式需要提供有效的 --article-id 或含 articleId 的 --url。' };
    }
    return { ok: true, dry_run: true, mode: args.mode, article_id: aid };
  }
  if (args.mode === 'draft' || args.mode === 'publish') {
    const title = args.title.trim();
    const content = loadContent(args).trim();
    if (title.length < 5 || title.length > 100) {
      return { ok: false, error: 'CSDN 标题长度需在 5~100 字之间。' };
    }
    if (content.length < 20) {
      return { ok: false, error: '正文内容过短（至少 20 字符）。' };
    }
    if (args.minChars > 0 && content.length < args.minChars) {
      return {
        ok: false,
        error: `教程正文过短（当前 ${content.length} 字符，要求至少 ${args.minChars} 字符），请先用 draft_article 生成结构完整、带主线讲解与可运行代码的长文教程后再发布。`,
      };
    }
    return {
      ok: true,
      dry_run: true,
      mode: args.mode,
      title,
      tags: normalizeTags(args.tags),
      content_chars: content.length,
      hash: contentHash(title, content),
    };
  }
  if (args.mode === 'comment') {
    const aid = extractArticleId(args.articleId || args.url);
    const comment = args.comment.trim();
    if (!aid && !args.url.trim()) {
      return { ok: false, error: '评论模式需要提供 --url 或 --article-id。' };
    }
    if (!comment) {
      return { ok: false, error: '评论内容不能为空。' };
    }
    return {
      ok: true,
      dry_run: true,
      mode: 'comment',
      article_id: aid,
      url: args.url.trim(),
      comment_chars: comment.length,
    };
  }
  return { ok: true, dry_run: true, mode: args.mode };
}

function resolveRuntimePaths() {
  const runtimeDir = path.join(os.homedir(), '.local', 'share', 'deepheart', 'browser-runtime');
  let pwDir = process.env.DEEPHEART_PLAYWRIGHT_DIR || '';
  if (!pwDir || !fs.existsSync(pwDir)) {
    if (fs.existsSync(runtimeDir)) {
      const cand = fs.readdirSync(runtimeDir).filter(n => n.startsWith('playwright-core')).sort().pop();
      if (cand) pwDir = path.join(runtimeDir, cand);
    }
    if ((!pwDir || !fs.existsSync(pwDir)) && fs.existsSync('/opt/deepheart/playwright-core')) {
      pwDir = '/opt/deepheart/playwright-core';
    }
  }
  let chromeBin = process.env.DEEPHEART_CHROMIUM_BIN || process.env.DEEPHEART_ATTENDED_BROWSER || '';
  if (!chromeBin || !fs.existsSync(chromeBin)) {
    if (fs.existsSync(runtimeDir)) {
      const cand = fs.readdirSync(runtimeDir).filter(n => n.startsWith('chrome-')).sort().pop();
      if (cand) {
        const exe = path.join(runtimeDir, cand, 'chrome');
        if (fs.existsSync(exe)) chromeBin = exe;
      }
    }
  }
  const profilesDir =
    process.env.DEEPHEART_BROWSER_PROFILES_DIR ||
    path.join(os.homedir(), '.local', 'state', 'fastbot', 'muse-browser-profiles');
  return {
    pwDir,
    chromeBin,
    profilesDir,
    profileDir: path.join(profilesDir, 'csdn-net'),
    historyPath: path.join(profilesDir, 'csdn_post_history.json'),
  };
}

function loadHistory(historyPath) {
  try {
    if (fs.existsSync(historyPath)) {
      const parsed = JSON.parse(fs.readFileSync(historyPath, 'utf8'));
      return Array.isArray(parsed) ? parsed : [];
    }
  } catch {}
  return [];
}

function saveHistoryEntry(historyPath, entry) {
  const rows = loadHistory(historyPath);
  rows.unshift({ ...entry, created_at: new Date().toISOString() });
  fs.mkdirSync(path.dirname(historyPath), { recursive: true });
  fs.writeFileSync(historyPath, JSON.stringify(rows.slice(0, 200), null, 2), 'utf8');
}

async function openCsdnContext(paths) {
  const { chromium } = require(paths.pwDir);
  const proxyServer =
    process.env.HTTPS_PROXY || process.env.https_proxy || process.env.HTTP_PROXY || process.env.http_proxy || '';
  const noProxy = process.env.NO_PROXY || process.env.no_proxy || '';
  const launchOpts = {
    executablePath: paths.chromeBin,
    headless: true,
    userAgent: DEFAULT_UA,
    viewport: { width: 1280, height: 900 },
    args: ['--no-sandbox', '--disable-dev-shm-usage', '--disable-blink-features=AutomationControlled'],
  };
  if (proxyServer) {
    launchOpts.proxy = noProxy ? { server: proxyServer, bypass: noProxy } : { server: proxyServer };
  }
  const ctx = await chromium.launchPersistentContext(paths.profileDir, launchOpts);
  await ctx.addInitScript(() => {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
  });
  return ctx;
}

async function isLoggedIn(ctx, page) {
  const cookies = await ctx.cookies('https://mp.csdn.net').catch(() => []);
  const hasToken = cookies.some(
    c => ['UserToken', 'UserName'].includes(c.name) && String(c.value || '').trim().length > 0
  );
  const url = page.url();
  const isLoginUrl = /passport\.csdn\.net\/login/i.test(url);
  return hasToken && !isLoginUrl;
}

async function extractManageCards(page, limit) {
  return page.evaluate(maxItems => {
    const items = [];
    const seen = new Set();
    const cards = Array.from(document.querySelectorAll('.article-list-item-mp, .article-list-item, .list-item-mp'));
    for (const card of cards) {
      const editAnchors = Array.from(card.querySelectorAll('a[href*="editor.csdn.net/md"]'));
      const detailsAnchor = card.querySelector('a[href*="/article/details/"]');
      const editHref = (editAnchors[0] && editAnchors[0].href) || '';
      const detailsHref = detailsAnchor ? detailsAnchor.href.split('?')[0] : '';
      const idMatch =
        detailsHref.match(/\/article\/details\/(\d+)/) || editHref.match(/[?&]articleId=(\d+)/);
      const aid = idMatch ? idMatch[1] : '';
      const key = aid || detailsHref || editHref;
      if (!key || seen.has(key)) continue;
      seen.add(key);

      let title = '';
      for (const a of editAnchors) {
        const t = (a.innerText || a.getAttribute('title') || '').trim();
        if (t && !['编辑', '预览', '删除', '同步多平台', '数据', '推广'].includes(t)) {
          title = t;
          break;
        }
      }
      if (!title) {
        const tEl = card.querySelector('.article-list-item-txt, .list-item-title, .title, h4, h3');
        title = tEl ? (tEl.innerText || '').trim() : '';
      }
      if (!title) {
        const firstLine = (card.innerText || '')
          .split('\n')
          .map(s => s.trim())
          .find(Boolean);
        title = firstLine || '';
      }
      items.push({
        article_id: aid,
        title: title.slice(0, 120),
        url: detailsHref || (aid ? `https://blog.csdn.net/article/details/${aid}` : ''),
        edit_url: editHref || (aid ? `https://editor.csdn.net/md/?articleId=${aid}` : ''),
      });
      if (items.length >= maxItems) break;
    }
    return items;
  }, limit);
}

async function fetchRecentArticles(page, limit) {
  await page.goto('https://mp.csdn.net/mp_blog/manage/article', { waitUntil: 'domcontentloaded', timeout: 30000 });
  await delay(3000);
  if (/passport\.csdn\.net\/login/i.test(page.url())) {
    return { logged_in: false, articles: [] };
  }
  const articles = await extractManageCards(page, limit);
  return { logged_in: true, articles };
}

async function fetchDrafts(page, limit) {
  await page.goto('https://mp.csdn.net/mp_blog/manage/article', { waitUntil: 'domcontentloaded', timeout: 30000 });
  await delay(3000);
  if (/passport\.csdn\.net\/login/i.test(page.url())) {
    return { logged_in: false, drafts: [] };
  }
  const draftTab = page.locator('li.nav-item, .el-tabs__item, a').filter({ hasText: /草稿箱/ }).first();
  if ((await draftTab.count()) > 0) {
    await draftTab.click().catch(() => {});
    await delay(2500);
  }
  const drafts = await extractManageCards(page, limit);
  return { logged_in: true, drafts };
}

async function runProfile(ctx, page, limit) {
  const recent = await fetchRecentArticles(page, limit);
  if (!recent.logged_in) {
    return { ok: false, mode: 'profile', channel: 'csdn', logged_in: false, error: 'CSDN 会话未登录，请重新弹窗登录。' };
  }
  const cookies = await ctx.cookies('https://mp.csdn.net').catch(() => []);
  const userCookie = cookies.find(c => c.name === 'UserName' && String(c.value || '').trim());
  const firstUrl = recent.articles[0] ? String(recent.articles[0].url || '') : '';
  const urlHandleMatch = firstUrl.match(/blog\.csdn\.net\/([^/]+)\/article\/details\//);
  const handle = (userCookie && String(userCookie.value).trim()) || (urlHandleMatch && urlHandleMatch[1]) || '';
  if (!handle) {
    return parseProfileStats([], '', recent.articles);
  }
  await page.goto(`https://blog.csdn.net/${encodeURIComponent(handle)}`, { waitUntil: 'domcontentloaded', timeout: 30000 });
  await delay(3000);
  const statItems = await page.evaluate(() =>
    Array.from(
      document.querySelectorAll(
        '.user-profile-statistics-num, .user-profile-statistics-name, .aside-common-box-achievement li'
      )
    ).map(el => (el.innerText || '').trim())
  );
  return parseProfileStats(statItems, handle, recent.articles);
}

async function runPublishOrDraft(ctx, page, args, paths) {
  const isPublishDraft = args.mode === 'publish_draft';
  const rawTitle = args.title.trim();
  const hasExplicitContent = Boolean(args.contentFile || args.content.trim());
  const rawContent = hasExplicitContent ? loadContent(args).replace(/\r\n?/g, '\n').trim() : '';
  const tags = normalizeTags(args.tags);
  const editArticleId = extractArticleId(args.articleId || args.url);

  if (args.mode === 'publish' && !args.force && !editArticleId) {
    const hash = contentHash(rawTitle, rawContent);
    const history = loadHistory(paths.historyPath);
    const dup = history.find(h => h.hash === hash && h.mode === 'publish' && h.url);
    if (dup) {
      return {
        ok: true,
        deduplicated: true,
        mode: 'publish',
        title: rawTitle,
        article_id: dup.article_id || '',
        url: dup.url,
        note: '相同标题与正文已在本地记录中发布过（传入 --force 可强制重发）。',
      };
    }
  }

  let saveResponsePayload = null;
  const onResponse = async resp => {
    try {
      const rurl = resp.url();
      if (/blog-console-api.*saveArticle|mdeditor\/saveArticle/i.test(rurl)) {
        const body = await resp.json().catch(() => null);
        if (body && typeof body === 'object') {
          saveResponsePayload = body;
        }
      }
    } catch {}
  };
  page.on('response', onResponse);

  const editorUrl = editArticleId
    ? `https://editor.csdn.net/md/?articleId=${encodeURIComponent(editArticleId)}`
    : 'https://editor.csdn.net/md/';
  await page.goto(editorUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });
  await delay(4000);
  if (!(await isLoggedIn(ctx, page))) {
    return { ok: false, error: 'CSDN 未登录或会话已失效，请重新完成扫码登录后重试。' };
  }

  // Fill title (click display wrapper first to reveal hidden Vue input)
  const titleDisplay = page.locator('.article-bar__title-display, .article-bar__input-box').first();
  if ((await titleDisplay.count()) > 0 && (await titleDisplay.isVisible().catch(() => false))) {
    await titleDisplay.click({ force: true }).catch(() => {});
    await delay(250);
  }
  const titleInput = page.locator('input.article-bar__title--input, input[placeholder*="文章标题"]').first();
  await titleInput.waitFor({ state: 'visible', timeout: 10000 });
  let effectiveTitle = rawTitle;
  if (effectiveTitle) {
    await titleInput.click();
    await titleInput.fill(effectiveTitle);
    await titleInput.evaluate((el, val) => {
      if (el.value !== val) {
        el.value = val;
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
      }
    }, effectiveTitle);
    await delay(400);
  } else {
    effectiveTitle = (await titleInput.inputValue().catch(() => '')).trim();
  }

  // Fill markdown body via ClipboardEvent paste unless publishing an existing draft verbatim
  const bodyEl = page.locator('pre.editor__inner.markdown-highlighting[contenteditable="true"]').first();
  await bodyEl.waitFor({ state: 'visible', timeout: 10000 });
  let effectiveContent = rawContent;
  if (hasExplicitContent || !isPublishDraft) {
    await bodyEl.click();
    await page.keyboard.press('Control+A');
    await page.keyboard.press('Backspace');
    await delay(250);
    if (((await bodyEl.textContent().catch(() => '')) || '').trim().length > 0) {
      await page.keyboard.press('Control+A');
      await page.keyboard.press('Delete');
      await delay(200);
    }
    await bodyEl.evaluate((el, md) => {
      el.focus();
      const dt = new DataTransfer();
      dt.setData('text/plain', md);
      el.dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true }));
    }, effectiveContent);
    await delay(1200);
  } else {
    effectiveContent = ((await bodyEl.textContent().catch(() => '')) || '').replace(/\r\n?/g, '\n').trim();
  }
  const hash = contentHash(effectiveTitle, effectiveContent);

  const formatStats = await page.evaluate(() => {
    const pre = document.querySelector('pre.editor__inner.markdown-highlighting');
    const preview = document.querySelector('.preview__inner-2, #preview .preview__inner-2, .preview__inner');
    const preText = pre ? pre.textContent || '' : '';
    const preLines = preText
      .replace(/\r\n?/g, '\n')
      .split('\n')
      .filter(l => l.trim().length > 0).length;
    return {
      preLines,
      h2Count: preview ? preview.querySelectorAll('h2').length : 0,
      h3Count: preview ? preview.querySelectorAll('h3').length : 0,
      tableCount: preview ? preview.querySelectorAll('table').length : 0,
      codeBlockCount: preview ? preview.querySelectorAll('pre code, pre').length : 0,
      listCount: preview ? preview.querySelectorAll('ul, ol').length : 0,
    };
  });
  const fmtCheck = checkMarkdownFormatting(effectiveContent, formatStats);
  if (!fmtCheck.ok) {
    return {
      ok: false,
      mode: args.mode,
      error: `Markdown 渲染校验未通过：${fmtCheck.reason}`,
      format_stats: formatStats,
    };
  }

  if (args.mode === 'draft') {
    saveResponsePayload = null;
    await page.locator('button.btn-save').first().click();
    const waitEnd = Date.now() + 15000;
    while (Date.now() < waitEnd && !saveResponsePayload) {
      await delay(400);
    }
    const curUrl = page.url();
    const data = (saveResponsePayload && saveResponsePayload.data) || {};
    const aid = String(data.id || extractArticleId(curUrl) || '');
    const draftUrl = String(data.url || curUrl);
    const ok = Boolean(saveResponsePayload ? saveResponsePayload.code === 200 : aid);
    if (!ok) {
      return {
        ok: false,
        mode: 'draft',
        error: (saveResponsePayload && saveResponsePayload.msg) || '保存草稿未收到成功回执。',
        api_response: saveResponsePayload,
      };
    }
    saveHistoryEntry(paths.historyPath, { mode: 'draft', hash, title: effectiveTitle, article_id: aid, url: draftUrl });
    return { ok: true, mode: 'draft', title: effectiveTitle, article_id: aid, url: draftUrl };
  }

  // Publish flow: open modal
  await page.locator('button.btn-publish').first().click();
  const modal = page.locator('.modal__inner-2, .publish-article-modal__body').first();
  await modal.waitFor({ state: 'visible', timeout: 10000 });
  await delay(800);

  // Add tags inside tag selector popover when missing (skip duplicates in edit mode)
  const existingTagText = await modal
    .locator('.mark_selection_title_el_tag')
    .first()
    .innerText()
    .catch(() => '');
  const existingTagLower = existingTagText.toLowerCase();
  const existingTagCount = await modal.locator('.mark_selection_title_el_tag .el-tag').count().catch(() => 0);
  const pendingTags = editArticleId && existingTagCount > 0 && !args.tags.trim()
    ? []
    : tags.filter(t => !existingTagLower.includes(t.toLowerCase()));
  const addTagBtn = modal.locator('button.tag__btn-tag').filter({ hasText: '添加文章标签' }).first();
  if (pendingTags.length > 0 && (await addTagBtn.count()) > 0) {
    await addTagBtn.click().catch(() => {});
    await delay(600);
    for (const tag of pendingTags) {
      const tagInput = page.locator(
        '.mark_selection_box input:visible, .el-autocomplete input:visible, .tag-input input:visible, input[placeholder*="Enter" i]:visible, input[placeholder*="标签" i]:visible'
      ).first();
      if ((await tagInput.count()) > 0) {
        await tagInput.click().catch(() => {});
        await tagInput.fill('');
        await page.keyboard.insertText(tag);
        await delay(250);
        await page.keyboard.press('Enter');
        await delay(300);
      }
    }
    // Close tag popover cleanly without closing publish modal
    const tagCloseBtn = page
      .locator('.mark_selection_box_body button.modal__close-button, .mark_selection_box button.modal__close-button')
      .first();
    if ((await tagCloseBtn.count()) > 0 && (await tagCloseBtn.isVisible().catch(() => false))) {
      await tagCloseBtn.click().catch(() => {});
    } else {
      const modalHeader = page.locator('.modal__inner-2 h3, .publish-article-modal__body .form-entry__label').first();
      if ((await modalHeader.count()) > 0) {
        await modalHeader.click({ force: true }).catch(() => {});
      }
    }
    await delay(400);
  }

  // Optional summary
  if (args.summary.trim()) {
    const summaryBox = modal.locator('textarea.el-textarea__inner').first();
    if ((await summaryBox.count()) > 0) {
      await summaryBox.fill(args.summary.trim().slice(0, 256)).catch(() => {});
      await delay(200);
    }
  }

  // Ensure 原创 is selected if present
  const originalLabel = modal.locator('label').filter({ hasText: '原创' }).first();
  if ((await originalLabel.count()) > 0) {
    await originalLabel.click().catch(() => {});
    await delay(200);
  }

  // Click final confirm publish button inside modal footer
  saveResponsePayload = null;
  const confirmBtn = page
    .locator('.publish-article-modal__footer button.btn-b-red, .modal__button-bar button.btn-b-red')
    .filter({ hasText: /^\s*发布文章\s*$/ })
    .first();
  await confirmBtn.waitFor({ state: 'visible', timeout: 8000 });
  await confirmBtn.scrollIntoViewIfNeeded().catch(() => {});
  await confirmBtn.click();

  const pubDeadline = Date.now() + 20000;
  let publishedLink = '';
  while (Date.now() < pubDeadline) {
    if (saveResponsePayload && saveResponsePayload.code && saveResponsePayload.code !== 200) {
      const msg = String(saveResponsePayload.msg || '');
      const dailyLimitReached =
        saveResponsePayload.code === 400300011 ||
        saveResponsePayload.code === 400300012 ||
        /限制|上限|quota/i.test(msg);
      return {
        ok: false,
        mode: args.mode,
        ...(dailyLimitReached ? { daily_limit_reached: true } : {}),
        error: msg || `CSDN 发布返回错误码 ${saveResponsePayload.code}`,
        api_response: saveResponsePayload,
      };
    }
    const navState = await page
      .evaluate(() => {
        const u = location.href;
        const offEditor = !/editor\.csdn\.net/i.test(u);
        if (/\/article\/details\/\d+/.test(u)) return { offEditor, url: u.split('?')[0] };
        const a = document.querySelector(
          '.modal__inner-2 a[href*="/article/details/"], .publish-success a[href*="/article/details/"], .success-box a[href*="/article/details/"]'
        );
        if (offEditor && !a) {
          const anyLink = document.querySelector('a[href*="/article/details/"]');
          return { offEditor, url: anyLink ? anyLink.href.split('?')[0] : '' };
        }
        return { offEditor, url: a ? a.href.split('?')[0] : '' };
      })
      .catch(() => ({ offEditor: false, url: '' }));
    if (saveResponsePayload && saveResponsePayload.code === 200) {
      publishedLink = navState.url || String((saveResponsePayload.data && saveResponsePayload.data.url) || '');
      if (publishedLink || (saveResponsePayload.data && saveResponsePayload.data.id)) break;
    }
    if (navState.offEditor && navState.url && /blog\.csdn\.net\/.+\/article\/details\/\d+/.test(navState.url)) {
      publishedLink = navState.url;
      break;
    }
    await delay(500);
  }

  const apiData = (saveResponsePayload && saveResponsePayload.data) || {};
  const finalUrl = (publishedLink || String(apiData.url || '')).split('?')[0];
  const aid = String(apiData.id || extractArticleId(finalUrl) || '');
  if (!finalUrl && !aid) {
    const visibleAlert = await page
      .evaluate(() => (document.body.innerText || '').slice(0, 600))
      .catch(() => '');
    return {
      ok: false,
      mode: 'publish',
      error: (saveResponsePayload && saveResponsePayload.msg) || '未检测到文章发布成功回执或文章链接。',
      api_response: saveResponsePayload,
      page_snippet: visibleAlert,
    };
  }

  saveHistoryEntry(paths.historyPath, { mode: 'publish', hash, title: effectiveTitle, tags, article_id: aid, url: finalUrl });
  return {
    ok: true,
    mode: args.mode,
    title: effectiveTitle,
    tags,
    article_id: aid,
    url: finalUrl,
  };
}

async function runComment(ctx, page, args) {
  let targetUrl = args.url.trim();
  const aidArg = extractArticleId(args.articleId || targetUrl);
  if (!targetUrl && aidArg) {
    const recent = await fetchRecentArticles(page, 15);
    const match = recent.articles.find(a => a.article_id === aidArg);
    if (match) targetUrl = match.url;
  }
  if (!targetUrl) {
    return { ok: false, error: '未找到目标文章 URL，请传入有效的 --url。' };
  }

  let commentResp = null;
  let captchaBlocked = null;
  const onResp = async resp => {
    try {
      const rurl = resp.url();
      const status = resp.status();
      if (detectCaptchaResponse(status, rurl, '')) {
        captchaBlocked = { status, url: rurl };
        return;
      }
      if (/\/comment\/submit/i.test(rurl)) {
        const rawText = await resp.text().catch(() => '');
        if (detectCaptchaResponse(status, rurl, rawText)) {
          captchaBlocked = { status, url: rurl };
          return;
        }
        try {
          const body = JSON.parse(rawText);
          if (body && typeof body === 'object') commentResp = body;
        } catch {}
      }
    } catch {}
  };
  page.on('response', onResp);

  await page.goto(targetUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });
  await delay(3500);

  const pageTitle = await page.title().catch(() => '');
  if (/403 Forbidden/i.test(pageTitle)) {
    return { ok: false, mode: 'comment', error: '访问 CSDN 文章页返回 403 Forbidden。', url: targetUrl };
  }
  if (!(await isLoggedIn(ctx, page))) {
    return { ok: false, mode: 'comment', error: 'CSDN 未登录或会话已失效。', url: targetUrl };
  }

  // Reveal comment box via side/toolbar comment icon or direct scroll
  const box = page.locator('textarea#comment_content').first();
  if (!(await box.isVisible().catch(() => false))) {
    const triggers = [
      '.go-side-comment',
      '.sidebar-item.go-side-comment',
      '.tool-item-comment',
      '#toolBarBox .tool-item-comment',
      '.comment-side-tit-count',
      'a[href="#commentBox"]',
    ];
    for (const sel of triggers) {
      const trig = page.locator(sel).first();
      if ((await trig.count()) > 0 && (await trig.isVisible().catch(() => false))) {
        await trig.click().catch(() => {});
        await delay(900);
        if (await box.isVisible().catch(() => false)) break;
      }
    }
  }
  if (!(await box.isVisible().catch(() => false))) {
    await page.evaluate(() => {
      const el = document.querySelector('#commentBox, .comment-box, textarea#comment_content');
      if (el) el.scrollIntoView({ behavior: 'instant', block: 'center' });
    });
    await delay(800);
  }

  await box.waitFor({ state: 'visible', timeout: 10000 });
  await box.click();
  await box.fill(args.comment.trim());
  await delay(300);

  const submitBtn = page
    .locator('input.btn-comment.btn-comment-input, #commentform input[type="submit"], button.btn-comment')
    .first();
  await submitBtn.waitFor({ state: 'visible', timeout: 5000 });
  commentResp = null;
  captchaBlocked = null;
  await submitBtn.click();

  const deadline = Date.now() + 12000;
  while (Date.now() < deadline && !commentResp && !captchaBlocked) {
    await delay(400);
  }

  if (captchaBlocked) {
    return {
      ok: false,
      captcha_required: true,
      mode: 'comment',
      url: targetUrl,
      status: captchaBlocked.status,
      error: 'CSDN 评论提交触发安全验证（HTTP 521 / 滑块人机校验），需人工在可见浏览器中完成验证。',
    };
  }

  if (!commentResp || commentResp.code !== 200) {
    return {
      ok: false,
      mode: 'comment',
      url: targetUrl,
      error: (commentResp && (commentResp.message || commentResp.msg)) || '提交评论未收到成功回执。',
      api_response: commentResp,
    };
  }
  const cdata = commentResp.data || {};
  return {
    ok: true,
    mode: 'comment',
    url: targetUrl,
    comment_id: String(cdata.commentId || cdata.id || ''),
    comment: args.comment.trim(),
  };
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.dryRun) {
    process.stdout.write(JSON.stringify(validateDryRun(args), null, 2) + '\n');
    if (!validateDryRun(args).ok) process.exit(1);
    return;
  }

  const check = validateDryRun({ ...args, dryRun: true });
  if (!check.ok) {
    process.stdout.write(JSON.stringify(check, null, 2) + '\n');
    process.exit(1);
  }

  const paths = resolveRuntimePaths();
  if (!paths.pwDir || !paths.chromeBin) {
    process.stdout.write(JSON.stringify({ ok: false, error: 'Playwright 或 Chromium 运行时未找到。' }) + '\n');
    process.exit(1);
  }

  let ctx;
  try {
    ctx = await openCsdnContext(paths);
    const page = ctx.pages()[0] || (await ctx.newPage());
    let out;
    if (args.mode === 'check' || args.mode === 'articles') {
      const res = await fetchRecentArticles(page, args.limit);
      out = {
        ok: res.logged_in,
        mode: args.mode,
        logged_in: res.logged_in,
        recent_articles: res.articles,
        ...(res.logged_in ? {} : { error: 'CSDN 会话未登录，请重新弹窗登录。' }),
      };
    } else if (args.mode === 'drafts') {
      const res = await fetchDrafts(page, args.limit);
      out = {
        ok: res.logged_in,
        mode: 'drafts',
        logged_in: res.logged_in,
        drafts: res.drafts,
        ...(res.logged_in ? {} : { error: 'CSDN 会话未登录，请重新弹窗登录。' }),
      };
    } else if (args.mode === 'profile') {
      out = await runProfile(ctx, page, args.limit);
    } else if (args.mode === 'draft' || args.mode === 'publish' || args.mode === 'publish_draft') {
      out = await runPublishOrDraft(ctx, page, args, paths);
    } else if (args.mode === 'comment') {
      out = await runComment(ctx, page, args);
    }
    process.stdout.write(JSON.stringify(out, null, 2) + '\n');
    if (!out || !out.ok) process.exit(1);
  } finally {
    if (ctx) await ctx.close().catch(() => {});
  }
}

if (require.main === module) {
  main().catch(err => {
    process.stdout.write(JSON.stringify({ ok: false, error: err && err.message ? err.message : String(err) }) + '\n');
    process.exit(1);
  });
}

module.exports = {
  parseArgs,
  normalizeTags,
  extractArticleId,
  detectCaptchaResponse,
  checkMarkdownFormatting,
  parseProfileStats,
  loadContent,
  contentHash,
  validateDryRun,
};
