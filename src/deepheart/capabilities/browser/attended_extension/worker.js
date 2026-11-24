const source = new URL("https://chat.deepseek.com/");
const signIn = new URL("/sign_in", source);
const menu = "deepheart-attended-selection";
const pairPage = chrome.runtime.getURL("pair.html");
const reviewPage = chrome.runtime.getURL("review.html");
const storage = chrome.storage.session;
const bindingKey = id => `binding:${id}`;
const previewKey = id => `preview:${id}`;
const signInReports = new Map();
const requestTimeout = 5000;
let launchAttempt;

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: menu,
    title: "预览并交回 DeepHeart",
    contexts: ["selection"],
    documentUrlPatterns: [`${source.origin}/*`],
  });
  if (chrome.webNavigation?.onCompleted) startAutomaticPairing();
});

chrome.action.onClicked.addListener(tab => openToolbar(tab).catch(() => {}));
chrome.tabs.onRemoved.addListener(id => {
  signInReports.delete(id);
  return storage.remove([bindingKey(id), previewKey(id)]);
});

class TransientHandoffError extends Error {}

async function request(port, operation, token, payload, timeout = requestTimeout) {
  let response;
  try {
    response = await fetch(`http://127.0.0.1:${port}/deepheart-handoff/v1/${operation}`, {
      method: "POST",
      credentials: "omit",
      cache: "no-store",
      redirect: "error",
      headers: {"Content-Type": "application/json", Authorization: `Bearer ${token}`},
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(timeout),
    });
  } catch {
    throw new TransientHandoffError("无法连接本机 DeepHeart，请检查交回命令是否仍在运行。");
  }
  if (!response.ok) {
    const Rejection = response.status >= 500 && response.status < 600 ? TransientHandoffError : Error;
    throw new Rejection("DeepHeart 未接受交回，请检查配对码、任务版本和交回窗口。");
  }
  try {
    return await response.json();
  } catch {
    throw new TransientHandoffError("DeepHeart 的响应未完整返回。");
  }
}

function parseCode(code) {
  const match = /^deepheart-v1:([1-9][0-9]{0,4}):([A-Za-z0-9_-]{43})$/.exec(code);
  return match && Number(match[1]) <= 65535 ? {port: Number(match[1]), token: match[2]} : null;
}

async function pair(code, automatic = false) {
  const parsed = parseCode(code);
  if (!parsed) throw new Error("请粘贴命令输出中的 pairing_code。");
  const {port, token} = parsed;
  const tab = await chrome.tabs.create({url: "about:blank", active: false});
  try {
    const receipt = await request(port, "pair", token, {tab_id: tab.id});
    await storage.set({[bindingKey(tab.id)]: {
      port,
      task_id: receipt.task_id,
      pause_version: receipt.pause_version,
      selection_token: receipt.selection_token,
      expires_at: receipt.expires_at,
      login_only: Boolean(receipt.login_only),
      chat_check: Boolean(receipt.chat_check),
      awaitingSignIn: automatic,
    }});
    await chrome.tabs.update(tab.id, {url: automatic ? signIn.href : source.href, active: true});
  } catch (error) {
    await chrome.tabs.remove(tab.id).catch(() => {});
    throw error;
  }
}

async function automaticPairing() {
  const response = await fetch(chrome.runtime.getURL("launch.json"), {cache: "no-store", redirect: "error"});
  if (!response.ok) return;
  const config = await response.json();
  if (typeof config.pairing_code !== "string" || Date.now() >= config.expires_at * 1000) return;
  await pair(config.pairing_code, true);
}

function startAutomaticPairing() {
  launchAttempt ??= automaticPairing().catch(() => {});
}

async function getStored(key) {
  return (await storage.get(key))[key];
}

async function reportSignIn(details) {
  if (details.frameId !== 0) return;
  const destination = new URL(details.url);
  if (destination.origin !== signIn.origin || destination.pathname !== signIn.pathname) return;
  const tabId = details.tabId;
  if (signInReports.has(tabId)) return;
  const report = Symbol();
  const key = bindingKey(tabId);
  signInReports.set(tabId, report);
  try {
    const binding = await getStored(key);
    if (!binding?.awaitingSignIn) return;
    const expiresAt = binding.expires_at * 1000;
    const scope = {tab_id: tabId, pause_version: binding.pause_version};
    const currentBinding = async () => {
      const current = await getStored(key);
      if (signInReports.get(tabId) !== report || !current?.awaitingSignIn || !(Date.now() < expiresAt)) return null;
      return current.port === binding.port && current.selection_token === binding.selection_token
        && current.task_id === binding.task_id && current.pause_version === binding.pause_version
        && current.expires_at === binding.expires_at && current.login_only === binding.login_only ? current : null;
    };

    let opened = false;
    // Each attempt reports this same observed navigation and reuses its idempotent server scope.
    for (const delay of [0, 150, 400]) {
      if (delay) {
        const remaining = expiresAt - Date.now();
        if (remaining <= 0) return;
        await new Promise(resolve => setTimeout(resolve, Math.min(delay, remaining)));
      }
      if (!await currentBinding()) return;
      const remaining = Math.ceil(expiresAt - Date.now());
      if (remaining <= 0) return;
      try {
        const receipt = await request(binding.port, "opened", binding.selection_token, scope, Math.min(requestTimeout, remaining));
        opened = receipt?.status === "opened";
        break;
      } catch (error) {
        if (!(error instanceof TransientHandoffError)) break;
      }
    }
    const current = await currentBinding();
    if (current) {
      const ready = opened && current.login_only;
      await storage.set({[key]: {...current, awaitingSignIn: false, ...(ready ? {opened: true} : {})}});
    }
  } finally {
    if (signInReports.get(tabId) === report) signInReports.delete(tabId);
  }
}

if (chrome.webNavigation?.onCompleted) {
  chrome.webNavigation.onCompleted.addListener(details => {
    reportSignIn(details).catch(() => {});
  }, {url: [{schemes: [signIn.protocol.slice(0, -1)], hostEquals: signIn.hostname, pathEquals: signIn.pathname}]});
  chrome.runtime.onStartup.addListener(startAutomaticPairing);
}

function officialSelection(info) {
  if (info.menuItemId !== menu || info.editable !== false || (info.frameId ?? 0) !== 0) return false;
  if (info.frameUrl && info.frameUrl !== info.pageUrl) return false;
  return officialUrl(info.pageUrl);
}

function officialUrl(url) {
  try {
    const page = new URL(url);
    return page.origin === source.origin && !page.username && !page.password;
  } catch {
    return false;
  }
}

async function activeBinding(tabId) {
  const key = bindingKey(tabId);
  const binding = await getStored(key);
  if (!binding || Date.now() >= binding.expires_at * 1000) {
    await storage.remove(key);
    return null;
  }
  return binding;
}

function selectionFits(text) {
  return typeof text === "string" && !!text.trim() && new TextEncoder().encode(text).length <= 32 * 1024;
}

async function present(sourceTabId, preview) {
  const review = await chrome.tabs.create({url: "about:blank", active: false});
  try {
    await storage.set({[previewKey(review.id)]: {sourceTabId, ...preview}});
    await chrome.tabs.update(review.id, {url: reviewPage, active: true});
  } catch (error) {
    await chrome.tabs.remove(review.id).catch(() => {});
    throw error;
  }
}

chrome.contextMenus.onClicked.addListener((info, tab) => {
  if (!Number.isInteger(tab?.id) || !officialSelection(info)) return;
  activeBinding(tab.id).then(binding => {
    if (binding?.login_only) return;
    if (binding && selectionFits(info.selectionText)) return present(tab.id, {kind: "selection", text: info.selectionText});
  }).catch(() => {});
});

// Chromium runs this function in the user-invoked, isolated top frame. It has no extension context.
function visibleSelection(allowedOrigin) {
  if (window.top !== window || location.origin !== allowedOrigin) return {code: "site"};
  const edit = "input, textarea, select, [contenteditable]:not([contenteditable='false']), [role='textbox'], [role='searchbox'], [role='combobox'], [role='spinbutton']";
  const editable = element => element?.isContentEditable || !!element?.closest(edit);
  if (document.designMode.toLowerCase() === "on" || editable(document.activeElement)) return {code: "editable"};
  const selection = window.getSelection();
  if (selection?.rangeCount !== 1 || selection.isCollapsed) return {code: "empty"};
  const range = selection.getRangeAt(0);
  const elementOf = node => node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
  for (const endpoint of [range.startContainer, range.endContainer]) {
    if (endpoint.getRootNode() !== document || editable(elementOf(endpoint))) return {code: "editable"};
  }

  const visible = {opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true};
  const walker = document.createTreeWalker(range.commonAncestorContainer, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, {
    acceptNode: node => range.intersectsNode(node) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT,
  });
  for (let node = walker.currentNode; node; node = walker.nextNode()) {
    if (editable(elementOf(node))) return {code: "editable"};
    if (node.nodeType === Node.TEXT_NODE) {
      let element = node.parentElement;
      while (element && getComputedStyle(element).display === "contents") element = element.parentElement;
      if (!element?.checkVisibility(visible)) return {code: "hidden"};
    }
  }
  if (!Array.from(range.getClientRects()).some(rect => rect.width > 0 && rect.height > 0)) return {code: "empty"};
  const text = selection.toString();
  if (!text.trim()) return {code: "empty"};
  if (new TextEncoder().encode(text).length > 32 * 1024) return {code: "tooLong"};
  return {text};
}

const selectionNotices = {
  empty: "当前没有选中正文。请回到 DeepHeart 打开的 DeepSeek 标签页，选中文字后再点击扩展图标。",
  editable: "编辑区和输入框里的文字无法交回。请选中页面上可见的普通文字。",
  hidden: "选区包含不可见文字。请重新选中页面上可见的正文。",
  site: "这个任务标签页当前未打开官方 DeepSeek。请返回官方页面后再交回。",
  tooLong: "选区超过 32 KiB。请选择更短的文字。",
  unavailable: "无法读取当前选区。请返回原 DeepSeek 标签页并重新选择正文。",
  opening: "DeepHeart 正在等待 DeepSeek 登录页完成导航。请在终端看到 opened 后再确认。",
};

async function openToolbar(tab) {
  const binding = Number.isInteger(tab?.id) ? await activeBinding(tab.id) : null;
  if (!binding) return chrome.tabs.create({url: pairPage});
  const notice = code => present(tab.id, {kind: "notice", message: selectionNotices[code]});
  if (!officialUrl(tab.url ?? (await chrome.tabs.get(tab.id)).url)) return notice("site");
  if (binding.login_only) return binding.opened ? present(tab.id, {kind: "login"}) : notice("opening");
  let results;
  try {
    results = await chrome.scripting.executeScript({
      target: {tabId: tab.id, frameIds: [0]}, world: "ISOLATED", func: visibleSelection, args: [source.origin],
    });
  } catch {
    return notice("unavailable");
  }
  const result = results[0]?.frameId === 0 ? results[0].result : null;
  if (!selectionFits(result?.text)) return notice(result?.code || "unavailable");
  return present(tab.id, {kind: "selection", text: result.text});
}

async function review(action, reviewTabId) {
  const key = previewKey(reviewTabId);
  if (action === "discard") {
    await storage.remove(key);
    return {};
  }
  const preview = await getStored(key);
  if (!preview) throw new Error("此预览已结束，请在配对原标签页重新选择正文。");
  if (preview.kind === "notice") {
    if (action === "preview") return {notice: preview.message};
    throw new Error("没有可交回的选区。");
  }
  const sourceKey = bindingKey(preview.sourceTabId);
  const binding = await getStored(sourceKey);
  if (!binding || Date.now() >= binding.expires_at * 1000) {
    await storage.remove([sourceKey, key]);
    throw new Error("交回已结束。请重新运行 DeepHeart 交回命令并配对。");
  }
  if (action === "preview") {
    return {taskId: binding.task_id, version: binding.pause_version, expiresAt: binding.expires_at,
      loginOnly: preview.kind === "login", text: preview.text};
  }
  const scope = {tab_id: preview.sourceTabId, pause_version: binding.pause_version};
  if (binding.login_only && preview.kind === "login") {
    await request(binding.port, "confirm-login", binding.selection_token, scope);
  } else if (!binding.login_only && preview.kind === "selection") {
    await request(binding.port, "confirm", binding.selection_token, {...scope, text: preview.text});
  } else {
    throw new Error("此交回操作与暂停任务的类型不匹配。");
  }
  signInReports.delete(preview.sourceTabId);
  await storage.remove([sourceKey, key]);
  return {};
}

chrome.runtime.onMessage.addListener((message, sender, reply) => {
  if (sender.id !== chrome.runtime.id || (sender.frameId ?? 0) !== 0) return false;
  if (!Number.isInteger(sender.tab?.id) || sender.tab.id < 0) {
    reply({error: "请在 DeepHeart 扩展标签页中继续。"});
    return false;
  }
  let page;
  try {
    page = new URL(sender.url);
  } catch {
    reply({error: "请在 DeepHeart 扩展标签页中继续。"});
    return false;
  }
  const fragment = page.hash;
  page.hash = "";
  let action;
  if (page.href === pairPage && (!fragment || parseCode(fragment.slice(1)))
      && message?.action === "pair" && typeof message.code === "string") {
    action = pair(message.code);
  } else if (page.href === reviewPage && !fragment && ["preview", "confirm", "discard"].includes(message?.action)) {
    action = review(message.action, sender.tab.id);
  } else {
    reply({error: "请从 DeepHeart 的配对或预览标签页继续。"});
    return false;
  }
  action.then(value => reply({ok: true, ...value}), error => reply({error: error.message}));
  return true;
});
