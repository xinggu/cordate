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
  assert.deepEqual(
    {...testApi.taskBadgeInfo({
      normalized_status: 'waiting',
      workflow: {outcome_route: 'wait'},
    })},
    {text: '等人工', cls: 'collab-badge-present'}
  );
  assert.deepEqual(
    {...testApi.taskBadgeInfo({
      normalized_status: 'completed',
      workflow: {outcome_route: 'handoff', next_kind: 'review_manuscript'},
    })},
    {text: '→', cls: 'collab-badge-running'}
  );
});

test('workflow handoff card transitions and query builder behave deterministically', () => {
  const {testApi} = loadCollaboration('zh-CN');
  const simplify = {
    kind: 'simplify_manuscript',
    on_result: {submitted: 'review_manuscript', blocked: 'wait'},
  };
  const review = {
    kind: 'review_manuscript',
    on_result: {accepted: 'finish', revise: 'simplify_manuscript', author_input: 'wait'},
  };
  assert.deepEqual(
    JSON.parse(JSON.stringify(testApi.workflowTransitionBetween(simplify, review))),
    {symbol: '⇄', forward: ['submitted'], backward: ['revise']}
  );
  assert.equal(
    testApi.buildTasksQuery('active', '', '', {workflowKind: 'review_manuscript', latestOnly: true}),
    '/api/workbench/tasks?status=active&workflow_kind=review_manuscript&latest_only=true&limit=24'
  );

  const partitioned = JSON.parse(JSON.stringify(testApi.partitionWorkflowTasks({
    tasks: [
      simplify,
      review,
      {kind: 'help_request', on_result: {}, claim: 'passive'},
    ],
    watchers: [{id: 'new_ms', material: 'manuscript', open: 'simplify_manuscript'}],
  })));
  assert.deepEqual(partitioned.chainCards.map(c => c.kind), ['simplify_manuscript', 'review_manuscript']);
  assert.deepEqual(partitioned.poolCards.map(c => c.kind), ['help_request']);
});

test('workflow routes accept object targets and route mappings without rewriting legacy shapes', () => {
  const zh = loadCollaboration('zh-CN').testApi;
  const en = loadCollaboration('en').testApi;
  const withRoutes = {
    kind: 'draft',
    routes: [
      {outcome: 'submitted', target: 'review', map: {draft: 'output.summary'}},
      {outcome: 'blocked', target: 'wait', map: {}},
    ],
  };
  assert.deepEqual(
    JSON.parse(JSON.stringify(zh.workflowRouteEntries(withRoutes))),
    [
      {outcome: 'submitted', target: 'review', map: {draft: 'output.summary'}},
      {outcome: 'blocked', target: 'wait', map: {}},
    ]
  );
  assert.deepEqual(
    JSON.parse(JSON.stringify(zh.workflowRouteEntries({
      on_result: {submitted: {task: 'review', map: {draft: 'output.summary'}}, blocked: 'wait'},
    }))),
    [
      {outcome: 'submitted', target: 'review', map: {draft: 'output.summary'}},
      {outcome: 'blocked', target: 'wait', map: {}},
    ]
  );
  assert.equal(zh.workflowRouteTargetLabel({task: 'finish'}), '结项');
  assert.equal(zh.workflowRouteTargetLabel({task: 'wait'}), '等待人工');
  assert.equal(en.workflowRouteTargetLabel({task: 'finish'}), 'Finish');
  assert.equal(zh.workflowMappingText({draft: 'output.summary'}), 'draft ← output.summary');
  assert.deepEqual(
    JSON.parse(JSON.stringify(zh.workflowTransitionBetween(
      withRoutes,
      {kind: 'review', on_result: {revise: 'draft'}},
    ))),
    {symbol: '⇄', forward: ['submitted'], backward: ['revise']}
  );
});

test('attention radar collects blocked roles, waiting tasks, stale subjects, and unclaimable tasks', () => {
  const {testApi} = loadCollaboration('zh-CN');
  const items = JSON.parse(JSON.stringify(testApi.collectAttentionItems(
    {roles: [{role_id: 'reviewer', name: '审核员', blocked_count: 1}]},
    [
      {task_id: 't1', title: '等待作者确认', normalized_status: 'waiting', workflow: {outcome_route: 'wait'}},
      {task_id: 't2', title: '稿件已更新', normalized_status: 'pending', workflow: {subject: {stale: true}}},
      {task_id: 't3', title: '缺能力任务', normalized_status: 'pending', eligibility: {status: 'none'}},
      {task_id: 't4', title: '正常完成', normalized_status: 'completed'},
    ]
  )));
  assert.deepEqual(items.map(i => i.kind), ['blocked_role', 'wait_task', 'stale_task', 'unclaimable_task']);
});

test('index.html and home.js wire all Collaboration Overview, Overview strip, manual ticket modal, and bookmark hooks', () => {
  const html = readFileSync(new URL('../src/cordate/web/static/index.html', import.meta.url), 'utf8');
  for (const snippet of [
    'href="/static/collaboration.css"',
    'src="/static/i18n-collaboration.js"',
    'src="/static/collaboration.js"',
    'data-page="collaboration"',
    'id="collaboration-page"',
    'id="collab-attention-bar"',
    'id="overview-collab-bar"',
    'id="collab-workflow-strip"',
    'id="collab-workflow-toolbar"',
    'id="collab-role-dialog"',
    'id="collab-task-dialog"',
    'id="workflow-ticket-dialog"',
    'id="task-workflow-kind"',
    'id="task-latest-only"',
  ]) {
    assert.ok(html.includes(snippet), `Expected index.html to include ${snippet}`);
  }
  const homeJs = readFileSync(new URL('../src/cordate/web/static/home.js', import.meta.url), 'utf8');
  assert.ok(homeJs.includes('overview|collaboration|tasks'), 'Expected home.js projectRoute to include collaboration');
});

test('all collaboration.js strings have English translations', () => {
  const {i18n} = loadCollaboration('en');
  const source = readFileSync(new URL('../src/cordate/web/static/collaboration.js', import.meta.url), 'utf8');
  const keys = [...new Set([...source.matchAll(/t\(['"]([^'"]+)['"]/g)].map(m => m[1]))]
    .filter(k => /[\u4e00-\u9fff]/.test(k));
  const missing = keys.filter(k => i18n.t(k) === k);
  assert.deepEqual(missing, []);
});
