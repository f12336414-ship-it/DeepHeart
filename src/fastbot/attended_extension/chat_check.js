const chatChecks = new Set();
const chatStateKey = id => `chat-check:${id}`;
const chatAlarmPrefix = "fastbot-chat-check:";
const chatMarkerPattern = /^FASTBOT-[a-f0-9]{16}$/;

function chatRoute(url) {
  if (typeof url !== "string" || !officialUrl(url)) return null;
  const page = new URL(url);
  if (page.search || page.hash) return null;
  if (["/", "/a/chat", "/a/chat/"].includes(page.pathname)) return "new";
  if (/^\/a\/chat\/s\/[a-zA-Z0-9_-]{6,128}\/?$/.test(page.pathname)) return "thread";
  return null;
}

// This self-contained function runs in the extension's isolated world on the bound document only.
async function chatPage(operation, allowedOrigin, marker, expiresAt) {
  if (window.top !== window || location.origin !== allowedOrigin || Date.now() >= expiresAt
      || !/^FASTBOT-[a-f0-9]{16}$/.test(marker)) return false;
  const url = new URL(location.href);
  if (url.search || url.hash) return false;
  const newPage = ["/", "/a/chat", "/a/chat/"].includes(url.pathname);
  const threadPage = /^\/a\/chat\/s\/[a-zA-Z0-9_-]{6,128}\/?$/.test(url.pathname);
  if (!newPage && !threadPage) return false;

  const visible = element => element.isConnected && element.getClientRects().length > 0
    && element.checkVisibility({opacityProperty: true, visibilityProperty: true});
  const assistant = '[data-message-author-role="assistant"], .ds-assistant-message-main-content';
  const user = '[data-message-author-role="user"], .ds-user-message, .ds-user-message-main-content, .fbb737a4';
  const turns = `${assistant}, ${user}, .ds-markdown`;
  const prompt = `请只回复：${marker}`;
  const challenge = 'input[type="password"], input[autocomplete="one-time-code"], [role="dialog"][aria-modal="true"], '
    + 'iframe[src*="captcha"], iframe[src*="challenges.cloudflare.com"]';
  if (Array.from(document.querySelectorAll(challenge)).some(visible)) return false;
  const seen = globalThis.fastbotAttendedChat;

  if (operation === "reply") {
    if (seen?.marker !== marker || seen.interrupted) return false;
    if (threadPage && seen.threadPath === null) seen.threadPath = url.pathname;
    if (seen.threadPath !== null && url.pathname !== seen.threadPath) return false;
    const newOutput = node => !seen.before.has(node) && !node.closest(`${user}, [contenteditable], form, nav, aside`) && visible(node);
    const assistantNodes = Array.from(document.querySelectorAll(assistant)).filter(newOutput);
    let matching = assistantNodes.find(node => node.innerText.trim() === marker);
    if (!matching && !assistantNodes.length) {
      const userNodes = Array.from(document.querySelectorAll(user)).filter(node => !seen.before.has(node) && visible(node));
      const leaves = userNodes.filter(node => !userNodes.some(other => node !== other && node.contains(other)));
      const echo = leaves.length === 1 && leaves[0].innerText.trim() === prompt ? leaves[0] : null;
      if (echo) {
        const underSameConversation = node => {
          if (echo.contains(node) || !(echo.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING)) return false;
          for (let branch = echo, depth = 0; branch.parentElement && depth < 4; depth++, branch = branch.parentElement) {
            const parent = branch.parentElement;
            if (parent === document.body || parent === document.documentElement) return false;
            if (parent.contains(node)) return !!branch.nextElementSibling?.contains(node);
          }
          return false;
        };
        matching = Array.from(document.querySelectorAll(".ds-markdown"))
          .find(node => newOutput(node) && underSameConversation(node) && node.innerText.trim() === marker);
      }
    }
    if (!matching) {
      seen.candidate = null;
      return false;
    }
    if (seen.candidate !== matching) {
      seen.candidate = matching;
      seen.matchedAt = Date.now();
      return false;
    }
    return Date.now() - seen.matchedAt >= 500;
  }

  const composers = 'textarea#chat-input, textarea[placeholder="Message DeepSeek"], '
    + 'textarea[placeholder="给 DeepSeek 发送消息"], textarea[placeholder="给DeepSeek发送消息"]';
  const visibleComposers = Array.from(document.querySelectorAll(composers)).filter(node => visible(node)
    && !node.disabled && !node.readOnly && !node.closest('[role="dialog"], [aria-modal="true"]'));
  if (visibleComposers.length !== 1) return false;
  const composer = visibleComposers[0];
  if (operation === "existing") return threadPage && composer.matches(":placeholder-shown");
  if (!newPage || seen || document.querySelector(turns) || composer.value !== "") return false;
  if (operation === "probe") return true;
  if (operation !== "send") return false;

  const sendSelector = '[aria-label="Send message"], [aria-label="Send"], [aria-label="发送"], '
    + '[aria-label="发送消息"], [data-testid="send-button"], '
    + '[role="button"].ds-button--primary.ds-button--circle:not([aria-label]):not([title])';
  const sendControl = () => {
    let scope = composer.parentElement;
    for (let depth = 0; scope && depth < 6 && scope !== document.body; depth++, scope = scope.parentElement) {
      const controls = Array.from(scope.querySelectorAll(sendSelector))
        .filter(node => node.matches('button, [role="button"]') && visible(node));
      if (controls.length) return controls;
    }
    return [];
  };
  const originalControls = sendControl();
  if (originalControls.length > 1) return false;
  const before = new WeakSet(document.querySelectorAll(turns));
  const setValue = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set;
  const change = value => {
    setValue.call(composer, value);
    composer.dispatchEvent(new InputEvent("input", {bubbles: true, composed: true, data: value, inputType: "insertText"}));
  };
  composer.focus();
  change(prompt);
  const stillHere = () => Date.now() < expiresAt && location.href === url.href && composer.isConnected;
  try {
    for (let attempt = 0; attempt < 7; attempt++) {
      await new Promise(resolve => setTimeout(resolve, 75));
      if (!stillHere() || composer.value !== prompt || !visible(composer)
          || Array.from(document.querySelectorAll(challenge)).some(visible)) return false;
      const controls = sendControl();
      if (controls.length > 1) return false;
      const send = controls[0];
      if (send?.disabled || send?.getAttribute("aria-disabled") === "true") continue;
      if (!send && originalControls.length) return false;
      const sent = {marker, before, threadPath: null, candidate: null, matchedAt: 0, interrupted: false};
      globalThis.fastbotAttendedChat = sent;
      const interrupt = event => { if (event.isTrusted) sent.interrupted = true; };
      window.addEventListener("pointerdown", interrupt, {capture: true});
      window.addEventListener("keydown", interrupt, {capture: true});
      window.addEventListener("popstate", interrupt, {capture: true});
      if (send) send.click();
      else composer.dispatchEvent(new KeyboardEvent("keydown", {
        key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true, composed: true,
      }));
      return true;
    }
  } finally {
    // Clear only the draft this attempt took ownership of if no send action was dispatched.
    if (!globalThis.fastbotAttendedChat && stillHere() && composer.value === prompt) change("");
  }
  return false;
}

async function injectChat(tabId, operation, binding, documentId) {
  const target = documentId ? {tabId, documentIds: [documentId]} : {tabId, frameIds: [0]};
  try {
    const [result] = await chrome.scripting.executeScript({target, world: "ISOLATED", func: chatPage,
      args: [operation, source.origin, binding.chat_marker, binding.expires_at * 1000]});
    return result?.frameId === 0 && result.result === true ? result.documentId : null;
  } catch {
    return null;
  }
}

function sameChat(first, current) {
  return current?.chat_check === true && current.opened && current.chat_marker === first.chat_marker
    && current.selection_token === first.selection_token && current.pause_version === first.pause_version
    && current.task_id === first.task_id && current.port === first.port
    && current.expires_at === first.expires_at && Date.now() < first.expires_at * 1000;
}

async function checkChat(tabId, binding) {
  const current = () => getStored(bindingKey(tabId)).then(value => sameChat(binding, value));
  const stateKey = chatStateKey(tabId);
  const state = await getStored(stateKey) || {marker: binding.chat_marker};
  if (state.marker !== binding.chat_marker || !await current()) return true;
  const route = chatRoute((await chrome.tabs.get(tabId)).url);
  const scope = {tab_id: tabId, pause_version: binding.pause_version};
  if (state.attemptDocument) {
    if (!route || !await injectChat(tabId, "reply", binding, state.attemptDocument) || !await current()) return false;
    try {
      const receipt = await request(binding.port, "confirm-chat", binding.selection_token, {...scope, reply: binding.chat_marker});
      return receipt?.status === "confirmed";
    } catch (error) {
      return !(error instanceof TransientHandoffError);
    }
  }
  if (route === "thread" && !state.openedNew) {
    const verified = await injectChat(tabId, "existing", binding);
    if (!verified || !await current() || chatRoute((await chrome.tabs.get(tabId)).url) !== "thread") return false;
    await storage.set({[stateKey]: {...state, openedNew: true}});
    if (await current()) await chrome.tabs.update(tabId, {url: source.href});
    return false;
  }
  if (route !== "new") return false;
  const documentId = await injectChat(tabId, "probe", binding);
  if (!documentId || !await current()) return false;
  // Persist before requesting the one-use claim. A lost acknowledgement can never trigger another send.
  await storage.set({[stateKey]: {...state, attemptDocument: documentId}});
  if (!await current()) return true;
  const claim = await request(binding.port, "claim-chat", binding.selection_token, scope).catch(() => null);
  if (claim?.status === "claimed" && await current()) await injectChat(tabId, "send", binding, documentId);
  return false;
}

async function runChatCheck(tabId) {
  const alarm = `${chatAlarmPrefix}${tabId}`;
  const binding = await getStored(bindingKey(tabId));
  if (!binding || !sameChat(binding, binding) || !chatMarkerPattern.test(binding.chat_marker)) {
    await chrome.alarms?.clear(alarm);
    return;
  }
  await chrome.alarms?.create(alarm, {periodInMinutes: 0.5});
  try {
    while (sameChat(binding, await getStored(bindingKey(tabId)))) {
      if (await checkChat(tabId, binding)) {
        if (sameChat(binding, await getStored(bindingKey(tabId))))
          await storage.remove([bindingKey(tabId), chatStateKey(tabId)]);
        break;
      }
      await new Promise(resolve => setTimeout(resolve, 750));
    }
  } finally {
    await chrome.alarms?.clear(alarm);
  }
}

function startChatCheck(tabId) {
  if (chatChecks.has(tabId)) return;
  chatChecks.add(tabId);
  runChatCheck(tabId).catch(() => {}).finally(() => chatChecks.delete(tabId));
}

chrome.alarms?.onAlarm.addListener(({name}) => {
  if (!name.startsWith(chatAlarmPrefix)) return;
  const tabId = Number(name.slice(chatAlarmPrefix.length));
  if (Number.isSafeInteger(tabId) && tabId >= 0) startChatCheck(tabId);
});
