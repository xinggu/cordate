import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

function loadCollaboration(locale = 'zh-CN') {
  const storage = new Map([['cordate-language', locale]]);
  const context = vm.createContext({
    URL,
    URLSearchParams,
    Intl,
    location: new URL('http://127.0.0.1:8765/project/?lang=' + locale + '#collaboration'),
    navigator: {languages: [locale]},
    localStorage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value)},
    sessionStorage: {getItem: () => null},
  });
  for (const file of [
    'i18n.js',
    'i18n-workbench.js',
    'i18n-project.js',
    'i18n-tasks.js',
    'i18n-collaboration.js',
    'collaboration.js',
  ]) {
    const source = new URL('../src/cordate/web/static/' + file, import.meta.url);
    vm.runInContext(readFileSync(source, 'utf8'), context);
  }
  return {i18n: context.CordateI18n, testApi: context.collaborationOverview.__test};
}

test('role visuals map semantic role categories and deterministic custom fallbacks', () => {
  const {testApi} = loadCollaboration('zh-CN');
  assert.equal(testApi.roleVisual('coordinator', '研究协调员').icon, 'role-plan');
  assert.equal(testApi.roleVisual('proof_reviewer', '证明审核员').icon, 'role-verify');
  assert.equal(testApi.roleVisual('extractor', '文献摘录员').icon, 'role-search');
  assert.equal(testApi.roleVisual('prover', '证明研究员').icon, 'role-math');
  assert.equal(testApi.roleVisual('statistician', '统计分析员').icon, 'role-data');
  assert.equal(testApi.roleVisual('developer', '程序开发员').icon, 'role-code');
  const customA = testApi.roleVisual('custom_role_x', '自定义专员');
  const customB = testApi.roleVisual('custom_role_x', '自定义专员');
  assert.equal(customA.icon, 'role-agent');
  assert.equal(customA.tone, customB.tone);
});

test('role badge tones prioritize blocked > running > present > zero', () => {
  const {testApi} = loadCollaboration('zh-CN');
  assert.equal(testApi.roleBadgeTone({total: 2, running_count: 1, blocked_count: 1}), 'collab-badge-danger');
  assert.equal(testApi.roleBadgeTone({total: 2, running_count: 1, blocked_count: 0}), 'collab-badge-running');
  assert.equal(testApi.roleBadgeTone({total: 2, running_count: 0, active_count: 0, blocked_count: 0}), 'collab-badge-present');
  assert.equal(testApi.roleBadgeTone({total: 0, running_count: 0, blocked_count: 0}), 'collab-badge-zero');
});

test('configuration formatters render Chinese and English cleanly', () => {
  const zh = loadCollaboration('zh-CN').testApi;
  const en = loadCollaboration('en').testApi;
  const cfg = {
    executor: 'codex_fast',
    executor_kind: 'codex',
    model: 'gpt-5.4',
    reasoning_effort: 'high',
    mode: 'single_round',
    flow_id: 'review_flow',
    capacity_mode: 'trigger',
  };
  assert.equal(zh.formatExecutor(cfg), 'Codex · codex_fast');
  assert.equal(zh.formatModel(cfg), 'gpt-5.4');
  assert.equal(zh.formatEffort(cfg), 'high');
  assert.equal(zh.formatMode(cfg), 'Flow · review_flow (单轮) · 按触发');
  assert.equal(en.formatMode(cfg), 'Flow · review_flow (Single round) · Triggered');
  assert.equal(en.formatModel({model: 'YOUR_MODEL_ID'}), 'Model not selected');
  assert.equal(en.formatEffort({reasoning_effort: null}), 'Executor default');
});

test('task icon symbols and corner badges reflect status, seats, and passive claim state', () => {
  const {testApi} = loadCollaboration('zh-CN');
  assert.equal(testApi.taskIconSymbol({kind: 'review', normalized_status: 'active'}), 'task-review');
  assert.equal(testApi.taskIconSymbol({kind: 'task', normalized_status: 'pending'}), 'task-work');
  assert.equal(testApi.taskIconSymbol({kind: 'task', normalized_status: 'needs_attention'}), 'task-alert');

  assert.deepEqual(
    {...testApi.taskBadgeInfo({normalized_status: 'active', active_executions: 2, assignments_count: 3})},
    {text: '2/3', cls: 'collab-badge-running'}
  );
  assert.deepEqual(
    {...testApi.taskBadgeInfo({normalized_status: 'needs_attention', active_executions: 0, assignments_count: 1})},
    {text: '!', cls: 'collab-badge-attention'}
  );
  assert.deepEqual(
    {...testApi.taskBadgeInfo({
      normalized_status: 'pending',
      active_executions: 0,
      assignments_count: 1,
      dispatch: {mode: 'passive_claim', claim_state: 'claimable'},
    })},
    {text: '可领', cls: 'collab-badge-present'}
  );
  assert.deepEqual(
    {...testApi.taskBadgeInfo({normalized_status: 'completed', active_executions: 0, assignments_count: 1})},
    {text: '✓', cls: 'collab-badge-running'}
  );
});

test('index.html wires Collaboration Overview nav, page section, centered dialogs, and assets', () => {
  const html = readFileSync(new URL('../src/cordate/web/static/index.html', import.meta.url), 'utf8');
  for (const snippet of [
    'href="/static/collaboration.css"',
    'src="/static/i18n-collaboration.js"',
    'src="/static/collaboration.js"',
    'data-page="collaboration"',
    'id="collaboration-page"',
    'id="collab-role-dialog"',
    'id="collab-task-dialog"',
  ]) {
    assert.ok(html.includes(snippet), `Expected index.html to include ${snippet}`);
  }
});

test('all collaboration.js strings have English translations', () => {
  const {i18n} = loadCollaboration('en');
  const source = readFileSync(new URL('../src/cordate/web/static/collaboration.js', import.meta.url), 'utf8');
  const keys = [...new Set([...source.matchAll(/t\(['"]([^'"]+)['"]/g)].map(m => m[1]))]
    .filter(k => /[\u4e00-\u9fff]/.test(k));
  const missing = keys.filter(k => i18n.t(k) === k);
  assert.deepEqual(missing, []);
});
