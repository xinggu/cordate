'use strict';

(() => {
  const PAGE_SIZE = 30;
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const FILTER_KEYS = ['status', 'kind', 'role', 'dispatch_mode', 'eligibility', 'q'];
  const STATUS_KEYS = ['pending', 'active', 'waiting', 'needs_attention', 'completed', 'cancelled', 'unknown'];
  const SUMMARY_STATUSES = ['pending', 'active', 'needs_attention', 'completed'];
  const SUMMARY_ICONS = {pending: 'time', active: 'activity', needs_attention: 'pin', completed: 'check'};
  const ELIGIBILITY_KEYS = ['available', 'busy', 'none', 'unknown'];
  const DISPATCH_KEYS = ['active_trigger', 'passive_claim'];
  const CLAIM_STATE_KEYS = ['claimable', 'claimed', 'unavailable', 'unknown'];
  const STATUS_LABELS = Object.freeze({
    pending: '待处理',
    active: '进行中',
    waiting: '等待中',
    needs_attention: '需关注',
    completed: '已完成',
    cancelled: '已取消',
    unknown: '状态待确认',
  });
  const ELIGIBILITY_LABELS = Object.freeze({
    available: '当前可承接',
    busy: '合格实例均忙碌或离线',
    none: '当前无人可领',
    unknown: '资格匹配结果由节点确认',
  });
  const DISPATCH_LABELS = Object.freeze({
    active_trigger: '主动触发',
    passive_claim: '被动申领',
  });
  const DISPATCH_DESCRIPTIONS = Object.freeze({
    active_trigger: '由触发规则主动创建并派发给合格实例，不等待实例申领。',
    passive_claim: '被动申领任务保持开放，由当前可承接的合格实例认领后执行。',
  });
  const CLAIM_STATE_LABELS = Object.freeze({
    claimable: '可申领',
    claimed: '已申领',
    unavailable: '暂不可申领',
    unknown: '申领状态待确认',
  });
  const NAV_ACTIONS = Object.freeze({
    open_source_record: '打开来源记录',
    open_conversation: '查看实例对话',
  });
  const REASON_TEMPLATES = Object.freeze({
    group_missing: '实例组 {group} 不存在',
    role_not_allowed: '角色 {role} 不在允许范围内',
    missing_capabilities: '缺少能力：{capabilities}',
    model_not_allowed: '模型 {model} 不在允许范围内',
    executor_not_allowed: '执行器 {executor} 不在允许范围内',
    no_trigger_role_intersection: '触发角色与允许角色没有交集',
    no_eligible_group: '没有满足条件的实例组',
    capacity_exhausted: '合格实例组当前没有可用容量',
    runtime_unavailable: '运行状态暂不可用',
    resolve_failed: '实例组 {group} 解析失败',
    eligibility_error: '实例组 {group} 资格判定失败',
    evaluation_failed: '资格判定失败',
    invalid_task_requirements: '任务资格条件格式无效',
    claim_not_enabled: '实例组 {group} 未启用被动认领（可设置 claimable: true）',
    no_claim_capacity: '可认领实例组 {groups} 当前没有可用容量',
    no_idle_resident_instance: '常驻实例组 {groups} 当前没有空闲且未绑定的实例',
  });
  const DENIED_REASON_LABELS = Object.freeze({
    not_visible: '来源记录未在网页中展示',
    management_required: '需要连接项目管理身份',
    forbidden: '当前权限不允许此操作',
    not_found: '记录不存在或不可见',
  });
  const ALLOWED_DECISIONS = new Set([
    'allow', 'allowed', 'permit', 'permitted', 'available', 'enabled',
    'show', 'visible', 'read', 'readonly', 'read_only', 'navigate', 'ok', 'yes', 'true',
  ]);
  const HIDDEN_DECISIONS = new Set(['hidden', 'hide', 'omit', 'omitted', 'none', 'not_visible', 'suppressed']);

  function translate(source, values) {
    if (typeof globalThis.cordateText === 'function') return globalThis.cordateText(source, values);
    if (!values) return source;
    return String(source).replace(/\{(\w+)\}/g, (token, key) => (
      Object.hasOwn(values, key) ? String(values[key]) : token
    ));
  }

  function parseRoute(hash) {
    const raw = String(hash ?? '').replace(/^#/, '');
    if (!raw) return {page: 'overview', taskId: ''};
    if (raw === 'tasks') return {page: 'tasks', taskId: ''};
    if (raw.startsWith('tasks/')) {
      let rest = raw.slice(6);
      const query = rest.indexOf('?');
      if (query >= 0) rest = rest.slice(0, query);
      try { rest = decodeURIComponent(rest); } catch { /* keep the encoded text */ }
      return {page: 'tasks', taskId: rest.trim()};
    }
    return {page: raw.split(/[/?]/)[0] || 'overview', taskId: ''};
  }

  function taskHash(taskId) {
    const id = taskId == null ? '' : String(taskId).trim();
    return id ? '#tasks/' + encodeURIComponent(id) : '#tasks';
  }

  function normalizeFilters(raw) {
    const source = raw && typeof raw === 'object' ? raw : {};
    const out = {};
    for (const key of FILTER_KEYS) {
      const value = source[key];
      out[key] = typeof value === 'string' ? value.trim() : value == null ? '' : String(value).trim();
    }
    return out;
  }

  function filtersEqual(previous, next) {
    const a = normalizeFilters(previous);
    const b = normalizeFilters(next);
    return FILTER_KEYS.every(key => a[key] === b[key]);
  }

  function hasActiveFilters(filters) {
    return Object.values(normalizeFilters(filters)).some(Boolean);
  }

  function cursorAfterFilterChange(previous, next, cursor) {
    return filtersEqual(previous, next) ? cursor : '';
  }

  function buildTasksApiPath(filters, cursor, limit = PAGE_SIZE) {
    const normalized = normalizeFilters(filters);
    const params = new URLSearchParams();
    for (const key of FILTER_KEYS) {
      if (normalized[key]) params.set(key, normalized[key]);
    }
    if (cursor) params.set('cursor', String(cursor));
    params.set('limit', String(limit == null ? PAGE_SIZE : limit));
    return '/api/workbench/tasks?' + params.toString();
  }

  function taskDetailApiPath(taskId) {
    return '/api/workbench/tasks/' + encodeURIComponent(String(taskId ?? ''));
  }

  function createListState(filters) {
    return {
      filters: normalizeFilters(filters),
      requestSeq: 0,
      items: [],
      nextCursor: null,
      summary: null,
      facets: null,
      generatedAt: '',
      loading: false,
      loadingMore: false,
      error: '',
      pageDepth: 0,
    };
  }

  function startListRequest(state, filters, options = {}) {
    const base = state && typeof state === 'object' ? state : createListState();
    const nextFilters = normalizeFilters(filters == null ? base.filters : filters);
    const changed = !filtersEqual(base.filters, nextFilters);
    const append = Boolean(options.append) && !changed && Boolean(base.nextCursor);
    return {
      ...base,
      filters: nextFilters,
      requestSeq: (Number.isInteger(base.requestSeq) ? base.requestSeq : 0) + 1,
      items: append ? base.items : [],
      nextCursor: append ? base.nextCursor : null,
      loading: !append,
      loadingMore: append,
      error: '',
      pageDepth: append ? base.pageDepth || 0 : 0,
    };
  }

  function mergeTaskItems(existing, incoming) {
    const result = [];
    const seen = new Set();
    const append = list => {
      if (!Array.isArray(list)) return;
      for (const item of list) {
        if (!item || typeof item !== 'object') continue;
        const id = item.task_id == null ? '' : String(item.task_id);
        if (id) {
          if (seen.has(id)) continue;
          seen.add(id);
        }
        result.push(item);
      }
    };
    append(existing);
    append(incoming);
    return result;
  }

  function applyListResponse(state, requestSeq, response) {
    if (!state || requestSeq !== state.requestSeq) return state;
    const page = response && typeof response === 'object' ? response : {};
    const incoming = Array.isArray(page.items) ? page.items : [];
    const append = Boolean(state.loadingMore);
    return {
      ...state,
      items: append ? mergeTaskItems(state.items, incoming) : mergeTaskItems([], incoming),
      nextCursor: typeof page.next_cursor === 'string' && page.next_cursor ? page.next_cursor : null,
      summary: page.summary && typeof page.summary === 'object' ? page.summary : state.summary,
      facets: page.facets && typeof page.facets === 'object' ? page.facets : state.facets,
      generatedAt: typeof page.generated_at === 'string' ? page.generated_at : state.generatedAt,
      loading: false,
      loadingMore: false,
      error: '',
      pageDepth: append ? Math.max(1, (state.pageDepth || 0) + 1) : 1,
    };
  }

  function applyListError(state, requestSeq, message) {
    if (!state || requestSeq !== state.requestSeq) return state;
    return {
      ...state,
      loading: false,
      loadingMore: false,
      error: message == null ? '' : String(message),
      pageDepth: state.loadingMore ? state.pageDepth || 1 : 0,
    };
  }

  function applyBackgroundListResponse(state, requestSeq, response) {
    if (!state || requestSeq !== state.requestSeq) return state;
    const page = response && typeof response === 'object' ? response : {};
    if (!Array.isArray(page.items)) return state;
    const next = {
      ...state,
      error: '',
      summary: page.summary && typeof page.summary === 'object' ? page.summary : state.summary,
      facets: page.facets && typeof page.facets === 'object' ? page.facets : state.facets,
      generatedAt: typeof page.generated_at === 'string' ? page.generated_at : state.generatedAt,
    };
    if ((state.pageDepth || 0) <= 1) {
      next.items = mergeTaskItems([], page.items);
      next.nextCursor = typeof page.next_cursor === 'string' && page.next_cursor ? page.next_cursor : null;
      next.pageDepth = 1;
    }
    return next;
  }

  function isTaskListResponse(value) {
    return Boolean(value && typeof value === 'object' && !Array.isArray(value) && Array.isArray(value.items));
  }

  function isTaskDetailResponse(value) {
    return Boolean(value && typeof value === 'object' && !Array.isArray(value) && typeof value.task_id === 'string');
  }

  function stringList(value) {
    if (!Array.isArray(value)) return [];
    const out = [];
    for (const item of value) {
      let text = '';
      if (typeof item === 'string') text = item.trim();
      else if (typeof item === 'number' || typeof item === 'boolean') text = String(item);
      else if (item && typeof item === 'object') {
        if (typeof item.id === 'string' && item.id.trim()) text = item.id.trim();
        else if (typeof item.label === 'string' && item.label.trim()) text = item.label.trim();
      }
      if (text && !out.includes(text)) out.push(text);
    }
    return out;
  }

  function statusCode(value) {
    const code = typeof value === 'string' ? value.trim() : '';
    return Object.hasOwn(STATUS_LABELS, code) ? code : 'unknown';
  }

  function statusInfo(value) {
    const code = statusCode(value);
    const labelKey = STATUS_LABELS[code];
    const raw = typeof value === 'string' ? value.trim() : value == null ? '' : String(value);
    return {code, labelKey, label: translate(labelKey), raw};
  }

  function eligibilityInfo(eligibility) {
    const present = Boolean(eligibility && typeof eligibility === 'object' && !Array.isArray(eligibility));
    const source = present ? eligibility : {};
    const rawState = typeof source.status === 'string' ? source.status.trim() : '';
    const state = Object.hasOwn(ELIGIBILITY_LABELS, rawState) ? rawState : 'unknown';
    const labelKey = ELIGIBILITY_LABELS[state];
    const count = value => typeof value === 'number' && Number.isFinite(value) ? value : null;
    const showCounts = state !== 'unknown';
    const eligibleCount = showCounts ? count(source.eligible_count) : null;
    const availableCount = showCounts ? count(source.available_count) : null;
    const requiredCapabilities = stringList(source.required_capabilities);
    const allowedRoles = stringList(source.allowed_roles);
    const allowedModels = stringList(source.allowed_models);
    const allowedExecutors = stringList(source.allowed_executors);
    const maxClaims = typeof source.max_claims === 'number'
      && Number.isInteger(source.max_claims)
      && source.max_claims >= 0
      ? source.max_claims
      : null;
    const hasRestrictions = requiredCapabilities.length + allowedRoles.length
      + allowedModels.length + allowedExecutors.length > 0;
    const reasons = Array.isArray(source.reasons) ? source.reasons : [];
    const invalidRequirements = reasons.some(reason => (
      reason && typeof reason === 'object' && reason.code === 'invalid_task_requirements'
    ));
    return {
      present,
      state,
      labelKey,
      label: translate(labelKey),
      showCounts,
      eligibleCount,
      availableCount,
      requiredCapabilities,
      allowedRoles,
      allowedModels,
      allowedExecutors,
      maxClaims,
      hasRestrictions,
      unrestricted: present && !hasRestrictions && maxClaims === null && !invalidRequirements,
      reasons,
      candidates: Array.isArray(source.candidates) ? source.candidates : [],
    };
  }

  function eligibilitySummary(eligibility) {
    const info = eligibilityInfo(eligibility);
    if (!info.showCounts) {
      return {text: info.label, showCounts: false, eligibleCount: null, availableCount: null, parts: []};
    }
    const parts = [];
    if (info.eligibleCount !== null) parts.push(translate('合格 {count}', {count: info.eligibleCount}));
    if (info.availableCount !== null) parts.push(translate('可承接 {count}', {count: info.availableCount}));
    return {
      text: parts.length ? info.label + ' · ' + parts.join(' · ') : info.label,
      showCounts: true,
      eligibleCount: info.eligibleCount,
      availableCount: info.availableCount,
      parts,
    };
  }

  function dispatchMode(dispatch) {
    if (typeof dispatch === 'string') return dispatch.trim();
    if (dispatch && typeof dispatch === 'object' && typeof dispatch.mode === 'string') return dispatch.mode.trim();
    return '';
  }

  function claimStateInfo(dispatch, mode) {
    const source = dispatch && typeof dispatch === 'object' && !Array.isArray(dispatch) ? dispatch : {};
    const resolvedMode = typeof mode === 'string' ? mode.trim() : dispatchMode(dispatch);
    const raw = typeof source.claim_state === 'string' ? source.claim_state.trim() : '';
    if (!raw) {
      if (resolvedMode === 'passive_claim') {
        const labelKey = CLAIM_STATE_LABELS.unknown;
        return {
          state: 'unknown',
          known: false,
          labelKey,
          label: translate(labelKey),
          raw: '',
        };
      }
      return {state: '', known: false, labelKey: '', label: '', raw: ''};
    }
    const known = Object.hasOwn(CLAIM_STATE_LABELS, raw);
    const state = known ? raw : 'unknown';
    const labelKey = CLAIM_STATE_LABELS[state];
    return {
      state,
      known,
      labelKey,
      label: translate(labelKey),
      raw,
    };
  }

  function dispatchInfo(dispatch) {
    const mode = dispatchMode(dispatch);
    const known = Object.hasOwn(DISPATCH_LABELS, mode);
    const claim = claimStateInfo(dispatch, mode);
    return {
      mode,
      known,
      labelKey: known ? DISPATCH_LABELS[mode] : '',
      descriptionKey: known ? DISPATCH_DESCRIPTIONS[mode] : '',
      label: known
        ? translate(DISPATCH_LABELS[mode])
        : mode ? translate('未知派发模式') + ' · ' + mode : translate('未指定'),
      description: known ? translate(DISPATCH_DESCRIPTIONS[mode]) : '',
      claimState: claim,
      claimStateLabel: claim.label,
    };
  }

  function actionDecision(action) {
    if (!action || typeof action !== 'object') return 'hidden';
    const value = action.decision;
    if (value === true) return 'allowed';
    if (value === false) return 'denied';
    const decision = typeof value === 'string' ? value.trim().toLowerCase() : '';
    if (!decision) return 'denied';
    if (ALLOWED_DECISIONS.has(decision)) return 'allowed';
    if (HIDDEN_DECISIONS.has(decision)) return 'hidden';
    return 'denied';
  }

  function navigationActions(actions) {
    if (!Array.isArray(actions)) return [];
    const result = [];
    for (const action of actions) {
      if (!action || typeof action !== 'object' || !Object.hasOwn(NAV_ACTIONS, action.id)) continue;
      const decision = actionDecision(action);
      if (decision === 'hidden') continue;
      result.push({id: action.id, label: translate(NAV_ACTIONS[action.id]), decision, action});
    }
    return result;
  }

  function resolveSourceTarget(action, task) {
    const target = action && typeof action === 'object' ? action.target : null;
    const source = task && typeof task === 'object' && task.source && typeof task.source === 'object' ? task.source : {};
    const sourceMaterial = typeof source.material === 'string' ? source.material.trim() : '';
    const sourceRecord = typeof source.record_id === 'string' ? source.record_id.trim() : '';
    let material = '';
    let recordId = '';
    if (typeof target === 'string') {
      const text = target.trim();
      if (sourceRecord && text === sourceRecord) {
        material = sourceMaterial;
        recordId = sourceRecord;
      } else if (text.includes('/')) {
        const at = text.indexOf('/');
        material = text.slice(0, at).trim();
        recordId = text.slice(at + 1).trim();
      } else if (text) {
        material = sourceMaterial;
        recordId = text;
      }
    } else if (target && typeof target === 'object') {
      material = typeof target.material === 'string' ? target.material.trim() : '';
      if (!material && target.source && typeof target.source === 'object' && typeof target.source.material === 'string') {
        material = target.source.material.trim();
      }
      if (typeof target.record_id === 'string') recordId = target.record_id.trim();
      else if (typeof target.recordId === 'string') recordId = target.recordId.trim();
      else if (typeof target.id === 'string') recordId = target.id.trim();
      else if (target.record && typeof target.record === 'object' && typeof target.record.id === 'string') {
        recordId = target.record.id.trim();
      }
    }
    if (!material && sourceMaterial) material = sourceMaterial;
    if (!recordId && sourceRecord) recordId = sourceRecord;
    return {material, recordId};
  }

  function resolveConversationTarget(action, detail) {
    const target = action && typeof action === 'object' ? action.target : null;
    const executions = detail && Array.isArray(detail.executions) ? detail.executions : [];
    let instanceId = '';
    let executionId = '';
    let status = '';
    if (typeof target === 'string') {
      const text = target.trim();
      const execution = executions.find(item => item && item.execution_id === text);
      if (execution && typeof execution.instance_id === 'string') {
        instanceId = execution.instance_id;
        executionId = text;
        status = typeof execution.state === 'string' ? execution.state : '';
      } else {
        instanceId = text;
      }
    } else if (target && typeof target === 'object') {
      executionId = typeof target.execution_id === 'string'
        ? target.execution_id.trim()
        : typeof target.executionId === 'string' ? target.executionId.trim() : '';
      instanceId = typeof target.instance_id === 'string'
        ? target.instance_id.trim()
        : typeof target.instanceId === 'string' ? target.instanceId.trim() : '';
      status = typeof target.state === 'string' ? target.state : typeof target.status === 'string' ? target.status : '';
      if (!instanceId && executionId) {
        const execution = executions.find(item => item && item.execution_id === executionId);
        if (execution && typeof execution.instance_id === 'string') instanceId = execution.instance_id;
        if (!status && execution && typeof execution.state === 'string') status = execution.state;
      }
    }
    return {instanceId: instanceId.trim(), executionId: executionId.trim(), status: status.trim()};
  }

  function formatValue(value) {
    if (value == null || value === '') return '—';
    if (typeof value === 'string') return value;
    if (typeof value === 'number' || typeof value === 'boolean') return String(value);
    try { return JSON.stringify(value, null, 2); } catch { return String(value); }
  }

  function formatReason(reason) {
    if (reason == null || reason === '') return '';
    if (typeof reason === 'string') return translate(reason);
    if (typeof reason !== 'object') return String(reason);
    if (typeof reason.message === 'string' && reason.message.trim()) return translate(reason.message);
    const code = typeof reason.code === 'string' ? reason.code : '';
    const params = reason.params && typeof reason.params === 'object' && !Array.isArray(reason.params) ? reason.params : {};
    if (code && Object.hasOwn(REASON_TEMPLATES, code)) {
      const values = {};
      for (const [key, value] of Object.entries(params)) {
        values[key] = Array.isArray(value) ? value.map(item => String(item)).join(', ') : value == null ? '—' : String(value);
      }
      return translate(REASON_TEMPLATES[code], values);
    }
    if (code) return code;
    return formatValue(reason);
  }

  function summaryValue(summary, code) {
    if (!summary || typeof summary !== 'object') return null;
    const byStatus = summary.by_status;
    if (!byStatus || typeof byStatus !== 'object' || !Object.hasOwn(byStatus, code)) return null;
    const value = byStatus[code];
    return typeof value === 'number' && Number.isFinite(value) ? value : null;
  }

  function summaryTotal(summary) {
    if (!summary || typeof summary !== 'object') return null;
    return typeof summary.total === 'number' && Number.isFinite(summary.total) ? summary.total : null;
  }

  function resultTotal(summary, filters) {
    const normalized = normalizeFilters(filters);
    if (normalized.status) {
      const filtered = summaryValue(summary, normalized.status);
      if (filtered !== null) return filtered;
    }
    return summaryTotal(summary);
  }

  const pure = Object.freeze({
    PAGE_SIZE,
    STATUS_KEYS,
    ELIGIBILITY_KEYS,
    DISPATCH_KEYS,
    CLAIM_STATE_KEYS,
    STATUS_LABELS,
    ELIGIBILITY_LABELS,
    DISPATCH_LABELS,
    DISPATCH_DESCRIPTIONS,
    CLAIM_STATE_LABELS,
    parseRoute,
    taskHash,
    normalizeFilters,
    filtersEqual,
    hasActiveFilters,
    cursorAfterFilterChange,
    buildTasksApiPath,
    taskDetailApiPath,
    createListState,
    startListRequest,
    mergeTaskItems,
    applyListResponse,
    applyListError,
    applyBackgroundListResponse,
    isTaskListResponse,
    isTaskDetailResponse,
    statusCode,
    statusInfo,
    eligibilityInfo,
    eligibilitySummary,
    dispatchInfo,
    claimStateInfo,
    actionDecision,
    navigationActions,
    resolveSourceTarget,
    resolveConversationTarget,
    formatValue,
    formatReason,
    summaryValue,
    summaryTotal,
    resultTotal,
  });
  globalThis.TaskCenterPure = pure;

  const ui = {
    ready: false,
    refs: null,
    list: createListState(),
    loadedOnce: false,
    listPromise: null,
    summaryNodes: new Map(),
    facetsSignature: '',
    searchTimer: null,
    selectedTaskId: '',
    detail: null,
    detailSeq: 0,
    detailLoading: false,
    detailTaskId: '',
    detailError: '',
    backgroundBusy: false,
  };

  function t(source, values) {
    return translate(source, values);
  }

  function fmtNumber(value) {
    if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
    try {
      return globalThis.CordateI18n?.number ? globalThis.CordateI18n.number(value) : String(value);
    } catch {
      return String(value);
    }
  }

  function numericText(value) {
    if (value == null || value === '') return '—';
    const number = typeof value === 'number' ? value : Number(value);
    return Number.isFinite(number) ? fmtNumber(number) : String(value);
  }

  function dateText(value) {
    if (!value) return '—';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    try {
      return globalThis.CordateI18n?.date
        ? globalThis.CordateI18n.date(date, {year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'})
        : date.toLocaleString();
    } catch {
      return String(value);
    }
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function icon(name) {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', 'icon');
    svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS(SVG_NS, 'use');
    use.setAttribute('href', '#i-' + name);
    svg.append(use);
    return svg;
  }

  function makeButton(label, cls, onClick) {
    const button = el('button', cls || 'quiet', label);
    button.type = 'button';
    if (onClick) button.addEventListener('click', onClick);
    return button;
  }

  function appendValue(target, value) {
    if (value && typeof value === 'object' && typeof value.nodeType === 'number') target.append(value);
    else target.textContent = value == null ? '—' : String(value);
  }

  function kvList(rows) {
    const dl = el('dl', 'task-kv');
    for (const row of rows) {
      if (!row) continue;
      const [label, value] = row;
      if (value === undefined || value === null) continue;
      dl.append(el('dt', '', label));
      const dd = el('dd');
      appendValue(dd, value);
      dl.append(dd);
    }
    return dl;
  }

  function tagList(items, formatter) {
    const wrap = el('div', 'task-tag-list');
    for (const item of items) {
      const text = formatter ? formatter(item) : String(item);
      if (text) wrap.append(el('span', 'tag', text));
    }
    return wrap;
  }

  function joinLabels(labels) {
    if (!labels.length) return '';
    try {
      if (typeof Intl !== 'undefined' && typeof Intl.ListFormat === 'function') {
        return new Intl.ListFormat(globalThis.CordateI18n?.locale?.() || 'zh-CN', {style: 'short'}).format(labels);
      }
    } catch { /* fall through */ }
    return labels.join('、');
  }

  function roleDisplay(role) {
    if (!role) return '';
    if (typeof role === 'string') return translate(role);
    const text = role.label ? String(role.label) : role.id ? String(role.id) : '';
    return text ? translate(text) : '';
  }

  function roleLabelsOf(task) {
    if (!task || !Array.isArray(task.roles)) return [];
    return task.roles.map(roleDisplay).filter(Boolean);
  }

  function roleLabelFor(id, task) {
    if (id == null || id === '') return '';
    const roles = task && Array.isArray(task.roles) ? task.roles : [];
    const match = roles.find(role => role && role.id === id);
    if (match && match.label) return translate(String(match.label));
    const facetRoles = ui.list.facets && Array.isArray(ui.list.facets.roles) ? ui.list.facets.roles : [];
    const facet = facetRoles.find(role => role && role.id === id);
    if (facet && facet.label) return translate(String(facet.label));
    return translate(String(id));
  }

  function roleLabelsFromIds(roles, task) {
    if (!Array.isArray(roles) || !roles.length) return null;
    const labels = roles.map(role => {
      if (role && typeof role === 'object') {
        return role.label ? translate(String(role.label)) : roleLabelFor(role.id, task);
      }
      return roleLabelFor(role, task);
    }).filter(Boolean);
    return labels.length ? joinLabels(labels) : null;
  }

  function occurrenceRolesText(roles, task) {
    if (!roles) return null;
    if (Array.isArray(roles)) return roleLabelsFromIds(roles, task);
    if (typeof roles === 'string') return roleLabelFor(roles, task);
    if (typeof roles !== 'object') return null;
    const labels = [];
    for (const [roleId, count] of Object.entries(roles)) {
      if (!roleId) continue;
      if (typeof count === 'number' && count === 0) continue;
      const label = roleLabelFor(roleId, task);
      labels.push(typeof count === 'number' && Number.isFinite(count) && count > 1 ? `${label} × ${count}` : label);
    }
    return labels.length ? joinLabels(labels) : null;
  }

  function deniedReasonText(code) {
    if (code == null || code === '') return t('不可用');
    const key = Object.hasOwn(DENIED_REASON_LABELS, String(code)) ? DENIED_REASON_LABELS[String(code)] : '';
    return key ? t(key) : t('不可用：{reason}', {reason: String(code)});
  }

  function dispatchOf(task) {
    if (task && task.dispatch && typeof task.dispatch === 'object' && typeof task.dispatch.mode === 'string') return task.dispatch;
    if (task && typeof task.dispatch === 'string') return task.dispatch;
    if (task && typeof task.dispatch_mode === 'string') return task.dispatch_mode;
    return '';
  }

  function rawStatusText(value) {
    if (value == null || value === '') return '';
    const text = String(value);
    return Object.hasOwn(STATUS_LABELS, text) ? t(STATUS_LABELS[text]) : translate(text);
  }

  function boolText(value) {
    return value ? t('是') : t('否');
  }

  function facetItems(items) {
    if (!Array.isArray(items)) return [];
    const out = [];
    const seen = new Set();
    for (const item of items) {
      let id = '';
      let label = '';
      if (typeof item === 'string') {
        id = item;
        label = item;
      } else if (item && typeof item === 'object') {
        id = typeof item.id === 'string' ? item.id : '';
        label = typeof item.label === 'string' && item.label.trim() ? item.label : id;
      }
      if (!id || seen.has(id)) continue;
      seen.add(id);
      out.push({id, label: label ? translate(label) : id});
    }
    return out;
  }

  function announce(message, isError = false) {
    if (!ui.refs) return;
    ui.refs.status.textContent = message || '';
    ui.refs.status.classList.toggle('task-status-error', Boolean(isError));
  }

  function announceDetail(message) {
    if (!ui.refs) return;
    ui.refs.detailStatus.textContent = message || '';
  }

  function isNarrow() {
    try {
      return typeof globalThis.matchMedia === 'function' && globalThis.matchMedia('(max-width: 900px)').matches;
    } catch {
      return false;
    }
  }

  function ensureReady() {
    return ui.ready ? true : init();
  }

  function buildSummaryCards() {
    const container = ui.refs.summary;
    container.replaceChildren();
    ui.summaryNodes.clear();
    for (const code of SUMMARY_STATUSES) {
      const card = el('article', 'metric task-metric');
      card.dataset.status = code;
      const label = el('span', 'metric-label');
      label.append(icon(SUMMARY_ICONS[code] || 'time'), el('span', '', t(STATUS_LABELS[code])));
      const valueRow = el('span', 'metric-value');
      const value = el('strong', '', '—');
      valueRow.append(value);
      card.append(label, valueRow);
      container.append(card);
      ui.summaryNodes.set(code, value);
    }
  }

  function renderSummaries() {
    if (!ui.refs) return;
    for (const code of SUMMARY_STATUSES) {
      const node = ui.summaryNodes.get(code);
      if (!node) continue;
      const value = summaryValue(ui.list.summary, code);
      node.textContent = value === null ? '—' : fmtNumber(value);
    }
  }

  function renderStatusChips() {
    const container = ui.refs.statusChips;
    container.replaceChildren();
    const all = makeButton(t('全部'), 'chip', () => changeFilters({status: ''}, {focusControl: all}));
    all.dataset.status = '';
    container.append(all);
    for (const code of STATUS_KEYS) {
      const chip = makeButton(t(STATUS_LABELS[code]), 'chip', () => changeFilters({status: code}, {focusControl: chip}));
      chip.dataset.status = code;
      container.append(chip);
    }
  }

  function fillSelect(select, key, allLabel, items) {
    const selected = ui.list.filters[key] || '';
    const options = items.slice();
    if (selected && !options.some(item => item.id === selected)) options.push({id: selected, label: selected});
    select.replaceChildren(new Option(allLabel, ''));
    for (const item of options) select.append(new Option(item.label, item.id));
    select.value = options.some(item => item.id === selected) ? selected : '';
  }

  function renderFilterOptions(force = false) {
    if (!ui.refs) return;
    const facets = ui.list.facets && typeof ui.list.facets === 'object' ? ui.list.facets : {};
    const kinds = facetItems(facets.kinds);
    const roles = facetItems(facets.roles);
    const modeFacet = facetItems(facets.dispatch_modes);
    const modes = modeFacet.length
      ? (() => {
        const map = new Map(DISPATCH_KEYS.map(id => [id, {id, label: t(DISPATCH_LABELS[id])}]));
        for (const item of modeFacet) if (!map.has(item.id)) map.set(item.id, item);
        return [...map.values()];
      })()
      : DISPATCH_KEYS.map(id => ({id, label: t(DISPATCH_LABELS[id])}));
    const eligibility = ELIGIBILITY_KEYS.map(id => ({id, label: t(ELIGIBILITY_LABELS[id])}));
    const signature = JSON.stringify([kinds, roles, modes, eligibility]);
    if (!force && signature === ui.facetsSignature) return;
    ui.facetsSignature = signature;
    fillSelect(ui.refs.kind, 'kind', t('全部类型'), kinds);
    fillSelect(ui.refs.role, 'role', t('全部角色'), roles);
    fillSelect(ui.refs.dispatch, 'dispatch_mode', t('全部派发模式'), modes);
    fillSelect(ui.refs.eligibility, 'eligibility', t('全部可领性'), eligibility);
    syncFilterControls();
  }

  function syncFilterControls() {
    if (!ui.refs) return;
    const filters = ui.list.filters;
    for (const chip of ui.refs.statusChips.querySelectorAll('button[data-status]')) {
      const active = (chip.dataset.status || '') === filters.status;
      chip.classList.toggle('selected', active);
      chip.setAttribute('aria-pressed', String(active));
    }
    if (document.activeElement !== ui.refs.search && ui.refs.search.value !== filters.q) {
      ui.refs.search.value = filters.q;
    }
    for (const [select, value] of [
      [ui.refs.kind, filters.kind],
      [ui.refs.role, filters.role],
      [ui.refs.dispatch, filters.dispatch_mode],
      [ui.refs.eligibility, filters.eligibility],
    ]) {
      if (select.value !== value) {
        select.value = [...select.options].some(option => option.value === value) ? value : '';
      }
    }
    ui.refs.clear.hidden = !hasActiveFilters(filters);
  }

  function renderMoreButton() {
    if (!ui.refs) return;
    const more = ui.refs.more;
    const visible = Boolean(ui.list.nextCursor) && !ui.list.loading && !(ui.list.error && !ui.list.items.length);
    more.hidden = !visible;
    more.disabled = ui.list.loadingMore;
    more.setAttribute('aria-busy', String(ui.list.loadingMore));
    more.textContent = ui.list.loadingMore ? t('正在加载更多…') : t('加载更多');
  }

  function renderResultCount() {
    if (!ui.refs) return;
    const node = ui.refs.resultCount;
    const loaded = Array.isArray(ui.list.items) ? ui.list.items.length : 0;
    if (!ui.loadedOnce || ui.list.loading || (ui.list.error && !loaded) || !loaded) {
      node.textContent = '';
      return;
    }
    const total = resultTotal(ui.list.summary, ui.list.filters);
    node.textContent = total !== null
      ? t('已加载 {loaded} / 共 {total} 项', {loaded: fmtNumber(loaded), total: fmtNumber(total)})
      : t('已加载 {loaded} 项', {loaded: fmtNumber(loaded)});
  }

  function findTaskRow(taskId) {
    if (!ui.refs || !taskId) return null;
    return [...ui.refs.list.querySelectorAll('.task-row')].find(row => row.dataset.taskId === taskId) || null;
  }

  function taskRow(item) {
    const id = item.task_id == null ? '' : String(item.task_id);
    const status = statusInfo(item.normalized_status);
    const title = item.title != null && String(item.title).trim() ? String(item.title) : t('无标题');
    const row = el('button', 'task-row');
    row.type = 'button';
    row.dataset.taskId = id;
    if (id && id === ui.selectedTaskId) {
      row.classList.add('selected');
      row.setAttribute('aria-current', 'true');
    }
    const top = el('span', 'task-row-top');
    top.append(el('strong', 'task-row-title', title));
    const statusTag = el('span', 'tag task-status-tag', status.label);
    statusTag.dataset.status = status.code;
    top.append(statusTag);
    row.append(top);

    const meta = el('span', 'task-row-meta');
    if (item.kind_label) meta.append(el('span', '', translate(String(item.kind_label))));
    else if (item.kind) meta.append(el('span', '', translate(String(item.kind))));
    const roles = roleLabelsOf(item);
    if (roles.length) meta.append(el('span', '', joinLabels(roles)));
    const dispatch = dispatchInfo(dispatchOf(item));
    meta.append(el('span', '', dispatch.label));
    if (dispatch.claimState.state) {
      const claimTag = el('span', 'tag task-claim-tag', dispatch.claimState.label);
      claimTag.dataset.claimState = dispatch.claimState.state;
      meta.append(claimTag);
    }
    const eligibility = eligibilityInfo(item.eligibility);
    meta.append(el('span', '', eligibility.label));
    row.append(meta);

    const sub = el('span', 'task-row-sub');
    if (id) sub.append(el('code', 'task-row-id', String(id)));
    if (typeof item.occurrences_count === 'number') {
      sub.append(el('span', '', t('发生项 {count}', {count: fmtNumber(item.occurrences_count)})));
    }
    if (typeof item.assignments_count === 'number') {
      sub.append(el('span', '', t('派工 {count}', {count: fmtNumber(item.assignments_count)})));
    }
    if (typeof item.active_executions === 'number') {
      sub.append(el('span', '', t('活跃执行 {count}', {count: fmtNumber(item.active_executions)})));
    }
    if (item.updated_at) sub.append(el('span', '', dateText(item.updated_at)));
    if (sub.childNodes.length) row.append(sub);
    row.addEventListener('click', () => selectTask(id));
    return row;
  }

  function renderListMessage() {
    const wrap = el('div', 'task-state');
    const spinner = el('span', 'task-spinner');
    spinner.setAttribute('aria-hidden', 'true');
    wrap.append(spinner, el('span', '', t('正在读取任务…')));
    ui.refs.list.replaceChildren(wrap);
  }

  function renderListEmpty(filtered) {
    const wrap = el('div', 'task-state task-empty');
    wrap.append(el('p', '', filtered ? t('没有符合当前筛选条件的任务。') : t('尚未发现任务。')));
    if (filtered) wrap.append(makeButton(t('清除筛选'), 'quiet', clearFilters));
    ui.refs.list.replaceChildren(wrap);
  }

  function renderListError(message) {
    const wrap = el('div', 'task-state task-error');
    wrap.append(el('p', '', t('无法读取任务列表：{message}', {message})));
    wrap.append(makeButton(t('重试'), 'quiet', () => {
      ui.list = {...ui.list, error: ''};
      void fetchListPage();
      renderList();
    }));
    ui.refs.list.replaceChildren(wrap);
  }

  function renderList(options = {}) {
    if (!ui.refs) return;
    const list = ui.refs.list;
    const active = document.activeElement;
    const focusedRow = active && list.contains(active) ? active.closest('.task-row') : null;
    const focusTaskId = options.focusTaskId != null ? options.focusTaskId : focusedRow?.dataset.taskId || '';
    renderResultCount();

    if (!ui.loadedOnce && !ui.list.error) {
      renderListMessage();
      renderMoreButton();
      return;
    }
    const items = Array.isArray(ui.list.items) ? ui.list.items : [];
    if (!items.length) {
      if (ui.list.error) renderListError(ui.list.error);
      else if (ui.list.loading) renderListMessage();
      else renderListEmpty(hasActiveFilters(ui.list.filters));
      renderMoreButton();
      return;
    }

    list.replaceChildren();
    for (const item of items) list.append(taskRow(item));
    renderMoreButton();
    if (focusTaskId) {
      const row = findTaskRow(focusTaskId);
      if (row) row.focus({preventScroll: true});
    }
  }

  function updateSelectionUI() {
    if (!ui.refs) return;
    for (const row of ui.refs.list.querySelectorAll('.task-row')) {
      const active = Boolean(ui.selectedTaskId) && row.dataset.taskId === ui.selectedTaskId;
      row.classList.toggle('selected', active);
      if (active) row.setAttribute('aria-current', 'true');
      else row.removeAttribute('aria-current');
    }
    ui.refs.page.classList.toggle('detail-open', Boolean(ui.selectedTaskId));
  }

  function renderDetailPlaceholder() {
    if (!ui.refs) return;
    ui.refs.detail.replaceChildren(el('p', 'empty', t('从左侧选择一项任务查看详情。')));
    ui.refs.detailPanel.setAttribute('aria-busy', 'false');
  }

  function renderDetailLoading() {
    if (!ui.refs) return;
    ui.refs.detailPanel.setAttribute('aria-busy', 'true');
    const wrap = el('div', 'task-state');
    const spinner = el('span', 'task-spinner');
    spinner.setAttribute('aria-hidden', 'true');
    wrap.append(spinner, el('span', '', t('正在读取任务详情…')));
    ui.refs.detail.replaceChildren(wrap);
    announceDetail(t('正在读取任务详情…'));
  }

  function renderDetailError(message) {
    if (!ui.refs) return;
    ui.refs.detailPanel.setAttribute('aria-busy', 'false');
    const wrap = el('div', 'task-state task-error');
    wrap.append(el('p', '', t('无法读取任务详情：{message}', {message})));
    wrap.append(makeButton(t('重试'), 'quiet', () => {
      if (ui.selectedTaskId) void loadDetail(ui.selectedTaskId, {focus: false});
    }));
    ui.refs.detail.replaceChildren(wrap);
  }

  function focusDetailHeading() {
    if (!ui.refs) return;
    const target = ui.refs.detail.querySelector('#task-detail-title') || ui.refs.detailHeading;
    if (target && typeof target.focus === 'function') target.focus();
  }

  function detailSection(titleKey) {
    const section = el('section', 'task-detail-section');
    section.append(el('h4', '', t(titleKey)));
    return section;
  }

  function candidateCard(candidate, task) {
    const card = el('article', 'task-card task-candidate');
    const head = el('div', 'task-card-head');
    head.append(el('strong', '', candidate.group_id != null ? String(candidate.group_id) : '—'));
    const badges = el('div', 'task-chip-row');
    if (typeof candidate.matched === 'boolean') {
      badges.append(el('span', 'tag', candidate.matched ? t('匹配') : t('不匹配')));
    }
    if (typeof candidate.available === 'boolean') {
      badges.append(el('span', 'tag', candidate.available ? t('可承接') : t('不可承接')));
    }
    if (badges.childElementCount) head.append(badges);
    card.append(head);

    const meta = [];
    if (candidate.role_label) meta.push(t('角色') + '：' + translate(String(candidate.role_label)));
    else if (candidate.role_id != null) meta.push(t('角色') + '：' + roleLabelFor(candidate.role_id, task));
    if (candidate.model) meta.push(t('模型') + '：' + String(candidate.model));
    if (candidate.executor) meta.push(t('执行器') + '：' + String(candidate.executor));
    if (meta.length) card.append(el('p', 'task-card-sub', meta.join(' · ')));

    const capabilities = stringList(candidate.effective_capabilities);
    if (capabilities.length) {
      const row = el('div', 'task-condition-group');
      row.append(el('span', 'task-condition-label', t('有效能力')));
      row.append(tagList(capabilities));
      card.append(row);
    }
    const reasons = Array.isArray(candidate.reasons) ? candidate.reasons.map(formatReason).filter(Boolean) : [];
    if (reasons.length) {
      const list = el('ul', 'task-reason-list');
      for (const text of reasons) list.append(el('li', '', text));
      card.append(list);
    }
    return card;
  }

  function seatCard(seat, task) {
    const card = el('div', 'task-card task-seat');
    const head = el('div', 'task-card-head');
    const label = seat.label != null ? String(seat.label)
      : seat.task_key != null ? String(seat.task_key) : t('席位');
    head.append(el('strong', '', label));
    if (seat.state != null && String(seat.state) !== '') {
      head.append(el('span', 'tag', rawStatusText(seat.state)));
    }
    card.append(head);
    const roleText = seat.role_label ? translate(String(seat.role_label))
      : seat.role_id != null ? roleLabelFor(seat.role_id, task) : null;
    const rows = [
      [t('任务键'), seat.task_key != null ? String(seat.task_key) : null],
      [t('角色'), roleText],
      [t('序号'), seat.index != null ? String(seat.index) : null],
      [t('状态'), seat.state != null && String(seat.state) !== '' ? rawStatusText(seat.state) : null],
      [t('认领'), seat.claim != null && seat.claim !== '' ? formatValue(seat.claim) : null],
      [t('已关闭'), typeof seat.closed === 'boolean' ? (seat.closed ? t('已关闭') : t('未关闭')) : null],
      [t('结果'), seat.result != null && seat.result !== '' ? formatValue(seat.result) : null],
      [t('执行编号'), Array.isArray(seat.execution_ids) && seat.execution_ids.length ? seat.execution_ids.map(String).join(', ') : null],
    ];
    const dl = kvList(rows);
    if (dl.childElementCount) card.append(dl);
    return card;
  }

  function occurrenceCard(occurrence, task) {
    const card = el('article', 'task-card task-occurrence');
    const head = el('div', 'task-card-head');
    head.append(el('strong', '', occurrence.occurrence_id != null ? String(occurrence.occurrence_id) : '—'));
    if (occurrence.superseded === true) head.append(el('span', 'tag', t('已替代')));
    card.append(head);
    const rows = [
      [t('已替代'), typeof occurrence.superseded === 'boolean' ? boolText(occurrence.superseded) : null],
      [t('规则编号'), occurrence.rule_id != null ? String(occurrence.rule_id) : null],
      [t('来源修订'), occurrence.source_revision != null ? formatValue(occurrence.source_revision) : null],
      [t('来源状态'), occurrence.source_state != null ? formatValue(occurrence.source_state) : null],
      [t('角色'), occurrenceRolesText(occurrence.roles, task)],
      [t('处理结果'), occurrence.resolution != null && occurrence.resolution !== '' ? formatValue(occurrence.resolution) : null],
    ];
    const dl = kvList(rows);
    if (dl.childElementCount) card.append(dl);
    card.append(el('h5', '', t('席位')));
    const seats = Array.isArray(occurrence.seats) ? occurrence.seats : [];
    if (!seats.length) {
      card.append(el('p', 'task-empty-inline muted', t('暂无席位。')));
    } else {
      const list = el('div', 'task-seat-list');
      for (const seat of seats) list.append(seatCard(seat, task));
      card.append(list);
    }
    return card;
  }

  function executionCard(execution, task) {
    const card = el('article', 'task-card task-execution');
    const head = el('div', 'task-card-head');
    head.append(el('strong', '', execution.execution_id != null ? String(execution.execution_id) : '—'));
    if (execution.state != null && String(execution.state) !== '') {
      head.append(el('span', 'tag', rawStatusText(execution.state)));
    }
    card.append(head);
    const rows = [
      [t('实例编号'), execution.instance_id != null ? String(execution.instance_id) : null],
      [t('角色'), execution.role_id != null ? roleLabelFor(execution.role_id, task) : null],
      [t('状态'), execution.state != null && String(execution.state) !== '' ? rawStatusText(execution.state) : null],
      [t('开始时间'), execution.started_at ? dateText(execution.started_at) : null],
      [t('Token 用量'), execution.usage_tokens != null ? numericText(execution.usage_tokens) : null],
      [t('用时（秒）'), execution.usage_seconds != null ? numericText(execution.usage_seconds) : null],
      [t('共享完成'), typeof execution.shared_finished === 'boolean' ? boolText(execution.shared_finished) : null],
      [t('共享隔离'), typeof execution.shared_fenced === 'boolean' ? boolText(execution.shared_fenced) : null],
      [t('待结算'), typeof execution.accounting_pending === 'boolean' ? boolText(execution.accounting_pending) : null],
    ];
    const dl = kvList(rows);
    if (dl.childElementCount) card.append(dl);
    return card;
  }

  function renderDetail(task) {
    if (!ui.refs) return;
    const body = el('div', 'task-detail-body');
    const basis = task.status_basis && typeof task.status_basis === 'object' ? task.status_basis : {};
    const normalizedValue = task.normalized_status ?? basis.normalized;
    const status = statusInfo(normalizedValue);
    const dispatch = dispatchInfo(dispatchOf(task));
    const eligibility = eligibilityInfo(task.eligibility);
    const title = task.title != null && String(task.title).trim() ? String(task.title) : t('无标题');

    const header = el('div', 'task-detail-header');
    const titleRow = el('div', 'task-detail-title-row');
    const heading = el('h3', 'task-detail-title', title);
    heading.id = 'task-detail-title';
    heading.tabIndex = -1;
    const statusTag = el('span', 'tag task-status-tag', status.label);
    statusTag.dataset.status = status.code;
    titleRow.append(heading, statusTag);
    header.append(titleRow);

    if (status.code === 'unknown' && task.raw_status != null && String(task.raw_status) !== '') {
      header.append(el('p', 'task-detail-raw muted small', t('原始状态') + '：' + String(task.raw_status)));
    }
    if (task.summary != null && String(task.summary).trim()) {
      header.append(el('p', 'task-detail-summary', String(task.summary)));
    }

    const chips = el('div', 'task-chip-row');
    if (task.kind_label) chips.append(el('span', 'tag', translate(String(task.kind_label))));
    else if (task.kind) chips.append(el('span', 'tag', translate(String(task.kind))));
    chips.append(el('span', 'tag', dispatch.label));
    if (dispatch.claimState.state) {
      const claimTag = el('span', 'tag task-claim-tag', dispatch.claimState.label);
      claimTag.dataset.claimState = dispatch.claimState.state;
      chips.append(claimTag);
    }
    const eligibilityTag = el('span', 'tag task-eligibility-tag', eligibility.label);
    eligibilityTag.dataset.state = eligibility.state;
    chips.append(eligibilityTag);
    for (const role of roleLabelsOf(task)) chips.append(el('span', 'tag', role));
    if (task.task_id != null && String(task.task_id)) chips.append(el('code', 'task-code', String(task.task_id)));
    header.append(chips);

    const metaBits = [];
    if (task.title_source) metaBits.push(t('标题来源') + '：' + translate(String(task.title_source)));
    if (task.outcome != null && task.outcome !== '') metaBits.push(t('任务结果') + '：' + formatValue(task.outcome));
    if (task.created_at) metaBits.push(t('创建时间') + '：' + dateText(task.created_at));
    if (task.updated_at) metaBits.push(t('更新时间') + '：' + dateText(task.updated_at));
    if (task.revision != null && task.revision !== '') metaBits.push(t('修订版本') + '：' + String(task.revision));
    if (typeof task.occurrences_count === 'number') {
      metaBits.push(t('发生项 {count}', {count: fmtNumber(task.occurrences_count)}));
    }
    if (typeof task.assignments_count === 'number') {
      metaBits.push(t('派工 {count}', {count: fmtNumber(task.assignments_count)}));
    }
    if (typeof task.active_executions === 'number') {
      metaBits.push(t('活跃执行 {count}', {count: fmtNumber(task.active_executions)}));
    }
    const source = task.source && typeof task.source === 'object' ? task.source : {};
    if (source.material) metaBits.push(t('来源材料') + '：' + String(source.material));
    if (source.record_id) metaBits.push(t('来源记录') + '：' + String(source.record_id));
    if (Array.isArray(source.rule_ids) && source.rule_ids.length) {
      metaBits.push(t('触发规则') + '：' + source.rule_ids.map(String).join(', '));
    }
    if (metaBits.length) header.append(el('p', 'task-detail-meta muted small', metaBits.join(' · ')));
    body.append(header);

    const statusSection = detailSection('状态依据');
    const normalizedRaw = typeof normalizedValue === 'string' ? normalizedValue.trim() : '';
    const normalizedLabel = status.code === 'unknown' && normalizedRaw && normalizedRaw !== 'unknown'
      ? status.label + '（' + normalizedRaw + '）'
      : status.label;
    const rawStatus = basis.raw_status ?? task.raw_status;
    const recordState = basis.record_state ?? task.record_state;
    const reasonCode = basis.reason_code ?? task.status_reason_code;
    const reasonParams = basis.reason_params ?? task.status_reason_params;
    statusSection.append(kvList([
      [t('归一化状态'), normalizedLabel],
      [t('原始状态'), rawStatus == null || rawStatus === '' ? '—' : String(rawStatus)],
      [t('记录状态'), recordState == null || recordState === '' ? '—' : String(recordState)],
      [t('原因代码'), reasonCode == null || reasonCode === '' ? '—' : String(reasonCode)],
      [t('原因参数'), reasonParams == null || (typeof reasonParams === 'object' && !Array.isArray(reasonParams) && !Object.keys(reasonParams).length) ? null : formatValue(reasonParams)],
      [t('确认时间'), basis.as_of ? dateText(basis.as_of) : null],
    ]));
    body.append(statusSection);

    const dispatchSection = detailSection('派发模式');
    const dispatchRow = el('div', 'task-dispatch-row');
    dispatchRow.append(el('span', 'tag', dispatch.label));
    if (dispatch.claimState.state) {
      const claimTag = el('span', 'tag task-claim-tag', dispatch.claimState.label);
      claimTag.dataset.claimState = dispatch.claimState.state;
      dispatchRow.append(claimTag);
    }
    dispatchSection.append(dispatchRow);
    if (dispatch.description) dispatchSection.append(el('p', 'task-dispatch-desc muted', dispatch.description));
    body.append(dispatchSection);

    const eligibilitySection = detailSection('承接资格');
    const eligHeader = el('div', 'task-eligibility-summary');
    const eligStateTag = el('span', 'tag task-eligibility-tag', eligibility.label);
    eligStateTag.dataset.state = eligibility.state;
    eligHeader.append(eligStateTag);
    if (eligibility.showCounts) {
      if (eligibility.eligibleCount !== null) {
        eligHeader.append(el('span', 'tag', t('合格 {count}', {count: fmtNumber(eligibility.eligibleCount)})));
      }
      if (eligibility.availableCount !== null) {
        eligHeader.append(el('span', 'tag', t('可承接 {count}', {count: fmtNumber(eligibility.availableCount)})));
      }
    }
    eligibilitySection.append(eligHeader);
    if (eligibility.present) {
      if (eligibility.unrestricted) {
        eligibilitySection.append(el('p', 'task-unrestricted muted', t('不限资格')));
      } else {
        const conditions = el('div', 'task-conditions');
        const addGroup = (labelKey, values, formatter) => {
          if (!values.length) return;
          const row = el('div', 'task-condition-group');
          row.append(el('span', 'task-condition-label', t(labelKey)));
          row.append(tagList(values, formatter));
          conditions.append(row);
        };
        addGroup('能力要求', eligibility.requiredCapabilities);
        addGroup('允许角色', eligibility.allowedRoles, id => roleLabelFor(id, task));
        addGroup('允许模型', eligibility.allowedModels);
        addGroup('允许执行器', eligibility.allowedExecutors);
        if (eligibility.maxClaims !== null) {
          addGroup('认领上限', [String(eligibility.maxClaims)]);
        }
        eligibilitySection.append(conditions);
      }
    }
    if (eligibility.reasons.length) {
      const reasonTexts = eligibility.reasons.map(formatReason).filter(Boolean);
      if (reasonTexts.length) {
        eligibilitySection.append(el('h5', '', t('原因')));
        const reasons = el('ul', 'task-reason-list');
        for (const text of reasonTexts) reasons.append(el('li', '', text));
        eligibilitySection.append(reasons);
      }
    }
    if (eligibility.candidates.length) {
      eligibilitySection.append(el('h5', '', t('候选实例组')));
      const candidates = el('div', 'task-candidate-list');
      for (const candidate of eligibility.candidates) {
        if (candidate && typeof candidate === 'object') candidates.append(candidateCard(candidate, task));
      }
      if (candidates.childElementCount) eligibilitySection.append(candidates);
    }
    body.append(eligibilitySection);

    const fieldsSection = detailSection('任务字段');
    const fields = Array.isArray(task.fields) ? task.fields : [];
    if (!fields.length) {
      fieldsSection.append(el('p', 'task-empty-inline muted', t('暂无任务字段。')));
    } else {
      const dl = el('dl', 'task-kv');
      for (const field of fields) {
        if (!field || typeof field !== 'object') continue;
        const label = field.label ? translate(String(field.label)) : field.key != null ? String(field.key) : '—';
        dl.append(el('dt', '', label));
        dl.append(el('dd', 'task-field-value', formatValue(field.value)));
      }
      if (dl.childElementCount) fieldsSection.append(dl);
      else fieldsSection.append(el('p', 'task-empty-inline muted', t('暂无任务字段。')));
    }
    body.append(fieldsSection);

    const occurrencesSection = detailSection('任务发生项');
    const occurrences = Array.isArray(task.occurrences) ? task.occurrences : [];
    if (!occurrences.length) {
      occurrencesSection.append(el('p', 'task-empty-inline muted', t('暂无任务发生项。')));
    } else {
      const list = el('div', 'task-occurrence-list');
      for (const occurrence of occurrences) {
        if (occurrence && typeof occurrence === 'object') list.append(occurrenceCard(occurrence, task));
      }
      if (list.childElementCount) occurrencesSection.append(list);
    }
    body.append(occurrencesSection);

    const executionsSection = detailSection('执行记录');
    const executions = Array.isArray(task.executions) ? task.executions : [];
    if (!executions.length) {
      executionsSection.append(el('p', 'task-empty-inline muted', t('暂无执行记录。')));
    } else {
      const list = el('div', 'task-execution-list');
      for (const execution of executions) {
        if (execution && typeof execution === 'object') list.append(executionCard(execution, task));
      }
      if (list.childElementCount) executionsSection.append(list);
    }
    body.append(executionsSection);

    const actionsSection = detailSection('操作');
    const navActions = navigationActions(task.actions);
    if (!navActions.length) {
      actionsSection.append(el('p', 'task-empty-inline muted', t('当前没有可执行的操作。')));
    } else {
      const row = el('div', 'task-action-row');
      let actionIndex = 0;
      for (const entry of navActions) {
        const item = el('div', 'task-action-item');
        const button = makeButton(entry.label, entry.decision === 'allowed' ? 'secondary' : 'quiet');
        if (entry.decision !== 'allowed') {
          button.disabled = true;
          const reason = deniedReasonText(entry.action.denied_reason_code);
          const reasonId = 'task-action-reason-' + (actionIndex++);
          button.title = reason;
          button.setAttribute('aria-describedby', reasonId);
          const note = el('span', 'task-action-reason', reason);
          note.id = reasonId;
          item.append(button, note);
        } else {
          button.addEventListener('click', () => void runNavigationAction(entry, task));
          item.append(button);
        }
        row.append(item);
      }
      actionsSection.append(row);
    }
    body.append(actionsSection);

    ui.refs.detail.replaceChildren(body);
  }

  async function runNavigationAction(entry, detail) {
    try {
      if (entry.id === 'open_source_record') {
        const target = resolveSourceTarget(entry.action, detail);
        if (!target.material && !target.recordId) {
          announce(t('来源记录信息不完整。'), true);
          return;
        }
        if (target.material && target.recordId && typeof globalThis.openRecord === 'function') {
          try {
            await globalThis.openRecord(target.material, target.recordId);
            return;
          } catch { /* Fall back to the material view below. */ }
        }
        if (target.material && typeof globalThis.openMaterial === 'function') {
          const before = typeof location !== 'undefined' ? location.hash : '';
          globalThis.openMaterial(target.material);
          if (typeof location !== 'undefined' && location.hash === before) {
            announce(t('无法打开来源记录。'), true);
          }
          return;
        }
        announce(t('无法打开来源记录。'), true);
        return;
      }
      if (entry.id === 'open_conversation') {
        const target = resolveConversationTarget(entry.action, detail);
        if (!target.instanceId) {
          announce(t('实例对话信息不完整。'), true);
          return;
        }
        if (typeof globalThis.openInstanceChat !== 'function') {
          announce(t('无法打开实例对话。'), true);
          return;
        }
        const readOnly = typeof localView !== 'undefined' && localView;
        if (readOnly) {
          announce(t('当前视图无法打开实例对话。'), true);
          return;
        }
        if (typeof globalThis.showPage === 'function'
            && typeof currentPage !== 'undefined' && currentPage !== 'work') {
          await globalThis.showPage('work');
        }
        await globalThis.openInstanceChat({
          instance_id: target.instanceId,
          status: target.status === 'closed' ? 'closed' : 'running',
        });
      }
    } catch (error) {
      const message = error && error.message ? error.message : String(error);
      announce(entry.id === 'open_source_record'
        ? t('无法打开来源记录。') + ' ' + message
        : t('无法打开实例对话。') + ' ' + message, true);
    }
  }

  function selectTask(taskId, options = {}) {
    if (!ensureReady()) return;
    const id = String(taskId ?? '').trim();
    if (!id) return;
    const changed = ui.selectedTaskId !== id;
    ui.selectedTaskId = id;
    if (options.pushHistory !== false && typeof history !== 'undefined') {
      const wanted = taskHash(id);
      if (typeof location === 'undefined' || location.hash !== wanted) {
        history.pushState(null, '', wanted);
      }
    }
    updateSelectionUI();
    if (changed || !ui.detail || ui.detail.task_id !== id) renderDetailLoading();
    if (options.focus !== false && isNarrow()) focusDetailHeading();
    void loadDetail(id, {focus: options.focus});
  }

  function backToList() {
    if (!ensureReady()) return;
    const returningId = ui.selectedTaskId;
    ui.selectedTaskId = '';
    if (typeof history !== 'undefined' && typeof location !== 'undefined' && location.hash !== '#tasks') {
      history.pushState(null, '', '#tasks');
    }
    updateSelectionUI();
    ui.detail = null;
    ui.detailTaskId = '';
    ui.detailError = '';
    renderDetailPlaceholder();
    const row = findTaskRow(returningId);
    if (row) row.focus();
    else if (ui.refs.search) ui.refs.search.focus();
  }

  async function loadDetail(taskId, options = {}) {
    if (!ensureReady()) return;
    const id = String(taskId ?? '').trim();
    if (!id) return;
    const seq = ++ui.detailSeq;
    ui.detailLoading = true;
    ui.detailError = '';
    if (options.quiet) {
      ui.refs.detailPanel.setAttribute('aria-busy', 'true');
    } else {
      renderDetailLoading();
    }
    try {
      const data = await api(taskDetailApiPath(id));
      if (seq !== ui.detailSeq || ui.selectedTaskId !== id) return;
      if (!isTaskDetailResponse(data)) throw Error(t('未收到任务详情响应。'));
      if (options.quiet && ui.detail && JSON.stringify(ui.detail) === JSON.stringify(data)) {
        ui.detailLoading = false;
        ui.refs.detailPanel.setAttribute('aria-busy', 'false');
        return;
      }
      ui.detail = data;
      ui.detailLoading = false;
      ui.detailTaskId = id;
      ui.detailError = '';
      renderDetail(data);
      ui.refs.detailPanel.setAttribute('aria-busy', 'false');
      announceDetail(t('已加载任务详情。'));
      if (options.focus !== false && isNarrow()) focusDetailHeading();
    } catch (error) {
      if (seq !== ui.detailSeq || ui.selectedTaskId !== id) return;
      ui.detailLoading = false;
      const message = error && error.message ? error.message : String(error);
      ui.detailError = message;
      if (!options.quiet || !ui.detail) {
        renderDetailError(message);
      } else {
        ui.refs.detailPanel.setAttribute('aria-busy', 'false');
      }
      announceDetail(t('无法读取任务详情：{message}', {message}));
    }
  }

  function changeFilters(patch, options = {}) {
    if (!ensureReady()) return;
    clearTimeout(ui.searchTimer);
    ui.searchTimer = null;
    const next = normalizeFilters({...ui.list.filters, ...(patch || {})});
    if (filtersEqual(ui.list.filters, next)) {
      syncFilterControls();
      if (options.focusControl) options.focusControl.focus();
      return;
    }
    ui.list = startListRequest(ui.list, next, {append: false});
    syncFilterControls();
    ui.loadedOnce = true;
    renderList();
    announce(t('正在读取任务…'));
    void fetchListPage({reuse: true});
  }

  function clearFilters() {
    if (!ensureReady()) return;
    ui.refs.search.value = '';
    changeFilters({status: '', kind: '', role: '', dispatch_mode: '', eligibility: '', q: ''});
    if (ui.refs.search) ui.refs.search.focus();
  }

  function onSearchInput() {
    if (!ensureReady()) return;
    const next = normalizeFilters({...ui.list.filters, q: ui.refs.search.value});
    if (filtersEqual(ui.list.filters, next)) return;
    clearTimeout(ui.searchTimer);
    ui.list = startListRequest(ui.list, next, {append: false});
    syncFilterControls();
    ui.loadedOnce = true;
    renderList();
    announce(t('正在读取任务…'));
    ui.searchTimer = setTimeout(() => {
      ui.searchTimer = null;
      void fetchListPage({reuse: true});
    }, 220);
  }

  function fetchListPage(options = {}) {
    if (!ensureReady()) return Promise.resolve();
    const append = Boolean(options.append);
    const reuse = Boolean(options.reuse);
    if (append && !ui.list.nextCursor) return Promise.resolve();
    if (append && ui.list.loadingMore) return ui.listPromise || Promise.resolve();
    if (!reuse) {
      ui.list = startListRequest(ui.list, ui.list.filters, {append});
    }
    const seq = ui.list.requestSeq;
    const filters = ui.list.filters;
    const cursor = append ? ui.list.nextCursor : '';
    if (append) {
      ui.refs.more.disabled = true;
      ui.refs.more.setAttribute('aria-busy', 'true');
      ui.refs.more.textContent = t('正在加载更多…');
      announce(t('正在加载更多…'));
    } else {
      ui.refs.list.setAttribute('aria-busy', 'true');
      ui.refs.page.setAttribute('aria-busy', 'true');
      renderMoreButton();
    }
    const promise = (async () => {
      try {
        const data = await api(buildTasksApiPath(filters, cursor, PAGE_SIZE));
        if (seq !== ui.list.requestSeq) return;
        if (!isTaskListResponse(data)) throw Error(t('未收到任务列表响应。'));
        ui.loadedOnce = true;
        ui.list = applyListResponse(ui.list, seq, data);
        renderSummaries();
        renderFilterOptions();
        syncFilterControls();
        renderList();
        updateSelectionUI();
        if (ui.list.items.length) {
          const loaded = ui.list.items.length;
          const total = resultTotal(ui.list.summary, ui.list.filters);
          announce(total !== null
            ? t('已加载 {loaded} / 共 {total} 项', {loaded: fmtNumber(loaded), total: fmtNumber(total)})
            : t('已加载 {loaded} 项', {loaded: fmtNumber(loaded)}));
        } else {
          announce(hasActiveFilters(ui.list.filters)
            ? t('没有符合当前筛选条件的任务。')
            : t('尚未发现任务。'));
        }
      } catch (error) {
        if (seq !== ui.list.requestSeq) return;
        const message = error && error.message ? error.message : String(error);
        if (append && ui.list.items.length) {
          ui.list = {...ui.list, loadingMore: false, error: message};
          renderMoreButton();
          announce(t('加载更多失败：{message}', {message}), true);
        } else {
          ui.loadedOnce = true;
          ui.list = applyListError(ui.list, seq, message);
          renderList();
          announce(t('无法读取任务列表：{message}', {message}), true);
        }
      } finally {
        if (seq === ui.list.requestSeq) {
          ui.refs.list.setAttribute('aria-busy', 'false');
          ui.refs.page.setAttribute('aria-busy', 'false');
          renderMoreButton();
        }
      }
    })();
    ui.listPromise = promise;
    return promise;
  }

  function loadMore() {
    if (!ensureReady() || !ui.list.nextCursor || ui.list.loadingMore) return;
    const hadFocus = document.activeElement === ui.refs.more;
    const beforeCount = Array.isArray(ui.list.items) ? ui.list.items.length : 0;
    void fetchListPage({append: true}).then(() => {
      if (!hadFocus || !ui.refs) return;
      const more = ui.refs.more;
      if (!more.hidden) {
        more.focus();
        return;
      }
      const rows = ui.refs.list.querySelectorAll('.task-row');
      const target = rows[beforeCount] || rows[rows.length - 1];
      if (target) target.focus();
    });
  }

  function load() {
    if (!ensureReady()) return Promise.resolve();
    const route = parseRoute(typeof location !== 'undefined' ? location.hash : '');
    const routeTaskId = route.page === 'tasks' ? route.taskId : '';
    clearTimeout(ui.searchTimer);
    ui.searchTimer = null;
    ui.loadedOnce = false;
    ui.selectedTaskId = routeTaskId;
    ui.list = startListRequest(ui.list, ui.list.filters, {append: false});
    ui.list.summary = null;
    updateSelectionUI();
    if (routeTaskId) {
      if (ui.detail && ui.detail.task_id === routeTaskId) {
        void loadDetail(routeTaskId, {quiet: true, focus: false});
      } else {
        void loadDetail(routeTaskId, {focus: false});
      }
    } else {
      ui.detail = null;
      ui.detailTaskId = '';
      ui.detailError = '';
      renderDetailPlaceholder();
    }
    renderSummaries();
    renderFilterOptions();
    syncFilterControls();
    renderList();
    announce(t('正在读取任务…'));
    return fetchListPage({reuse: true});
  }

  function refresh() {
    if (!ensureReady()) return Promise.resolve();
    if (typeof document !== 'undefined' && document.hidden) return Promise.resolve();
    if (ui.list.loading || ui.list.loadingMore) return ui.listPromise || Promise.resolve();
    if (!ui.loadedOnce && !ui.list.error) return load();
    if (ui.backgroundBusy) return Promise.resolve();
    ui.backgroundBusy = true;
    const tasks = [];
    const seq = ui.list.requestSeq;
    const filters = ui.list.filters;
    tasks.push((async () => {
      try {
        const data = await api(buildTasksApiPath(filters, '', PAGE_SIZE));
        if (seq !== ui.list.requestSeq || !isTaskListResponse(data)) return;
        const next = applyBackgroundListResponse(ui.list, seq, data);
        if (next === ui.list) return;
        ui.list = next;
        ui.loadedOnce = true;
        renderSummaries();
        renderFilterOptions();
        syncFilterControls();
        renderList();
        updateSelectionUI();
      } catch { /* Background refresh keeps the current view. */ }
    })());
    if (ui.selectedTaskId && !ui.detailLoading) {
      tasks.push(loadDetail(ui.selectedTaskId, {quiet: true, focus: false}));
    }
    return Promise.all(tasks).finally(() => { ui.backgroundBusy = false; });
  }

  function init() {
    if (ui.ready) return true;
    if (typeof document === 'undefined') return false;
    const refs = {
      page: document.getElementById('tasks-page'),
      summary: document.getElementById('task-summary'),
      status: document.getElementById('tasks-status'),
      search: document.getElementById('task-search'),
      clear: document.getElementById('task-clear-filters'),
      statusChips: document.getElementById('task-status-chips'),
      kind: document.getElementById('task-kind'),
      role: document.getElementById('task-role'),
      dispatch: document.getElementById('task-dispatch'),
      eligibility: document.getElementById('task-eligibility'),
      layout: document.getElementById('task-layout'),
      list: document.getElementById('task-list'),
      resultCount: document.getElementById('task-result-count'),
      more: document.getElementById('task-more'),
      detailPanel: document.getElementById('task-detail-panel'),
      detail: document.getElementById('task-detail'),
      detailHeading: document.getElementById('task-detail-heading'),
      detailBack: document.getElementById('task-detail-back'),
      detailStatus: document.getElementById('task-detail-status'),
    };
    if (!refs.page || !refs.summary || !refs.search || !refs.list || !refs.detail || !refs.more) return false;
    ui.refs = refs;
    ui.ready = true;
    buildSummaryCards();
    renderStatusChips();
    renderFilterOptions(true);
    syncFilterControls();
    renderDetailPlaceholder();
    renderList();
    refs.search.addEventListener('input', onSearchInput);
    refs.search.addEventListener('search', onSearchInput);
    refs.clear.addEventListener('click', clearFilters);
    refs.statusChips.addEventListener('click', event => {
      const chip = event.target.closest ? event.target.closest('button[data-status]') : null;
      if (!chip || !refs.statusChips.contains(chip)) return;
      changeFilters({status: chip.dataset.status || ''}, {focusControl: chip});
    });
    refs.kind.addEventListener('change', () => changeFilters({kind: refs.kind.value}));
    refs.role.addEventListener('change', () => changeFilters({role: refs.role.value}));
    refs.dispatch.addEventListener('change', () => changeFilters({dispatch_mode: refs.dispatch.value}));
    refs.eligibility.addEventListener('change', () => changeFilters({eligibility: refs.eligibility.value}));
    refs.more.addEventListener('click', loadMore);
    refs.detailBack.addEventListener('click', backToList);
    return true;
  }

  const taskCenter = {
    load,
    refresh,
    selectTask,
    backToList,
    init,
    __test: pure,
  };
  globalThis.taskCenter = taskCenter;

  if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, {once: true});
    else init();
  }
})();
