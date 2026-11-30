// Run through test_community_browser.py against two isolated, loopback-only services.
const assert = require("node:assert/strict");
const { chromium } = require(process.env.DEEPHEART_TEST_PLAYWRIGHT_DIR);
const [portal, consoleUrl] = process.argv.slice(2);

(async () => {
  const browser = await chromium.launch({headless: true, executablePath: process.env.DEEPHEART_TEST_BROWSER});
  const errors = [];
  async function context() {
    const ctx = await browser.newContext();
    ctx.on("page", p => p.on("pageerror", e => errors.push(e.message)));
    return ctx;
  }
  async function signup(page, user) {
    await page.getByRole("navigation").getByRole("link", {name:"注册",exact:true}).click();
    await page.locator("[name=username]").fill(user);
    await page.locator("[name=password1]").fill("Bamboo!47!orchid");
    await page.locator("[name=password2]").fill("Bamboo!47!orchid");
    await page.getByRole("button",{name:"注册并继续"}).click();
  }
  try {
    const a = await context(), b = await context(), c = await context();
    const local = await a.newPage();
    await local.goto(consoleUrl + "/?bot=analyst", {waitUntil:"domcontentloaded"});
    await local.getByRole("button",{name:"打包为社区 Bot"}).click();
    await local.getByLabel("公开指令").fill("帮助整理清单，按优先级排列。");
    await local.getByRole("button",{name:"生成 Bot 包"}).click();
    const authorTab = a.waitForEvent("page");
    await local.getByRole("button",{name:"到社区预览发布"}).click();
    const author = await authorTab;
    await author.waitForURL("**/login/**");
    await signup(author,"orchid_author");
    await author.getByRole("button",{name:"确认发布"}).click();
    await author.waitForURL("**/s/*/");
    const original = author.url();
    const friend = await b.newPage();
    await friend.goto(original);
    await friend.getByRole("link",{name:"登录后生成我的分享链接"}).click();
    await signup(friend,"jade_sharer");
    await friend.getByRole("button",{name:"生成我的分享链接"}).click();
    const referral = await friend.getByRole("textbox",{name:"分享链接"}).inputValue();
    assert.notEqual(referral, original);
    const downloadEvent = friend.waitForEvent("download");
    await friend.getByRole("link",{name:"下载 Bot 包"}).click();
    const downloaded = await downloadEvent;
    const stream = await downloaded.createReadStream();
    const chunks = [];
    for await (const chunk of stream) chunks.push(chunk);
    const receiver = await c.newPage();
    await receiver.goto(consoleUrl, {waitUntil:"domcontentloaded"});
    await receiver.getByRole("button",{name:"导入",exact:true}).click();
    await receiver.getByLabel("选择 Bot 包文件").setInputFiles({
      name:downloaded.suggestedFilename(), mimeType:"application/json", buffer:Buffer.concat(chunks),
    });
    await receiver.getByRole("button",{name:"隔离导入",exact:true}).click();
    await receiver.waitForURL(referral);
    await receiver.getByRole("link",{name:"登录并安装"}).click();
    await signup(receiver,"peach_installer");
    await receiver.getByRole("button",{name:"安装到我的 DeepHeart"}).click();
    await receiver.getByText(/本次安装计入 @peach_installer/).waitFor();
    await receiver.getByRole("button",{name:"确认导入此版本"}).click();
    await receiver.getByText("社区已收到安装回执。").waitFor();
    await receiver.getByRole("link",{name:"查看并审核本机助手"}).click();
    await receiver.getByText("社区来源",{exact:true}).waitFor();
    await receiver.getByText(/发布者 @orchid_author · 分享者 @jade_sharer/).waitFor();
    await receiver.getByRole("button",{name:"签核此导入配方"}).click();
    await receiver.getByRole("button",{name:"复活",exact:true}).click();
    await receiver.getByRole("button",{name:"归档",exact:true}).waitFor();
    const importedId = new URL(receiver.url()).searchParams.get("bot");
    const bot = await (await receiver.request.get(consoleUrl + "/api/v1/bots/" + importedId)).json();
    assert.equal(bot.status, "active");
    assert.equal(bot.system_prompt, "帮助整理清单，按优先级排列。");
    assert.deepEqual(bot.permissions, []);
    await friend.goto(portal + "/mine/");
    await friend.getByText("本链接 1 人",{exact:true}).waitFor();
    assert(!(await friend.locator("main").innerText()).includes("peach_installer"));
    await author.goto(portal + "/mine/");
    await author.getByText(/Bot 累计 1 人安装/).waitFor();
    assert(!(await author.locator("main").innerText()).includes("peach_installer"));
    assert.deepEqual(errors, []);
    console.log("Three-account publish, reshare, install, local provenance and private counts verified");
  } finally { await browser.close(); }
})().catch(e => { console.error(e.message.replace(/ticket=[^\s&]+/g,"ticket=[redacted]")); process.exitCode = 1; });
