"use strict";
const incoming = document.getElementById("local-package");
if (incoming) {
  sessionStorage.setItem("deepheart.community.draft", incoming.textContent);
  location.replace("/publish/");
}
const upload = document.getElementById("upload-package");
if (upload) {
  const draft = sessionStorage.getItem("deepheart.community.draft");
  if (draft) {
    document.getElementById("draft-content").value = draft;
    document.getElementById("draft-name").textContent = "来自本机：" + JSON.parse(draft).recipe.blueprint.name;
    sessionStorage.removeItem("deepheart.community.draft");
    upload.requestSubmit();
  }
}
const copy = document.getElementById("copy-share");
if (copy) copy.addEventListener("click", async () => {
  const field = document.getElementById("share-url");
  try { await navigator.clipboard.writeText(field.value); copy.textContent = "已复制"; }
  catch { field.select(); copy.textContent = "请复制选中的链接"; }
});
