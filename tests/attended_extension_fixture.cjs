const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const directory = process.argv[2];
const openedCase = process.argv[3] === "--opened-fixture" ? process.argv[4] : null;
const loginOnly = !!openedCase || process.argv[3] === "--login-only";
const automatic = loginOnly || process.argv[3] === "--automatic";
const code = automatic ? null : fs.readFileSync(0, "utf8").trim();
const extensionId = "a".repeat(32);
const origin = `chrome-extension://${extensionId}`;
const source = "https://chat.deepseek.com/";
const menu = "fastbot-attended-selection";
const text = "新对话 <b>原文</b>\n选择的文字";
const sessions = new Map();
const tabs = new Map();
const requests = [];
const listeners = {};
let lastTab = 20;
let menuOptions;
let pageMode = "visible";
let injections = 0;
let textReads = 0;
let fakeNow = Date.now();
const fixtureExpiry = (fakeNow + 10000) / 1000;
const fixturePairing = `fastbot-v1:31337:${"b".repeat(43)}`;
const fixtureToken = "c".repeat(43);
const recorded = new Set();

function event(name) {
  return {addListener: listener => { listeners[name] = listener; }};
}

const chrome = {
  action: {onClicked: event("action")},
  contextMenus: {
    create(options) { menuOptions = options; },
    onClicked: event("selection"),
  },
  runtime: {
    id: extensionId,
    getURL: resource => `${origin}/${resource}`,
    onInstalled: event("install"),
    onMessage: event("message"),
    onStartup: event("startup"),
  },
  scripting: {
    async executeScript({target, world, func, args}) {
      assert.deepEqual(Array.from(target.frameIds), [0]);
      assert.equal(world, "ISOLATED");
      assert.equal(args[0], "https://chat.deepseek.com");
      injections++;
      const result = vm.runInNewContext(`(${func.toString()})(allowedOrigin)`, selectionContext(args[0]));
      return [{frameId: 0, result}];
    },
  },
  storage: {session: {
    async get(key) { return {[key]: sessions.get(key)}; },
    async set(entries) { for (const [key, value] of Object.entries(entries)) sessions.set(key, value); },
    async remove(keys) { for (const key of [].concat(keys)) sessions.delete(key); },
  }},
  tabs: {
    onRemoved: event("remove"),
    async create({url}) { tabs.set(++lastTab, url); return {id: lastTab}; },
    async get(id) { return {id, url: tabs.get(id)}; },
    async update(id, {url}) { tabs.set(id, url); },
    async remove(id) { tabs.delete(id); await listeners.remove(id); },
  },
};
if (automatic) chrome.webNavigation = {onCompleted: event("completed")};

function selectionContext(allowedOrigin) {
  const document = {
    designMode: "off",
    activeElement: {isContentEditable: pageMode === "editable", closest: () => null},
    createTreeWalker() {
      return {currentNode: node, nextNode: () => pageMode === "mixed" ? input : null};
    },
  };
  const element = {closest: () => null, checkVisibility: () => pageMode !== "hidden"};
  const node = {nodeType: 3, parentElement: element, getRootNode: () => document};
  const input = {nodeType: 1, closest: () => input};
  const selection = {
    rangeCount: pageMode === "empty" ? 0 : 1,
    isCollapsed: false,
    getRangeAt() {
      return {startContainer: node, endContainer: node, commonAncestorContainer: node,
        getClientRects: () => [{width: 1, height: 1}]};
    },
    toString() { textReads++; return text; },
  };
  const window = {getSelection: () => selection};
  window.top = pageMode === "iframe" ? {} : window;
  return {allowedOrigin, document, window, location: {origin: allowedOrigin}, TextEncoder,
    Node: {ELEMENT_NODE: 1, TEXT_NODE: 3}, NodeFilter: {SHOW_ELEMENT: 1, SHOW_TEXT: 4},
    getComputedStyle: () => ({display: "inline"})};
}

async function localFetch(url, init) {
  if (url === `${origin}/launch.json`) {
    assert.ok(automatic);
    const config = openedCase ? {pairing_code: fixturePairing, expires_at: fixtureExpiry}
      : JSON.parse(fs.readFileSync(path.join(directory, "launch.json"), "utf8"));
    return {ok: true, json: async () => config};
  }
  assert.equal(new URL(url).hostname, "127.0.0.1");
  assert.equal(init.credentials, "omit");
  assert.equal(init.redirect, "error");
  const payload = JSON.parse(init.body);
  requests.push({path: new URL(url).pathname, payload});
  if (openedCase) return offlineReceipt(new URL(url).pathname, payload, init.headers.Authorization);
  return fetch(url, {...init, headers: {...init.headers, Origin: origin}});
}

async function offlineReceipt(route, payload, authorization) {
  const respond = (status, body) => ({ok: status === 200, status, json: async () => body});
  if (route.endsWith("/pair")) {
    assert.equal(authorization, `Bearer ${fixturePairing.split(":")[2]}`);
    return respond(200, {task_id: "research", pause_version: 1, expires_at: fixtureExpiry,
      selection_token: fixtureToken, login_only: true});
  }
  assert.equal(route, "/fastbot-handoff/v1/opened");
  assert.equal(authorization, `Bearer ${fixtureToken}`);
  assert.deepEqual(payload, {tab_id: lastTab, pause_version: 1});
  if (openedCase === "rejected") return respond(409, {error: "stale pause"});
  if (openedCase === "offline-limit") throw new TypeError("Local server is offline");
  if (requests.length === 2) {
    if (openedCase === "offline") throw new TypeError("Local server temporarily unavailable");
    if (openedCase === "busy") return respond(503, {error: "temporarily busy"});
    if (openedCase === "expired") fakeNow = fixtureExpiry * 1000;
    if (openedCase === "closed") await chrome.tabs.remove(payload.tab_id);
    if (openedCase === "rebound") {
      const key = `binding:${payload.tab_id}`;
      sessions.set(key, {...sessions.get(key), pause_version: 2});
    }
    if (["expired", "closed", "rebound"].includes(openedCase)) throw new TypeError("Local server temporarily unavailable");
  }
  recorded.add(`${payload.tab_id}:${payload.pause_version}`);
  if (openedCase === "lost-reply" && requests.length === 2) {
    return {ok: true, status: 200, async json() { throw new TypeError("Response body was lost after committing"); }};
  }
  return respond(200, {status: "opened"});
}

const extensionContext = vm.createContext({
  chrome, URL, TextEncoder, AbortSignal, fetch: localFetch,
  Date: openedCase ? {now: () => fakeNow} : Date,
  setTimeout: openedCase ? setImmediate : setTimeout,
});
extensionContext.importScripts = name => vm.runInContext(fs.readFileSync(path.join(directory, name), "utf8"), extensionContext);
extensionContext.importScripts("worker.js");

function message(page, tabId, body, {frameId = 0, asynchronous = true} = {}) {
  return new Promise(resolve => {
    const pending = listeners.message(body, {id: extensionId, url: `${origin}/${page}`, tab: {id: tabId}, frameId}, resolve);
    assert.equal(pending, asynchronous);
  });
}

async function click(tabId, overrides = {}) {
  listeners.selection({menuItemId: menu, pageUrl: source, editable: false, selectionText: text, ...overrides}, {id: tabId});
  await new Promise(resolve => setImmediate(resolve));
}

async function waitFor(predicate) {
  for (let i = 0; i < 100; i++) {
    if (predicate()) return;
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  assert.fail("The extension did not finish the expected startup step");
}

async function toolbar(tab, url = source) {
  const first = lastTab;
  listeners.action({id: tab, url});
  await waitFor(() => lastTab > first && tabs.get(lastTab) !== "about:blank");
  return lastTab;
}

async function checkOfflineOpened(sourceTab, signIn) {
  const key = `binding:${sourceTab}`;
  if (["normal", "duplicate", "offline", "busy", "lost-reply"].includes(openedCase)) {
    await waitFor(() => sessions.get(key)?.opened === true);
    assert.equal(requests.length, ["normal", "duplicate"].includes(openedCase) ? 2 : 3);
    assert.equal(recorded.size, 1, "One observed navigation produces one durable opened receipt");
  } else {
    // In the offline fixture each retry timer runs on the next event-loop turn.
    for (let i = 0; i < 5; i++) await new Promise(resolve => setImmediate(resolve));
    assert.equal(requests.length, openedCase === "offline-limit" ? 4 : 2);
    assert.equal(recorded.size, 0);
    assert.notEqual(sessions.get(key)?.opened, true);
    if (openedCase === "closed") assert.equal(sessions.has(key), false);
    if (openedCase === "rebound") assert.equal(sessions.get(key)?.pause_version, 2);
  }
  if (["normal", "rejected", "offline-limit"].includes(openedCase)) {
    const attempts = requests.length;
    listeners.completed({tabId: sourceTab, frameId: 0, url: signIn});
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(requests.length, attempts, "A repeated event cannot reopen a concluded report");
  }
}

async function main() {
  const manifest = JSON.parse(fs.readFileSync(path.join(directory, "manifest.json"), "utf8"));
  const permissions = ["contextMenus", "storage", "activeTab", "scripting"];
  if (automatic && !openedCase) permissions.push("webNavigation");
  assert.deepEqual(manifest.permissions, permissions);
  assert.deepEqual(manifest.host_permissions, ["http://127.0.0.1/*"]);
  assert.equal(manifest.content_scripts, undefined);
  listeners.install();
  assert.deepEqual(Array.from(menuOptions.contexts), ["selection"]);
  let sourceTab;
  if (automatic) {
    listeners.startup();
    const signIn = `${source}sign_in`;
    await waitFor(() => tabs.get(lastTab) === signIn);
    sourceTab = lastTab;
    assert.equal(requests.length, 1, "Only one pairing despite cold-start events");
    listeners.completed({tabId: sourceTab + 100, frameId: 0, url: signIn});
    listeners.completed({tabId: sourceTab, frameId: 1, url: signIn});
    listeners.completed({tabId: sourceTab, frameId: 0, url: `${source}other`});
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(requests.length, 1, "Unbound, embedded, and wrong-route navigations do not count");
    listeners.completed({tabId: sourceTab, frameId: 0, url: signIn});
    if (openedCase === "duplicate") listeners.completed({tabId: sourceTab, frameId: 0, url: signIn});
    await waitFor(() => requests.length >= 2);
    assert.deepEqual(requests[1], {
      path: "/fastbot-handoff/v1/opened", payload: {tab_id: sourceTab, pause_version: 1},
    });
    if (openedCase) return checkOfflineOpened(sourceTab, signIn);
  } else {
    await listeners.action();
    const pairTab = lastTab;
    const invalidPairPage = await message("pair.html#unexpected", pairTab, {action: "pair", code}, {asynchronous: false});
    assert.ok(invalidPairPage.error);
    assert.equal(requests.length, 0);
    // Chromium can report the initial URL after the page removes its fragment.
    const pairing = await message(`pair.html#${code}`, pairTab, {action: "pair", code});
    assert.equal(pairing.ok, true, pairing.error);
    sourceTab = lastTab;
    assert.equal(tabs.get(sourceTab), source);
    const replay = await message("pair.html", pairTab, {action: "pair", code});
    assert.ok(replay.error);
  }
  if (loginOnly) {
    await waitFor(() => sessions.get(`binding:${sourceTab}`)?.opened === true);
    const tab = await toolbar(sourceTab);
    const preview = await message("review.html", tab, {action: "preview"});
    assert.equal(preview.loginOnly, true);
    assert.equal(preview.text, undefined);
    assert.equal(injections, 0);
    assert.equal(requests.length, 2);
    const confirmed = await message("review.html", tab, {action: "confirm"});
    if (confirmed) assert.equal(confirmed.ok, true, confirmed.error);
    assert.deepEqual(requests[2], {
      path: "/fastbot-handoff/v1/confirm-login", payload: {tab_id: sourceTab, pause_version: 1},
    });
    return;
  }
  const count = lastTab;
  await click(sourceTab + 100);
  await click(sourceTab, {pageUrl: "https://another.example/"});
  await click(sourceTab, {selectionText: "username", editable: true});
  await click(sourceTab, {frameId: 1});
  assert.equal(lastTab, count);

  await click(sourceTab, {pageUrl: `${source}a/chat?private=not-exported`, frameId: 0});
  const menuPreview = await message("review.html", lastTab, {action: "preview"});
  assert.equal(menuPreview.text, text);
  await listeners.remove(lastTab);
  const unbound = await toolbar(sourceTab + 100);
  assert.equal(tabs.get(unbound), `${origin}/pair.html`);
  const wrongSite = await toolbar(sourceTab, "https://other.invalid/");
  assert.match((await message("review.html", wrongSite, {action: "preview"})).notice, /未打开官方 DeepSeek/);
  await listeners.remove(wrongSite);
  assert.equal(injections, 0);
  for (const [mode, notice] of [["empty", /没有选中/], ["editable", /输入框/], ["mixed", /输入框/], ["hidden", /不可见/], ["iframe", /未打开官方/]]) {
    pageMode = mode;
    const tab = await toolbar(sourceTab);
    const failure = await message("review.html", tab, {action: "preview"});
    assert.match(failure.notice, notice);
    assert.ok((await message("review.html", tab, {action: "confirm"})).error);
    await listeners.remove(tab);
  }
  assert.equal(textReads, 0);
  pageMode = "visible";
  await toolbar(sourceTab, `${source}a/chat?private=not-exported`);
  const previewTab = lastTab;
  assert.equal(tabs.get(previewTab), `${origin}/review.html`);
  assert.ok((await message("review.html", previewTab + 1, {action: "confirm"})).error);
  const preview = await message("review.html", previewTab, {action: "preview"});
  assert.equal(preview.text, text);
  assert.equal(preview.taskId, "research");
  assert.equal(preview.version, 1);
  assert.equal(textReads, 1);
  assert.equal(requests.length, 2, "Preview must not send the text");
  const confirmed = await message("review.html", previewTab, {action: "confirm", text: "ignored replacement"});
  assert.equal(confirmed.ok, true, confirmed.error);
  assert.equal(sessions.size, 0);
  assert.equal(requests.length, 3);
  assert.deepEqual(requests[2], {
    path: "/fastbot-handoff/v1/confirm",
    payload: {tab_id: sourceTab, pause_version: 1, text},
  });
  assert.ok((await message("review.html", previewTab, {action: "confirm"})).error);
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
