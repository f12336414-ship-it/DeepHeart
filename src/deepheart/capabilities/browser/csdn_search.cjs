const fs = require('node:fs');
const path = require('node:path');
const { setTimeout: delay } = require('node:timers/promises');

const config = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const { chromium } = require(config.driver);
const searchOrigin = 'https://so.csdn.net';
const deadline = Date.now() + 32000;
const budget = (limit = 8000) => Math.max(1, Math.min(limit, deadline - Date.now()));
const stopRequested = () => fs.existsSync(config.stop);
const stopped = { status: 'interrupted', error: 'The temporary CSDN browser stopped' };

function isAllowedCsdnUrl(raw) {
  try {
    const url = new URL(raw);
    if (url.protocol !== 'https:' || url.username || url.password || url.port) return false;
    return /^(?:[a-z0-9-]+\.)?csdn(?:img)?\.(?:net|cn)$/i.test(url.hostname);
  } catch {
    return false;
  }
}

function articleAddress(value) {
  if (typeof value !== 'string' || !value.startsWith('https://')) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== 'https:' || url.username || url.password || url.port) return null;
    const path = url.hostname === 'blog.csdn.net' ? /^\/[\w.-]+\/article\/details\/(\d+)\/?$/
      : /^[a-z0-9-]+\.blog\.csdn\.net$/.test(url.hostname) ? /^\/article\/details\/(\d+)\/?$/ : null;
    const match = path?.exec(url.pathname);
    return match ? { id: match[1], url: url.origin + url.pathname } : null;
  } catch {
    return null;
  }
}

async function verificationRequired(page) {
  try {
    const url = new URL(page.url());
    if (url.hostname === 'passport.csdn.net' || url.hostname === 'verify.csdn.net') return true;
    if (url.origin !== searchOrigin && !articleAddress(url.href)) return false;
    const title = await page.title();
    return /^(?:安全验证|请完成验证|人机验证|访问验证|Security Check)(?:\s*[-_|–]\s*CSDN.*)?$/i.test(title.trim())
      || await page.locator('input[type=password]:visible, iframe[src*=captcha i]:visible, #captcha:visible').count() > 0;
  } catch {
    return false;
  }
}

async function findArticle(context) {
  const end = Date.now() + budget(10000);
  while (!stopRequested() && Date.now() < end) {
    for (const page of context.pages()) {
      try {
        if (await verificationRequired(page)) return { status: 'verification_required' };
        const url = new URL(page.url());
        if (url.origin !== searchOrigin || !/^\/so\/search\/?$/.test(url.pathname)
            || url.searchParams.get('q') !== config.query) continue;
        const headings = await page.locator('h2 a[href]:visible, h3 a[href]:visible').evaluateAll(links =>
          links.slice(0, 100).map(link => ({ href: link.href, title: link.innerText.trim().slice(0, 500) })));
        for (const link of headings) {
          const article = articleAddress(link.href);
          if (article && link.title) return { ...article, ...link, search_url: url.href };
        }
      } catch {
        // Retry across transient navigation/context switches.
      }
    }
    await delay(200);
  }
  return stopRequested() ? stopped : { status: 'no_results', error: 'CSDN returned no usable article result before the deadline' };
}

async function openArticle(context, article) {
  const result = { status: 'completed', title: article.title, url: article.url, search_url: article.search_url,
    source: 'search_result', article_status: 'unavailable' };
  if (!isAllowedCsdnUrl(article.href) || !articleAddress(article.href)) return result;
  const page = await context.newPage();
  try {
    const response = await page.goto(article.href, { waitUntil: 'domcontentloaded', timeout: budget() });
    if (await verificationRequired(page)) return { ...result, article_status: 'verification_required' };
    if (response && [401, 403, 429].includes(response.status())) return { ...result, article_status: 'blocked' };
    const opened = articleAddress(page.url());
    if (!response?.ok() || opened?.id !== article.id) return result;
    const heading = page.getByRole('heading', { level: 1 }).first();
    await heading.waitFor({ state: 'visible', timeout: budget(2500) }).catch(() => {});
    if (await verificationRequired(page)) return { ...result, article_status: 'verification_required' };
    if (articleAddress(page.url())?.id !== article.id) return result;
    const headline = await heading.isVisible() ? (await heading.innerText({ timeout: budget(1000) })).trim() : '';
    const title = headline || (await page.title()).replace(/\s*[-_|–]\s*CSDN博客\s*$/i, '').trim();
    if (!title || /^(?:CSDN(?:博客)?|404|页面不存在)$/.test(title)) return result;
    return { ...result, title: title.slice(0, 500), url: opened.url, article_status: 'opened',
      source: headline ? 'article_h1' : 'article_page_title' };
  } catch {
    return result;
  }
}

async function search() {
  if (stopRequested()) return stopped;
  const context = await chromium.launchPersistentContext(config.profile, {
    artifactsDir: config.artifacts, executablePath: config.browser, headless: true, chromiumSandbox: true,
    ...(process.platform === 'linux' ? { env: {
      ...process.env,
      LD_LIBRARY_PATH: [path.dirname(config.browser), process.env.LD_LIBRARY_PATH].filter(Boolean).join(':'),
    } } : {}),
    acceptDownloads: false, timeout: budget(),
  });
  let closing;
  const close = () => (closing ??= context.close());
  const watchdog = setInterval(() => {
    if (stopRequested()) close().catch(() => {});
  }, 75);
  try {
    await context.route('**/*', route => {
      if (!isAllowedCsdnUrl(route.request().url())) return route.abort('blockedbyclient');
      return route.fallback ? route.fallback() : route.continue();
    });
    if (stopRequested()) return stopped;
    const page = context.pages()[0] || await context.newPage();
    const response = await page.goto(`${searchOrigin}/`, { waitUntil: 'domcontentloaded', timeout: budget() });
    const verification = { status: 'verification_required', error: 'CSDN requires verification' };
    if (await verificationRequired(page)) return verification;
    if (!response?.ok() || new URL(page.url()).origin !== searchOrigin) {
      return { status: 'unavailable', error: 'The CSDN search page did not load' };
    }
    const input = page.getByRole('searchbox');
    try {
      if (stopRequested()) return stopped;
      await input.fill(config.query, { timeout: budget(4000) });
      if (stopRequested()) return stopped;
      await input.press('Enter', { timeout: budget(4000) });
    } catch {
      if (await verificationRequired(page)) return verification;
      return { status: 'unavailable', error: 'The CSDN search input could not be submitted' };
    }
    const article = await findArticle(context);
    if (stopRequested()) return stopped;
    if (article.status === 'verification_required') return verification;
    return article.href ? await openArticle(context, article) : article;
  } finally {
    clearInterval(watchdog);
    await close();
  }
}

search().catch(() => ({ status: 'unavailable', error: 'The temporary browser could not complete the CSDN search' }))
  .then(result => console.log(JSON.stringify({ query: config.query, ...result })));
