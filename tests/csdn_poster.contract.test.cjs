'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');

const poster = require(
  fs.existsSync(path.join(__dirname, 'csdn_poster.cjs'))
    ? path.join(__dirname, 'csdn_poster.cjs')
    : path.join(__dirname, '..', 'src', 'deepheart', 'capabilities', 'browser', 'csdn_poster.cjs')
);

test('parseArgs parses publish, draft, and comment options cleanly', () => {
  const pub = poster.parseArgs([
    '--mode', 'publish',
    '--title', 'LangChain 从0到1实战 DeepHeart',
    '--content', '这是一篇超过二十个字符的完整技术文章正文内容。',
    '--tags', 'LangChain, AI Agent, Python, ExtraIgnored',
    '--dry-run',
    '--force',
  ]);
  assert.equal(pub.mode, 'publish');
  assert.equal(pub.title, 'LangChain 从0到1实战 DeepHeart');
  assert.equal(pub.dryRun, true);
  assert.equal(pub.force, true);

  const cmt = poster.parseArgs([
    '--mode', 'comment',
    '--url', 'https://blog.csdn.net/u/article/details/171253434',
    '--comment', '写得很清晰！',
  ]);
  assert.equal(cmt.mode, 'comment');
  assert.equal(poster.extractArticleId(cmt.url), '171253434');
});

test('normalizeTags deduplicates, caps at 3, and provides sensible defaults', () => {
  assert.deepEqual(poster.normalizeTags('LangChain, Python, LangChain, LLM, Agent'), [
    'LangChain',
    'Python',
    'LLM',
  ]);
  assert.deepEqual(poster.normalizeTags(''), ['LangChain', 'AI Agent', 'Python']);
});

test('validateDryRun validates title, body length, and comment parameters without launching Chrome', () => {
  const shortTitle = poster.validateDryRun(
    poster.parseArgs(['--mode', 'publish', '--title', '短', '--content', '足够长的测试正文内容超过了二十个字符', '--dry-run'])
  );
  assert.equal(shortTitle.ok, false);

  const validPub = poster.validateDryRun(
    poster.parseArgs([
      '--mode', 'publish',
      '--title', '从 0 到 1 学习 DeepHeart 与 LangChain',
      '--content', '这是一篇完整介绍 DeepHeart 多 Bot 协作与 LangChain 工具调用的技术指南。',
      '--tags', 'LangChain,DeepHeart',
      '--dry-run',
    ])
  );
  assert.equal(validPub.ok, true);
  assert.equal(validPub.mode, 'publish');
  assert.deepEqual(validPub.tags, ['LangChain', 'DeepHeart']);

  const validCmt = poster.validateDryRun(
    poster.parseArgs([
      '--mode', 'comment',
      '--url', 'https://blog.csdn.net/demo/article/details/987654',
      '--comment', '期待下一章源码拆解！',
      '--dry-run',
    ])
  );
  assert.equal(validCmt.ok, true);
  assert.equal(validCmt.article_id, '987654');
});

test('detectCaptchaResponse flags HTTP 521 and Security Verification / slide_v2 gates', () => {
  assert.equal(poster.detectCaptchaResponse(521, 'https://blog.csdn.net/phoenix/web/v1/comment/submit', ''), true);
  assert.equal(
    poster.detectCaptchaResponse(200, 'https://blog.csdn.net/cdn_cgi_bs_captcha/convert?type=1', ''),
    true
  );
  assert.equal(
    poster.detectCaptchaResponse(200, 'https://blog.csdn.net/other', '<title>请进行安全验证(Security Verification)</title>'),
    true
  );
  assert.equal(
    poster.detectCaptchaResponse(200, 'https://blog.csdn.net/phoenix/web/v1/comment/submit', '{"code":200}'),
    false
  );
});

test('checkMarkdownFormatting detects collapsed newlines or unrendered Markdown blocks', () => {
  const sampleMd = [
    '## 一、架构总览',
    '',
    '| 模块 | 职责 |',
    '| --- | --- |',
    '| Router | 路由派单 |',
    '',
    '- 列表项 A',
    '',
    '```bash',
    'uv run deepheart',
    '```',
  ].join('\n');

  assert.deepEqual(
    poster.checkMarkdownFormatting(sampleMd, {
      preLines: 8,
      h2Count: 1,
      h3Count: 0,
      tableCount: 1,
      codeBlockCount: 1,
      listCount: 1,
    }),
    { ok: true }
  );

  const collapsed = poster.checkMarkdownFormatting(sampleMd, {
    preLines: 1,
    h2Count: 0,
    h3Count: 0,
    tableCount: 0,
    codeBlockCount: 0,
    listCount: 0,
  });
  assert.equal(collapsed.ok, false);

  const missingTable = poster.checkMarkdownFormatting(sampleMd, {
    preLines: 8,
    h2Count: 1,
    h3Count: 0,
    tableCount: 0,
    codeBlockCount: 1,
    listCount: 1,
  });
  assert.equal(missingTable.ok, false);
});

test('loadContent unescapes literal backslash-n for inline CLI payloads', () => {
  assert.equal(
    poster.loadContent({ content: '## 标题\\n\\n- 列表 1\\n\\t缩进', contentFile: '' }),
    '## 标题\n\n- 列表 1\n\t缩进'
  );
  assert.equal(
    poster.loadContent({ content: '## 标题\n\n保留原有换行', contentFile: '' }),
    '## 标题\n\n保留原有换行'
  );
});

test('parseProfileStats parses CSDN profile counters and engagement totals cleanly', () => {
  const res = poster.parseProfileStats(
    ['556', '总访问量', '3', '原创', '0', '粉丝', '4', '关注', '获得6次点赞', '内容获得1次评论', '获得11次收藏'],
    'm0_59392335',
    [{ article_id: '171933365', title: 'LangGraph 实战', url: 'https://blog.csdn.net/m0_59392335/article/details/171933365' }]
  );
  assert.equal(res.ok, true);
  assert.equal(res.mode, 'profile');
  assert.equal(res.channel, 'csdn');
  assert.equal(res.handle, 'm0_59392335');
  assert.equal(res.metrics.total_views, 556);
  assert.equal(res.metrics.sample_posts, 3);
  assert.equal(res.metrics.followers, 0);
  assert.equal(res.metrics.following, 4);
  assert.equal(res.metrics.total_engagements, 18);
  assert.equal(res.metrics.avg_views, 185.3);
});

test('validateDryRun validates profile, drafts, and publish_draft modes', () => {
  assert.equal(poster.validateDryRun(poster.parseArgs(['--mode', 'profile', '--dry-run'])).ok, true);
  assert.equal(poster.validateDryRun(poster.parseArgs(['--mode', 'drafts', '--dry-run'])).ok, true);
  const badPubDraft = poster.validateDryRun(poster.parseArgs(['--mode', 'publish_draft', '--dry-run']));
  assert.equal(badPubDraft.ok, false);
  const okPubDraft = poster.validateDryRun(
    poster.parseArgs(['--mode', 'publish_draft', '--article-id', '171934175', '--dry-run'])
  );
  assert.equal(okPubDraft.ok, true);
  assert.equal(okPubDraft.article_id, '171934175');
});

test('validateDryRun enforces optional --min-chars tutorial depth threshold', () => {
  const shallow = poster.validateDryRun(
    poster.parseArgs([
      '--mode', 'publish',
      '--title', '从 0 到 1 实战深度教程',
      '--content', '这是一段只有几十个字的简单大纲正文，不足以让读者看懂原理与跑通代码。',
      '--min-chars', '200',
      '--dry-run',
    ])
  );
  assert.equal(shallow.ok, false);
  assert.match(shallow.error, /draft_article/);

  const deep = poster.validateDryRun(
    poster.parseArgs([
      '--mode', 'publish',
      '--title', '从 0 到 1 实战深度教程',
      '--content', '详细教程正文。'.repeat(40),
      '--min-chars', '200',
      '--dry-run',
    ])
  );
  assert.equal(deep.ok, true);
});
