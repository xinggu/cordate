'use strict';

(() => {
  const TASK_PAGE_SIZE = 24;
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const EXECUTOR_LABELS = {
    host: '宿主执行',
    codex: 'Codex',
    claude: 'Claude Code',
    pi: 'Pi',
    deepseek_harness: 'DeepSeek Harness',
  };
  const INSTANCE_STATUS_LABELS = {
    running: '运行中',
    starting: '启动中',
    admitting: '等待准入',
    settling: '结算中',
    prepared: '已准备',
    idle: '空闲',
    stopping: '停止中',
    blocked: '启动受阻',
    unknown: '待确认',
    closed: '已结束',
  };
  const TASK_STATUS_META = [
    {key: '', label: '全部', icon: 'layers', tone: 'accent'},
    {key: 'active', label: '进行中', icon: 'activity', tone: 'accent'},
    {key: 'pending', label: '待处理', icon: 'time', tone: 'muted'},
    {key: 'waiting', label: '等待中', icon: 'pause', tone: 'teal'},
    {key: 'needs_attention', label: '需关注', icon: 'task-alert', tone: 'amber'},
    {key: 'completed', label: '已完成', icon: 'check', tone: 'accent'},
    {key: 'cancelled', label: '已取消', icon: 'close', tone: 'muted', optional: true},
    {key: 'unknown', label: '状态待确认', icon: 'task-alert', tone: 'amber', optional: true},
  ];
  const TASK_STATUS_LABELS = Object.fromEntries(
    TASK_STATUS_META.filter(m => m.key).map(m => [m.key, m.label])
  );
  const TASK_STATUS_TONES = Object.fromEntries(
    TASK_STATUS_META.filter(m => m.key).map(m => [m.key, m.tone])
  );
  const KIND_LABELS = {review: '审核任务', task: '研究任务'};
  const DISPATCH_LABELS = {active_trigger: '主动触发', passive_claim: '被动申领'};
  const CLAIM_LABELS = {
    claimable: '可申领',
    claimed: '已申领',
    unavailable: '暂不可申领',
    unknown: '申领状态待确认',
  };
  const ELIGIBILITY_LABELS = {
    available: '当前可承接',
    busy: '合格实例均忙碌或离线',
    none: '当前无人可领',
    unknown: '资格匹配结果由节点确认',
  };

  function t(source, values) {
    if (typeof globalThis.cordateText === 'function') return globalThis.cordateText(source, values);
    if (!values) return source;
    return String(source).replace(/\{(\w+)\}/g, (token, key) => (
      Object.hasOwn(values, key) ? String(values[key]) : token
    ));
  }

  function fmtNumber(value) {
    if (typeof globalThis.number === 'function') return globalThis.number(value);
    return typeof value === 'number' ? String(value) : String(value ?? '—');
  }

  function createSvgIcon(symbolId) {
    const svgEl = document.createElementNS(SVG_NS, 'svg');
    svgEl.setAttribute('class', 'icon');
    svgEl.setAttribute('aria-hidden', 'true');
    const useEl = document.createElementNS(SVG_NS, 'use');
    useEl.setAttribute('href', '#i-' + symbolId);
    svgEl.append(useEl);
    return svgEl;
  }

  function roleVisual(roleId, roleName) {
    const text = (String(roleId || '') + ' ' + String(roleName || '')).toLowerCase();
    if (/coord|plan|req|method|track|sched|orchestr|协调|计划|规划|需求|进度|统筹/.test(text)) {
      return {icon: 'role-plan', tone: 'teal'};
    }
    if (/review|verify|check|audit|critic|counterexample|reproduc|fact|审核|核查|核验|复核|复现|反例|评审/.test(text)) {
      return {icon: 'role-verify', tone: 'amber'};
    }
    if (/search|screen|extract|citat|lit|paper|bib|synth|文献|检索|筛选|摘录|引文|综述|资料/.test(text)) {
      return {icon: 'role-search', tone: 'moss'};
    }
    if (/prov|math|lemma|theorem|formal|proof|证明|数学|定理|引理/.test(text)) {
      return {icon: 'role-math', tone: 'accent'};
    }
    if (/data|stat|analy|experi|visual|metric|sim|数据|统计|分析|实验|可视化/.test(text)) {
      return {icon: 'role-data', tone: 'teal'};
    }
    if (/dev|code|eng|prog|impl|test|debug|script|开发|代码|工程|程序|实现/.test(text)) {
      return {icon: 'role-code', tone: 'sand'};
    }
    if (/writ|edit|draft|report|doc|summar|simplif|撰|写|编辑|报告|文稿|简化/.test(text)) {
      return {icon: 'role-write', tone: 'moss'};
    }
    const tones = ['accent', 'teal', 'moss', 'sand'];
    let hash = 0;
    for (let i = 0; i < text.length; i++) hash = (hash * 31 + text.charCodeAt(i)) >>> 0;
    return {icon: 'role-agent', tone: tones[hash % tones.length]};
  }

  function displayRoleName(roleId, fallbackName) {
    const profile = globalThis.lastStatus?.agent_profile;
    if (typeof globalThis.translatedRoleName === 'function') {
      const translated = globalThis.translatedRoleName(roleId, fallbackName, profile);
      if (translated) return translated;
    }
    return fallbackName || roleId;
  }

  function formatExecutor(cfg) {
    if (!cfg) return t('待配置');
    const kindLabel = EXECUTOR_LABELS[cfg.executor_kind] ? t(EXECUTOR_LABELS[cfg.executor_kind]) : cfg.executor_kind;
    if (kindLabel && cfg.executor && cfg.executor !== cfg.executor_kind && cfg.executor !== 'host') {
      return kindLabel + ' · ' + cfg.executor;
    }
    return kindLabel || cfg.executor || t('待配置');
  }

  function formatModel(cfg) {
    if (!cfg?.model || cfg.model === 'YOUR_MODEL_ID') return t('待选择模型');
    return cfg.model;
  }

  function formatEffort(cfg) {
    return cfg?.reasoning_effort || t('执行端默认');
  }

  function formatMode(cfg) {
    if (!cfg) return t('待配置');
    const mode = cfg.mode === 'goal'
      ? 'Goal'
      : cfg.mode === 'single_round'
        ? (cfg.flow_id ? t('单轮') : t('单轮循环'))
        : (cfg.mode || t('待配置'));
    const flowPart = cfg.flow_id ? 'Flow · ' + cfg.flow_id + ' (' + mode + ')' : mode;
    const capPart = cfg.capacity_mode === 'trigger' ? t('按触发') : t('常驻');
    return flowPart + ' · ' + capPart;
  }

  function roleBadgeTone(role) {
    if ((role.blocked_count || 0) > 0) return 'collab-badge-danger';
    if ((role.running_count || 0) > 0 || (role.active_count || 0) > 0) return 'collab-badge-running';
    if ((role.total || 0) > 0) return 'collab-badge-present';
    return 'collab-badge-zero';
  }

  function roleSubtitle(role) {
    const parts = [];
    if (role.running_count > 0) parts.push(t('运行 {count}', {count: fmtNumber(role.running_count)}));
    if (role.blocked_count > 0) parts.push(t('受阻 {count}', {count: fmtNumber(role.blocked_count)}));
    if (!parts.length && role.total === 0) {
      if (role.configured_trigger_capacity > 0) {
        parts.push(t('并发上限 {count}', {count: fmtNumber(role.configured_trigger_capacity)}));
      } else if (role.configured_standing > 0) {
        parts.push(t('常驻容量 {count}', {count: fmtNumber(role.configured_standing)}));
      }
    }
    if (role.config_count > 0) {
      parts.push(t('{count} 种配置', {count: fmtNumber(role.config_count)}));
    }
    return parts.join(' · ');
  }

  function workflowCardBadgeTone(card) {
    if ((card.needs_attention_count || 0) > 0) return 'collab-badge-attention';
    if ((card.active_count || 0) > 0) return 'collab-badge-running';
    if ((card.open_count || 0) > 0) return 'collab-badge-present';
    return 'collab-badge-zero';
  }

  function workflowRouteTarget(target) {
    if (typeof target === 'string') return target;
    if (target && typeof target === 'object' && typeof target.task === 'string') return target.task;
    return '';
  }

  function workflowRouteEntries(card) {
    if (!card || typeof card !== 'object') return [];
    const entries = [];
    if (Array.isArray(card.routes) && card.routes.length) {
      for (const route of card.routes) {
        if (!route || typeof route !== 'object') continue;
        const outcome = route.outcome != null ? String(route.outcome) : '';
        const target = workflowRouteTarget(route.target);
        if (!outcome || !target) continue;
        const map = route.map && typeof route.map === 'object' && !Array.isArray(route.map)
          ? route.map
          : {};
        entries.push({outcome, target, map});
      }
      if (entries.length) return entries;
    }
    for (const [outcome, target] of Object.entries(card.on_result || {})) {
      const resolved = workflowRouteTarget(target);
      if (!outcome || !resolved) continue;
      const map = target && typeof target === 'object' && target.map
        && typeof target.map === 'object' && !Array.isArray(target.map)
        ? target.map
        : {};
      entries.push({outcome, target: resolved, map});
    }
    return entries;
  }

  function workflowMappingText(map) {
    if (!map || typeof map !== 'object' || Array.isArray(map)) return '';
    return Object.entries(map)
      .filter(([field, source]) => typeof field === 'string' && field && typeof source === 'string' && source)
      .map(([field, source]) => field + ' ← ' + source)
      .join(' · ');
  }

  function workflowTransitionBetween(prevCard, nextCard) {
    const prevToNext = workflowRouteEntries(prevCard)
      .filter(route => route.target === nextCard?.kind)
      .map(route => route.outcome);
    const nextToPrev = workflowRouteEntries(nextCard)
      .filter(route => route.target === prevCard?.kind)
      .map(route => route.outcome);
    if (prevToNext.length && nextToPrev.length) {
      return {symbol: '⇄', forward: prevToNext, backward: nextToPrev};
    }
    if (prevToNext.length) {
      return {symbol: '→', forward: prevToNext, backward: []};
    }
    if (nextToPrev.length) {
      return {symbol: '←', forward: [], backward: nextToPrev};
    }
    return null;
  }

  function partitionWorkflowTasks(workflow) {
    const tasks = Array.isArray(workflow?.tasks) ? workflow.tasks : [];
    const watchers = Array.isArray(workflow?.watchers) ? workflow.watchers : [];
    if (!tasks.length) return {chainCards: [], poolCards: []};
    const taskKinds = new Set(tasks.map(item => item.kind));
    const connected = new Set();
    for (const watcher of watchers) {
      if (watcher?.open && taskKinds.has(watcher.open)) connected.add(watcher.open);
    }
    for (const card of tasks) {
      for (const route of workflowRouteEntries(card)) {
        const target = route.target;
        if (target === 'finish' || taskKinds.has(target)) {
          connected.add(card.kind);
          if (taskKinds.has(target)) connected.add(target);
        }
      }
    }
    const chainCards = [];
    const poolCards = [];
    for (const card of tasks) {
      if (connected.has(card.kind)) chainCards.push(card);
      else poolCards.push(card);
    }
    return {chainCards, poolCards};
  }

  function collectAttentionItems(overview, tasks) {
    const items = [];
    for (const role of (overview?.roles || [])) {
      if ((role.blocked_count || 0) > 0) {
        items.push({
          kind: 'blocked_role',
          severity: 'danger',
          roleId: role.role_id,
          label: displayRoleName(role.role_id, role.name) + ' (' + fmtNumber(role.blocked_count) + ')',
        });
      }
    }
    for (const task of (tasks || [])) {
      if (!task?.task_id) continue;
      const wf = task.workflow;
      const status = task.normalized_status;
      if (wf?.outcome_route === 'wait') {
        items.push({
          kind: 'wait_task',
          severity: status === 'needs_attention' ? 'danger' : 'warning',
          task,
          label: task.title || wf.ticket_kind || task.task_id,
        });
      } else if (wf?.subject?.stale) {
        items.push({
          kind: 'stale_task',
          severity: 'warning',
          task,
          label: task.title || wf.ticket_kind || task.task_id,
        });
      } else if (
        (status === 'pending' || status === 'needs_attention')
        && task.eligibility?.status === 'none'
      ) {
        items.push({
          kind: 'unclaimable_task',
          severity: 'warning',
          task,
          label: task.title || task.task_id,
        });
      }
    }
    return items;
  }

  function workflowRouteTargetLabel(target) {
    const resolved = workflowRouteTarget(target);
    if (resolved === 'finish') return t('结项');
    if (resolved === 'wait') return t('等待人工');
    return String(resolved || '');
  }

  function taskBadgeInfo(task) {
    const status = task.normalized_status || 'unknown';
    const active = Number(task.active_executions || 0);
    const seats = Number(task.assignments_count || 0);
    const wf = task.workflow;

    if (wf && wf.outcome_route === 'wait') {
      return {
        text: status === 'needs_attention' ? '!' : t('等人工'),
        cls: status === 'needs_attention' ? 'collab-badge-attention' : 'collab-badge-present',
      };
    }
    if (wf && wf.outcome_route === 'finish') {
      return {text: '✓', cls: 'collab-badge-running'};
    }
    if (wf && wf.outcome_route === 'handoff') {
      return {text: '→', cls: 'collab-badge-running'};
    }
    if (status === 'needs_attention') {
      return {text: active > 0 ? String(active) : '!', cls: 'collab-badge-attention'};
    }
    if (status === 'completed') {
      return {text: '✓', cls: 'collab-badge-running'};
    }
    if (status === 'cancelled') {
      return {text: '×', cls: 'collab-badge-zero'};
    }
    if (active > 0) {
      return {
        text: seats > 1 ? active + '/' + seats : String(active),
        cls: 'collab-badge-running',
      };
    }
    if (task.dispatch?.mode === 'passive_claim' && task.dispatch?.claim_state === 'claimable') {
      return {text: t('可领'), cls: 'collab-badge-present'};
    }
    if (seats > 0) {
      return {text: String(seats), cls: status === 'waiting' ? 'collab-badge-present' : 'collab-badge-zero'};
    }
    return {text: '0', cls: 'collab-badge-zero'};
  }

  function taskIconSymbol(task) {
    if (task.normalized_status === 'needs_attention') return 'task-alert';
    if (task.workflow?.outcome_route === 'wait') return 'pause';
    if (task.kind === 'review') return 'task-review';
    if (task.workflow?.assignee) {
      return roleVisual(task.workflow.assignee, task.workflow.assignee_label).icon;
    }
    return 'task-work';
  }

  function buildTasksQuery(status, kind, cursor, options = {}) {
    const params = new URLSearchParams();
    if (status) params.set('status', status);
    if (kind) params.set('kind', kind);
    if (options.workflowKind) params.set('workflow_kind', options.workflowKind);
    if (options.latestOnly) params.set('latest_only', 'true');
    if (cursor) params.set('cursor', cursor);
    params.set('limit', String(TASK_PAGE_SIZE));
    return '/api/workbench/tasks?' + params.toString();
  }

  const state = {
    ready: false,
    refs: null,
    overview: null,
    overviewLoading: false,
    overviewError: '',
    overviewSeq: 0,
    openRoleId: '',
    linkedRoleId: '',
    workflow: null,
    workflowInitialized: false,
    taskWorkflowKind: '',
    taskLatestOnly: false,
    taskStatus: '',
    taskKind: '',
    taskSummary: null,
    tasks: [],
    taskNextCursor: null,
    taskLoading: false,
    taskLoadingMore: false,
    taskError: '',
    taskSeq: 0,
    taskDepth: 0,
    openTaskId: '',
    openTaskPreview: null,
    openTaskDetail: null,
    taskDetailLoading: false,
    taskDetailError: '',
    taskDetailSeq: 0,
    backgroundBusy: false,
  };

  function elNode(tag, cls = '', text = '') {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== '' && text != null) node.textContent = String(text);
    return node;
  }

  function effectiveLinkedRole() {
    if (state.linkedRoleId) return state.linkedRoleId;
    if (state.taskWorkflowKind && state.workflow?.tasks) {
      const selected = state.workflow.tasks.find(item => item.kind === state.taskWorkflowKind);
      if (selected?.assignee) return selected.assignee;
    }
    return '';
  }

  function applyRoleLinkHighlight() {
    const {refs} = state;
    if (!refs) return;
    const roleId = effectiveLinkedRole();
    for (const tile of refs.roleGrid.querySelectorAll('.collab-role-tile')) {
      tile.classList.toggle('is-linked', Boolean(roleId) && tile.dataset.roleId === roleId);
    }
    for (const card of refs.workflowStrip.querySelectorAll('.collab-wf-card')) {
      card.classList.toggle('is-linked', Boolean(roleId) && card.dataset.assignee === roleId);
    }
  }

  function renderAttentionBar() {
    const {refs} = state;
    if (!refs?.attentionBar) return;
    const items = collectAttentionItems(state.overview, state.tasks);
    refs.attentionBar.hidden = !items.length;
    if (!items.length) return;
    refs.attentionCount.textContent = fmtNumber(items.length);
    refs.attentionItems.replaceChildren();

    const tagMap = {
      blocked_role: {text: t('受阻实例'), cls: 'danger'},
      wait_task: {text: t('等待人工'), cls: 'amber'},
      stale_task: {text: t('版本过期'), cls: 'amber'},
      unclaimable_task: {text: t('无人可领'), cls: 'amber'},
    };
    for (const item of items.slice(0, 12)) {
      const btn = elNode('button', 'collab-attention-pill' + (item.severity === 'danger' ? ' is-danger' : ''));
      btn.type = 'button';
      const meta = tagMap[item.kind] || {text: t('需关注'), cls: 'amber'};
      btn.append(
        elNode('span', 'tag ' + meta.cls, meta.text),
        elNode('span', 'collab-attention-pill-text', item.label)
      );
      btn.onclick = () => {
        if (item.roleId) openRoleModal(item.roleId);
        else if (item.task) void openTaskModal(item.task);
      };
      refs.attentionItems.append(btn);
    }
  }

  function renderOverview() {
    const {refs} = state;
    if (!refs) return;
    refs.roleKpis.replaceChildren();
    refs.roleNote.textContent = '';
    refs.roleNote.classList.remove('is-error');

    const data = state.overview;
    if (data) {
      const addPill = (label, value, cls = '') => {
        const pill = elNode('span', 'collab-kpi-pill' + (cls ? ' ' + cls : ''));
        pill.append(document.createTextNode(label + ' '), elNode('strong', '', fmtNumber(value)));
        refs.roleKpis.append(pill);
      };
      addPill(t('当前实例'), data.total_instances || 0);
      addPill(t('运行中'), data.running_instances || 0, (data.running_instances || 0) > 0 ? 'is-active' : '');
      if ((data.blocked_instances || 0) > 0) {
        addPill(t('启动受阻'), data.blocked_instances, 'is-danger');
      }
    }

    refs.roleGrid.replaceChildren();
    if (state.overviewLoading && !data) {
      refs.roleGrid.append(elNode('div', 'collab-empty-box', t('正在读取角色实例…')));
      return;
    }
    if (state.overviewError && !data) {
      const box = elNode('div', 'collab-empty-box is-error');
      box.append(elNode('p', '', t('无法读取角色实例分布：{message}', {message: state.overviewError})));
      const retry = elNode('button', 'quiet', t('重试'));
      retry.type = 'button';
      retry.onclick = () => { void fetchOverview(); };
      box.append(retry);
      refs.roleGrid.append(box);
      return;
    }
    if (state.overviewError) {
      refs.roleNote.textContent = t('无法读取角色实例分布：{message}', {message: state.overviewError});
      refs.roleNote.classList.add('is-error');
    }

    const roles = Array.isArray(data?.roles) ? data.roles : [];
    if (!roles.length) {
      refs.roleGrid.append(elNode('div', 'collab-empty-box', t('当前方案尚未定义智能体角色。')));
      return;
    }

    for (const role of roles) {
      const title = displayRoleName(role.role_id, role.name);
      const visual = roleVisual(role.role_id, title);
      const tile = elNode('button', 'collab-role-tile' + (role.total === 0 ? ' is-empty' : ''));
      tile.type = 'button';
      tile.dataset.roleId = role.role_id;
      tile.setAttribute('aria-label', t('点击查看 {role} 的配置分布，当前共 {count} 个实例', {
        role: title,
        count: fmtNumber(role.total || 0),
      }));

      const iconWrap = elNode('span', 'collab-icon-wrap');
      const frame = elNode('span', 'collab-icon-frame collab-tone-' + (role.blocked_count > 0 ? 'danger' : visual.tone));
      frame.append(createSvgIcon(visual.icon));
      const badge = elNode('span', 'collab-badge ' + roleBadgeTone(role), fmtNumber(role.total || 0));
      iconWrap.append(frame, badge);
      if ((role.running_count || 0) > 0) {
        const dot = elNode('span', 'collab-live-dot');
        dot.setAttribute('aria-hidden', 'true');
        iconWrap.append(dot);
      }

      tile.append(iconWrap, elNode('span', 'collab-tile-name', title));
      const sub = roleSubtitle(role);
      if (sub) tile.append(elNode('span', 'collab-tile-sub', sub));
      tile.onclick = () => openRoleModal(role.role_id);
      tile.addEventListener('mouseenter', () => { state.linkedRoleId = role.role_id; applyRoleLinkHighlight(); });
      tile.addEventListener('mouseleave', () => { state.linkedRoleId = ''; applyRoleLinkHighlight(); });
      tile.addEventListener('focus', () => { state.linkedRoleId = role.role_id; applyRoleLinkHighlight(); });
      tile.addEventListener('blur', () => { state.linkedRoleId = ''; applyRoleLinkHighlight(); });
      refs.roleGrid.append(tile);
    }

    applyRoleLinkHighlight();
    renderAttentionBar();
    if (state.openRoleId && refs.roleDialog.open) {
      renderRoleModalContent(state.openRoleId);
    }
  }

  function renderRoleModalContent(roleId) {
    const {refs} = state;
    const role = (state.overview?.roles || []).find(item => item.role_id === roleId);
    if (!role) return;
    const title = displayRoleName(role.role_id, role.name);
    const visual = roleVisual(role.role_id, title);

    refs.roleDialogIcon.className = 'collab-icon-frame collab-tone-' + (role.blocked_count > 0 ? 'danger' : visual.tone);
    refs.roleDialogIcon.replaceChildren(createSvgIcon(visual.icon));
    refs.roleDialogTitle.textContent = title;
    refs.roleDialogSub.replaceChildren(
      elNode('code', '', role.role_id),
      document.createTextNode(' · ' + t('{count} 种配置', {count: fmtNumber(role.config_count || 0)}))
    );

    const body = refs.roleDialogBody;
    body.replaceChildren();

    const stats = elNode('div', 'collab-modal-stats');
    const addStat = (label, value, sub = '') => {
      const box = elNode('div', 'collab-modal-stat');
      box.append(elNode('span', '', label), elNode('strong', '', fmtNumber(value)));
      if (sub) box.append(elNode('small', '', sub));
      stats.append(box);
    };
    addStat(
      t('当前实例'),
      role.total || 0,
      t('常驻 {standing} · 触发 {triggered}', {
        standing: fmtNumber(role.standing_count || 0),
        triggered: fmtNumber(role.triggered_count || 0),
      })
    );
    addStat(t('运行中'), role.running_count || 0);
    addStat(t('空闲'), role.idle_count || 0);
    addStat(
      role.blocked_count > 0 ? t('启动受阻') : t('已配置容量'),
      role.blocked_count > 0
        ? role.blocked_count
        : (role.configured_standing || 0) + (role.configured_trigger_capacity || 0),
      role.blocked_count > 0
        ? ''
        : t('常驻 {standing} / 并发 {trigger}', {
            standing: fmtNumber(role.configured_standing || 0),
            trigger: fmtNumber(role.configured_trigger_capacity || 0),
          })
    );
    body.append(stats);

    const configs = Array.isArray(role.configs) ? role.configs : [];
    if (!configs.length) {
      body.append(elNode('p', 'empty', t('当前角色尚未配置实例组，也没有运行中的实例。')));
      return;
    }

    const list = elNode('div', 'collab-config-list');
    for (const cfg of configs) {
      const card = elNode('article', 'collab-config-card' + (cfg.count === 0 ? ' is-zero' : ''));
      const head = elNode('div', 'collab-config-head');
      const groupInfo = elNode('div', 'collab-config-group');
      groupInfo.append(elNode('strong', '', cfg.group_id || t('未分组实例')));
      groupInfo.append(elNode('span', 'tag ' + (cfg.capacity_mode === 'trigger' ? 'teal' : 'neutral'),
        cfg.capacity_mode === 'trigger' ? t('按触发') : t('常驻')));
      if (typeof cfg.configured_capacity === 'number') {
        const capText = cfg.capacity_mode === 'trigger'
          ? t('容量上限 {count}', {count: fmtNumber(cfg.configured_capacity)})
          : t('常驻目标 {count}', {count: fmtNumber(cfg.configured_capacity)});
        groupInfo.append(elNode('span', 'pill', capText));
      }

      const countPill = elNode('span', 'collab-config-count');
      countPill.append(elNode('strong', '', fmtNumber(cfg.count || 0)), document.createTextNode(' ' + t('{count} 个实例', {count: ''}).trim()));
      head.append(groupInfo, countPill);
      card.append(head);

      const specs = elNode('dl', 'collab-config-specs');
      const addSpec = (label, value, isCode = false) => {
        const wrap = elNode('div');
        const dd = elNode('dd');
        if (isCode) dd.append(elNode('code', '', value));
        else dd.textContent = value;
        wrap.append(elNode('dt', '', label), dd);
        specs.append(wrap);
      };
      addSpec(t('执行端'), formatExecutor(cfg));
      addSpec(t('模型'), formatModel(cfg), Boolean(cfg.model && cfg.model !== 'YOUR_MODEL_ID'));
      addSpec(t('思考程度'), formatEffort(cfg));
      addSpec(t('运行模式'), formatMode(cfg));
      card.append(specs);

      const statuses = elNode('div', 'collab-config-statuses');
      const entries = Object.entries(cfg.by_status || {}).filter(([, n]) => n > 0);
      if (entries.length) {
        for (const [st, count] of entries) {
          const label = t(INSTANCE_STATUS_LABELS[st] || st) + ' ' + fmtNumber(count);
          const color = st === 'running' ? 'green' : st === 'blocked' ? 'danger' : st === 'starting' || st === 'admitting' ? 'amber' : 'neutral';
          statuses.append(elNode('span', 'tag ' + color, label));
        }
      } else {
        statuses.append(elNode('span', 'muted small', t('当前无活跃实例')));
      }
      card.append(statuses);

      const instances = Array.isArray(cfg.instances) ? cfg.instances : [];
      if (instances.length) {
        const fold = elNode('details', 'collab-config-instances');
        fold.append(elNode('summary', '', t('查看此配置下的实例（{count}）', {count: fmtNumber(cfg.count || instances.length)})));
        const rows = elNode('div', 'collab-instance-rows');
        for (const inst of instances) {
          const row = elNode('div', 'collab-instance-row');
          const main = elNode('div', 'collab-instance-row-main');
          const instLabel = inst.instance_number ? title + '-' + inst.instance_number : title;
          const st = inst.display_status || 'unknown';
          const stColor = st === 'running' ? 'green' : st === 'blocked' ? 'danger' : 'neutral';
          main.append(
            elNode('strong', '', instLabel),
            elNode('span', 'tag ' + stColor, t(INSTANCE_STATUS_LABELS[st] || st)),
            elNode('span', 'muted', t('轮次 {count}', {count: fmtNumber(inst.cycles || 0)}))
          );
          if (inst.task_preview?.task_id) {
            const taskBtn = elNode('button', 'collab-instance-task-btn');
            taskBtn.type = 'button';
            taskBtn.append(elNode('span', '', t('正在处理：{title}', {title: inst.task_preview.task_title || inst.task_preview.task_record_id})));
            taskBtn.onclick = () => {
              refs.roleDialog.close();
              void openTaskModal({
                task_id: inst.task_preview.task_id,
                title: inst.task_preview.task_title,
                normalized_status: inst.display_status === 'running' ? 'active' : 'pending',
                source: {material: inst.task_preview.task_material, record_id: inst.task_preview.task_record_id},
              });
            };
            main.append(taskBtn);
          }
          if (inst.blocked_reason) {
            main.append(elNode('span', 'muted', String(inst.blocked_reason)));
          }
          row.append(main);
          if (!globalThis.localView) {
            const chatBtn = elNode('button', 'text-btn', t('查看对话'));
            chatBtn.type = 'button';
            chatBtn.onclick = () => {
              refs.roleDialog.close();
              jumpToInstanceChat(inst.instance_id);
            };
            row.append(chatBtn);
          }
          rows.append(row);
        }
        if (cfg.instances_truncated) {
          rows.append(elNode('p', 'muted small', t('已展示前 {shown} 个，共 {total} 个实例。', {
            shown: fmtNumber(instances.length),
            total: fmtNumber(cfg.count || instances.length),
          })));
        }
        fold.append(rows);
        card.append(fold);
      }
      list.append(card);
    }
    body.append(list);
  }

  function openRoleModal(roleId) {
    const {refs} = state;
    if (!refs?.roleDialog) return;
    state.openRoleId = roleId;
    renderRoleModalContent(roleId);
    if (!refs.roleDialog.open) refs.roleDialog.showModal();
    refs.roleDialogBody.scrollTop = 0;
  }

  function jumpToInstanceChat(instanceId) {
    if (!instanceId) return;
    if (typeof globalThis.requestedInstance !== 'undefined') {
      globalThis.requestedInstance = instanceId;
    }
    const search = document.getElementById('rail-search');
    if (search) search.value = '';
    const scope = document.getElementById('instance-scope');
    if (scope) scope.value = 'current';
    if (typeof globalThis.navigate === 'function') globalThis.navigate('work');
    else location.hash = 'work';
  }

  function renderWorkflowControls() {
    const {refs} = state;
    if (!refs) return;
    const wf = state.workflow;
    const hasWorkflow = Boolean(wf && Array.isArray(wf.tasks) && wf.tasks.length);

    refs.workflowStrip.hidden = !hasWorkflow;
    refs.workflowToolbar.hidden = !hasWorkflow;
    refs.taskStatusStrip.hidden = hasWorkflow;
    refs.taskKindBar.hidden = hasWorkflow;

    if (!hasWorkflow) return;

    // 1. Render Watcher entry badges + Handoff chains (with outcome edge labels) + Open ticket pools.
    refs.workflowStrip.replaceChildren();
    const watchers = Array.isArray(wf.watchers) ? wf.watchers : [];
    const {chainCards, poolCards} = partitionWorkflowTasks(wf);
    const groupsWrap = elNode('div', 'collab-wf-groups');

    const buildWorkflowCardButton = (card, nonAdjacentJumps = []) => {
      const assigneeLabel = displayRoleName(card.assignee, card.assignee_label);
      const visual = roleVisual(card.assignee, assigneeLabel);
      const selected = state.taskWorkflowKind === card.kind;
      const btn = elNode('button', 'collab-wf-card');
      btn.type = 'button';
      btn.dataset.workflowKind = card.kind;
      btn.dataset.assignee = card.assignee;
      btn.setAttribute('aria-pressed', String(selected));
      btn.setAttribute('aria-label', t('筛选工单类型 {kind}，当前待处理与进行中 {count} 项', {
        kind: card.kind,
        count: fmtNumber(card.open_count || 0),
      }));

      const iconWrap = elNode('span', 'collab-icon-wrap');
      const frame = elNode('span', 'collab-icon-frame collab-tone-' + (card.needs_attention_count > 0 ? 'amber' : visual.tone));
      frame.append(createSvgIcon(visual.icon));
      const badge = elNode('span', 'collab-badge ' + workflowCardBadgeTone(card), fmtNumber(card.open_count || 0));
      iconWrap.append(frame, badge);

      const copy = elNode('span', 'collab-wf-card-copy');
      copy.append(elNode('strong', '', card.kind));
      const sub = elNode('small');
      sub.append(document.createTextNode(assigneeLabel));
      if (card.claim === 'passive') {
        const capText = typeof card.max_claims === 'number'
          ? t('被动申领') + ' · ' + t('认领上限 {count}', {count: fmtNumber(card.max_claims)})
          : t('被动申领');
        sub.append(elNode('span', 'pill', capText));
      }
      copy.append(sub);
      if (nonAdjacentJumps.length) {
        copy.append(elNode('span', 'collab-wf-jump-note', '↪ ' + nonAdjacentJumps.join(' · ')));
      }

      btn.append(iconWrap, copy);
      btn.onclick = () => {
        state.taskWorkflowKind = state.taskWorkflowKind === card.kind ? '' : card.kind;
        renderWorkflowControls();
        applyRoleLinkHighlight();
        void fetchTasks({append: false});
      };
      btn.addEventListener('mouseenter', () => { state.linkedRoleId = card.assignee; applyRoleLinkHighlight(); });
      btn.addEventListener('mouseleave', () => { state.linkedRoleId = ''; applyRoleLinkHighlight(); });
      btn.addEventListener('focus', () => { state.linkedRoleId = card.assignee; applyRoleLinkHighlight(); });
      btn.addEventListener('blur', () => { state.linkedRoleId = ''; applyRoleLinkHighlight(); });
      return btn;
    };

    if (chainCards.length) {
      const lane = elNode('div', 'collab-wf-lane');
      if (poolCards.length) lane.append(elNode('span', 'collab-wf-lane-label', t('交接链路')));
      const row = elNode('div', 'collab-wf-lane-row');
      for (const watcher of watchers) {
        const box = elNode('div', 'collab-wf-watcher');
        const iconBox = elNode('span', 'collab-wf-watcher-icon');
        iconBox.append(createSvgIcon('watcher'));
        const copy = elNode('span', 'collab-wf-watcher-copy');
        const whereParts = Object.entries(watcher.where || {}).map(([k, v]) => k + '=' + v);
        const matLabel = typeof globalThis.matName === 'function'
          ? globalThis.matName(watcher.material, watcher.material_label)
          : (watcher.material_label || watcher.material);
        copy.append(
          elNode('strong', '', t('值守') + ' · ' + matLabel),
          elNode('small', '', whereParts.length ? whereParts.join(', ') + ' → ' + watcher.open : t('监听 {material}', {material: matLabel}))
        );
        box.append(iconBox, copy);
        row.append(box);
        const arrow = elNode('span', 'collab-wf-arrow', '→');
        arrow.setAttribute('aria-hidden', 'true');
        row.append(arrow);
      }

      const indexByKind = new Map(chainCards.map((c, idx) => [c.kind, idx]));
      let hasFinishCard = false;
      chainCards.forEach((card, index) => {
        if (index > 0) {
          const trans = workflowTransitionBetween(chainCards[index - 1], card);
          if (trans) {
            const conn = elNode('span', 'collab-wf-connector');
            conn.setAttribute('aria-hidden', 'true');
            if (trans.forward.length) conn.append(elNode('span', 'collab-wf-edge-tag', trans.forward.join('/')));
            const arrow = elNode('span', 'collab-wf-arrow', trans.symbol);
            const tips = [];
            if (trans.forward.length) tips.push(trans.forward.join('/') + ' → ' + card.kind);
            if (trans.backward.length) tips.push(trans.backward.join('/') + ' → ' + chainCards[index - 1].kind);
            arrow.title = tips.join(' · ');
            conn.append(arrow);
            if (trans.backward.length) conn.append(elNode('span', 'collab-wf-edge-tag', trans.backward.join('/')));
            row.append(conn);
          }
        }
        const cardRoutes = workflowRouteEntries(card);
        if (cardRoutes.some(route => route.target === 'finish')) hasFinishCard = true;
        const jumps = cardRoutes
          .filter(route => indexByKind.has(route.target) && Math.abs(indexByKind.get(route.target) - index) > 1)
          .map(route => route.outcome + ' → ' + route.target);
        row.append(buildWorkflowCardButton(card, jumps));
      });

      if (hasFinishCard) {
        const arrow = elNode('span', 'collab-wf-arrow', '→');
        arrow.setAttribute('aria-hidden', 'true');
        const fin = elNode('span', 'collab-wf-finish');
        fin.append(createSvgIcon('check'), document.createTextNode(t('结项')));
        row.append(arrow, fin);
      }
      lane.append(row);
      groupsWrap.append(lane);
    }

    if (poolCards.length) {
      const lane = elNode('div', 'collab-wf-lane');
      lane.append(elNode('span', 'collab-wf-lane-label', t('开放工单池')));
      const row = elNode('div', 'collab-wf-lane-row');
      for (const card of poolCards) row.append(buildWorkflowCardButton(card));
      lane.append(row);
      groupsWrap.append(lane);
    }

    refs.workflowStrip.append(groupsWrap);

    // 2. Render chain view segmented toggle (Latest per chain vs All tickets).
    refs.chainMode.replaceChildren();
    for (const [isLatest, label] of [[true, t('按最新一棒')], [false, t('全部工单')]]) {
      const btn = elNode('button', '', label);
      btn.type = 'button';
      btn.setAttribute('aria-pressed', String(state.taskLatestOnly === isLatest));
      btn.onclick = () => {
        if (state.taskLatestOnly === isLatest) return;
        state.taskLatestOnly = isLatest;
        renderWorkflowControls();
        void fetchTasks({append: false});
      };
      refs.chainMode.append(btn);
    }

    // 3. Render compact status filter chips with counts.
    refs.workflowStatusChips.replaceChildren();
    const byStatus = state.taskSummary?.by_status || {};
    const total = typeof state.taskSummary?.total === 'number' ? state.taskSummary.total : null;
    for (const meta of TASK_STATUS_META) {
      const count = meta.key === '' ? total : (typeof byStatus[meta.key] === 'number' ? byStatus[meta.key] : 0);
      if (meta.optional && (!count || count === 0) && state.taskStatus !== meta.key) continue;
      const chipText = count == null ? t(meta.label) : t(meta.label) + ' · ' + fmtNumber(count);
      const chip = elNode('button', 'chip' + (state.taskStatus === meta.key ? ' selected' : ''), chipText);
      chip.type = 'button';
      chip.setAttribute('aria-pressed', String(state.taskStatus === meta.key));
      chip.onclick = () => {
        if (state.taskStatus === meta.key) return;
        state.taskStatus = meta.key;
        renderWorkflowControls();
        void fetchTasks({append: false});
      };
      refs.workflowStatusChips.append(chip);
    }

    applyRoleLinkHighlight();
  }

  function renderTaskStatusStrip() {
    const {refs} = state;
    if (!refs) return;
    const summary = state.taskSummary;
    const byStatus = summary?.by_status || {};
    const total = typeof summary?.total === 'number' ? summary.total : null;
    refs.taskStatusStrip.replaceChildren();

    for (const meta of TASK_STATUS_META) {
      const count = meta.key === '' ? total : (typeof byStatus[meta.key] === 'number' ? byStatus[meta.key] : 0);
      if (meta.optional && (!count || count === 0) && state.taskStatus !== meta.key) continue;
      const btn = elNode('button', 'collab-status-icon-btn');
      btn.type = 'button';
      btn.dataset.status = meta.key;
      btn.setAttribute('aria-pressed', String(state.taskStatus === meta.key));

      const box = elNode('span', 'collab-status-icon-box collab-tone-' + meta.tone);
      box.append(createSvgIcon(meta.icon));
      const info = elNode('span', 'collab-status-icon-meta');
      info.append(elNode('span', '', t(meta.label)), elNode('strong', '', count == null ? '—' : fmtNumber(count)));
      btn.append(box, info);
      btn.onclick = () => {
        if (state.taskStatus === meta.key) return;
        state.taskStatus = meta.key;
        renderTaskStatusStrip();
        void fetchTasks({append: false});
      };
      refs.taskStatusStrip.append(btn);
    }
  }

  function renderTaskKindChips() {
    const {refs} = state;
    if (!refs) return;
    const choices = [
      ['', t('全部类型')],
      ['review', t('审核任务')],
      ['task', t('研究任务')],
    ];
    refs.taskKindBar.replaceChildren();
    for (const [value, label] of choices) {
      const chip = elNode('button', 'chip' + (state.taskKind === value ? ' selected' : ''), label);
      chip.type = 'button';
      chip.setAttribute('aria-pressed', String(state.taskKind === value));
      chip.onclick = () => {
        if (state.taskKind === value) return;
        state.taskKind = value;
        renderTaskKindChips();
        void fetchTasks({append: false});
      };
      refs.taskKindBar.append(chip);
    }
  }

  function renderTaskGrid() {
    const {refs} = state;
    if (!refs) return;
    refs.taskNote.textContent = '';
    refs.taskNote.classList.remove('is-error');
    refs.taskGrid.replaceChildren();

    if (state.taskLoading && !state.tasks.length) {
      refs.taskGrid.append(elNode('div', 'collab-empty-box', t('正在读取任务…')));
      refs.taskMore.hidden = true;
      return;
    }
    if (state.taskError && !state.tasks.length) {
      const box = elNode('div', 'collab-empty-box is-error');
      box.append(elNode('p', '', t('无法读取任务列表：{message}', {message: state.taskError})));
      const retry = elNode('button', 'quiet', t('重试'));
      retry.type = 'button';
      retry.onclick = () => { void fetchTasks({append: false}); };
      box.append(retry);
      refs.taskGrid.append(box);
      refs.taskMore.hidden = true;
      return;
    }
    if (state.taskError) {
      refs.taskNote.textContent = t('无法读取任务列表：{message}', {message: state.taskError});
      refs.taskNote.classList.add('is-error');
    }

    if (!state.tasks.length) {
      const msg = (state.taskStatus || state.taskKind || state.taskWorkflowKind)
        ? t('没有符合当前筛选条件的任务。')
        : t('尚未发现任务。');
      refs.taskGrid.append(elNode('div', 'collab-empty-box', msg));
      refs.taskMore.hidden = true;
      return;
    }

    for (const task of state.tasks) {
      const status = task.normalized_status || 'unknown';
      const tone = TASK_STATUS_TONES[status] || 'muted';
      const title = task.title || t('无标题');
      const wf = task.workflow;
      const tile = elNode('button', 'collab-task-tile');
      tile.type = 'button';
      tile.dataset.taskId = task.task_id;
      tile.setAttribute('aria-label', t('打开任务 {title} 的详情', {title}));

      const iconWrap = elNode('span', 'collab-icon-wrap');
      const frame = elNode('span', 'collab-icon-frame collab-tone-' + tone);
      frame.append(createSvgIcon(taskIconSymbol(task)));
      const badgeInfo = taskBadgeInfo(task);
      const badge = elNode('span', 'collab-badge ' + badgeInfo.cls, badgeInfo.text);
      iconWrap.append(frame, badge);

      if (status === 'active') {
        const dot = elNode('span', 'collab-live-dot');
        dot.setAttribute('aria-hidden', 'true');
        iconWrap.append(dot);
      }

      if (wf && wf.chain_size > 1) {
        iconWrap.append(elNode('span', 'collab-task-micro-pill', t('第 {step} 棒', {step: fmtNumber(wf.chain_step || 1)})));
      } else if (task.dispatch?.mode === 'passive_claim') {
        iconWrap.append(elNode('span', 'collab-task-micro-pill', t('申领')));
      } else if (wf?.subject?.pinned_revision != null) {
        iconWrap.append(elNode('span', 'collab-task-micro-pill', 'v' + fmtNumber(wf.subject.pinned_revision)));
      }

      const meta = elNode('span', 'collab-task-tile-meta');
      meta.append(elNode('span', 'collab-tile-name', title));

      let statusText = t(TASK_STATUS_LABELS[status] || '状态待确认');
      if (wf?.outcome_route === 'wait') statusText = t('等待人工');
      else if (wf?.outcome_route === 'finish') statusText = t('已结项');
      else if (wf?.outcome_route === 'handoff') statusText = t('已流转');

      const subParts = [];
      if (wf?.ticket_kind) {
        subParts.push(wf.ticket_kind);
        subParts.push(statusText);
      } else {
        subParts.push(statusText);
        const roleNames = (task.roles || []).map(r => displayRoleName(r.id, r.label)).filter(Boolean);
        if (roleNames.length) subParts.push(roleNames.slice(0, 2).join('、'));
      }
      meta.append(elNode('span', 'collab-task-roles', subParts.join(' · ')));

      tile.append(iconWrap, meta);
      tile.onclick = () => openTaskModal(task);
      refs.taskGrid.append(tile);
    }

    refs.taskMore.hidden = !state.taskNextCursor;
    refs.taskMore.disabled = state.taskLoadingMore;
    refs.taskMore.textContent = state.taskLoadingMore ? t('正在加载更多…') : t('加载更多任务');
  }

  function renderTaskModal() {
    const {refs} = state;
    if (!refs?.taskDialog) return;
    const item = state.openTaskDetail || state.openTaskPreview;
    if (!item) return;

    const status = item.normalized_status || 'unknown';
    const tone = TASK_STATUS_TONES[status] || 'muted';
    const title = item.title || t('无标题');
    const wf = item.workflow;

    refs.taskDialogIcon.className = 'collab-icon-frame collab-tone-' + tone;
    refs.taskDialogIcon.replaceChildren(createSvgIcon(taskIconSymbol(item)));
    refs.taskDialogTitle.textContent = title;

    let statusLabel = t(TASK_STATUS_LABELS[status] || '状态待确认');
    if (wf?.outcome_route === 'wait') statusLabel = t('等待人工处理');
    else if (wf?.outcome_route === 'finish') statusLabel = t('已结项');
    else if (wf?.outcome_route === 'handoff') statusLabel = t('已流转');

    const subTags = [
      elNode('span', 'tag ' + (tone === 'amber' ? 'amber' : tone === 'teal' ? 'teal' : tone === 'accent' ? 'green' : 'neutral'), statusLabel),
    ];
    if (wf?.ticket_kind) {
      subTags.push(elNode('code', '', wf.ticket_kind));
      if (wf.chain_size > 1) {
        subTags.push(elNode('span', 'pill', t('第 {step} 棒', {step: fmtNumber(wf.chain_step)}) + ' / ' + t('共 {count} 棒', {count: fmtNumber(wf.chain_size)})));
      }
    } else {
      subTags.push(elNode('span', 'pill', t(KIND_LABELS[item.kind] || item.kind_label || '研究任务')));
    }
    refs.taskDialogSub.replaceChildren(...subTags);

    const body = refs.taskDialogBody;
    body.replaceChildren();

    // Waiting for human intervention banner.
    if (wf?.outcome_route === 'wait') {
      const banner = elNode('div', 'collab-wait-banner');
      banner.append(createSvgIcon('task-alert'));
      const copy = elNode('div');
      copy.append(elNode('strong', '', t('等待人工处理') + (item.outcome ? ' · ' + item.outcome : '')));
      const note = state.openTaskDetail?.workflow_chain?.find(s => s.is_current)?.reason || item.summary;
      if (note) copy.append(elNode('p', '', note));
      banner.append(copy);
      body.append(banner);
    }

    // Subject & version-pin card for workflow tickets.
    if (wf?.subject) {
      const sub = wf.subject;
      const card = elNode('div', 'collab-subject-card' + (sub.stale ? ' is-stale' : ''));
      const info = elNode('div', 'collab-subject-info');
      const matLabel = typeof globalThis.matName === 'function'
        ? globalThis.matName(sub.material, sub.material_label)
        : (sub.material_label || sub.material);
      info.append(elNode('strong', '', sub.readable && sub.title ? sub.title : t('标的记录不可读')));
      const metaLine = elNode('div', 'collab-subject-meta');
      metaLine.append(elNode('span', '', t('针对材料') + ' · ' + matLabel));
      if (sub.pinned_revision != null) {
        metaLine.append(elNode('span', 'pill', t('钉住版本 v{rev}', {rev: fmtNumber(sub.pinned_revision)})));
      }
      if (sub.stale) {
        const staleMsg = sub.record_state !== 'active'
          ? t('材料已作废')
          : t('材料已更新至 v{rev}，需重新送交', {rev: fmtNumber(sub.current_revision)});
        metaLine.append(elNode('span', 'tag amber', staleMsg));
      } else if (sub.readable && sub.current_revision != null && sub.current_revision !== sub.pinned_revision) {
        metaLine.append(elNode('span', 'pill', t('当前 v{rev}', {rev: fmtNumber(sub.current_revision)})));
      }
      info.append(metaLine);
      card.append(info);
      if (sub.readable && sub.show_in_web && typeof globalThis.openRecord === 'function') {
        const openBtn = elNode('button', 'quiet', t('打开标的记录'));
        openBtn.type = 'button';
        openBtn.onclick = () => {
          refs.taskDialog.close();
          if (typeof globalThis.act === 'function') globalThis.act(() => globalThis.openRecord(sub.material, sub.record_id));
          else void globalThis.openRecord(sub.material, sub.record_id);
        };
        card.append(openBtn);
      }
      body.append(card);
    }

    if (item.summary) {
      body.append(elNode('p', 'collab-task-modal-summary', item.summary));
    }

    const kv = elNode('dl', 'collab-task-modal-kv');
    const addKv = (label, valueNode) => {
      kv.append(elNode('dt', '', label));
      const dd = elNode('dd');
      if (typeof valueNode === 'string') dd.textContent = valueNode;
      else dd.append(valueNode);
      kv.append(dd);
    };

    if (wf?.ticket_kind) {
      addKv(t('工单类型'), elNode('code', '', wf.ticket_kind));
      addKv(t('承办角色'), displayRoleName(wf.assignee, wf.assignee_label));
    } else {
      const roleNames = (item.roles || []).map(r => displayRoleName(r.id, r.label)).filter(Boolean);
      if (roleNames.length) addKv(t('参与角色'), roleNames.join('、'));
    }

    addKv(t('席位与执行'), t('{seats} 个席位 · {active} 个进行中', {
      seats: fmtNumber(item.assignments_count || 0),
      active: fmtNumber(item.active_executions || 0),
    }));
    const dispatchMode = item.dispatch?.mode;
    const claimState = item.dispatch?.claim_state;
    const dispatchParts = [];
    if (DISPATCH_LABELS[dispatchMode]) dispatchParts.push(t(DISPATCH_LABELS[dispatchMode]));
    if (dispatchMode === 'passive_claim' && CLAIM_LABELS[claimState]) dispatchParts.push(t(CLAIM_LABELS[claimState]));
    if (dispatchParts.length) addKv(t('派发模式'), dispatchParts.join(' · '));

    const eligState = item.eligibility?.status;
    if (eligState && ELIGIBILITY_LABELS[eligState]) {
      const eligParts = [t(ELIGIBILITY_LABELS[eligState])];
      if (typeof item.eligibility.eligible_count === 'number') {
        eligParts.push(t('合格 {count}', {count: fmtNumber(item.eligibility.eligible_count)}));
      }
      if (typeof item.eligibility.available_count === 'number') {
        eligParts.push(t('可承接 {count}', {count: fmtNumber(item.eligibility.available_count)}));
      }
      addKv(t('承接资格'), eligParts.join(' · '));
    }
    const routeEntries = workflowRouteEntries(wf);
    if (routeEntries.length) {
      const routeRow = elNode('div', 'collab-route-pills');
      for (const route of routeEntries) {
        const cls = route.target === 'finish' ? 'green' : route.target === 'wait' ? 'amber' : 'neutral';
        const mapText = workflowMappingText(route.map);
        const text = route.outcome + ' → ' + workflowRouteTargetLabel(route.target) + (mapText ? ' · ' + mapText : '');
        routeRow.append(elNode('span', 'tag ' + cls, text));
      }
      addKv(t('结论去向'), routeRow);
    }
    if (item.source?.material) {
      const matLabel = typeof globalThis.matName === 'function' ? globalThis.matName(item.source.material) : item.source.material;
      addKv(t('来源材料'), matLabel + ' · ' + (item.source.record_id || ''));
    }
    if (item.updated_at && typeof globalThis.dateText === 'function') {
      addKv(t('更新时间'), globalThis.dateText(item.updated_at, true));
    }
    body.append(kv);

    if (state.taskDetailLoading && !state.openTaskDetail) {
      body.append(elNode('p', 'muted small', t('正在读取任务详情…')));
    } else if (state.taskDetailError && !state.openTaskDetail) {
      body.append(elNode('p', 'collab-status-note is-error', t('无法读取任务详情：{message}', {message: state.taskDetailError})));
    } else if (state.openTaskDetail) {
      const detail = state.openTaskDetail;

      // Handoff Trail timeline when part of a workflow chain.
      const chain = Array.isArray(detail.workflow_chain) ? detail.workflow_chain : [];
      if (chain.length > 1) {
        const sec = elNode('section', 'collab-task-modal-section');
        sec.append(elNode('h3', '', t('交接接力链（{count} 棒）', {count: fmtNumber(chain.length)})));
        const trail = elNode('div', 'collab-trail');
        for (const step of chain) {
          const btn = elNode('button', 'collab-trail-item' + (step.is_current ? ' is-current' : ''));
          btn.type = 'button';
          btn.append(elNode('span', 'collab-trail-step', String(step.chain_step)));
          const tBody = elNode('span', 'collab-trail-body');
          const tHead = elNode('span', 'collab-trail-head');
          tHead.append(elNode('strong', '', step.ticket_kind));
          const stepSt = step.normalized_status || 'unknown';
          const stepTone = TASK_STATUS_TONES[stepSt] || 'muted';
          let stepBadge = step.outcome || t(TASK_STATUS_LABELS[stepSt] || '状态待确认');
          if (step.outcome_route === 'handoff' && step.next_kind) {
            stepBadge += ' → ' + step.next_kind;
          } else if (step.outcome_route === 'finish') {
            stepBadge += ' · ' + t('结项');
          } else if (step.outcome_route === 'wait') {
            stepBadge += ' · ' + t('等待人工');
          }
          tHead.append(elNode('span', 'tag ' + (stepTone === 'amber' ? 'amber' : stepTone === 'teal' ? 'teal' : stepTone === 'accent' ? 'green' : 'neutral'), stepBadge));

          const tMeta = elNode('span', 'collab-trail-meta');
          tMeta.append(elNode('span', '', displayRoleName(step.assignee, step.assignee_label)));
          if (step.subject_revision != null) tMeta.append(elNode('span', '', 'v' + fmtNumber(step.subject_revision)));
          if (step.is_current) tMeta.append(elNode('span', 'pill', t('当前查看')));
          tBody.append(tHead, tMeta);
          const noteText = step.reason || step.summary;
          if (noteText) tBody.append(elNode('p', 'collab-trail-note', noteText));

          btn.append(tBody);
          if (!step.is_current) {
            btn.onclick = () => {
              void openTaskModal({
                task_id: step.task_id,
                title: step.ticket_kind,
                normalized_status: step.normalized_status,
                workflow: {
                  ticket_kind: step.ticket_kind,
                  assignee: step.assignee,
                  assignee_label: step.assignee_label,
                  outcome_route: step.outcome_route,
                  chain_step: step.chain_step,
                  chain_size: chain.length,
                },
              });
            };
          }
          trail.append(btn);
        }
        sec.append(trail);
        body.append(sec);
      }

      const occurrences = Array.isArray(detail.occurrences) ? detail.occurrences : [];
      if (occurrences.length) {
        const sec = elNode('section', 'collab-task-modal-section');
        sec.append(elNode('h3', '', t('任务发生项（{count}）', {count: fmtNumber(occurrences.length)})));
        const seatList = elNode('div', 'collab-task-seat-list');
        let renderedSeats = 0;
        for (const occ of occurrences) {
          for (const seat of (occ.seats || [])) {
            renderedSeats++;
            const row = elNode('div', 'collab-task-seat-row');
            const st = seat.status || 'unknown';
            const stTone = TASK_STATUS_TONES[st] || 'muted';
            const left = elNode('div', 'collab-instance-row-main');
            left.append(
              elNode('strong', '', displayRoleName(seat.role_id, seat.role_label) + (seat.slot_index != null ? ' #' + (seat.slot_index + 1) : '')),
              elNode('span', 'tag ' + (stTone === 'amber' ? 'amber' : stTone === 'teal' ? 'teal' : stTone === 'accent' ? 'green' : 'neutral'),
                t(TASK_STATUS_LABELS[st] || st))
            );
            const right = elNode('span', 'muted', seat.outcome || seat.claimed_by || '');
            row.append(left, right);
            seatList.append(row);
          }
        }
        if (renderedSeats) sec.append(seatList);
        else sec.append(elNode('p', 'muted small', t('暂无具体席位信息。')));
        body.append(sec);
      }
    }

    // Footer actions
    const assigneeRoleId = wf?.assignee || (item.roles?.[0]?.id) || '';
    const hasOverviewRole = Boolean(assigneeRoleId && (state.overview?.roles || []).some(r => r.role_id === assigneeRoleId));
    if (refs.taskDialogOpenRole) {
      refs.taskDialogOpenRole.hidden = !hasOverviewRole;
      if (hasOverviewRole) {
        refs.taskDialogOpenRole.onclick = () => {
          refs.taskDialog.close();
          openRoleModal(assigneeRoleId);
        };
      }
    }
    if (refs.taskDialogReopen) {
      const canReopen = Boolean(wf && !globalThis.localView && typeof globalThis.openWorkflowTicketModal === 'function');
      refs.taskDialogReopen.hidden = !canReopen;
      if (canReopen) {
        refs.taskDialogReopen.onclick = () => {
          refs.taskDialog.close();
          globalThis.openWorkflowTicketModal(item, state.workflow);
        };
      }
    }

    refs.taskDialogOpenCenter.onclick = () => {
      refs.taskDialog.close();
      const target = '#tasks/' + encodeURIComponent(item.task_id);
      if (typeof globalThis.navigate === 'function') globalThis.navigate(target.slice(1));
      else location.hash = target;
    };

    const actions = Array.isArray(state.openTaskDetail?.actions) ? state.openTaskDetail.actions : [];
    const sourceAction = actions.find(a => a && a.action === 'open_source_record' && a.allowed !== false && a.decision !== 'deny' && a.decision !== 'hidden');
    refs.taskDialogOpenSource.hidden = !sourceAction;
    if (sourceAction) {
      refs.taskDialogOpenSource.onclick = () => {
        refs.taskDialog.close();
        const mat = sourceAction.target?.material || item.source?.material;
        const rid = sourceAction.target?.record_id || sourceAction.target?.id || item.source?.record_id;
        if (mat && rid && typeof globalThis.openRecord === 'function' && typeof globalThis.act === 'function') {
          globalThis.act(() => globalThis.openRecord(mat, rid));
        }
      };
    }

    const convAction = actions.find(a => a && a.action === 'open_conversation' && a.allowed !== false && a.decision !== 'deny' && a.decision !== 'hidden');
    const convInstance = convAction?.target?.instance_id;
    refs.taskDialogOpenChat.hidden = !convInstance || Boolean(globalThis.localView);
    if (convInstance) {
      refs.taskDialogOpenChat.onclick = () => {
        refs.taskDialog.close();
        jumpToInstanceChat(convInstance);
      };
    }
  }

  async function openTaskModal(task) {
    const {refs} = state;
    if (!refs?.taskDialog || !task?.task_id) return;
    state.openTaskId = task.task_id;
    state.openTaskPreview = task;
    state.openTaskDetail = null;
    state.taskDetailError = '';
    state.taskDetailLoading = true;
    const seq = ++state.taskDetailSeq;
    renderTaskModal();
    if (!refs.taskDialog.open) refs.taskDialog.showModal();
    refs.taskDialogBody.scrollTop = 0;

    try {
      const detail = await api('/api/workbench/tasks/' + encodeURIComponent(task.task_id));
      if (seq !== state.taskDetailSeq || state.openTaskId !== task.task_id) return;
      state.openTaskDetail = detail;
      state.taskDetailLoading = false;
      renderTaskModal();
    } catch (error) {
      if (seq !== state.taskDetailSeq || state.openTaskId !== task.task_id) return;
      state.taskDetailLoading = false;
      state.taskDetailError = error?.message || String(error);
      renderTaskModal();
    }
  }

  async function fetchOverview({quiet = false} = {}) {
    const seq = ++state.overviewSeq;
    if (!quiet) {
      state.overviewLoading = true;
      state.overviewError = '';
      renderOverview();
    }
    try {
      const data = await api('/api/workbench/instance-overview');
      if (seq !== state.overviewSeq) return;
      state.overview = data;
      state.overviewLoading = false;
      state.overviewError = '';
      renderOverview();
    } catch (error) {
      if (seq !== state.overviewSeq) return;
      state.overviewLoading = false;
      if (!quiet) state.overviewError = error?.message || String(error);
      renderOverview();
    }
  }

  async function fetchTasks({append = false, quiet = false} = {}) {
    const seq = ++state.taskSeq;
    const cursor = append ? state.taskNextCursor : '';
    if (!quiet) {
      if (append) state.taskLoadingMore = true;
      else {
        state.taskLoading = true;
        state.taskError = '';
      }
      renderTaskGrid();
    }
    try {
      const page = await api(buildTasksQuery(state.taskStatus, state.taskKind, cursor, {
        workflowKind: state.taskWorkflowKind,
        latestOnly: state.taskLatestOnly,
      }));
      if (seq !== state.taskSeq) return;

      const incomingWf = page?.workflow && typeof page.workflow === 'object' ? page.workflow : null;
      state.workflow = incomingWf;
      if (incomingWf && !state.workflowInitialized) {
        state.workflowInitialized = true;
        if (!state.taskLatestOnly) {
          // Default workflow projects to "latest per chain" so repeated review cycles stay concise.
          state.taskLatestOnly = true;
          renderWorkflowControls();
          return fetchTasks({append: false, quiet});
        }
      } else if (!incomingWf && state.workflowInitialized) {
        state.workflowInitialized = false;
        state.taskWorkflowKind = '';
        state.taskLatestOnly = false;
      }

      const incoming = Array.isArray(page?.items) ? page.items : [];
      if (append) {
        const seen = new Set(state.tasks.map(i => i.task_id));
        for (const item of incoming) {
          if (item?.task_id && !seen.has(item.task_id)) {
            seen.add(item.task_id);
            state.tasks.push(item);
          }
        }
        state.taskDepth = Math.max(1, state.taskDepth + 1);
      } else {
        state.tasks = incoming;
        state.taskDepth = 1;
      }
      state.taskNextCursor = typeof page?.next_cursor === 'string' && page.next_cursor ? page.next_cursor : null;
      if (page?.summary && typeof page.summary === 'object') state.taskSummary = page.summary;
      state.taskLoading = false;
      state.taskLoadingMore = false;
      state.taskError = '';
      renderWorkflowControls();
      renderTaskStatusStrip();
      renderTaskGrid();
      renderAttentionBar();
    } catch (error) {
      if (seq !== state.taskSeq) return;
      state.taskLoading = false;
      state.taskLoadingMore = false;
      if (!quiet) state.taskError = error?.message || String(error);
      renderTaskGrid();
    }
  }

  function wireDialogBackdropClose(dialog, onClose) {
    if (!dialog) return;
    dialog.addEventListener('click', event => {
      if (event.target === dialog) dialog.close();
    });
    dialog.addEventListener('close', () => {
      if (onClose) onClose();
    });
  }

  function init() {
    if (state.ready) return true;
    if (typeof document === 'undefined') return false;
    const refs = {
      page: document.getElementById('collaboration-page'),
      attentionBar: document.getElementById('collab-attention-bar'),
      attentionCount: document.getElementById('collab-attention-count'),
      attentionItems: document.getElementById('collab-attention-items'),
      roleKpis: document.getElementById('collab-role-kpis'),
      roleNote: document.getElementById('collab-role-note'),
      roleGrid: document.getElementById('collab-role-grid'),
      workflowStrip: document.getElementById('collab-workflow-strip'),
      workflowToolbar: document.getElementById('collab-workflow-toolbar'),
      chainMode: document.getElementById('collab-chain-mode'),
      workflowStatusChips: document.getElementById('collab-workflow-status-chips'),
      taskStatusStrip: document.getElementById('collab-task-status-strip'),
      taskKindBar: document.getElementById('collab-task-kind-bar'),
      taskNote: document.getElementById('collab-task-note'),
      taskGrid: document.getElementById('collab-task-grid'),
      taskMore: document.getElementById('collab-task-more'),
      roleDialog: document.getElementById('collab-role-dialog'),
      roleDialogIcon: document.getElementById('collab-role-dialog-icon'),
      roleDialogTitle: document.getElementById('collab-role-dialog-title'),
      roleDialogSub: document.getElementById('collab-role-dialog-sub'),
      roleDialogBody: document.getElementById('collab-role-dialog-body'),
      roleDialogClose: document.getElementById('collab-role-dialog-close'),
      roleDialogDismiss: document.getElementById('collab-role-dialog-dismiss'),
      roleDialogToConfig: document.getElementById('collab-role-to-config'),
      roleDialogToWork: document.getElementById('collab-role-to-work'),
      taskDialog: document.getElementById('collab-task-dialog'),
      taskDialogIcon: document.getElementById('collab-task-dialog-icon'),
      taskDialogTitle: document.getElementById('collab-task-dialog-title'),
      taskDialogSub: document.getElementById('collab-task-dialog-sub'),
      taskDialogBody: document.getElementById('collab-task-dialog-body'),
      taskDialogClose: document.getElementById('collab-task-dialog-close'),
      taskDialogDismiss: document.getElementById('collab-task-dialog-dismiss'),
      taskDialogOpenCenter: document.getElementById('collab-task-open-center'),
      taskDialogOpenRole: document.getElementById('collab-task-open-role'),
      taskDialogOpenSource: document.getElementById('collab-task-open-source'),
      taskDialogOpenChat: document.getElementById('collab-task-open-chat'),
      taskDialogReopen: document.getElementById('collab-task-reopen'),
    };
    if (!refs.page || !refs.roleGrid || !refs.taskGrid) return false;
    state.refs = refs;
    state.ready = true;

    refs.taskMore.addEventListener('click', () => {
      if (!state.taskLoadingMore && state.taskNextCursor) void fetchTasks({append: true});
    });
    refs.roleDialogClose.addEventListener('click', () => refs.roleDialog.close());
    refs.roleDialogDismiss.addEventListener('click', () => refs.roleDialog.close());
    refs.roleDialogToConfig.addEventListener('click', () => {
      refs.roleDialog.close();
      if (typeof globalThis.navigate === 'function') globalThis.navigate('config/groups');
      else location.hash = 'config/groups';
    });
    refs.roleDialogToWork.addEventListener('click', () => {
      refs.roleDialog.close();
      if (typeof globalThis.navigate === 'function') globalThis.navigate('work/operations');
      else location.hash = 'work/operations';
    });

    refs.taskDialogClose.addEventListener('click', () => refs.taskDialog.close());
    refs.taskDialogDismiss.addEventListener('click', () => refs.taskDialog.close());

    wireDialogBackdropClose(refs.roleDialog, () => { state.openRoleId = ''; });
    wireDialogBackdropClose(refs.taskDialog, () => {
      state.openTaskId = '';
      state.openTaskPreview = null;
      state.openTaskDetail = null;
    });

    renderWorkflowControls();
    renderTaskKindChips();
    renderTaskStatusStrip();
    return true;
  }

  function load() {
    if (!init()) return Promise.resolve();
    renderWorkflowControls();
    renderTaskKindChips();
    renderTaskStatusStrip();
    return Promise.all([
      fetchOverview({quiet: false}),
      fetchTasks({append: false, quiet: false}),
    ]);
  }

  function refresh() {
    if (!init()) return Promise.resolve();
    if (typeof document !== 'undefined' && document.hidden) return Promise.resolve();
    if (state.backgroundBusy) return Promise.resolve();
    state.backgroundBusy = true;
    const jobs = [fetchOverview({quiet: true})];
    if (state.taskDepth <= 1 && !state.taskLoading && !state.taskLoadingMore) {
      jobs.push(fetchTasks({append: false, quiet: true}));
    }
    return Promise.all(jobs).finally(() => { state.backgroundBusy = false; });
  }

  const collaborationOverview = {
    load,
    refresh,
    init,
    roleVisual,
    __test: {
      roleVisual,
      roleBadgeTone,
      roleSubtitle,
      workflowCardBadgeTone,
      workflowTransitionBetween,
      workflowRouteTargetLabel,
      workflowRouteEntries,
      workflowMappingText,
      partitionWorkflowTasks,
      collectAttentionItems,
      formatExecutor,
      formatModel,
      formatEffort,
      formatMode,
      taskBadgeInfo,
      taskIconSymbol,
      buildTasksQuery,
    },
  };
  globalThis.collaborationOverview = collaborationOverview;

  if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, {once: true});
    else init();
  }
})();
