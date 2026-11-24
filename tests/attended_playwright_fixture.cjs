// Exercise the normal handoff with real Playwright and Chromium using local responses for a synthetic site.
const { chromium } = require(process.env.DEEPHEART_TEST_PLAYWRIGHT_DIR);
const scenario = process.env.DEEPHEART_TEST_CHAT_SCENARIO;
const composerAttributes = {
  'localized-placeholder': 'placeholder="给 DeepSeek 发送消息 "',
  'english-placeholder': 'placeholder="  Message DeepSeek  "',
  'official-search': 'name="search" placeholder="给 DeepSeek 发送消息 "',
  'historical-editor': 'name="user query" placeholder="Message DeepSeek"',
  'missing': 'name="search" placeholder="Search"',
};
const chat = draft => `<textarea ${composerAttributes[scenario] || 'name="search" placeholder="Message DeepSeek"'}>${draft ? 'User draft' : ''}</textarea>`;
const shells = scenario === 'shells' ? '<p class="fbb737a4" hidden>Hidden message</p>'
  + '<div class="ds-assistant-message-main-content" style="min-height: 10px"><span hidden>Hidden content</span></div>' : '';
const existing = scenario === 'existing' || scenario === 'existing-draft';
const visibleHistory = scenario === 'visible-history' ? '<p class="fbb737a4">Earlier unrelated message</p>' : '';
const ambiguous = scenario === 'ambiguous' ? '<textarea placeholder="Message DeepSeek"></textarea>' : '';
const splash = `<!doctype html><button>Fake login</button><input type="password">
<script>setTimeout(() => location.href = '${existing ? '/a/chat/s/previous-thread' : '/a/chat/'}', 350);</script>`;
const app = `<!doctype html>${chat(scenario === 'draft')}${shells}${visibleHistory}${ambiguous}${scenario === 'challenge' ? '<input autocomplete="one-time-code">' : ''}
<script>
  const composer = document.querySelector('textarea');
  let typed = false;
  composer.addEventListener('input', event => { typed = event.isTrusted; });
  composer.addEventListener('keydown', event => {
    if (!typed || !event.isTrusted || event.key !== 'Enter') return;
    event.preventDefault();
    const message = event.currentTarget.value;
    history.pushState({}, '', '/a/chat/s/this-test-thread');
    const turn = document.createElement('p');
    turn.className = 'fbb737a4';
    turn.textContent = message;
    document.body.append(turn);
    const answer = document.createElement('p');
    answer.className = 'ds-assistant-message-main-content';
    answer.textContent = ${scenario === 'echo' ? "'different reply'" : "message.split('：')[1]"};
    document.body.append(answer);
  });
</script>`;

exports.chromium = {
  async launchPersistentContext(profile, options) {
    if (options.headless !== false) throw new Error('The production driver must request a visible browser');
    const context = await chromium.launchPersistentContext(profile, { ...options, headless: true });
    await context.route('**/*', route => {
      const address = new URL(route.request().url());
      if (address.origin !== 'https://chat.deepseek.com') return route.abort();
      const body = address.pathname === '/sign_in' ? splash : address.pathname === '/a/chat/s/previous-thread'
        ? `<!doctype html><p class="fbb737a4">Earlier unrelated message</p>${chat(scenario === 'existing-draft')}` : app;
      return route.fulfill({ contentType: 'text/html; charset=utf-8', body });
    });
    return context;
  },
};
