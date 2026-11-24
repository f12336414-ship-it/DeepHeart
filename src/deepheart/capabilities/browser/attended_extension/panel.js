const element = id => document.getElementById(id);
const status = element("status");

async function send(action, data = {}) {
  const response = await chrome.runtime.sendMessage({action, ...data});
  if (!response?.ok) throw new Error(response?.error || "DeepHeart 扩展未能完成操作。");
  return response;
}

const form = element("pair");
if (form) {
  const code = element("code");
  const prefill = /^deepheart-v1:([1-9][0-9]{0,4}):[A-Za-z0-9_-]{43}$/.exec(location.hash.slice(1));
  if (location.hash) history.replaceState(null, "", location.pathname);
  if (prefill && Number(prefill[1]) <= 65535) code.value = prefill[0];
  const button = form.querySelector("button");
  form.addEventListener("submit", async event => {
    event.preventDefault();
    button.disabled = true;
    status.textContent = "正在配对…";
    try {
      await send("pair", {code: code.value.trim()});
      code.value = "";
      status.textContent = "DeepSeek 已在新的任务标签页打开。";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
} else {
  const confirm = element("confirm");
  const discard = element("discard");
  const selection = element("selection");
  const heading = element("heading");
  const instructions = element("instructions");
  let loginOnly = false;
  let expiry;

  function closePreview(message) {
    clearTimeout(expiry);
    selection.textContent = "";
    confirm.disabled = true;
    discard.disabled = true;
    status.textContent = message;
  }

  send("preview").then(preview => {
    if (preview.notice) {
      heading.textContent = "DeepHeart 网页交回";
      instructions.textContent = preview.notice;
      selection.hidden = true;
      confirm.hidden = true;
      discard.textContent = "关闭提示";
      discard.addEventListener("click", () => window.close(), {once: true});
      return;
    }
    element("task").textContent = `任务 ${preview.taskId} · 暂停版本 ${preview.version}`;
    loginOnly = preview.loginOnly;
    if (loginOnly) {
      heading.textContent = "确认本人已登录 DeepSeek";
      instructions.textContent = "请在官方页面查看登录结果。点击按钮会将您的本人声明记入任务。";
      selection.hidden = true;
      confirm.textContent = "本人已登录";
      discard.textContent = "取消确认";
    } else {
      selection.textContent = preview.text;
    }
    confirm.disabled = false;
    expiry = setTimeout(() => {
      closePreview("交回时间已到。");
      send("discard").catch(() => {});
    }, Math.max(0, preview.expiresAt * 1000 - Date.now()));
  }, error => closePreview(error.message));

  confirm.addEventListener("click", async () => {
    confirm.disabled = true;
    discard.disabled = true;
    try {
      await send("confirm");
      closePreview(loginOnly ? "已记录您的登录确认。" : "已交回，DeepHeart 将继续分析。");
    } catch (error) {
      status.textContent = error.message;
      confirm.disabled = !loginOnly && !selection.textContent;
      discard.disabled = !loginOnly && !selection.textContent;
    }
  });

  discard.addEventListener("click", async () => {
    closePreview(loginOnly ? "已取消这次确认。" : "已放弃这次选区。可以回到原标签页重新选择。");
    await send("discard").catch(() => {});
  });
}
