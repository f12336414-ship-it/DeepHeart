// Read visible recommendations or open a verified detail in a task-owned browser.
const fs = require('node:fs');
const path = require('node:path');
const { setTimeout: delay } = require('node:timers/promises');

const config = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const { chromium } = require(config.driver);
const origin = 'https://www.xiaohongshu.com';
const feed = origin + '/explore';
const error = (status, message) => ({status, error: message});

function allowed(raw) {
  try {
    const url = new URL(raw);
    return url.protocol === 'https:' && !url.port && !url.username && !url.password
      && /(^|\.)(xiaohongshu\.com|xhscdn\.com)$/.test(url.hostname);
  } catch {
    return false;
  }
}

async function inspect(page) {
  return page.evaluate(({expectedOrigin, limit}) => {
    if (location.origin !== expectedOrigin) {
      return {status: 'unavailable', error: '浏览器离开了小红书官方页面。'};
    }

    const visible = el => el && el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})
      && el.getBoundingClientRect().height > 0 && el.getBoundingClientRect().width > 0;
    const text = el => el.innerText.trim().replace(/\s+/g, ' ');
    const verification = /安全验证|人机验证|请完成验证|拖动滑块|滑动验证/;
    const restriction = /安全限制|访问受限|访问频次|网络环境存在风险|IP.{0,8}风险|当前网络.{0,8}风险|IP at risk|access restricted/i;
    const dialogs = [...document.querySelectorAll('[role=dialog], .login-container, [class*="login-modal"], [class*="captcha"], h1')]
      .filter(visible);
    const login = /扫码登录|请先登录|手机登录|验证码登录|登录后(查看|浏览)|手机号登录/;
    const pageText = document.body?.innerText.trim() || '';
    const isErrorPage = /^\/website-login\/error\/?$/.test(location.pathname);
    if (restriction.test(document.title) || dialogs.some(el => restriction.test(text(el)))
        || ((isErrorPage || pageText.length < 1000) && restriction.test(pageText))) {
      const code = pageText.match(/^\s*(\d{6})\s*$/m);
      return {status: 'access_restricted', error: '小红书官方页面显示当前访问受到限制。',
              ...(code ? {reason_code: code[1]} : {})};
    }
    if (verification.test(document.title) || dialogs.some(el => verification.test(text(el)))
        || (pageText.length < 1000 && verification.test(pageText))) {
      return {status: 'verification_required', error: '小红书要求在官方页面完成人工验证。'};
    }
    if (/^\/login(?:\/|$)/.test(location.pathname) || dialogs.some(el => login.test(text(el)))) {
      return {status: 'login_required', error: '小红书推荐页要求先登录。'};
    }
    const notePath = /^\/(?:explore|discovery\/item)\/([a-fA-F0-9]{24})\/?$/;
    const noteID = location.pathname.match(notePath)?.[1];
    if (noteID) {
      const detail = [...document.querySelectorAll('#detail-title, .note-content .title, article h1')].find(visible);
      if (detail && text(detail)) return {status: 'detail', id: noteID, title: text(detail)};
    }
    if (!/^\/explore\/?$/.test(location.pathname)) return null;
    const cards = new Map();
    for (const card of document.querySelectorAll('section.note-item, .feeds-container .note-item, [data-note-id]')) {
      if (!visible(card)) continue;
      const titleNode = [...card.querySelectorAll('.title, [class*="note-title"], h2, h3')].find(visible);
      if (!titleNode) continue;
      const title = text(titleNode);
      if (!title || title.length > 500) continue;
      const rect = card.getBoundingClientRect();
      const top = Math.max(0, rect.top), bottom = Math.min(innerHeight, rect.bottom);
      const left = Math.max(0, rect.left), right = Math.min(innerWidth, rect.right);
      if (left >= right || top >= bottom || !card.contains(document.elementFromPoint((left+right)/2, (top+bottom)/2))) continue;
      const links = new Map();
      for (const a of card.querySelectorAll('a[href]')) {
        const url = new URL(a.href);
        if (url.origin !== expectedOrigin || url.username || url.password) continue;
        const match = notePath.exec(url.pathname);
        if (!match) continue;
        // The card may expose both a canonical link and a signed navigation link.
        if (!links.has(match[1]) || url.searchParams.has('xsec_token')) links.set(match[1], url.href);
      }
      if (links.size === 1) {
        const [id, url] = links.entries().next().value;
        if (!cards.has(id)) cards.set(id, {title, id, url});
        if (cards.size === limit) break;
      }
    }
    return cards.size ? {status: 'cards', cards: [...cards.values()]} : null;
  }, {expectedOrigin: origin, limit: config.feed_limit || 1});
}

async function clickCard(page, card) {
  const link = await page.evaluateHandle(({id, url}) => {
    const matches = [...document.querySelectorAll('section.note-item a[href], .feeds-container .note-item a[href], [data-note-id] a[href]')]
      .filter(anchor => {
        const target = new URL(anchor.href);
        return target.origin === location.origin && !target.username && !target.password
          && ['/explore/' + id, '/discovery/item/' + id].includes(target.pathname.replace(/\/$/, ''))
          && anchor.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})
          && anchor.getBoundingClientRect().width > 0;
      });
    return matches.find(anchor => anchor.href === url) || matches.find(anchor => anchor.matches('.cover')) || matches[0];
  }, card);
  try {
    const target = link.asElement();
    if (target) await target.click({timeout: 3500});
  } finally {
    await link.dispose();
  }
}

async function run() {
  const env = {...process.env};
  if (process.platform === 'linux') {
    env.LD_LIBRARY_PATH = [path.dirname(config.browser), env.LD_LIBRARY_PATH].filter(Boolean).join(':');
    if (config.headed && env.DEEPHEART_ATTENDED_DISPLAY) env.DISPLAY = env.DEEPHEART_ATTENDED_DISPLAY;
  }
  const context = await chromium.launchPersistentContext(config.profile, {
    executablePath: config.browser, artifactsDir: config.artifacts, env,
    headless: !config.headed, chromiumSandbox: true, serviceWorkers: 'block', acceptDownloads: false,
    timeout: 12000,
  });
  let closing;
  const close = () => (closing ??= context.close());
  const stop = setInterval(() => { if (fs.existsSync(config.stop)) close().catch(() => {}); }, 150);
  try {
    await context.route('**/*', route => allowed(route.request().url()) ? route.fallback() : route.abort('blockedbyclient'));
    let page = context.pages()[0] || await context.newPage();
    const response = await page.goto(feed, { waitUntil: 'domcontentloaded', timeout: 18000 });
    const httpError = response && response.status() >= 400 ? response.status() : null;
    const loginWait = config.headed ? config.login_timeout * 1000 : 0;
    let end = Date.now() + 14000;
    let gated = false;
    let observed;
    let attempted = false;
    const outcome = result => observed ? {...result, observed_card: {title: observed.title, url: observed.url}} : result;
    while (Date.now() < end && !fs.existsSync(config.stop)) {
      const opened = context.pages().at(-1);
      if (attempted && opened && opened.url() !== 'about:blank') page = opened;
      let found;
      try {
        found = await inspect(page);
      } catch (err) {
        if (page.isClosed()) return error('cancelled', '小红书专用窗口已关闭。');
        if (!String(err).includes('Execution context was destroyed')) throw err;
      }
      if (found?.status === 'unavailable' || found?.status === 'access_restricted') return outcome(found);
      if (found?.status === 'detail' && observed) {
        const title = observed.title;
        const abbreviated = /(?:…+|\.{3})$/.test(title);
        const prefix = title.replace(/(?:…+|\.{3})$/, '').trim();
        if (found.id !== observed.id || (found.title !== title && !(abbreviated && prefix && found.title.startsWith(prefix)))) {
          return outcome(error('unavailable', '打开的详情与推荐卡片不一致。'));
        }
        return {status: 'completed', detail_status: 'opened', title: found.title, url: observed.url};
      }
      if (found?.status === 'login_required' || found?.status === 'verification_required') {
        if (!loginWait) return outcome(found);
        if (!gated) {
          gated = true;
          end = Date.now() + loginWait;
        }
        attempted = false;
      } else if (httpError && !gated) {
        return outcome(error(httpError === 401 ? 'login_required' : [403, 429].includes(httpError) ? 'access_restricted' : 'unavailable',
                             '小红书推荐页返回 HTTP ' + httpError + '，未取得笔记。'));
      } else if (found?.status === 'cards' && !attempted) {
        if (config.feed_limit) return {status: 'completed', cards: found.cards};
        observed = found.cards[0];
        attempted = true;
        try {
          await clickCard(page, observed);
        } catch (err) {
          // A navigation (including an official access restriction) can replace the card during the click.
          if (page.isClosed()) return outcome(error('cancelled', '小红书专用窗口已关闭。'));
          if (!/detached|not attached|Execution context was destroyed|Timeout/i.test(String(err))) throw err;
        }
      }
      await delay(350);
    }
    if (fs.existsSync(config.stop)) return error('cancelled', '本次读取已取消。');
    if (gated) return outcome(error('expired', '专用窗口等待到期，请重新确认登录或验证。'));
    return outcome(error('unavailable', observed ? '已读到推荐卡片，尚未能打开并核对笔记详情。'
                                                : '官方推荐页没有展示能核对标题和链接的笔记。'));
  } finally {
    clearInterval(stop);
    await close();
  }
}

run().catch(() => error('unavailable', '无法打开小红书专用浏览器或加载官方推荐页。'))
  .then(result => console.log(JSON.stringify(result)));
