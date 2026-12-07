const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const readline = require('node:readline');

const WORKER_PATH = path.resolve(__dirname, '..', 'src', 'deepheart', 'capabilities', 'browser', 'muse_browser_session.cjs');

function spawnSessionWorker(config) {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dh-browser-sess-test-'));
  const cfgPath = path.join(tmpDir, 'config.json');
  fs.writeFileSync(cfgPath, JSON.stringify(config), 'utf8');

  const child = spawn(process.execPath, [WORKER_PATH, cfgPath], {
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  const rl = readline.createInterface({ input: child.stdout });
  const queue = [];
  const waiters = [];
  let stderr = '';

  child.stderr.on('data', chunk => {
    stderr += String(chunk);
  });

  rl.on('line', line => {
    const trimmed = String(line || '').trim();
    if (!trimmed) return;
    const item = JSON.parse(trimmed);
    if (waiters.length > 0) {
      waiters.shift().resolve(item);
    } else {
      queue.push(item);
    }
  });

  rl.on('close', () => {
    while (waiters.length > 0) {
      waiters.shift().reject(new Error(`worker closed unexpectedly; stderr=${stderr}`));
    }
  });

  const nextLine = (timeoutMs = 15000) => {
    if (queue.length > 0) return Promise.resolve(queue.shift());
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        reject(new Error(`timed out waiting for worker response; stderr=${stderr}`));
      }, timeoutMs);
      waiters.push({
        resolve: val => {
          clearTimeout(timer);
          resolve(val);
        },
        reject: err => {
          clearTimeout(timer);
          reject(err);
        },
      });
    });
  };

  const send = async (payload, timeoutMs = 15000) => {
    child.stdin.write(JSON.stringify(payload) + '\n');
    return nextLine(timeoutMs);
  };

  const cleanup = async () => {
    try {
      if (!child.killed && child.exitCode === null) {
        child.stdin.end();
        await new Promise(resolve => {
          const timer = setTimeout(() => {
            child.kill();
            resolve();
          }, 2000);
          child.once('exit', () => {
            clearTimeout(timer);
            resolve();
          });
        });
      }
    } finally {
      rl.close();
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  };

  return { child, nextLine, send, cleanup };
}

test('muse_browser_session.cjs mock driver JSONL protocol persists session & recovers from invalid op', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dh-mock-driver-'));
  const driverPath = path.join(tmpDir, 'mock-playwright.js');
  const profileDir = path.join(tmpDir, 'profile');
  fs.mkdirSync(profileDir, { recursive: true });

  fs.writeFileSync(
    driverPath,
    `
    let launches = 0;
    function makeFrame(url, title, text, idxStart) {
      const state = { url, title, text, value: '' };
      return {
        isDetached: () => false,
        url: () => state.url,
        title: async () => state.title,
        goto: async u => { state.url = u; state.title = 'Navigated ' + u; state.text = 'Body ' + u; },
        evaluate: async (fn, arg) => {
          if (arg && typeof arg.startIdx === 'number') {
            return {
              href: state.url,
              title: state.title,
              text: state.text + (state.value ? ' val=' + state.value : ''),
              elements: [
                { idx: arg.startIdx, tag: 'input', type: 'text', value: state.value },
                { idx: arg.startIdx + 1, tag: 'button', text: 'Submit' }
              ],
              nextIdx: arg.startIdx + 2,
              loginPath: false,
              hasPasswordInput: false,
            };
          }
          return undefined;
        },
        locator: sel => ({
          first: () => ({
            count: async () => 1,
            scrollIntoViewIfNeeded: async () => {},
            click: async () => { state.text = 'Clicked val=' + state.value; },
            fill: async v => { state.value = String(v); },
            selectOption: async v => { state.value = typeof v === 'string' ? v : v.label; },
            press: async k => { state.text += ' key=' + k; },
          })
        }),
        getByText: () => ({ first: () => ({ count: async () => 0 }) }),
      };
    }
    exports.chromium = {
      launchPersistentContext: async () => {
        launches += 1;
        if (launches > 1) throw new Error('must not cold-launch twice');
        const mainFrame = makeFrame('about:blank', 'Blank', '', 1);
        const page = {
          ...mainFrame,
          frames: () => [mainFrame],
          isClosed: () => false,
          on: () => {},
          keyboard: { press: async k => mainFrame.locator('').first().press(k) },
          goBack: async () => {},
          bringToFront: async () => {},
          waitForLoadState: async () => {},
        };
        const pages = [page];
        return {
          pages: () => pages,
          newPage: async () => page,
          on: () => {},
          cookies: async () => [],
          close: async () => {},
        };
      }
    };
    `,
    'utf8'
  );

  const worker = spawnSessionWorker({
    driver: driverPath,
    browser: process.execPath,
    profile: profileDir,
    downloads_dir: path.join(tmpDir, 'downloads'),
  });

  try {
    const hello = await worker.nextLine();
    assert.equal(hello.ready, true);

    const g = await worker.send({ op: 'goto', url: 'https://example.org/app' });
    assert.equal(g.ok, true);
    assert.equal(g.final_url, 'https://example.org/app');
    assert.equal(g.elements.length, 2);
    assert.equal(g.elements[0].idx, 1);

    const f = await worker.send({ op: 'fill', element_index: 1, value: 'MuseTest' });
    assert.equal(f.ok, true);
    assert.match(f.text, /val=MuseTest/);

    const bad = await worker.send({ op: 'unsupported_op' });
    assert.equal(bad.ok, false);
    assert.equal(bad.status, 'error');

    const c = await worker.send({ op: 'click', element_index: 2 });
    assert.equal(c.ok, true);
    assert.match(c.text, /Clicked val=MuseTest/);

    const closed = await worker.send({ op: 'close' });
    assert.equal(closed.ok, true);
    assert.equal(closed.status, 'closed');
  } finally {
    await worker.cleanup();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

const pwDir = process.env.DEEPHEART_PLAYWRIGHT_DIR || '';
const chromeBin = process.env.DEEPHEART_CHROMIUM_BIN || '';
const hasRealBrowser = Boolean(pwDir && chromeBin && fs.existsSync(path.join(pwDir, 'package.json')) && fs.existsSync(chromeBin));

test('muse_browser_session.cjs real Chromium persists session across goto/fill/select/click/iframe/tabs', { skip: !hasRealBrowser }, async () => {
  const server = http.createServer((req, res) => {
    if (req.url === '/child') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      res.end(`<!doctype html><html><body style="font-family:sans-serif">
        <div id="child-state">unclicked</div>
        <button id="child-btn" onclick="document.getElementById('child-state').textContent='child-clicked'">Child Action</button>
      </body></html>`);
      return;
    }
    if (req.url === '/popup') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      res.end(`<!doctype html><html><head><title>Popup Page</title></head><body>
        <h1>Popup Page</h1>
        <button id="pop-btn">Popup Ready</button>
      </body></html>`);
      return;
    }
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end(`<!doctype html><html><head><title>Interactive Portal</title></head><body style="font-family:sans-serif">
      <h1>Interactive Portal</h1>
      <div id="status">idle</div>
      <input id="name" type="text" placeholder="Your name" />
      <select id="role">
        <option value="viewer">Viewer</option>
        <option value="admin">Admin</option>
      </select>
      <button id="apply" onclick="document.getElementById('status').textContent='applied:' + document.getElementById('name').value + ':' + document.getElementById('role').value">Apply Changes</button>
      <a id="open-tab" href="/popup" target="_blank">Open Popup Tab</a>
      <br />
      <iframe id="subframe" src="/child" width="400" height="140"></iframe>
    </body></html>`);
  });

  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  const baseUrl = `http://127.0.0.1:${port}`;

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dh-real-browser-'));
  const worker = spawnSessionWorker({
    driver: pwDir,
    browser: chromeBin,
    profile: path.join(tmpDir, 'profile'),
    downloads_dir: path.join(tmpDir, 'downloads'),
    headed: false,
  });

  try {
    const hello = await worker.nextLine(20000);
    assert.equal(hello.ready, true);

    const g = await worker.send({ op: 'goto', url: baseUrl + '/' }, 20000);
    assert.equal(g.ok, true);
    assert.equal(g.title, 'Interactive Portal');
    assert.ok(g.frames_count >= 2, `expected iframe, got frames_count=${g.frames_count}`);

    const nameInput = g.elements.find(e => e.tag === 'input' && e.placeholder === 'Your name');
    const roleSelect = g.elements.find(e => e.tag === 'select');
    const applyBtn = g.elements.find(e => e.tag === 'button' && e.text === 'Apply Changes');
    const childBtn = g.elements.find(e => e.frame >= 1 && e.text === 'Child Action');
    assert.ok(nameInput && roleSelect && applyBtn && childBtn, `missing expected elements: ${JSON.stringify(g.elements)}`);

    const f1 = await worker.send({ op: 'fill', element_index: nameInput.idx, value: 'Alice' });
    assert.equal(f1.ok, true);

    const s1 = await worker.send({ op: 'select', element_index: roleSelect.idx, value: 'Admin' });
    assert.equal(s1.ok, true);

    const applyLatest = s1.elements.find(e => e.tag === 'button' && e.text === 'Apply Changes');
    const c1 = await worker.send({ op: 'click', element_index: applyLatest.idx });
    assert.equal(c1.ok, true);
    assert.match(c1.text, /applied:Alice:admin/);

    const childLatest = c1.elements.find(e => e.frame >= 1 && e.text === 'Child Action');
    assert.ok(childLatest);
    const c2 = await worker.send({ op: 'click', element_index: childLatest.idx });
    assert.equal(c2.ok, true);
    assert.match(c2.text, /\[iframe #1\] child-clicked/);

    const popupLink = c2.elements.find(e => e.tag === 'a' && e.text === 'Open Popup Tab');
    assert.ok(popupLink);
    const c3 = await worker.send({ op: 'click', element_index: popupLink.idx });
    assert.equal(c3.ok, true);
    assert.equal(c3.title, 'Popup Page');
    assert.equal(c3.tabs.length, 2);

    const backTab = await worker.send({ op: 'switch_tab', tab_index: 0 });
    assert.equal(backTab.ok, true);
    assert.equal(backTab.title, 'Interactive Portal');
    assert.match(backTab.text, /applied:Alice:admin/);

    const closed = await worker.send({ op: 'close' });
    assert.equal(closed.ok, true);
    assert.equal(closed.status, 'closed');
  } finally {
    await worker.cleanup();
    await new Promise(resolve => server.close(resolve));
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
