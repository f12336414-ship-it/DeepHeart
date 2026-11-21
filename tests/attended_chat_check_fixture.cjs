const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const [directory, scenario] = process.argv.slice(2);
const root = "https://chat.deepseek.com/";
const thread = `${root}a/chat/s/12345678-abcd`;
const marker = "FASTBOT-0123456789abcdef";
const prompt = `请只回复：${marker}`;
const token = "t".repeat(43);
const code = `fastbot-v1:12345:${"b".repeat(43)}`;
const tabId = 21;
const calls = [];
const dispatches = [];
const sessions = new Map();
const alarms = new Set();
let events = {};
let clock = Date.now();
let documentId = "fresh-document";
let frozen = false;
let generation = 0;
const expires = (clock + 15_000) / 1000;

class Element {
  constructor(type, text = "", parent = null) {
    this.type = type;
    this.innerText = text;
    this.parentElement = parent;
    this.isConnected = true;
  }
  getClientRects() { return [1]; }
  checkVisibility() { return true; }
  matches(query) { return query === 'button, [role="button"]' && this.type === "send"; }
  closest(query) {
    if (query.includes('[data-message-author-role="user"]')) {
      for (let item = this; item; item = item.parentElement) if (item.type === "user") return item;
    }
    return null;
  }
  contains(other) {
    for (let item = other; item; item = item.parentElement) if (item === this) return true;
    return false;
  }
  compareDocumentPosition(other) { return this === user && other !== user ? 4 : 0; }
}

const location = {href: `${root}sign_in`, origin: new URL(root).origin};
const body = new Element("body");
const conversation = new Element("conversation", "", body);
const userRow = new Element("userRow", "", conversation);
const assistantRow = new Element("assistantRow", "", conversation);
userRow.nextElementSibling = assistantRow;
const user = new Element("user", prompt, userRow);
const assistant = new Element("assistant", marker, assistantRow);
const markdown = new Element("markdown", marker, assistantRow);
const echoMarkdown = new Element("markdown", marker, user);
const otherScope = new Element("other", "", body);
const unrelated = new Element("markdown", marker, otherScope);
const challenge = new Element("challenge");
const composerScope = new Element("compose", "", body);
const send = new Element("send", "", composerScope);
const seenPageEvents = {};
let userNodes = [];
let assistantNodes = [];
let markdownNodes = [];
let openRoot = 0;

class Composer extends Element {
  constructor() { super("composer", "", composerScope); this.draft = ""; }
  get value() { return this.draft; }
  set value(value) { this.draft = value; }
  focus() {}
  matches(query) { return query === ":placeholder-shown" && this.draft === ""; }
  dispatchEvent(event) {
    if (event.type === "keydown") {
      assert.equal(event.key, "Enter");
      submit("enter");
    }
  }
}
const composer = new Composer();
composerScope.querySelectorAll = () => scenario === "enter" ? [] : [send];
send.getAttribute = attr => attr === "aria-disabled" && (composer.value === "" || scenario === "disabled") ? "true" : null;
send.click = () => submit("click");

function submit(control) {
  assert.equal(composer.value, prompt);
  dispatches.push(control);
  composer.value = "";
  location.href = thread;
  userNodes = [user];
  if (scenario === "echo") markdownNodes = [echoMarkdown, unrelated];
  else if (scenario === "markdown" || scenario === "existing") markdownNodes = [markdown];
  else assistantNodes = [assistant];
  if (scenario === "restart") frozen = true;
  if (scenario === "reload") documentId = "unrelated-document";
  if (scenario === "interrupt") seenPageEvents.pointerdown({isTrusted: true});
}

function query(selector) {
  const results = [];
  if (selector.startsWith('input[type="password"]')) return scenario === "challenge" ? [challenge] : [];
  if (selector.startsWith("textarea")) return [composer];
  if (selector.includes('data-message-author-role="assistant"')) results.push(...assistantNodes);
  if (selector.includes('data-message-author-role="user"')) results.push(...userNodes);
  if (selector.includes(".ds-markdown")) results.push(...markdownNodes);
  return results;
}
const window = {addEventListener(type, handler) { seenPageEvents[type] = handler; }};
window.top = window;
const PageEvent = class { constructor(type, init) { this.type = type; Object.assign(this, init); } };
const page = vm.createContext({window, URL, location, HTMLTextAreaElement: Composer, InputEvent: PageEvent,
  KeyboardEvent: PageEvent, Node: {DOCUMENT_POSITION_FOLLOWING: 4}, Date: {now: () => clock},
  setTimeout: callback => setImmediate(callback), document: {body, documentElement: body, querySelectorAll: query,
    querySelector: selector => query(selector)[0] ?? null}});

const item = name => ({addListener: listener => { events[name] = listener; }});
const chrome = {
  action: {onClicked: item("action")}, contextMenus: {onClicked: item("menu"), create() {}},
  runtime: {id: "a".repeat(32), getURL: name => `chrome-extension://${"a".repeat(32)}/${name}`,
    onInstalled: item("install"), onStartup: item("startup"), onMessage: item("message")},
  webNavigation: {onCompleted: item("completed")},
  alarms: {onAlarm: item("alarm"), async create(name) { alarms.add(name); }, async clear(name) { alarms.delete(name); }},
  tabs: {
    onRemoved: item("removed"), async create() { return {id: tabId}; },
    async get(id) { assert.equal(id, tabId); return {id, url: location.href}; },
    async update(id, {url}) { assert.equal(id, tabId); location.href = url; if (url === root) openRoot++; },
  },
  storage: {session: {async get(key) { return {[key]: sessions.get(key)}; },
    async set(obj) { for (const [key, value] of Object.entries(obj)) sessions.set(key, value); },
    async remove(keys) { keys.forEach(key => sessions.delete(key)); }}},
  scripting: {
    async executeScript({target, world, func, args}) {
      assert.equal(target.tabId, tabId);
      assert.equal(world, "ISOLATED");
      if (target.documentIds && target.documentIds[0] !== documentId) return [];
      if (!target.documentIds) assert.deepEqual(Array.from(target.frameIds), [0]);
      assert.equal(args[1], new URL(root).origin);
      page.args = args;
      const result = await vm.runInContext(`(${func})(...args)`, page);
      return [{frameId: 0, documentId, result}];
    },
  },
};

function fetch(url, options) {
  const respond = body => ({ok: true, status: 200, async json() { return body; }});
  if (url.endsWith("/launch.json")) return respond({pairing_code: code, expires_at: expires});
  assert.equal(new URL(url).hostname, "127.0.0.1");
  assert.equal(options.credentials, "omit");
  const operation = new URL(url).pathname.split("/").at(-1);
  const payload = JSON.parse(options.body);
  calls.push({operation, payload});
  if (operation === "pair") return respond({chat_check: true, chat_marker: marker, task_id: "check", pause_version: 1,
    selection_token: token, expires_at: expires});
  assert.equal(options.headers.Authorization, `Bearer ${token}`);
  if (operation === "confirm-chat") {
    assert.deepEqual(payload, {tab_id: tabId, pause_version: 1, reply: marker});
    return respond({status: "confirmed"});
  }
  assert.deepEqual(payload, {tab_id: tabId, pause_version: 1});
  if (operation === "opened") return respond({status: "opened"});
  assert.equal(operation, "claim-chat");
  assert.equal(calls.filter(call => call.operation === operation).length, 1);
  if (scenario === "lost-claim") throw new TypeError("simulated lost acknowledgement");
  return respond({status: "claimed"});
}

function loadWorker() {
  const ownGeneration = ++generation;
  events = {};
  const context = vm.createContext({chrome, URL, TextEncoder, AbortSignal, fetch, Date: {now: () => clock},
    setTimeout: (callback, time) => setImmediate(() => {
      if (!frozen && generation === ownGeneration) { clock += time; callback(); }
    })});
  context.importScripts = name => vm.runInContext(fs.readFileSync(path.join(directory, name), "utf8"), context);
  context.importScripts("worker.js");
}

async function until(predicate) {
  for (let i = 0; i < 100; i++) {
    if (predicate()) return;
    await new Promise(resolve => setImmediate(resolve));
  }
  assert.fail(`Fixture did not finish: ${scenario}`);
}

async function main() {
  loadWorker();
  events.install();
  await until(() => sessions.has(`binding:${tabId}`));
  events.completed({tabId, frameId: 0, url: `${root}sign_in`});
  location.href = scenario === "existing" ? thread : `${root}a/chat/`;
  if (scenario === "draft") composer.value = "fixture draft";
  if (scenario === "restart") {
    await until(() => dispatches.length === 1 && frozen);
    loadWorker();
    frozen = false;
    events.alarm({name: `fastbot-chat-check:${tabId}`});
  }
  await until(() => calls.length >= 2 && alarms.size === 0 && clock >= expires * 1000
    || calls.some(call => call.operation === "confirm-chat"));
  const operations = calls.map(call => call.operation);
  const success = ["normal", "enter", "markdown", "existing", "restart"].includes(scenario);
  const hasClaim = !["challenge", "draft"].includes(scenario);
  const hasDispatch = hasClaim && !["lost-claim", "disabled"].includes(scenario);
  assert.deepEqual(operations, ["pair", "opened", ...(hasClaim ? ["claim-chat"] : []), ...(success ? ["confirm-chat"] : [])]);
  assert.deepEqual(dispatches, hasDispatch ? [scenario === "enter" ? "enter" : "click"] : []);
  assert.equal(openRoot, scenario === "existing" ? 1 : 0);
  if (scenario === "draft") assert.equal(composer.value, "fixture draft");
}

main().catch(error => { console.error(error); process.exitCode = 1; });
