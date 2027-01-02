'use strict';

(() => {
  const PAGE_SIZE = 30;
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const FILTER_KEYS = ['status', 'kind', 'workflow_kind', 'latest_only', 'task_type', 'stage', 'priority', 'role', 'dispatch_mode', 'eligibility', 'q'];
  const STATUS_KEYS = ['pending', 'active', 'waiting', 'needs_attention', 'completed', 'cancelled', 'unknown'];
  const SUMMARY_STATUSES = ['pending', 'active', 'needs_attention', 'completed'];
  const SUMMARY_ICONS = {pending: 'time', active: 'activity', needs_attention: 'pin', completed: 'check'};
  const ELIGIBILITY_KEYS = ['available', 'busy', 'none', 'unknown'];
  const DISPATCH_KEYS = ['active_trigger', 'passive_claim'];
  const PRIORITY_KEYS = ['P0', 'P1', 'P2', 'P3'];
  const LIFECYCLE_KEYS = ['pending', 'claimed', 'active', 'waiting', 'suspended', 'completed', 'failed', 'cancelled', 'unknown'];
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
    dedicated: '专属派发',
    assigned: '指定承接',
    claimed: '认领承接',
  });
  const DISPATCH_DESCRIPTIONS = Object.freeze({
    active_trigger: '由触发规则主动创建并派发给合格实例，不等待实例申领。',
    passive_claim: '被动申领任务保持开放，由当前可承接的合格实例认领后执行。',
    dedicated: '由任务系统专属派发给指定承接者。',
    assigned: '任务已指定责任角色承接。',
    claimed: '任务进入认领池，由合格承接者认领。',
  });
  const LIFECYCLE_LABELS = Object.freeze({
    pending: '待处理',
    claimed: '已认领',
    active: '进行中',
    waiting: '等待中',
    suspended: '已暂停',
    completed: '已完成',
    failed: '失败',
    cancelled: '已取消',
    unknown: '状态待确认',
  });
  const LIFECYCLE_NORMALIZED = Object.freeze({
    pending: 'pending',
    claimed: 'active',
    active: 'active',
    waiting: 'waiting',
    suspended: 'waiting',
    completed: 'completed',
    failed: 'needs_attention',
    cancelled: 'cancelled',
    unknown: 'unknown',
  });
  const PRIORITY_LABELS = Object.freeze({
    P0: 'P0 · 紧急',
    P1: 'P1 · 高',
    P2: 'P2 · 普通',
    P3: 'P3 · 低',
  });
  const PRIORITY_RANKS = Object.freeze({P0: 0, P1: 1, P2: 2, P3: 3});
  const ROUTE_ACTION_LABELS = Object.freeze({
    next_stage: '下一阶段',
    return: '打回',
    finish: '完成',
    wait: '等待',
    transfer: '转交',
  });
  const ROUTE_ACTION_ALIASES = Object.freeze({
    next: 'next_stage', next_stage: 'next_stage', advance: 'next_stage', continue: 'next_stage',
    return: 'return', back: 'return', rework: 'return', send_back: 'return',
    finish: 'finish', complete: 'finish', done: 'finish', close: 'finish',
    wait: 'wait', pause: 'wait', hold: 'wait',
    transfer: 'transfer', handoff: 'transfer', delegate: 'transfer',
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
      taskContract: null,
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
      workflow: page.workflow && typeof page.workflow === 'object' ? page.workflow : state.workflow,
      taskContract: page.task_contract && typeof page.task_contract === 'object' ? page.task_contract : state.taskContract,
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
      workflow: page.workflow && typeof page.workflow === 'object' ? page.workflow : state.workflow,
      taskContract: page.task_contract && typeof page.task_contract === 'object' ? page.task_contract : state.taskContract,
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

  function isContractTask(task) {
    return Boolean(task && typeof task === 'object' && !Array.isArray(task) && task.projection === 'task_contract');
  }

  function lifecycleInfo(value) {
    const source = value && typeof value === 'object' && !Array.isArray(value) ? value : {};
    const raw = typeof value === 'string'
      ? value.trim()
      : typeof source.lifecycle_status === 'string' ? source.lifecycle_status.trim() : '';
    const code = raw || (typeof source.normalized_status === 'string' ? source.normalized_status.trim() : '');
    const known = Object.hasOwn(LIFECYCLE_LABELS, code);
    const labelKey = known ? LIFECYCLE_LABELS[code] : '';
    let label = known ? translate(labelKey) : (code ? translate(code) : translate('状态待确认'));
    if (typeof source.lifecycle_label === 'string' && source.lifecycle_label.trim()) {
      label = translate(source.lifecycle_label.trim());
    }
    const normalizedRaw = typeof source.normalized_status === 'string' && source.normalized_status.trim()
      ? source.normalized_status.trim()
      : LIFECYCLE_NORMALIZED[code] || 'unknown';
    const tone = Object.hasOwn(STATUS_LABELS, normalizedRaw) ? normalizedRaw : 'unknown';
    return {code: known ? code : (code || 'unknown'), known, labelKey, label, tone, raw};
  }

  function priorityInfo(value) {
    const source = value && typeof value === 'object' && !Array.isArray(value) ? value : {};
    let raw = typeof value === 'string' ? value.trim() : '';
    let labelOverride = '';
    let rankOverride = null;
    if (!raw && source.priority && typeof source.priority === 'object') {
      raw = typeof source.priority.code === 'string' ? source.priority.code.trim() : '';
      if (typeof source.priority.label === 'string') labelOverride = source.priority.label.trim();
      if (typeof source.priority.rank === 'number' && Number.isFinite(source.priority.rank)) {
        rankOverride = source.priority.rank;
      }
    } else if (!raw && typeof source.priority === 'string') {
      raw = source.priority.trim();
    }
    if (!labelOverride && typeof source.priority_label === 'string') labelOverride = source.priority_label.trim();
    if (rankOverride === null && typeof source.priority_rank === 'number' && Number.isFinite(source.priority_rank)) {
      rankOverride = source.priority_rank;
    }
    const code = raw ? raw.toUpperCase() : '';
    const known = Object.hasOwn(PRIORITY_LABELS, code);
    const labelKey = known ? PRIORITY_LABELS[code] : '';
    let label = known ? translate(labelKey) : (code ? code : t('未设置优先级'));
    if (labelOverride && labelOverride.toUpperCase() !== code) label = translate(labelOverride);
    const rank = rankOverride !== null ? rankOverride : (known ? PRIORITY_RANKS[code] : null);
    return {code, known, labelKey, label, rank, raw: code};
  }

  function stageInfo(value) {
    const source = value && typeof value === 'object' && !Array.isArray(value) ? value : {};
    const rawStage = source.stage;
    const stage = rawStage && typeof rawStage === 'object' && !Array.isArray(rawStage)
      ? rawStage
      : typeof rawStage === 'string' ? {id: rawStage} : {};
    const id = typeof stage.id === 'string' ? stage.id.trim() : '';
    const title = typeof stage.title === 'string' && stage.title.trim() ? stage.title.trim() : id;
    const integer = item => typeof item === 'number' && Number.isInteger(item) && item >= 0 ? item : null;
    return {
      id,
      title,
      description: typeof stage.description === 'string' ? stage.description : '',
      index: integer(stage.index),
      total: integer(stage.total),
      attempt: integer(stage.attempt),
      known: stage.known !== false,
      resultSchema: Array.isArray(stage.result_schema) ? stage.result_schema : [],
      routes: Array.isArray(stage.routes) ? stage.routes : [],
    };
  }

  function normalizeRouteAction(action) {
    const key = typeof action === 'string' ? action.trim().toLowerCase().replace(/[-\s]+/g, '_') : '';
    if (!key) return '';
    return ROUTE_ACTION_ALIASES[key] || key;
  }

  function routeActionLabel(action) {
    const key = normalizeRouteAction(action);
    if (key && Object.hasOwn(ROUTE_ACTION_LABELS, key)) return translate(ROUTE_ACTION_LABELS[key]);
    return key || translate('未指定去向');
  }

  function stageRoutes(task) {
    return stageInfo(task).routes
      .filter(route => route && typeof route === 'object' && !Array.isArray(route))
      .map(route => {
        const action = normalizeRouteAction(route.action);
        return {...route, action, actionLabel: routeActionLabel(action)};
      });
  }

  function stageResults(task) {
    if (!task || !Array.isArray(task.stage_results)) return [];
    return task.stage_results.filter(item => item && typeof item === 'object' && !Array.isArray(item));
  }

  function priorityHistoryOf(task) {
    if (!task || !Array.isArray(task.priority_history)) return [];
    return task.priority_history.filter(item => item && typeof item === 'object' && !Array.isArray(item));
  }

  function evidenceRefsOf(task) {
    if (!task || !Array.isArray(task.evidence_refs)) return [];
    return task.evidence_refs.filter(item => item && typeof item === 'object' && !Array.isArray(item));
  }

  function taskTypeInfo(task) {
    const source = task && typeof task === 'object' && !Array.isArray(task) ? task : {};
    const meta = source.task_type && typeof source.task_type === 'object' && !Array.isArray(source.task_type)
      ? source.task_type
      : {};
    const id = typeof source.type_id === 'string' && source.type_id.trim()
      ? source.type_id.trim()
      : typeof meta.id === 'string' ? meta.id.trim() : '';
    const title = typeof source.type_title === 'string' && source.type_title.trim()
      ? source.type_title.trim()
      : typeof meta.title === 'string' && meta.title.trim() ? meta.title.trim() : id;
    const description = typeof meta.description === 'string' && meta.description.trim()
      ? meta.description.trim()
      : typeof source.type_description === 'string' && source.type_description.trim()
        ? source.type_description.trim() : '';
    return {
      id,
      title,
      description,
      guide: typeof meta.guide === 'string' ? meta.guide : '',
      stages: Array.isArray(meta.stages) ? meta.stages : [],
      outcomes: Array.isArray(meta.outcomes) ? meta.outcomes : [],
      outcomesLabels: meta.outcome_labels && typeof meta.outcome_labels === 'object' && !Array.isArray(meta.outcome_labels)
        ? meta.outcome_labels : {},
      inputSchema: Array.isArray(meta.input_schema) ? meta.input_schema : [],
      priorities: Array.isArray(meta.priorities) ? meta.priorities : [],
    };
  }

  function stageTitleFor(task, stageId) {
    if (stageId == null || stageId === '') return '';
    const id = String(stageId);
    const stages = taskTypeInfo(task).stages;
    const match = stages.find(stage => stage && String(stage.id) === id);
    if (match && typeof match.title === 'string' && match.title.trim()) return match.title.trim();
    return id;
  }

  function assigneeText(assignee, task) {
    if (assignee == null || assignee === '') return '';
    if (typeof assignee === 'string') return roleLabelFor(assignee, task);
    if (typeof assignee !== 'object' || Array.isArray(assignee)) return '';
    const roleId = assignee.role_id;
    const roleLabel = typeof assignee.role_label === 'string' && assignee.role_label.trim()
      ? translate(assignee.role_label.trim()) : '';
    const roleText = roleLabel || (roleId ? roleLabelFor(roleId, task) : '');
    const instanceId = typeof assignee.instance_id === 'string' && assignee.instance_id.trim()
      ? assignee.instance_id.trim() : '';
    if (roleText && instanceId) return roleText + ' · ' + instanceId;
    return roleText || instanceId;
  }

  function outcomeText(task) {
    if (!task || typeof task !== 'object') return '';
    if (task.outcome == null || task.outcome === '') return '';
    const raw = typeof task.outcome === 'string' ? task.outcome : formatValue(task.outcome);
    const label = typeof task.outcome_label === 'string' && task.outcome_label.trim()
      ? translate(task.outcome_label.trim()) : '';
    return label && label !== raw ? label : raw;
  }

  function formatActor(actor, task) {
    if (actor == null || actor === '') return '';
    if (typeof actor === 'string') return roleLabelFor(actor, task);
    if (typeof actor === 'object' && !Array.isArray(actor)) {
      const roleId = actor.role_id || actor.role || actor.id;
      const roleText = roleId
        ? roleLabelFor(roleId, task)
        : typeof actor.role_label === 'string' ? translate(actor.role_label)
          : typeof actor.label === 'string' ? translate(actor.label) : '';
      const instanceId = typeof actor.instance_id === 'string' ? actor.instance_id : '';
      if (roleText && instanceId) return roleText + ' · ' + instanceId;
      return roleText || instanceId || formatValue(actor);
    }
    return formatValue(actor);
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
    const source = dispatch && typeof dispatch === 'object' && !Array.isArray(dispatch) ? dispatch : {};
    const customLabel = typeof source.label === 'string' && source.label.trim()
      ? translate(source.label.trim()) : '';
    const known = Object.hasOwn(DISPATCH_LABELS, mode);
    const claim = claimStateInfo(dispatch, mode);
    const descriptionKey = known && Object.hasOwn(DISPATCH_DESCRIPTIONS, mode)
      ? DISPATCH_DESCRIPTIONS[mode] : '';
    return {
      mode,
      known,
      labelKey: known ? DISPATCH_LABELS[mode] : '',
      descriptionKey,
      label: known
        ? translate(DISPATCH_LABELS[mode])
        : customLabel || (mode ? translate('未知派发模式') + ' · ' + mode : translate('未指定')),
      description: descriptionKey ? translate(descriptionKey) : '',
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

  function workflowRouteTarget(target) {
    if (typeof target === 'string') return target;
    if (target && typeof target === 'object' && typeof target.task === 'string') return target.task;
    return '';
  }

  function workflowMappingText(map) {
    if (!map || typeof map !== 'object' || Array.isArray(map)) return '';
    return Object.entries(map)
      .filter(([field, source]) => typeof field === 'string' && field && typeof source === 'string' && source)
      .map(([field, source]) => field + ' ← ' + source)
      .join(' · ');
  }

  function workflowRoutes(workflow) {
    if (!workflow || typeof workflow !== 'object') return [];
    const routes = [];
    if (Array.isArray(workflow.routes) && workflow.routes.length) {
      for (const entry of workflow.routes) {
        if (!entry || typeof entry !== 'object') continue;
        const outcome = entry.outcome != null ? String(entry.outcome) : '';
        const target = workflowRouteTarget(entry.target);
        if (!outcome || !target) continue;
        const map = entry.map && typeof entry.map === 'object' && !Array.isArray(entry.map)
          ? {...entry.map}
          : {};
        routes.push({outcome, target, map});
      }
      if (routes.length) return routes;
    }
    if (workflow.on_result && typeof workflow.on_result === 'object' && !Array.isArray(workflow.on_result)) {
      for (const [outcome, value] of Object.entries(workflow.on_result)) {
        const target = workflowRouteTarget(value);
        if (!outcome || !target) continue;
        const map = value && typeof value === 'object' && value.map
          && typeof value.map === 'object' && !Array.isArray(value.map)
          ? {...value.map}
          : {};
        routes.push({outcome, target, map});
      }
    }
    return routes;
  }

  function workflowRouteTargetLabel(target) {
    const resolved = workflowRouteTarget(target);
    if (resolved === 'finish') return t('结项');
    if (resolved === 'wait') return t('等待人工处理');
    return resolved;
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
    PRIORITY_KEYS,
    LIFECYCLE_KEYS,
    STATUS_LABELS,
    ELIGIBILITY_LABELS,
    DISPATCH_LABELS,
    DISPATCH_DESCRIPTIONS,
    CLAIM_STATE_LABELS,
    LIFECYCLE_LABELS,
    PRIORITY_LABELS,
    PRIORITY_RANKS,
    ROUTE_ACTION_LABELS,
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
    isContractTask,
    lifecycleInfo,
    priorityInfo,
    stageInfo,
    stageRoutes,
    stageResults,
    priorityHistoryOf,
    evidenceRefsOf,
    taskTypeInfo,
    stageTitleFor,
    assigneeText,
    outcomeText,
    formatActor,
    normalizeRouteAction,
    routeActionLabel,
    routeTargetText,
    stageRouteText,
    transitionDisplay,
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
    workflowRoutes,
    workflowRouteTarget,
    workflowRouteTargetLabel,
    workflowMappingText,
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
    const workflowKinds = facetItems(facets.workflow_kinds);
    const hasWorkflow = workflowKinds.length > 0 || Boolean(ui.list.filters.workflow_kind);
    const taskTypes = facetItems(facets.task_types);
    const stages = facetItems(facets.stages);
    const priorities = facetItems(facets.priorities);
    const hasContractFilters = taskTypes.length > 0
      || stages.length > 0
      || priorities.length > 0
      || Boolean(ui.list.filters.task_type || ui.list.filters.stage || ui.list.filters.priority);
    const eligibility = ELIGIBILITY_KEYS.map(id => ({id, label: t(ELIGIBILITY_LABELS[id])}));
    const signature = JSON.stringify([
      kinds, workflowKinds, taskTypes, stages, priorities, roles, modes, eligibility,
      hasWorkflow, hasContractFilters,
    ]);
    if (!force && signature === ui.facetsSignature) return;
    ui.facetsSignature = signature;
    fillSelect(ui.refs.kind, 'kind', t('全部类型'), kinds);
    if (ui.refs.workflowKind) {
      fillSelect(ui.refs.workflowKind, 'workflow_kind', t('全部工单类型'), workflowKinds);
      if (ui.refs.workflowKindWrap) ui.refs.workflowKindWrap.hidden = !hasWorkflow;
    }
    if (ui.refs.latestOnlyWrap) ui.refs.latestOnlyWrap.hidden = !hasWorkflow;
    if (ui.refs.taskType) {
      fillSelect(ui.refs.taskType, 'task_type', t('全部任务类型'), taskTypes);
      if (ui.refs.taskTypeWrap) ui.refs.taskTypeWrap.hidden = !hasContractFilters;
    }
    if (ui.refs.stage) {
      fillSelect(ui.refs.stage, 'stage', t('全部阶段'), stages);
      if (ui.refs.stageWrap) ui.refs.stageWrap.hidden = !hasContractFilters;
    }
    if (ui.refs.priority) {
      fillSelect(ui.refs.priority, 'priority', t('全部优先级'), priorities);
      if (ui.refs.priorityWrap) ui.refs.priorityWrap.hidden = !hasContractFilters;
    }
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
      ...(ui.refs.workflowKind ? [[ui.refs.workflowKind, filters.workflow_kind]] : []),
      ...(ui.refs.taskType ? [[ui.refs.taskType, filters.task_type]] : []),
      ...(ui.refs.stage ? [[ui.refs.stage, filters.stage]] : []),
      ...(ui.refs.priority ? [[ui.refs.priority, filters.priority]] : []),
      [ui.refs.role, filters.role],
      [ui.refs.dispatch, filters.dispatch_mode],
      [ui.refs.eligibility, filters.eligibility],
    ]) {
      if (select.value !== value) {
        select.value = [...select.options].some(option => option.value === value) ? value : '';
      }
    }
    if (ui.refs.latestOnly) {
      ui.refs.latestOnly.checked = filters.latest_only === 'true';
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

  function priorityBadge(task) {
    const info = priorityInfo(task);
    if (!info.code) return null;
    const tag = el('span', 'tag task-priority-tag', info.label);
    tag.dataset.priority = info.code;
    return tag;
  }

  function contractStageText(task) {
    const stage = stageInfo(task);
    if (!stage.id && !stage.title) return '';
    if (stage.index !== null && stage.total !== null) {
      return t('阶段 {index}/{total} · {stage}', {
        index: fmtNumber(stage.index),
        total: fmtNumber(stage.total),
        stage: stage.title,
      });
    }
    return t('阶段：{stage}', {stage: stage.title});
  }

  function taskRow(item) {
    const id = item.task_id == null ? '' : String(item.task_id);
    const contract = isContractTask(item);
    const status = contract ? lifecycleInfo(item) : statusInfo(item.normalized_status);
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
    statusTag.dataset.status = contract ? status.tone : status.code;
    if (contract) {
      const badges = el('span', 'task-row-badges');
      const priorityTag = priorityBadge(item);
      if (priorityTag) badges.append(priorityTag);
      badges.append(statusTag);
      top.append(badges);
    } else {
      top.append(statusTag);
    }
    row.append(top);

    const meta = el('span', 'task-row-meta');
    if (contract) {
      const typeInfo = taskTypeInfo(item);
      if (typeInfo.title) meta.append(el('span', 'tag', translate(typeInfo.title)));
      const stageText = contractStageText(item);
      if (stageText) {
        const stageTag = el('span', 'tag task-stage-tag', stageText);
        stageTag.dataset.stage = stageInfo(item).id || '';
        meta.append(stageTag);
      }
      const dispatch = dispatchInfo(dispatchOf(item));
      meta.append(el('span', '', dispatch.label));
      if (dispatch.claimState.state) {
        const claimTag = el('span', 'tag task-claim-tag', dispatch.claimState.label);
        claimTag.dataset.claimState = dispatch.claimState.state;
        meta.append(claimTag);
      }
      const assignee = assigneeText(item.assignee, item);
      if (assignee) meta.append(el('span', '', t('承接') + '：' + assignee));
      const outcome = outcomeText(item);
      if (outcome) meta.append(el('span', '', t('结果') + '：' + outcome));
    } else {
      if (item.workflow && item.workflow.ticket_kind) {
        const wfKind = String(item.workflow.ticket_kind);
        const wfTitle = typeof item.workflow.title === 'string' && item.workflow.title.trim()
          ? item.workflow.title.trim()
          : '';
        meta.append(el('span', 'tag', wfTitle || wfKind));
        if (wfTitle && wfTitle !== wfKind) {
          meta.append(el('code', 'task-code', wfKind));
        }
        if (item.workflow.chain_size > 1) {
          meta.append(el('span', '', t('第 {step} 棒', {step: fmtNumber(item.workflow.chain_step || 1)})));
        }
      } else if (item.kind_label) meta.append(el('span', '', translate(String(item.kind_label))));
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
    }
    row.append(meta);

    const sub = el('span', 'task-row-sub');
    if (id) sub.append(el('code', 'task-row-id', String(id)));
    if (contract && typeof item.stage_results_count === 'number') {
      sub.append(el('span', '', t('阶段结果 {count}', {count: fmtNumber(item.stage_results_count)})));
    }
    if (contract && typeof item.evidence_refs_count === 'number') {
      sub.append(el('span', '', t('证据 {count}', {count: fmtNumber(item.evidence_refs_count)})));
    }
    if (!contract && typeof item.occurrences_count === 'number') {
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

  function workflowContractBlock(section, titleKey, schema, actual, emptyKey) {
    section.append(el('h5', '', t(titleKey)));
    const wrap = el('div', 'task-wf-contract-block');
    wrap.setAttribute('role', 'group');
    wrap.setAttribute('aria-label', t(titleKey));
    const fields = Array.isArray(schema)
      ? schema.filter(field => field && typeof field === 'object' && field.name != null && String(field.name) !== '')
      : [];
    const actualObject = actual && typeof actual === 'object' && !Array.isArray(actual) ? actual : null;
    const rows = [];
    const seen = new Set();
    for (const field of fields) {
      const name = String(field.name);
      if (seen.has(name)) continue;
      seen.add(name);
      const hasValue = Boolean(actualObject && Object.hasOwn(actualObject, name));
      rows.push({name, schema: field, hasValue, value: hasValue ? actualObject[name] : undefined});
    }
    if (actualObject) {
      for (const [name, value] of Object.entries(actualObject)) {
        if (seen.has(name) || !name || name.startsWith('_')) continue;
        rows.push({name, schema: null, hasValue: true, value});
      }
    }
    if (!rows.length) {
      if (actual != null && actual !== '' && typeof actual !== 'object') {
        wrap.append(el('p', 'task-empty-inline', formatValue(actual)));
      } else if (Array.isArray(actual) && actual.length) {
        wrap.append(el('p', 'task-empty-inline', formatValue(actual)));
      } else {
        wrap.append(el('p', 'task-empty-inline muted', t(emptyKey)));
      }
      section.append(wrap);
      return;
    }
    const dl = el('dl', 'task-kv');
    for (const row of rows) {
      const dt = el('dt');
      dt.append(el('code', 'task-code', row.name));
      if (row.schema) {
        if (row.schema.type) dt.append(el('span', 'tag', String(row.schema.type)));
        if (row.schema.required) dt.append(el('span', 'tag', t('必填')));
        if (row.schema.pin) dt.append(el('span', 'tag', t('钉住引用')));
      }
      const dd = el('dd', 'task-field-value');
      if (row.schema && row.schema.description) {
        dd.append(el('p', 'muted small', String(row.schema.description)));
      }
      dd.append(el('div', row.hasValue ? '' : 'muted', row.hasValue ? formatValue(row.value) : '—'));
      dl.append(dt, dd);
    }
    wrap.append(dl);
    section.append(wrap);
  }

  function workflowPinRow(pin) {
    const row = el('div', 'task-wf-subject-row');
    row.setAttribute('role', 'listitem');
    if (pin.field != null && String(pin.field) !== '') {
      row.append(el('code', 'task-code', String(pin.field)));
    }
    const refText = [pin.material, pin.record_id]
      .filter(value => value != null && String(value) !== '')
      .map(String)
      .join(' · ');
    row.append(el('span', '', refText || '—'));
    if (pin.pinned_revision != null) {
      row.append(el('span', 'tag', t('钉住版本 v{rev}', {rev: fmtNumber(pin.pinned_revision)})));
    }
    if (pin.readable === false) {
      row.append(el('span', 'tag', t('引用不可读')));
      return row;
    }
    if (pin.stale) {
      const staleText = pin.record_state != null && pin.record_state !== 'active'
        ? t('引用已作废')
        : pin.current_revision != null
          ? t('引用已更新至 v{rev}，需重新送交', {rev: fmtNumber(pin.current_revision)})
          : t('引用已作废');
      row.append(el('span', 'tag amber', staleText));
    } else if (
      pin.current_revision != null
      && pin.pinned_revision != null
      && pin.current_revision !== pin.pinned_revision
    ) {
      row.append(el('span', 'tag', t('当前版本 v{rev}', {rev: fmtNumber(pin.current_revision)})));
    }
    if (pin.record_state != null && pin.record_state !== 'active' && !pin.stale) {
      row.append(el('span', 'tag amber', t('引用已作废')));
    }
    return row;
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

  function eligibilityMatrix(candidates, task, dispatch) {
    const isPassive = dispatch?.mode === 'passive_claim';
    const wrap = el('div', 'task-elig-matrix-wrap');
    wrap.setAttribute('role', 'region');
    wrap.setAttribute('aria-label', t('候选实例组资格核对矩阵'));
    const table = el('table', 'task-elig-matrix');
    const thead = document.createElement('thead');
    const headRow = document.createElement('tr');
    const headers = [
      t('实例组'),
      t('角色'),
      t('有效能力'),
      t('模型'),
      t('执行器'),
      ...(isPassive ? [t('被动认领')] : []),
      t('状态'),
    ];
    for (const label of headers) {
      const th = el('th', '', label);
      th.scope = 'col';
      headRow.append(th);
    }
    thead.append(headRow);
    table.append(thead);

    const tbody = document.createElement('tbody');
    const makeCell = (ok, mark, detail = '', busy = false) => {
      const td = document.createElement('td');
      const span = el('span', 'task-elig-cell ' + (ok ? 'is-ok' : busy ? 'is-busy' : 'is-fail'));
      span.append(document.createTextNode(mark));
      if (detail) span.append(el('small', '', detail));
      td.append(span);
      return td;
    };

    for (const candidate of candidates) {
      if (!candidate || typeof candidate !== 'object') continue;
      const tr = document.createElement('tr');
      const codes = new Set(
        (Array.isArray(candidate.reasons) ? candidate.reasons : [])
          .map(r => r && typeof r === 'object' ? r.code : '')
          .filter(Boolean)
      );
      const groupTh = el('th', '', candidate.group_id != null ? String(candidate.group_id) : '—');
      groupTh.scope = 'row';
      tr.append(groupTh);

      const roleText = candidate.role_label
        ? translate(String(candidate.role_label))
        : candidate.role_id != null ? roleLabelFor(candidate.role_id, task) : '—';
      const roleOk = !codes.has('role_not_allowed') && !codes.has('no_trigger_role_intersection');
      tr.append(makeCell(roleOk, roleOk ? '✓' : '×', roleText));

      const caps = stringList(candidate.effective_capabilities);
      const capOk = !codes.has('missing_capabilities');
      tr.append(makeCell(capOk, capOk ? '✓' : '×', caps.length ? caps.join(', ') : '—'));

      const modelOk = !codes.has('model_not_allowed');
      tr.append(makeCell(modelOk, modelOk ? '✓' : '×', candidate.model ? String(candidate.model) : '—'));

      const execOk = !codes.has('executor_not_allowed');
      tr.append(makeCell(execOk, execOk ? '✓' : '×', candidate.executor ? String(candidate.executor) : '—'));

      if (isPassive) {
        const claimOk = !codes.has('claim_not_enabled');
        tr.append(makeCell(claimOk, claimOk ? '✓' : '×', claimOk ? t('已启用') : t('未启用')));
      }

      const busyOnly = candidate.matched === true && candidate.available === false;
      const availOk = candidate.matched === true && candidate.available !== false;
      const statusText = availOk ? t('可承接') : busyOnly ? t('忙碌') : t('不匹配');
      tr.append(makeCell(availOk, availOk ? '✓' : busyOnly ? '…' : '×', statusText, busyOnly));
      tbody.append(tr);
    }
    table.append(tbody);
    wrap.append(table);
    return wrap;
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

  function priorityLabelForCode(code) {
    if (code == null || String(code).trim() === '') return '—';
    const raw = String(code).trim();
    const upper = raw.toUpperCase();
    return Object.hasOwn(PRIORITY_LABELS, upper) ? translate(PRIORITY_LABELS[upper]) : raw;
  }

  function routeTargetText(task, route) {
    if (!route || typeof route !== 'object') return '';
    const parts = [];
    if (route.to_stage) parts.push(stageTitleFor(task, route.to_stage));
    if (route.to_outcome) parts.push(String(route.to_outcome));
    if (route.to_type) parts.push(String(route.to_type));
    if (route.to_assignee) parts.push(roleLabelFor(route.to_assignee, task));
    if (route.to_dispatch) parts.push(dispatchInfo({mode: route.to_dispatch}).label);
    if (!parts.length && route.label) parts.push(String(route.label));
    return parts.filter(Boolean).join(' · ');
  }

  function stageRouteText(task, route) {
    if (!route || typeof route !== 'object') return '';
    const on = route.on != null && String(route.on).trim() ? String(route.on).trim() : '';
    const action = route.actionLabel || routeActionLabel(route.action);
    const target = routeTargetText(task, route);
    let text = on ? on + ' → ' + action : action;
    if (target) text += ' · ' + target;
    if (route.label && target) text += ' · ' + String(route.label);
    return text;
  }

  function stageIndexFor(task, stageId) {
    if (stageId == null || stageId === '') return null;
    const id = String(stageId);
    const stage = taskTypeInfo(task).stages.find(item => item && String(item.id) === id);
    if (!stage) return null;
    return typeof stage.index === 'number' && Number.isInteger(stage.index) ? stage.index : null;
  }

  function transitionDisplay(task, transition, fromStageId = '') {
    if (transition == null || transition === '') return '';
    if (typeof transition === 'string') {
      const action = normalizeRouteAction(transition);
      return Object.hasOwn(ROUTE_ACTION_LABELS, action) ? routeActionLabel(action) : transition;
    }
    if (typeof transition !== 'object' || Array.isArray(transition)) return formatValue(transition);
    if (typeof transition.next === 'string' && transition.next.trim()) {
      const target = transition.next.trim();
      const targetIndex = stageIndexFor(task, target);
      const fromIndex = stageIndexFor(task, fromStageId);
      const action = targetIndex !== null && fromIndex !== null && targetIndex < fromIndex
        ? 'return' : 'next_stage';
      return routeActionLabel(action) + ' · ' + stageTitleFor(task, target);
    }
    if (transition.complete != null && transition.complete !== '') {
      return routeActionLabel('finish') + ' · ' + String(transition.complete);
    }
    if (transition.wait != null && transition.wait !== false) {
      const reason = typeof transition.wait === 'string' && transition.wait.trim()
        ? ' · ' + transition.wait.trim() : '';
      return routeActionLabel('wait') + reason;
    }
    if (transition.transfer && typeof transition.transfer === 'object') {
      const transfer = transition.transfer;
      const parts = [routeActionLabel('transfer')];
      if (transfer.stage) parts.push(stageTitleFor(task, transfer.stage));
      if (transfer.role) parts.push(roleLabelFor(transfer.role, task));
      if (transfer.dispatch) parts.push(dispatchInfo({mode: transfer.dispatch}).label);
      return parts.join(' · ');
    }
    const actionRaw = transition.action || transition.kind || transition.route;
    const action = normalizeRouteAction(actionRaw);
    const parts = [];
    if (action && Object.hasOwn(ROUTE_ACTION_LABELS, action)) parts.push(routeActionLabel(action));
    else if (typeof actionRaw === 'string' && actionRaw.trim()) parts.push(actionRaw.trim());
    const stage = transition.to_stage || transition.stage || transition.next;
    if (typeof stage === 'string' && stage.trim()) parts.push(stageTitleFor(task, stage.trim()));
    const outcome = transition.to_outcome || transition.outcome || transition.complete;
    if (outcome != null && String(outcome).trim()) parts.push(String(outcome));
    const targetType = transition.to_type || transition.task_type;
    if (typeof targetType === 'string' && targetType.trim()) parts.push(targetType.trim());
    const assignee = transition.to_assignee || transition.assignee || transition.role;
    if (typeof assignee === 'string' && assignee.trim()) parts.push(roleLabelFor(assignee, task));
    if (!parts.length) return formatValue(transition);
    return parts.join(' · ');
  }

  function renderEvidenceList(refs, task) {
    const list = el('div', 'task-evidence-list');
    list.setAttribute('role', 'list');
    for (const ref of refs) {
      if (!ref || typeof ref !== 'object' || Array.isArray(ref)) continue;
      const row = el('div', 'task-evidence-row');
      row.setAttribute('role', 'listitem');
      const main = el('div', 'task-evidence-main');
      const refText = [ref.material, ref.record_id]
        .filter(value => value != null && String(value) !== '')
        .map(String)
        .join(' · ');
      main.append(el('code', 'task-code', refText || '—'));
      if (ref.kind != null && String(ref.kind)) main.append(el('span', 'tag', String(ref.kind)));
      if (ref.readable === false) {
        main.append(el('span', 'tag amber', t('引用不可读')));
      } else {
        if (typeof ref.title === 'string' && ref.title.trim()) {
          main.append(el('strong', 'task-evidence-title', ref.title.trim()));
        }
        if (ref.pinned_revision != null) {
          main.append(el('span', 'tag', t('钉住版本 v{rev}', {rev: fmtNumber(ref.pinned_revision)})));
        }
        if (ref.current_revision != null) {
          main.append(el('span', 'tag', t('当前版本 v{rev}', {rev: fmtNumber(ref.current_revision)})));
        }
        if (ref.stale) {
          const staleText = ref.record_state != null && ref.record_state !== 'active'
            ? t('引用已作废')
            : ref.current_revision != null
              ? t('引用已更新至 v{rev}，需重新送交', {rev: fmtNumber(ref.current_revision)})
              : t('引用已作废');
          main.append(el('span', 'tag amber', staleText));
        }
        if (ref.readable && ref.show_in_web !== false && typeof globalThis.openRecord === 'function') {
          row.append(main);
          row.append(makeButton(t('打开证据记录'), 'text-btn', () => {
            void globalThis.openRecord(ref.material, ref.record_id);
          }));
          list.append(row);
          continue;
        }
      }
      row.append(main);
      list.append(row);
    }
    return list;
  }

  function renderStageContractSection(task) {
    const section = detailSection('阶段与结果契约');
    const stage = stageInfo(task);
    const type = taskTypeInfo(task);
    const rows = [];
    if (stage.title) rows.push([t('当前阶段'), contractStageText(task)]);
    if (stage.attempt !== null) rows.push([t('阶段尝试'), '#' + fmtNumber(stage.attempt)]);
    if (type.title) rows.push([t('任务类型'), type.title]);
    if (type.description) rows.push([t('类型说明'), type.description]);
    if (type.guide) rows.push([t('用户 Guide'), type.guide]);
    if (rows.length) section.append(kvList(rows));
    if (stage.description) section.append(el('p', 'muted small', stage.description));
    if (type.stages.length) {
      section.append(el('h5', '', t('类型阶段')));
      const stageRow = el('div', 'task-route-list');
      for (const item of type.stages) {
        if (!item || typeof item !== 'object') continue;
        const isCurrent = String(item.id || '') === stage.id;
        const tag = el('span', 'tag task-stage-tag' + (isCurrent ? ' is-current' : ''), stageTitleFor(task, item.id));
        stageRow.append(tag);
      }
      section.append(stageRow);
    }
    const results = stageResults(task);
    const lastResult = results.length ? results[results.length - 1] : null;
    const actual = lastResult && lastResult.result
      && typeof lastResult.result === 'object' && !Array.isArray(lastResult.result)
      ? lastResult.result : {};
    workflowContractBlock(
      section,
      '阶段结果字段',
      stage.resultSchema,
      actual,
      '当前阶段未声明结果字段。',
    );
    return section;
  }

  function renderStageResultsSection(task) {
    const section = detailSection('阶段结果时间线');
    const results = stageResults(task);
    if (!results.length) {
      section.append(el('p', 'task-empty-inline muted', t('暂无阶段结果记录。')));
      return section;
    }
    const timeline = el('div', 'task-stage-timeline');
    timeline.setAttribute('role', 'list');
    for (const item of results) {
      const card = el('article', 'task-card task-stage-result-card');
      card.setAttribute('role', 'listitem');
      const head = el('div', 'task-card-head');
      const stageTitle = stageTitleFor(task, item.stage) || t('未知阶段');
      const titleParts = [stageTitle];
      if (item.attempt !== null && item.attempt !== undefined) {
        titleParts.push(t('尝试 {attempt}', {attempt: fmtNumber(item.attempt)}));
      }
      head.append(el('strong', '', titleParts.join(' · ')));
      if (item.outcome != null && String(item.outcome) !== '') {
        head.append(el('span', 'tag', String(item.outcome)));
      }
      card.append(head);
      if (item.at) card.append(el('p', 'task-card-sub muted small', dateText(item.at)));
      const result = item.result;
      if (result && typeof result === 'object' && !Array.isArray(result)) {
        const rows = Object.entries(result)
          .filter(([key]) => key && !key.startsWith('_'))
          .map(([key, value]) => [key, formatValue(value)]);
        if (rows.length) card.append(kvList(rows));
      } else if (result != null && result !== '') {
        card.append(el('div', 'task-field-value', formatValue(result)));
      }
      if (item.reason) {
        card.append(el('p', 'task-stage-result-reason', t('结果说明') + '：' + String(item.reason)));
      }
      const actor = formatActor(item.actor, task);
      if (actor) card.append(el('p', 'task-card-sub muted', t('操作者') + '：' + actor));
      if (item.transition != null && item.transition !== '') {
        const transitionText = transitionDisplay(task, item.transition, item.stage);
        if (transitionText) {
          card.append(el('span', 'tag task-stage-transition', t('实际去向') + '：' + transitionText));
        }
      }
      if (Array.isArray(item.evidence_refs) && item.evidence_refs.length) {
        card.append(el('h5', '', t('证据引用')));
        card.append(renderEvidenceList(item.evidence_refs, task));
      }
      timeline.append(card);
    }
    section.append(timeline);
    return section;
  }

  function renderStageRoutesSection(task) {
    const section = detailSection('阶段去向');
    const routes = stageRoutes(task);
    if (!routes.length) {
      section.append(el('p', 'task-empty-inline muted', t('当前阶段未声明流转去向。')));
      return section;
    }
    const list = el('div', 'task-route-list');
    list.setAttribute('role', 'list');
    for (const route of routes) {
      const tag = el('span', 'tag task-stage-route', stageRouteText(task, route));
      tag.dataset.action = route.action || '';
      tag.setAttribute('role', 'listitem');
      const gates = [];
      if (route.require_evidence === true) gates.push(t('需要证据'));
      if (route.evidence_must_be_written === true) gates.push(t('证据须已写入'));
      if (route.require_reason === true) gates.push(t('需要理由'));
      if (route.priority) gates.push(t('默认优先级 {priority}', {priority: String(route.priority)}));
      if (gates.length) tag.title = gates.join(' · ');
      list.append(tag);
    }
    section.append(list);
    const transfer = task.transfer && typeof task.transfer === 'object' ? task.transfer : null;
    if (transfer && transfer.target_task_id) {
      const link = el('div', 'task-transfer-link');
      link.append(el('span', '', t('转交目标') + '：'));
      link.append(el('code', 'task-code', String(transfer.target_task_id)));
      if (transfer.readable) {
        if (typeof transfer.title === 'string' && transfer.title.trim()) {
          link.append(el('strong', '', transfer.title.trim()));
        }
        link.append(makeButton(t('打开转交任务'), 'text-btn', () => {
          selectTask(transfer.target_task_id);
        }));
      } else {
        link.append(el('span', 'tag amber', t('目标不可读')));
      }
      section.append(link);
    }
    return section;
  }

  function renderPrioritySection(task) {
    const section = detailSection('优先级与历史');
    const current = el('div', 'task-dispatch-row');
    const badge = priorityBadge(task);
    if (badge) current.append(badge);
    else current.append(el('span', 'tag', t('未设置优先级')));
    section.append(current);
    section.append(el('h5', '', t('优先级历史')));
    const history = priorityHistoryOf(task);
    if (!history.length) {
      section.append(el('p', 'task-empty-inline muted', t('暂无优先级变更记录。')));
      return section;
    }
    const list = el('div', 'task-priority-history');
    list.setAttribute('role', 'list');
    for (const entry of history) {
      const row = el('div', 'task-priority-history-item');
      row.setAttribute('role', 'listitem');
      const main = el('div', 'task-priority-history-main');
      main.append(
        el('span', '', priorityLabelForCode(entry.from)),
        el('span', 'task-priority-arrow', '→'),
        el('span', '', priorityLabelForCode(entry.to)),
      );
      if (entry.reason) main.append(el('span', 'muted small', ' · ' + String(entry.reason)));
      row.append(main);
      if (entry.at) row.append(el('span', 'muted small', dateText(entry.at)));
      list.append(row);
    }
    section.append(list);
    return section;
  }

  function renderEvidenceSection(task) {
    const section = detailSection('证据引用');
    const refs = evidenceRefsOf(task);
    if (!refs.length) {
      section.append(el('p', 'task-empty-inline muted', t('暂无证据引用。')));
    } else {
      section.append(renderEvidenceList(refs, task));
    }
    return section;
  }

  function renderTaskInputSection(task) {
    const type = taskTypeInfo(task);
    const input = task.input;
    const hasInput = input && typeof input === 'object' && !Array.isArray(input)
      && Object.keys(input).length > 0;
    if (!hasInput && !type.inputSchema.length) return null;
    const section = detailSection('任务输入');
    workflowContractBlock(
      section,
      '输入契约',
      type.inputSchema,
      hasInput ? input : {},
      '未设置输入。',
    );
    return section;
  }

  function renderAssignmentSection(task) {
    const section = detailSection('承接与执行');
    const dispatch = dispatchInfo(dispatchOf(task));
    const rows = [];
    rows.push([t('派发模式'), dispatch.label]);
    if (dispatch.claimState.state) {
      const claimTag = el('span', 'tag task-claim-tag', dispatch.claimState.label);
      claimTag.dataset.claimState = dispatch.claimState.state;
      rows.push([t('认领'), claimTag]);
    }
    const assignee = assigneeText(task.assignee, task);
    if (assignee) rows.push([t('承接者'), assignee]);
    if (task.claim && typeof task.claim === 'object' && Object.keys(task.claim).length) {
      rows.push([t('认领'), formatValue(task.claim)]);
    }
    if (typeof task.active_executions === 'number') {
      rows.push([t('活跃执行'), fmtNumber(task.active_executions)]);
    }
    if (task.waiting_reason != null && task.waiting_reason !== '') {
      rows.push([
        t('等待原因'),
        typeof task.waiting_reason === 'string' ? task.waiting_reason : formatValue(task.waiting_reason),
      ]);
    }
    if (rows.length) section.append(kvList(rows));
    if (dispatch.description) section.append(el('p', 'task-dispatch-desc muted', dispatch.description));
    return section;
  }

  function renderDetail(task) {
    if (!ui.refs) return;
    const body = el('div', 'task-detail-body');
    const isContract = isContractTask(task);
    const basis = task.status_basis && typeof task.status_basis === 'object' ? task.status_basis : {};
    const normalizedValue = task.normalized_status ?? basis.normalized;
    const status = isContract ? lifecycleInfo(task) : statusInfo(normalizedValue);
    const dispatch = dispatchInfo(dispatchOf(task));
    const eligibility = eligibilityInfo(task.eligibility);
    const title = task.title != null && String(task.title).trim() ? String(task.title) : t('无标题');

    const header = el('div', 'task-detail-header');
    const titleRow = el('div', 'task-detail-title-row');
    const heading = el('h3', 'task-detail-title', title);
    heading.id = 'task-detail-title';
    heading.tabIndex = -1;
    const statusTag = el('span', 'tag task-status-tag', status.label);
    statusTag.dataset.status = isContract ? status.tone : status.code;
    titleRow.append(heading, statusTag);
    header.append(titleRow);

    if ((status.code === 'unknown' || (isContract && status.known === false))
      && task.raw_status != null && String(task.raw_status) !== '') {
      header.append(el('p', 'task-detail-raw muted small', t('原始状态') + '：' + String(task.raw_status)));
    }
    if (task.summary != null && String(task.summary).trim()) {
      header.append(el('p', 'task-detail-summary', String(task.summary)));
    }

    const chips = el('div', 'task-chip-row');
    if (isContract) {
      const priorityTag = priorityBadge(task);
      if (priorityTag) chips.append(priorityTag);
      const typeInfo = taskTypeInfo(task);
      if (typeInfo.title) chips.append(el('span', 'tag', typeInfo.title));
      const stageText = contractStageText(task);
      if (stageText) {
        const stageChip = el('span', 'tag task-stage-tag', stageText);
        stageChip.dataset.stage = stageInfo(task).id || '';
        chips.append(stageChip);
      }
      const outcome = outcomeText(task);
      if (outcome) chips.append(el('span', 'tag', t('结果') + '：' + outcome));
      chips.append(el('span', 'tag', dispatch.label));
      if (dispatch.claimState.state) {
        const claimTag = el('span', 'tag task-claim-tag', dispatch.claimState.label);
        claimTag.dataset.claimState = dispatch.claimState.state;
        chips.append(claimTag);
      }
      for (const role of roleLabelsOf(task)) chips.append(el('span', 'tag', role));
      if (task.task_id != null && String(task.task_id)) chips.append(el('code', 'task-code', String(task.task_id)));
    } else {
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
    }
    header.append(chips);

    const metaBits = [];
    if (task.title_source) metaBits.push(t('标题来源') + '：' + translate(String(task.title_source)));
    if (task.outcome != null && task.outcome !== '') metaBits.push(t('任务结果') + '：' + formatValue(task.outcome));
    if (task.created_at) metaBits.push(t('创建时间') + '：' + dateText(task.created_at));
    if (task.updated_at) metaBits.push(t('更新时间') + '：' + dateText(task.updated_at));
    if (task.revision != null && task.revision !== '') metaBits.push(t('修订版本') + '：' + String(task.revision));
    if (!isContract && typeof task.occurrences_count === 'number') {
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

    if (isContract) {
      body.append(renderStageContractSection(task));
      const inputSection = renderTaskInputSection(task);
      if (inputSection) body.append(inputSection);
      body.append(renderStageResultsSection(task));
      body.append(renderStageRoutesSection(task));
      body.append(renderPrioritySection(task));
      body.append(renderEvidenceSection(task));
    }

    if (task.workflow && typeof task.workflow === 'object') {
      const wf = task.workflow;
      const wfSection = detailSection('工单流转');
      const dl = el('dl', 'task-kv');
      const addRow = (label, valueNode) => {
        dl.append(el('dt', '', label));
        const dd = el('dd');
        if (typeof valueNode === 'string') dd.textContent = valueNode;
        else dd.append(valueNode);
        dl.append(dd);
      };
      const wfTitleText = typeof wf.title === 'string' && wf.title.trim()
        ? wf.title.trim()
        : wf.ticket_kind ? String(wf.ticket_kind) : '';
      if (wfTitleText || wf.description) {
        const contract = el('div');
        if (wfTitleText) contract.append(el('strong', '', wfTitleText));
        if (wf.description) contract.append(el('p', 'muted small', String(wf.description)));
        addRow(t('任务契约'), contract);
      }
      if (typeof wf.guide === 'string' && wf.guide.trim()) {
        addRow(t('用户 Guide'), el('p', 'task-wf-guide', wf.guide.trim()));
      }
      if (wf.ticket_kind) addRow(t('工单类型'), el('code', 'task-code', String(wf.ticket_kind)));
      if (wf.assignee) addRow(t('承办角色'), roleLabelFor(wf.assignee, task));
      if (wf.subject && typeof wf.subject === 'object') {
        const sub = wf.subject;
        const wrap = el('div', 'task-wf-subject-row');
        const label = sub.readable && sub.title
          ? String(sub.title)
          : String(sub.material || '') + ' · ' + String(sub.record_id || '');
        wrap.append(el('span', '', label));
        if (sub.pinned_revision != null) {
          wrap.append(el('span', 'tag', t('钉住版本 v{rev}', {rev: fmtNumber(sub.pinned_revision)})));
        }
        if (sub.stale) {
          const staleText = sub.record_state !== 'active'
            ? t('材料已作废')
            : t('材料已更新至 v{rev}，需重新送交', {rev: fmtNumber(sub.current_revision)});
          wrap.append(el('span', 'tag amber', staleText));
        }
        if (sub.readable && sub.show_in_web && typeof globalThis.openRecord === 'function') {
          const openBtn = makeButton(t('打开标的记录'), 'text-btn', () => {
            void globalThis.openRecord(sub.material, sub.record_id);
          });
          wrap.append(openBtn);
        }
        addRow(t('针对材料'), wrap);
      }
      const routeEntries = workflowRoutes(wf);
      if (routeEntries.length) {
        const routes = el('div', 'task-wf-routes');
        routes.setAttribute('role', 'list');
        routes.setAttribute('aria-label', t('结论去向'));
        for (const route of routeEntries) {
          const mapText = workflowMappingText(route.map);
          const targetLabel = workflowRouteTargetLabel(route.target);
          const text = route.outcome + ' → ' + targetLabel + (mapText ? ' · ' + mapText : '');
          const tag = el('span', 'tag', text);
          tag.setAttribute('role', 'listitem');
          if (mapText) tag.title = t('字段映射') + '：' + mapText;
          routes.append(tag);
        }
        addRow(t('结论去向'), routes);
      }
      const pins = Array.isArray(wf.input_pins)
        ? wf.input_pins.filter(pin => pin && typeof pin === 'object')
        : [];
      if (pins.length) {
        const pinList = el('div');
        pinList.setAttribute('role', 'list');
        pinList.setAttribute('aria-label', t('钉住引用'));
        for (const pin of pins) pinList.append(workflowPinRow(pin));
        addRow(t('钉住引用'), pinList);
      }
      wfSection.append(dl);

      workflowContractBlock(wfSection, '任务输入', wf.input_schema, wf.input, '未设置输入。');
      workflowContractBlock(wfSection, '任务输出', wf.output_schema, wf.output, '未设置输出。');

      const chain = Array.isArray(task.workflow_chain) ? task.workflow_chain : [];
      if (chain.length > 1) {
        wfSection.append(el('h5', '', t('交接接力链（{count} 棒）', {count: fmtNumber(chain.length)})));
        const chainList = el('div', 'task-wf-chain');
        for (const step of chain) {
          const btn = el('button', 'task-wf-chain-btn' + (step.is_current ? ' is-current' : ''));
          btn.type = 'button';
          const head = el('div', 'task-wf-chain-head');
          head.append(el('strong', '', '#' + fmtNumber(step.chain_step) + ' · ' + String(step.ticket_kind || '')));
          const st = statusInfo(step.normalized_status);
          const tagText = step.outcome ? String(step.outcome) : st.label;
          const stTag = el('span', 'tag task-status-tag', tagText);
          stTag.dataset.status = st.code;
          head.append(stTag);
          const metaLine = el('div', 'task-wf-chain-meta');
          metaLine.append(el('span', '', roleLabelFor(step.assignee, task)));
          if (step.subject_revision != null) metaLine.append(el('span', '', 'v' + fmtNumber(step.subject_revision)));
          if (step.is_current) metaLine.append(el('span', 'tag', t('当前查看')));
          btn.append(head, metaLine);
          const note = step.reason || step.summary;
          if (note) btn.append(el('p', 'task-wf-chain-note', String(note)));
          if (!step.is_current && step.task_id) {
            btn.addEventListener('click', () => selectTask(step.task_id));
          }
          chainList.append(btn);
        }
        wfSection.append(chainList);
      }
      body.append(wfSection);
    }

    const statusSection = detailSection('状态依据');
    const normalizedRaw = typeof normalizedValue === 'string' ? normalizedValue.trim() : '';
    const normalizedLabel = status.code === 'unknown' && normalizedRaw && normalizedRaw !== 'unknown'
      ? status.label + '（' + normalizedRaw + '）'
      : status.label;
    const rawStatus = basis.raw_status ?? task.raw_status;
    const recordState = basis.record_state ?? task.record_state;
    const reasonCode = basis.reason_code ?? task.status_reason_code;
    const reasonParams = basis.reason_params ?? task.status_reason_params;
    if (isContract) {
      const lifecycle = lifecycleInfo(task);
      const rawLifecycle = basis.lifecycle_status_raw ?? task.lifecycle_status_raw;
      statusSection.append(kvList([
        [t('生命周期状态'), lifecycle.label],
        [t('原始生命周期'), rawLifecycle == null || rawLifecycle === '' ? '—' : String(rawLifecycle)],
        [t('归一化状态'), statusInfo(normalizedValue).label],
        [t('记录状态'), recordState == null || recordState === '' ? '—' : String(recordState)],
        [t('原因代码'), reasonCode == null || reasonCode === '' ? '—' : String(reasonCode)],
        [t('原因参数'), reasonParams == null || (typeof reasonParams === 'object' && !Array.isArray(reasonParams) && !Object.keys(reasonParams).length) ? null : formatValue(reasonParams)],
        [t('等待原因'), task.waiting_reason == null || task.waiting_reason === ''
          ? null
          : (typeof task.waiting_reason === 'string' ? task.waiting_reason : formatValue(task.waiting_reason))],
        [t('确认时间'), basis.as_of ? dateText(basis.as_of) : null],
      ]));
    } else {
      statusSection.append(kvList([
        [t('归一化状态'), normalizedLabel],
        [t('原始状态'), rawStatus == null || rawStatus === '' ? '—' : String(rawStatus)],
        [t('记录状态'), recordState == null || recordState === '' ? '—' : String(recordState)],
        [t('原因代码'), reasonCode == null || reasonCode === '' ? '—' : String(reasonCode)],
        [t('原因参数'), reasonParams == null || (typeof reasonParams === 'object' && !Array.isArray(reasonParams) && !Object.keys(reasonParams).length) ? null : formatValue(reasonParams)],
        [t('确认时间'), basis.as_of ? dateText(basis.as_of) : null],
      ]));
    }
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
    if (!isContract) body.append(dispatchSection);

    if (!isContract) {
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
      eligibilitySection.append(eligibilityMatrix(eligibility.candidates, task, dispatch));
      const candidates = el('div', 'task-candidate-list');
      for (const candidate of eligibility.candidates) {
        if (candidate && typeof candidate === 'object') candidates.append(candidateCard(candidate, task));
      }
      if (candidates.childElementCount) eligibilitySection.append(candidates);
    }
    body.append(eligibilitySection);
    }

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

    const occurrences = Array.isArray(task.occurrences) ? task.occurrences : [];
    if (!isContract || occurrences.length) {
      const occurrencesSection = detailSection('任务发生项');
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
    }

    if (isContract) {
      body.append(renderAssignmentSection(task));
    }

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
    const canManualTicket = Boolean(
      task.workflow && typeof task.workflow === 'object'
      && !(typeof localView !== 'undefined' && localView)
    );
    if (!navActions.length && !canManualTicket) {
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
      if (canManualTicket) {
        const item = el('div', 'task-action-item');
        const reopen = makeButton(t('重新送交 / 开工单'), 'secondary', () => {
          openWorkflowTicketModal(task, ui.list.workflow || null);
        });
        item.append(reopen);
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
    const cleared = {};
    for (const key of FILTER_KEYS) cleared[key] = '';
    changeFilters(cleared);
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
      workflowKindWrap: document.getElementById('task-workflow-kind-wrap'),
      workflowKind: document.getElementById('task-workflow-kind'),
      taskTypeWrap: document.getElementById('task-type-wrap'),
      taskType: document.getElementById('task-type'),
      stageWrap: document.getElementById('task-stage-wrap'),
      stage: document.getElementById('task-stage'),
      priorityWrap: document.getElementById('task-priority-wrap'),
      priority: document.getElementById('task-priority'),
      latestOnlyWrap: document.getElementById('task-latest-only-wrap'),
      latestOnly: document.getElementById('task-latest-only'),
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
    if (refs.workflowKind) {
      refs.workflowKind.addEventListener('change', () => changeFilters({workflow_kind: refs.workflowKind.value}));
    }
    if (refs.taskType) {
      refs.taskType.addEventListener('change', () => changeFilters({task_type: refs.taskType.value}));
    }
    if (refs.stage) {
      refs.stage.addEventListener('change', () => changeFilters({stage: refs.stage.value}));
    }
    if (refs.priority) {
      refs.priority.addEventListener('change', () => changeFilters({priority: refs.priority.value}));
    }
    if (refs.latestOnly) {
      refs.latestOnly.addEventListener('change', () => changeFilters({latest_only: refs.latestOnly.checked ? 'true' : ''}));
    }
    refs.role.addEventListener('change', () => changeFilters({role: refs.role.value}));
    refs.dispatch.addEventListener('change', () => changeFilters({dispatch_mode: refs.dispatch.value}));
    refs.eligibility.addEventListener('change', () => changeFilters({eligibility: refs.eligibility.value}));
    refs.more.addEventListener('click', loadMore);
    refs.detailBack.addEventListener('click', backToList);
    return true;
  }

  let wfTicketWired = false;
  let wfTicketMaterial = 'tasks';
  function wireWorkflowTicketDialog() {
    if (wfTicketWired || typeof document === 'undefined') return;
    const dialog = document.getElementById('workflow-ticket-dialog');
    const form = document.getElementById('workflow-ticket-form');
    if (!dialog || !form) return;
    wfTicketWired = true;
    const closeBtn = document.getElementById('wf-ticket-close');
    const cancelBtn = document.getElementById('wf-ticket-cancel');
    if (closeBtn) closeBtn.addEventListener('click', () => dialog.close());
    if (cancelBtn) cancelBtn.addEventListener('click', () => dialog.close());
    dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const kindEl = document.getElementById('wf-ticket-kind');
      const matEl = document.getElementById('wf-ticket-subject-material');
      const idEl = document.getElementById('wf-ticket-subject-id');
      const sumEl = document.getElementById('wf-ticket-summary');
      const fb = document.getElementById('wf-ticket-feedback');
      const submit = document.getElementById('wf-ticket-submit');
      if (!kindEl?.value) return;
      const domain = {kind: kindEl.value};
      const subMat = matEl?.value.trim() || '';
      const subId = idEl?.value.trim() || '';
      if ((subMat && !subId) || (!subMat && subId)) {
        if (fb) { fb.textContent = t('标的物材料和记录编号需同时填写或同时留空。'); fb.classList.add('is-error'); }
        return;
      }
      if (subMat && subId) domain.subject = {material: subMat, id: subId};
      const summary = sumEl?.value.trim() || '';
      if (summary) domain.summary = summary;
      submit.disabled = true;
      if (fb) { fb.textContent = t('正在开立工单…'); fb.classList.remove('is-error'); }
      try {
        const receipt = await stateAPI('append', {
          material: wfTicketMaterial || 'tasks',
          entry: {record_type: 'item', domain},
        });
        if (receipt?.status && receipt.status !== 'committed') {
          throw Error(t('工单开立等待节点确认。'));
        }
        dialog.close();
        if (typeof globalThis.notice === 'function') globalThis.notice(t('已开立新工单。'));
        if (globalThis.taskCenter && typeof currentPage !== 'undefined' && currentPage === 'tasks') {
          void globalThis.taskCenter.refresh();
        }
        if (globalThis.collaborationOverview && typeof currentPage !== 'undefined' && currentPage === 'collaboration') {
          void globalThis.collaborationOverview.refresh();
        }
      } catch (error) {
        if (fb) {
          fb.textContent = error?.message || String(error);
          fb.classList.add('is-error');
        }
      } finally {
        submit.disabled = false;
      }
    });
  }

  function openWorkflowTicketModal(task, workflowSummary) {
    if (typeof document === 'undefined') return;
    wireWorkflowTicketDialog();
    const dialog = document.getElementById('workflow-ticket-dialog');
    const kindEl = document.getElementById('wf-ticket-kind');
    const matEl = document.getElementById('wf-ticket-subject-material');
    const idEl = document.getElementById('wf-ticket-subject-id');
    const sumEl = document.getElementById('wf-ticket-summary');
    const subEl = document.getElementById('wf-ticket-dialog-sub');
    const fb = document.getElementById('wf-ticket-feedback');
    if (!dialog || !kindEl) return;

    const wf = task?.workflow && typeof task.workflow === 'object' ? task.workflow : {};
    wfTicketMaterial = wf.material || workflowSummary?.material || 'tasks';
    const kindOptions = [];
    const seen = new Set();
    for (const item of (workflowSummary?.tasks || [])) {
      if (item?.kind && !seen.has(item.kind)) { seen.add(item.kind); kindOptions.push(item.kind); }
    }
    for (const item of (ui.list.facets?.workflow_kinds || [])) {
      const k = typeof item === 'string' ? item : item?.id;
      if (k && !seen.has(k)) { seen.add(k); kindOptions.push(k); }
    }
    if (wf.ticket_kind && !seen.has(wf.ticket_kind)) {
      seen.add(wf.ticket_kind);
      kindOptions.unshift(wf.ticket_kind);
    }
    kindEl.replaceChildren(...kindOptions.map(k => new Option(k, k)));
    if (wf.ticket_kind && kindOptions.includes(wf.ticket_kind)) kindEl.value = wf.ticket_kind;

    if (matEl) matEl.value = wf.subject?.material || '';
    if (idEl) idEl.value = wf.subject?.record_id || '';
    if (sumEl) sumEl.value = '';
    if (subEl) subEl.textContent = t('向工单材料「{material}」写入一条新工单，框架会自动钉住当前版本。', {material: wfTicketMaterial});
    if (fb) { fb.textContent = ''; fb.classList.remove('is-error'); }
    if (!dialog.open) dialog.showModal();
  }
  globalThis.openWorkflowTicketModal = openWorkflowTicketModal;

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
