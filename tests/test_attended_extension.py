import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is required to run the offline extension fixture")
@pytest.mark.parametrize("scenario", [
    "normal", "duplicate", "offline", "busy", "lost-reply", "rejected", "offline-limit", "expired", "closed", "rebound",
])
def test_automatic_opened_receipt(scenario):
    fixture = Path(__file__).with_name("attended_extension_fixture.cjs")
    extension = fixture.parents[1] / "src" / "deepheart" / "capabilities" / "browser" / "attended_extension"
    subprocess.run(["node", str(fixture), str(extension), "--opened-fixture", scenario], check=True, timeout=10)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is required to run the offline extension fixture")
def test_worker_pair_whitelists_storage_fields():
    worker = Path(__file__).parents[1] / "src" / "deepheart" / "capabilities" / "browser" / "attended_extension" / "worker.js"
    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const stored = {};
const chrome = {
  runtime: {getURL: p => `chrome-extension://id/${p}`, onInstalled: {addListener() {}}, onMessage: {addListener() {}}, onStartup: {addListener() {}}},
  action: {onClicked: {addListener() {}}},
  contextMenus: {create() {}, onClicked: {addListener() {}}},
  tabs: {
    onRemoved: {addListener() {}},
    async create() { return {id: 7}; },
    async update() {},
    async remove() {},
  },
  storage: {session: {async set(obj) { Object.assign(stored, obj); }, async remove() {}, async get() { return {}; }}},
};
const ctx = {
  chrome, URL, Map, Set, Number, Boolean, Error, Object, Date, Promise, JSON,
  fetch: async () => ({
    ok: true,
    status: 200,
    async json() {
      return {
        task_id: "t1", pause_version: 2, selection_token: "tok", expires_at: 9999999999,
        login_only: true, chat_check: false, injected_admin: true, extra_cookie: "leak",
      };
    },
  }),
  AbortSignal: {timeout: () => undefined},
};
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
(async () => {
  await ctx.pair("deepheart-v1:31337:" + "b".repeat(43), false);
  const binding = stored["binding:7"];
  assert.deepEqual(Object.keys(binding).sort(), [
    "awaitingSignIn", "chat_check", "expires_at", "login_only", "pause_version", "port", "selection_token", "task_id",
  ]);
})().catch(err => { console.error(err); process.exit(1); });
"""
    subprocess.run(["node", "-e", script, str(worker)], check=True, timeout=10)
