import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const staticDir = new URL('../src/cordate/web/static/', import.meta.url);
const read = name => readFileSync(new URL(name, staticDir), 'utf8');
const plain = value => JSON.parse(JSON.stringify(value));

const WORKBENCH_I18N = [
  'i18n-workbench.js',
  'i18n-template-materials.js',
  'i18n-project.js',
  'i18n-materials.js',
  'i18n-errors.js',
  'i18n-external.js',
];
const APP_I18N = ['i18n.js', ...WORKBENCH_I18N, 'i18n-tasks.js'];

function appContext({url = 'http://127.0.0.1:8765/project/#tasks', lang = 'zh-CN'} = {}) {
  const storage = new Map([['cordate-language', lang]]);
  const context = vm.createContext({
    URL,
    URLSearchParams,
    Intl,
    location: new URL(url),
    navigator: {languages: [lang]},
    localStorage: {
      getItem: key => storage.get(key),
      setItem: (key, value) => storage.set(key, value),
    },
    sessionStorage: {getItem: () => null, setItem: () => {}},
  });
  for (const file of APP_I18N) {
    vm.runInContext(read(file), context, {filename: file});
  }
  vm.runInContext(read('tasks.js'), context, {filename: 'tasks.js'});
  return {context, i18n: context.CordateI18n, pure: context.TaskCenterPure, taskCenter: context.taskCenter};
}

function registeredDictionaries(files) {
  const result = {};
  for (const file of files) {
    const dictionaries = [];
    const context = vm.createContext({
      URL,
      URLSearchParams,
      Intl,
      location: new URL('http://127.0.0.1:8765/project/'),
      navigator: {languages: ['zh-CN']},
      localStorage: {getItem: () => null, setItem: () => {}},
      CordateI18n: {
        register: dictionary => dictionaries.push(dictionary),
        locale: () => 'zh-CN',
        date: () => '',
        number: value => String(value),
      },
      cordateText: source => source,
    });
    vm.runInContext(read(file), context, {filename: file});
    for (const dictionary of dictionaries) {
      for (const [key, value] of Object.entries(dictionary)) result[key] = {file, value};
    }
  }
  return result;
}

test('task-center i18n keys are bilingual, unique, and conflict-free', () => {
  const source = read('i18n-tasks.js');
  const literalKeys = [...source.matchAll(/^\s*(?:"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)')\s*:/gm)]
    .map(match => match[1] ?? match[2]);
  assert.equal(new Set(literalKeys).size, literalKeys.length, 'i18n-tasks.js has duplicate literal keys');

  const tasksDict = registeredDictionaries(['i18n-tasks.js']);
  assert.ok(Object.keys(tasksDict).length > 80);
  for (const [key, entry] of Object.entries(tasksDict)) {
    assert.ok(key.trim(), 'empty i18n key');
    assert.equal(typeof entry.value, 'string');
    assert.ok(entry.value.trim(), `missing English text for ${key}`);
    assert.notEqual(entry.value, key, `English value for ${key} should be translated`);
  }

  const existing = registeredDictionaries(WORKBENCH_I18N);
  const conflicts = Object.entries(tasksDict)
    .filter(([key, entry]) => existing[key] && existing[key].value !== entry.value)
    .map(([key, entry]) => `${key}: ${entry.value} != ${existing[key].value}`);
  assert.deepEqual(conflicts, [], 'existing keys must not receive a different translation');

  const zh = appContext({url: 'http://127.0.0.1:8765/project/#tasks', lang: 'zh-CN'});
  const en = appContext({url: 'http://127.0.0.1:8765/project/?lang=en#tasks', lang: 'en'});
  assert.equal(zh.i18n.t('任务中心'), '任务中心');
  assert.equal(en.i18n.t('任务中心'), 'Task center');
  for (const [key, entry] of Object.entries(tasksDict)) {
    assert.equal(en.i18n.t(key), entry.value, `English lookup mismatch for ${key}`);
  }
  assert.equal(en.i18n.t('待处理'), 'Pending');
  assert.equal(en.i18n.t('状态待确认'), 'Status pending confirmation');
  assert.equal(en.i18n.t('主动触发'), 'Active trigger');
  assert.equal(en.i18n.t('被动申领'), 'Passive claim');
  assert.equal(en.i18n.t('资格匹配结果由节点确认'), 'Eligibility is confirmed by the node');
  assert.equal(en.i18n.t('不限资格'), 'No eligibility restrictions');
  assert.equal(typeof zh.taskCenter, 'object');
  assert.equal(typeof zh.pure, 'object');
});

test('index.html wires the navigation, styles, scripts, and accessible task skeleton', () => {
  const html = read('index.html');
  const workspaceAt = html.indexOf('id="workspace"');
  const tasksAt = html.indexOf('<section id="tasks-page" class="page hidden">');
  const mainEnd = html.indexOf('</main>');
  assert.ok(workspaceAt >= 0 && tasksAt > workspaceAt && tasksAt < mainEnd, 'tasks page must live inside #workspace');

  const overviewNav = html.indexOf('data-page="overview"');
  const tasksNav = html.indexOf('data-page="tasks"');
  const externalNav = html.indexOf('../external/tasks/');
  assert.ok(overviewNav >= 0 && overviewNav < tasksNav && tasksNav < externalNav,
    'tasks nav belongs in the project group after overview and before external tasks');
  const navStart = html.lastIndexOf('<button', tasksNav);
  const navEnd = html.indexOf('</button>', tasksNav) + '</button>'.length;
  const navSnippet = html.slice(navStart, navEnd);
  assert.match(navSnippet, /<use href="#i-tasks"\/>/);
  assert.doesNotMatch(navSnippet, /#i-review/);
  assert.match(html, /<symbol id="i-tasks" viewBox="0 0 24 24">/);
  assert.match(html, /href="\.\.\/external\/tasks\/"/, 'external task entry stays independent');

  const linkAt = html.indexOf('/static/task-center.css');
  assert.ok(linkAt >= 0 && linkAt < html.indexOf('</head>'));
  const before = needle => html.indexOf(needle);
  const i18nAt = before('/static/i18n.js"');
  const i18nTasksAt = before('/static/i18n-tasks.js"');
  const appAt = before('/static/app.js"');
  const tasksScriptAt = before('/static/tasks.js"');
  assert.ok(i18nAt >= 0 && i18nTasksAt > i18nAt, 'i18n-tasks.js loads after i18n.js');
  assert.ok(tasksScriptAt > i18nTasksAt, 'tasks.js loads after i18n-tasks.js');
  assert.ok(tasksScriptAt > appAt, 'tasks.js loads after app.js');

  const graphAt = html.indexOf('<section id="graph-page"');
  const section = html.slice(tasksAt, graphAt);
  assert.doesNotMatch(section, /<form\b/, 'task center is read-only and has no forms');
  for (const id of [
    'task-summary', 'tasks-status', 'task-search', 'task-clear-filters', 'task-status-chips',
    'task-kind', 'task-role', 'task-dispatch', 'task-eligibility', 'task-layout',
    'task-list', 'task-more', 'task-detail-panel', 'task-detail', 'task-detail-back', 'task-detail-status',
  ]) {
    assert.match(section, new RegExp(`id="${id}"`), `missing #${id}`);
  }
  assert.match(section, /id="tasks-status"[^>]*role="status"[^>]*aria-live="polite"/);
  assert.match(section, /id="task-detail-status"[^>]*role="status"[^>]*aria-live="polite"/);
  assert.match(section, /id="task-list"[^>]*aria-busy="false"/);
  assert.match(section, /id="task-detail-panel"[^>]*aria-busy="false"/);
  assert.match(section, /class="task-layout"/);
  assert.match(section, /class="panel task-list-panel"/);
  assert.match(section, /class="panel task-detail-panel"/);
  assert.match(section, /aria-label="任务筛选"/);
  assert.match(section, /aria-label="按状态筛选"/);
  assert.match(section, /placeholder="搜索任务标题或编号"/);

  const css = read('task-center.css');
  assert.match(css, /@media\(max-width:900px\)/);
  assert.match(css, /#tasks-page:not\(\.detail-open\) \.task-detail-panel/);
  assert.match(css, /\.detail-open \.task-list-panel/);
  assert.match(css, /prefers-reduced-motion/);
});

test('all task-center UI strings and static labels resolve in English', () => {
  const en = appContext({url: 'http://127.0.0.1:8765/project/?lang=en#tasks', lang: 'en'});
  const source = read('tasks.js');
  const literalKeys = new Set();
  for (const match of source.matchAll(/(?:\bt|translate)\(\s*(?:"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)')/g)) {
    const key = match[1] ?? match[2];
    if (/\p{Script=Han}/u.test(key)) literalKeys.add(key);
  }
  assert.ok(literalKeys.size > 60, 'task center should have a broad localized surface');
  for (const key of literalKeys) {
    assert.notEqual(en.i18n.t(key), key, `missing English translation for ${key}`);
  }
  for (const map of [
    en.pure.STATUS_LABELS,
    en.pure.ELIGIBILITY_LABELS,
    en.pure.DISPATCH_LABELS,
    en.pure.DISPATCH_DESCRIPTIONS,
    en.pure.CLAIM_STATE_LABELS,
  ]) {
    for (const value of Object.values(map)) {
      assert.notEqual(en.i18n.t(value), value, `missing English translation for ${value}`);
    }
  }
  const html = read('index.html');
  const section = html.slice(html.indexOf('<section id="tasks-page"'), html.indexOf('<section id="graph-page"'));
  const staticTexts = new Set();
  for (const match of section.matchAll(/>([^<>]*[\u4e00-\u9fff][^<>]*)</g)) staticTexts.add(match[1].trim());
  for (const match of section.matchAll(/(?:aria-label|placeholder|title)="([^"]*[\u4e00-\u9fff][^"]*)"/g)) {
    staticTexts.add(match[1].trim());
  }
  for (const text of staticTexts) {
    assert.notEqual(en.i18n.t(text), text, `missing English translation for static label ${text}`);
  }
});

test('status codes, eligibility states, and dispatch modes map without downgrading', () => {
  const zh = appContext();
  const en = appContext({url: 'http://127.0.0.1:8765/project/?lang=en#tasks', lang: 'en'});
  const p = zh.pure;
  const pe = en.pure;

  for (const code of ['pending', 'active', 'waiting', 'needs_attention', 'completed', 'cancelled', 'unknown']) {
    assert.equal(p.statusCode(code), code);
    assert.equal(p.statusInfo(code).code, code);
    assert.equal(p.statusInfo(code).labelKey, p.STATUS_LABELS[code]);
    assert.equal(pe.statusInfo(code).label, en.i18n.t(p.STATUS_LABELS[code]));
  }
  assert.equal(p.statusCode('mystery'), 'unknown');
  assert.equal(p.statusInfo('mystery').labelKey, '状态待确认');
  assert.equal(p.statusInfo('mystery').raw, 'mystery');
  assert.equal(pe.statusInfo('mystery').label, 'Status pending confirmation');

  for (const state of ['available', 'busy', 'none', 'unknown']) {
    assert.equal(p.eligibilityInfo({status: state}).state, state);
    assert.equal(p.eligibilityInfo({status: state}).labelKey, p.ELIGIBILITY_LABELS[state]);
  }
  assert.equal(p.eligibilityInfo({status: 'unexpected'}).state, 'unknown');
  const unknownSource = {status: 'unknown', eligible_count: 0, available_count: 0, required_capabilities: ['python']};
  const unknown = p.eligibilityInfo(unknownSource);
  assert.equal(unknown.state, 'unknown');
  assert.equal(unknown.showCounts, false);
  assert.equal(unknown.eligibleCount, null);
  assert.equal(unknown.availableCount, null);
  assert.equal(unknown.labelKey, '资格匹配结果由节点确认');
  assert.deepEqual(plain(unknown.requiredCapabilities), ['python']);
  const unknownSummary = p.eligibilitySummary(unknownSource);
  assert.equal(unknownSummary.showCounts, false);
  assert.equal(unknownSummary.text, '资格匹配结果由节点确认');
  assert.doesNotMatch(unknownSummary.text, /\b0\b/, 'unknown eligibility must not read as zero people');
  const unknownEn = pe.eligibilitySummary(unknownSource);
  assert.equal(unknownEn.text, 'Eligibility is confirmed by the node');
  assert.doesNotMatch(unknownEn.text, /\b0\b/);

  const available = p.eligibilitySummary({status: 'available', eligible_count: 2, available_count: 1});
  assert.equal(available.showCounts, true);
  assert.match(available.text, /2/);
  assert.match(available.text, /1/);
  const none = p.eligibilityInfo({status: 'none'});
  assert.equal(none.unrestricted, true);
  assert.equal(p.eligibilityInfo({
    status: 'unknown',
    required_capabilities: [],
    reasons: [{code: 'invalid_task_requirements'}],
  }).unrestricted, false);
  assert.equal(p.eligibilityInfo({
    status: 'available',
    required_capabilities: ['analysis'],
    allowed_roles: ['worker'],
    allowed_models: ['model-a'],
    allowed_executors: ['codex'],
  }).hasRestrictions, true);

  for (const mode of ['active_trigger', 'passive_claim']) {
    const info = p.dispatchInfo({mode});
    assert.equal(info.mode, mode);
    assert.equal(info.known, true);
    assert.equal(info.labelKey, p.DISPATCH_LABELS[mode]);
    assert.ok(info.descriptionKey);
    assert.ok(info.description.length > 0);
  }
  assert.equal(pe.dispatchInfo('active_trigger').label, 'Active trigger');
  assert.equal(pe.dispatchInfo('passive_claim').label, 'Passive claim');
  assert.match(pe.dispatchInfo('active_trigger').description, /trigger/i);
  assert.match(pe.dispatchInfo('passive_claim').description, /claim/i);
  const unknownMode = p.dispatchInfo('manual');
  assert.equal(unknownMode.known, false);
  assert.equal(unknownMode.mode, 'manual');
  assert.match(unknownMode.label, /manual/);
});

test('claim states are bilingual, fall back to unknown, and stay separate from dispatch mode', () => {
  const zh = appContext();
  const en = appContext({url: 'http://127.0.0.1:8765/project/?lang=en#tasks', lang: 'en'});
  const p = zh.pure;
  const pe = en.pure;

  assert.deepEqual(
    plain(p.CLAIM_STATE_KEYS),
    ['claimable', 'claimed', 'unavailable', 'unknown'],
  );
  const expectedZh = {
    claimable: '可申领',
    claimed: '已申领',
    unavailable: '暂不可申领',
    unknown: '申领状态待确认',
  };
  const expectedEn = {
    claimable: 'Claimable',
    claimed: 'Claimed',
    unavailable: 'Not claimable',
    unknown: 'Claim status pending confirmation',
  };
  for (const state of p.CLAIM_STATE_KEYS) {
    const info = p.claimStateInfo({claim_state: state});
    assert.equal(info.state, state);
    assert.equal(info.known, true);
    assert.equal(info.labelKey, p.CLAIM_STATE_LABELS[state]);
    assert.equal(info.label, expectedZh[state]);
    const enInfo = pe.claimStateInfo({claim_state: state});
    assert.equal(enInfo.state, state);
    assert.equal(enInfo.label, expectedEn[state]);
    assert.equal(en.i18n.t(p.CLAIM_STATE_LABELS[state]), expectedEn[state]);
  }

  // Missing or unrecognized claim_state falls back to the explicit unknown copy.
  const missing = p.claimStateInfo({mode: 'passive_claim'});
  assert.equal(missing.state, 'unknown');
  assert.equal(missing.label, '申领状态待确认');
  const missingEn = pe.claimStateInfo({mode: 'passive_claim'});
  assert.equal(missingEn.label, 'Claim status pending confirmation');
  const bogus = p.claimStateInfo({mode: 'passive_claim', claim_state: 'mystery'});
  assert.equal(bogus.state, 'unknown');
  assert.equal(bogus.known, false);
  assert.equal(bogus.raw, 'mystery');
  assert.equal(bogus.label, '申领状态待确认');
  const hidden = p.claimStateInfo({mode: 'active_trigger', claim_state: null});
  assert.equal(hidden.state, '');
  assert.equal(hidden.label, '');
  assert.equal(p.claimStateInfo(null).state, '');

  // The dispatch mode label and the claim badge are separate fields and never conflated.
  const passive = p.dispatchInfo({mode: 'passive_claim', claim_state: 'claimable'});
  assert.equal(passive.mode, 'passive_claim');
  assert.equal(passive.label, '被动申领');
  assert.equal(passive.claimState.state, 'claimable');
  assert.equal(passive.claimState.label, '可申领');
  assert.notEqual(passive.label, passive.claimState.label);
  const passiveEn = pe.dispatchInfo({mode: 'passive_claim', claim_state: 'claimed'});
  assert.equal(passiveEn.label, 'Passive claim');
  assert.equal(passiveEn.claimState.label, 'Claimed');
  const active = p.dispatchInfo({mode: 'active_trigger', claim_state: null});
  assert.equal(active.label, '主动触发');
  assert.equal(active.claimState.state, '');
  assert.equal(active.claimStateLabel, '');
  const activeEn = pe.dispatchInfo({mode: 'active_trigger', claim_state: null});
  assert.equal(activeEn.label, 'Active trigger');
  assert.equal(activeEn.claimStateLabel, '');
  const missingDispatch = p.dispatchInfo({mode: 'passive_claim'});
  assert.equal(missingDispatch.label, '被动申领');
  assert.equal(missingDispatch.claimState.state, 'unknown');
  assert.equal(missingDispatch.claimStateLabel, '申领状态待确认');
  const bogusDispatch = p.dispatchInfo({mode: 'passive_claim', claim_state: 'mystery'});
  assert.equal(bogusDispatch.claimState.state, 'unknown');
  assert.equal(bogusDispatch.claimState.known, false);
  assert.equal(bogusDispatch.claimStateLabel, '申领状态待确认');

  assert.equal(
    p.formatReason({code: 'claim_not_enabled', params: {group: 'transient'}}),
    '实例组 transient 未启用被动认领（可设置 claimable: true）',
  );
  assert.equal(
    pe.formatReason({code: 'claim_not_enabled', params: {group: 'transient'}}),
    'Instance group transient is not enabled for passive claiming (set claimable: true)',
  );
  assert.equal(
    p.formatReason({code: 'no_claim_capacity', params: {groups: ['burst']}}),
    '可认领实例组 burst 当前没有可用容量',
  );
  assert.equal(
    pe.formatReason({code: 'no_claim_capacity', params: {groups: ['burst']}}),
    'Claimable instance groups burst currently have no available capacity',
  );
  const zhIdle = p.formatReason({code: 'no_idle_resident_instance', params: {groups: ['residents']}});
  assert.match(zhIdle, /residents/);
  const enIdle = pe.formatReason({code: 'no_idle_resident_instance', params: {groups: ['residents']}});
  assert.match(enIdle, /residents/);
  assert.match(enIdle, /idle/i);
});

test('max_claims stays informative without altering claim states or dispatch modes', () => {
  const zh = appContext();
  const en = appContext({url: 'http://127.0.0.1:8765/project/?lang=en#tasks', lang: 'en'});
  const p = zh.pure;
  const pe = en.pure;

  assert.equal(p.eligibilityInfo({status: 'available', max_claims: null}).maxClaims, null);
  assert.equal(p.eligibilityInfo({status: 'available', max_claims: 0}).maxClaims, 0);
  assert.equal(p.eligibilityInfo({status: 'available', max_claims: 2}).maxClaims, 2);
  assert.equal(p.eligibilityInfo({status: 'available'}).maxClaims, null);
  assert.equal(p.eligibilityInfo({status: 'available', max_claims: -1}).maxClaims, null);
  assert.equal(p.eligibilityInfo({status: 'available', max_claims: '2'}).maxClaims, null);
  assert.equal(en.i18n.t('认领上限'), 'Claim limit');

  const limited = p.eligibilityInfo({
    status: 'available',
    eligible_count: 1,
    available_count: 1,
    max_claims: 0,
  });
  assert.equal(limited.state, 'available');
  assert.equal(limited.unrestricted, false, 'a claim limit is still a restriction');
  assert.equal(p.eligibilityInfo({status: 'available'}).unrestricted, true);

  const unknown = p.eligibilityInfo({
    status: 'unknown',
    eligible_count: 0,
    available_count: 0,
    max_claims: 0,
  });
  assert.equal(unknown.state, 'unknown');
  assert.equal(unknown.showCounts, false);
  assert.equal(unknown.maxClaims, 0);
  assert.doesNotMatch(p.eligibilitySummary(unknown).text, /\b0\b/);

  // All four claim states, the unknown fallback, and dispatch-mode separation
  // stay intact when claim state is inspected next to max_claims metadata.
  for (const state of p.CLAIM_STATE_KEYS) {
    const dispatch = p.dispatchInfo({mode: 'passive_claim', claim_state: state, max_claims: 0});
    assert.equal(dispatch.mode, 'passive_claim');
    assert.equal(dispatch.claimState.state, state);
    assert.notEqual(dispatch.label, dispatch.claimState.label);
  }
  const unknownFallback = p.dispatchInfo({
    mode: 'passive_claim',
    claim_state: 'mystery',
    max_claims: 0,
  });
  assert.equal(unknownFallback.mode, 'passive_claim');
  assert.equal(unknownFallback.claimState.state, 'unknown');
  assert.equal(unknownFallback.claimState.known, false);
  const active = p.dispatchInfo({mode: 'active_trigger', claim_state: null, max_claims: 0});
  assert.equal(active.claimState.state, '');
  assert.equal(active.label, '主动触发');
  assert.equal(
    pe.dispatchInfo({mode: 'passive_claim', claim_state: 'unavailable', max_claims: 0})
      .claimState.label,
    'Not claimable',
  );
});

test('routes, API paths, cursor resets, dedupe, and stale responses are deterministic', () => {
  const p = appContext().pure;
  assert.deepEqual(plain(p.parseRoute('#tasks')), {page: 'tasks', taskId: ''});
  assert.deepEqual(plain(p.parseRoute('#tasks/task-1')), {page: 'tasks', taskId: 'task-1'});
  assert.deepEqual(plain(p.parseRoute('#tasks/task%2F1')), {page: 'tasks', taskId: 'task/1'});
  assert.deepEqual(plain(p.parseRoute('#overview')), {page: 'overview', taskId: ''});
  assert.equal(p.taskHash('task/1'), '#tasks/task%2F1');
  assert.equal(p.taskHash(''), '#tasks');

  assert.equal(p.buildTasksApiPath({}, '', 30), '/api/workbench/tasks?limit=30');
  assert.equal(
    p.buildTasksApiPath({
      status: 'pending',
      kind: 'review',
      role: 'worker',
      dispatch_mode: 'active_trigger',
      eligibility: 'unknown',
      q: '  alpha  ',
    }, 'c1', 30),
    '/api/workbench/tasks?status=pending&kind=review&role=worker&dispatch_mode=active_trigger&eligibility=unknown&q=alpha&cursor=c1&limit=30',
  );
  assert.equal(p.taskDetailApiPath('task/1'), '/api/workbench/tasks/task%2F1');

  assert.equal(p.cursorAfterFilterChange({status: 'pending'}, {status: 'pending'}, 'c1'), 'c1');
  assert.equal(p.cursorAfterFilterChange({status: 'pending'}, {status: 'active'}, 'c1'), '');

  const initial = p.createListState({});
  const firstRequest = p.startListRequest(initial, {status: 'pending'});
  const firstPage = p.applyListResponse(firstRequest, firstRequest.requestSeq, {
    items: [{task_id: 'a'}, {task_id: 'b'}],
    next_cursor: 'c1',
    summary: {total: 3, by_status: {pending: 2}},
  });
  assert.equal(firstPage.nextCursor, 'c1');
  const changed = p.startListRequest(firstPage, {status: 'active'});
  assert.equal(changed.nextCursor, null, 'filter changes reset cursor');
  assert.deepEqual(plain(changed.items), []);

  const moreRequest = p.startListRequest(firstPage, firstPage.filters, {append: true});
  assert.equal(moreRequest.nextCursor, 'c1');
  assert.equal(moreRequest.loadingMore, true);
  const secondPage = p.applyListResponse(moreRequest, moreRequest.requestSeq, {
    items: [{task_id: 'b'}, {task_id: 'c'}],
    next_cursor: null,
    summary: {total: 3, by_status: {pending: 3}},
  });
  assert.deepEqual(plain(secondPage.items.map(item => item.task_id)), ['a', 'b', 'c']);
  assert.equal(secondPage.nextCursor, null);

  const older = p.startListRequest(initial, {status: 'pending'});
  const newer = p.startListRequest(older, {status: 'active'});
  const stale = p.applyListResponse(newer, older.requestSeq, {
    items: [{task_id: 'stale'}],
    summary: {total: 1, by_status: {pending: 1}},
  });
  assert.equal(stale, newer, 'stale response leaves newer filter state untouched');
  assert.deepEqual(plain(stale.items), []);
  assert.equal(stale.filters.status, 'active');
  const fresh = p.applyListResponse(newer, newer.requestSeq, {
    items: [{task_id: 'fresh'}],
    next_cursor: null,
    summary: {total: 1, by_status: {active: 1}},
  });
  assert.deepEqual(plain(fresh.items.map(item => item.task_id)), ['fresh']);
  assert.equal(fresh.summary.by_status.active, 1);
  const staleError = p.applyListError(newer, older.requestSeq, 'old failure');
  assert.equal(staleError, newer, 'stale errors must not replace a newer filter request');

  const deep = {...secondPage, pageDepth: 2};
  const background = p.applyBackgroundListResponse(deep, deep.requestSeq, {
    items: [{task_id: 'refreshed'}],
    next_cursor: null,
    summary: {total: 9, by_status: {pending: 9}},
  });
  assert.deepEqual(plain(background.items.map(item => item.task_id)), ['a', 'b', 'c'],
    'background refresh keeps already loaded pages');
  assert.equal(background.summary.total, 9);
  assert.equal(p.summaryValue({by_status: {pending: 0, active: 4}}, 'pending'), 0);
  assert.equal(p.summaryValue({by_status: {active: 4}}, 'missing'), null);
  assert.equal(p.resultTotal({total: 5, by_status: {pending: 2, active: 3}}, {status: 'pending'}), 2);
  assert.equal(p.resultTotal({total: 5, by_status: {pending: 2, active: 3}}, {}), 5);
});

test('actions honor backend decisions and task data never uses HTML string rendering', () => {
  const p = appContext().pure;
  const actions = p.navigationActions([
    {id: 'open_source_record', decision: 'allowed', target: {material: 'materials/books', record_id: 'r1'}},
    {id: 'open_conversation', decision: 'denied', denied_reason_code: 'forbidden', target: {instance_id: 'i1'}},
    {id: 'open_conversation', decision: 'hidden', target: {instance_id: 'i2'}},
    {id: 'delete_task', decision: 'allowed'},
  ]);
  assert.deepEqual(plain(actions.map(entry => [entry.id, entry.decision])), [
    ['open_source_record', 'allowed'],
    ['open_conversation', 'denied'],
  ]);
  assert.equal(p.navigationActions([{id: 'open_conversation', decision: 'blocked'}])[0].decision, 'denied');
  assert.equal(p.navigationActions([{id: 'open_conversation'}])[0].decision, 'denied');
  assert.equal(p.navigationActions([{id: 'open_conversation', decision: 'hidden'}]).length, 0);

  assert.deepEqual(
    plain(p.resolveSourceTarget({target: {material: 'materials/books', record_id: 'r1'}}, {source: {material: 'other', record_id: 'r0'}})),
    {material: 'materials/books', recordId: 'r1'},
  );
  assert.deepEqual(
    plain(p.resolveSourceTarget({target: {}}, {source: {material: 'books', record_id: 'r0'}})),
    {material: 'books', recordId: 'r0'},
  );
  assert.deepEqual(
    plain(p.resolveConversationTarget(
      {target: {execution_id: 'e1'}},
      {executions: [{execution_id: 'e1', instance_id: 'inst-1', state: 'running'}]},
    )),
    {instanceId: 'inst-1', executionId: 'e1', status: 'running'},
  );

  const source = read('tasks.js');
  assert.doesNotMatch(source, /\.innerHTML\b|insertAdjacentHTML|outerHTML|document\.write\b/);
  assert.doesNotMatch(source, /\b(?:POST|PUT|PATCH|DELETE)\b/);
  assert.doesNotMatch(source, /\bmethod\s*:/);
  assert.doesNotMatch(source, /\bfetch\s*\(/);
  const apiLines = source.split('\n').filter(line => /\bapi\s*\(/.test(line));
  assert.ok(apiLines.length >= 2, 'tasks.js should use the shared API client');
  for (const line of apiLines) {
    assert.match(line, /await api\((?:buildTasksApiPath|taskDetailApiPath)\(/,
      `task center must only issue read-only task GETs: ${line.trim()}`);
  }
  assert.match(source, /aria-busy/);
  assert.match(source, /aria-pressed/);
  assert.match(source, /aria-current/);
  assert.match(source, /globalThis\.taskCenter\s*=/);
  assert.match(source, /globalThis\.TaskCenterPure\s*=/);
});

test('workflow task contracts render routes, mappings, schemas, and pinned references', () => {
  const zh = appContext();
  const en = appContext({url: 'http://127.0.0.1:8765/project/?lang=en#tasks', lang: 'en'});
  const p = zh.pure;
  const pe = en.pure;

  const contract = {
    routes: [
      {outcome: 'submitted', target: 'review', map: {draft: 'output.summary', source: 'input.source'}},
      {outcome: 'blocked', target: 'wait', map: {}},
      {outcome: 'accepted', target: 'finish', map: {}},
    ],
    on_result: {submitted: 'review', blocked: 'wait'},
    input_schema: [{name: 'source', type: 'record_ref', required: true, description: '参考记录', enum: null, pin: true}],
    output_schema: [{name: 'summary', type: 'string', required: true, description: '摘要', enum: null, pin: false}],
    input: {source: {material: 'manuscript', id: 'm1'}},
    output: {summary: 'done'},
    input_pins: [{
      field: 'source', material: 'manuscript', record_id: 'm1',
      pinned_revision: 2, current_revision: 3, stale: true,
      record_state: 'active', readable: true,
    }],
  };

  assert.deepEqual(
    plain(p.workflowRoutes(contract)),
    [
      {outcome: 'submitted', target: 'review', map: {draft: 'output.summary', source: 'input.source'}},
      {outcome: 'blocked', target: 'wait', map: {}},
      {outcome: 'accepted', target: 'finish', map: {}},
    ],
    'routes take precedence and keep their order and mapping',
  );
  assert.deepEqual(
    plain(p.workflowRoutes({on_result: {submitted: 'review', blocked: 'wait'}})),
    [
      {outcome: 'submitted', target: 'review', map: {}},
      {outcome: 'blocked', target: 'wait', map: {}},
    ],
    'legacy flat on_result still renders as routes',
  );
  assert.deepEqual(
    plain(p.workflowRoutes({on_result: {submitted: {task: 'review', map: {draft: 'output.summary'}}}})),
    [{outcome: 'submitted', target: 'review', map: {draft: 'output.summary'}}],
    'object route targets remain readable if a caller supplies the raw contract',
  );
  assert.equal(
    p.workflowMappingText({draft: 'output.summary', source: 'input.source'}),
    'draft ← output.summary · source ← input.source',
  );
  assert.equal(p.workflowMappingText(null), '');
  assert.equal(p.workflowRouteTarget({task: 'review'}), 'review');
  assert.equal(p.workflowRouteTarget('wait'), 'wait');
  assert.equal(p.workflowRouteTarget(''), '');

  assert.equal(p.workflowRouteTargetLabel('finish'), '结项');
  assert.equal(p.workflowRouteTargetLabel({task: 'finish'}), '结项');
  assert.equal(p.workflowRouteTargetLabel('wait'), '等待人工处理');
  assert.equal(p.workflowRouteTargetLabel({task: 'review'}), 'review');
  assert.equal(pe.workflowRouteTargetLabel('finish'), 'Finish');
  assert.equal(pe.workflowRouteTargetLabel({task: 'wait'}), 'Waiting for human action');

  for (const [key, expected] of [
    ['任务契约', 'Task contract'],
    ['任务输入', 'Task input'],
    ['任务输出', 'Task output'],
    ['输入契约', 'Input contract'],
    ['输出契约', 'Output contract'],
    ['必填', 'Required'],
    ['未设置输入。', 'No task input set.'],
    ['未设置输出。', 'No task output set.'],
    ['字段映射', 'Field mapping'],
    ['钉住引用', 'Pinned references'],
    ['引用不可读', 'Reference is not readable'],
    ['引用已更新至 v{rev}，需重新送交', 'Reference updated to v{rev}; resend required'],
    ['引用已作废', 'Reference is void'],
  ]) {
    assert.equal(en.i18n.t(key), expected, `missing English contract copy for ${key}`);
  }
  assert.equal(
    en.i18n.t('引用已更新至 v{rev}，需重新送交', {rev: 3}),
    'Reference updated to v3; resend required',
  );

  const source = read('tasks.js');
  for (const snippet of [
    'wf.input_schema',
    'wf.output_schema',
    'wf.input_pins',
    'workflowRoutes(wf)',
    'workflowContractBlock',
    'workflowPinRow',
    '字段映射',
    '引用已更新至 v{rev}，需重新送交',
    '引用已作废',
    'aria-label',
  ]) {
    assert.ok(source.includes(snippet), `expected tasks.js to render ${snippet}`);
  }
});

test('flat task contracts expose lifecycle, priority, stages, routes, evidence, and new filters', () => {
  const zh = appContext();
  const en = appContext({url: 'http://127.0.0.1:8765/project/?lang=en#tasks', lang: 'en'});
  const p = zh.pure;
  const pe = en.pure;

  const task = {
    task_id: 'task_contract_1',
    projection: 'task_contract',
    type_id: 'research',
    type_title: '研究任务',
    lifecycle_status: 'suspended',
    lifecycle_status_raw: 'suspended',
    normalized_status: 'waiting',
    priority: 'P1',
    priority_label: 'P1',
    priority_rank: 1,
    stage: {
      id: 'review',
      title: '审核',
      description: '审核初稿',
      index: 2,
      total: 2,
      attempt: 3,
      known: true,
      result_schema: [
        {name: 'verdict', type: 'string', required: true, description: '结论', enum: ['accept', 'revise']},
      ],
      routes: [
        {on: 'accept', action: 'finish', to_outcome: 'accepted', require_reason: true},
        {on: 'revise', action: 'return', to_stage: 'draft'},
        {on: 'pause', action: 'wait', label: '等待回复'},
        {on: 'handoff', action: 'transfer', to_assignee: 'researcher', to_stage: 'draft'},
      ],
    },
    stage_results: [
      {stage: 'draft', attempt: 1, outcome: 'submit', result: {summary: 'v1'}, reason: '完成', evidence_refs: [], at: '2026-01-01T01:00:00Z', actor: {role_id: 'researcher'}, transition: {action: 'next_stage', to: 'review'}},
    ],
    priority_history: [
      {from: 'P2', to: 'P1', reason: '紧急', at: '2026-01-01T02:00:00Z'},
    ],
    evidence_refs: [
      {material: 'secrets', record_id: 'r1', readable: false},
      {material: 'notes', record_id: 'r2', readable: true, title: '证据', pinned_revision: 1, current_revision: 2, stale: true, show_in_web: true},
    ],
    input: {question: 'Q'},
    assignee: {role_id: 'reviewer', role_label: '审核员', instance_id: 'inst-1'},
    outcome: 'accepted',
    outcome_label: null,
    dispatch: {mode: 'claimed', claim_state: 'claimable'},
    task_type: {
      id: 'research',
      title: '研究任务',
      stages: [{id: 'draft', title: '起草', index: 1}, {id: 'review', title: '审核', index: 2}],
      outcomes: ['submit', 'accept'],
      input_schema: [{name: 'question', type: 'string', required: true, description: '问题'}],
    },
  };

  assert.equal(p.isContractTask(task), true);
  assert.equal(p.isContractTask({task_id: 'legacy'}), false);
  const lifecycle = p.lifecycleInfo(task);
  assert.equal(lifecycle.code, 'suspended');
  assert.equal(lifecycle.label, '已暂停');
  assert.equal(lifecycle.tone, 'waiting');
  assert.equal(pe.lifecycleInfo(task).label, 'Paused');
  assert.equal(p.lifecycleInfo({lifecycle_status: 'failed', normalized_status: 'needs_attention'}).tone, 'needs_attention');
  assert.equal(pe.lifecycleInfo({lifecycle_status: 'failed', normalized_status: 'needs_attention'}).label, 'Failed');

  const priority = p.priorityInfo(task);
  assert.equal(priority.code, 'P1');
  assert.equal(priority.rank, 1);
  assert.match(priority.label, /P1/);
  assert.equal(pe.priorityInfo('P0').label, 'P0 · Critical');
  for (const map of [pe.LIFECYCLE_LABELS, pe.PRIORITY_LABELS, pe.ROUTE_ACTION_LABELS]) {
    for (const value of Object.values(map)) {
      assert.notEqual(en.i18n.t(value), value, `missing English translation for ${value}`);
    }
  }
  assert.equal(p.priorityInfo('P9').known, false);
  assert.equal(p.priorityInfo('P9').rank, null);
  assert.equal(p.priorityInfo(null).label, '未设置优先级');
  assert.equal(pe.priorityInfo(null).label, 'No priority set');

  const stage = p.stageInfo(task);
  assert.equal(stage.id, 'review');
  assert.equal(stage.title, '审核');
  assert.equal(stage.index, 2);
  assert.equal(stage.total, 2);
  assert.equal(stage.attempt, 3);
  assert.equal(stage.resultSchema.length, 1);
  const routes = p.stageRoutes(task);
  assert.deepEqual(plain(routes.map(route => route.action)), [
    'finish', 'return', 'wait', 'transfer',
  ]);
  assert.equal(routes[0].actionLabel, '完成');
  assert.equal(pe.stageRoutes(task)[0].actionLabel, 'Complete');
  assert.equal(p.stageResults(task).length, 1);
  assert.equal(p.priorityHistoryOf(task).length, 1);
  assert.equal(p.evidenceRefsOf(task).length, 2);
  assert.equal(p.taskTypeInfo(task).title, '研究任务');
  assert.equal(p.stageTitleFor(task, 'draft'), '起草');
  assert.equal(p.transitionDisplay(task, {next: 'review'}, 'draft'), '下一阶段 · 审核');
  assert.equal(p.transitionDisplay(task, {next: 'draft'}, 'review'), '打回 · 起草');
  assert.equal(p.transitionDisplay(task, {complete: 'accepted'}, 'review'), '完成 · accepted');
  assert.equal(p.transitionDisplay(task, {wait: true}, 'review'), '等待');
  assert.equal(
    p.transitionDisplay(task, {transfer: {role: 'researcher', stage: 'draft', dispatch: 'assigned'}}, 'review'),
    '转交 · 起草 · researcher · 指定承接',
  );
  assert.equal(p.assigneeText(task.assignee, task), '审核员 · inst-1');
  assert.equal(p.outcomeText(task), 'accepted');

  const path = p.buildTasksApiPath({
    task_type: 'research',
    stage: 'review',
    priority: 'P1',
    status: 'waiting',
  }, '', 30);
  assert.equal(
    path,
    '/api/workbench/tasks?status=waiting&task_type=research&stage=review&priority=P1&limit=30',
  );
  const initial = p.createListState({});
  assert.equal(initial.taskContract, null);
  const request = p.startListRequest(initial, {});
  const applied = p.applyListResponse(request, request.requestSeq, {
    items: [{task_id: 'task_contract_1'}],
    summary: {total: 1, by_status: {waiting: 1}},
    facets: {task_types: [{id: 'research', label: '研究任务'}]},
    task_contract: {material: 'tasks', types: [{id: 'research', title: '研究任务'}]},
  });
  assert.equal(applied.taskContract.material, 'tasks');
  assert.equal(applied.facets.task_types[0].id, 'research');
  assert.equal(pe.priorityInfo({priority: 'P2', priority_label: 'P2'}).label, 'P2 · Normal');

  const html = read('index.html');
  for (const id of ['task-type-wrap', 'task-type', 'task-stage-wrap', 'task-stage', 'task-priority-wrap', 'task-priority']) {
    assert.match(html, new RegExp(`id="${id}"`), `missing #${id}`);
  }
  assert.match(html, /id="task-type"[^>]*aria-label="按任务类型筛选"/);
  assert.match(html, /id="task-stage"[^>]*aria-label="按阶段筛选"/);
  assert.match(html, /id="task-priority"[^>]*aria-label="按优先级筛选"/);
  const css = read('task-center.css');
  for (const selector of [
    '.task-priority-tag',
    '.task-stage-tag',
    '.task-stage-timeline',
    '.task-stage-route',
    '.task-priority-history',
    '.task-evidence-list',
    '.task-transfer-link',
  ]) {
    assert.ok(css.includes(selector), `missing ${selector}`);
  }
  const source = read('tasks.js');
  for (const snippet of [
    'isContractTask',
    'lifecycleInfo',
    'priorityInfo',
    'stageRoutes(task)',
    'renderStageContractSection',
    'renderStageResultsSection',
    'renderStageRoutesSection',
    'renderPrioritySection',
    'renderEvidenceList',
    'renderAssignmentSection',
    'task_contract',
  ]) {
    assert.ok(source.includes(snippet), `expected tasks.js to include ${snippet}`);
  }
});

test('app.js and home.js integrate the tasks route and refresh hook', () => {
  const app = read('app.js');
  assert.match(app, /tasks:cordateText\("任务中心"\)/);
  assert.match(app, /page==='tasks'\|\|page\.startsWith\('tasks\/'\)/);
  assert.match(app, /function pageUsesSchemas\(page\)\{return !\[[^\]]*'tasks'[^\]]*\]\.includes\(page\);\}/);
  assert.match(app, /else if\(page==='tasks'&&window\.taskCenter\)await window\.taskCenter\.load\(\);/);
  assert.match(app, /if\(currentPage==='tasks'&&window\.taskCenter\)void window\.taskCenter\.refresh\(\);/);
  const home = read('home.js');
  const routeLine = home.split('\n').find(line => line.includes('const projectRoute='));
  assert.ok(routeLine, 'home.js should keep the project route matcher');
  assert.match(routeLine, /\|tasks\|/);
});
