'use strict';

(() => {
  const apiRoot = '/api/external/v1';
  const t = cordateText;
  const parameters = new URLSearchParams(location.search);
  const participations = new Map();
  const pendingKeys = new Map();
  let selected = parameters.get('task');
  let nextCursor = null;
  let externalToken = '';
  let identity = null;
  let detailEpoch = 0;

  const statusLabels = {
    in_review: '待审', changes_requested: '待修', accepted: '已验收',
    rejected: '已拒绝', revision_expired: '修订已逾期',
  };
  const chineseErrors = {
    unauthorized: '请使用有效的访问令牌连接。', forbidden: '当前身份无权执行此操作。',
    not_found: '此资源不存在或不可访问。', not_found_or_not_visible: '此资源不存在或不可访问。',
    claim_taken: '该任务已有领取者。', task_closed: '该任务已关闭。',
    lease_expired: '领取或报备已过期。', revision_expired: '修订期限已过。',
    stale_version: '任务或稿件版本已更新，请刷新后重试。',
    idempotency_conflict: '此次操作的重试键已用于不同请求。', too_large: '上传文件超过 32 MiB。',
  };

  function url(path) {
    return (location.pathname.match(/^\/s\/[^/]+/)?.[0] || '') + apiRoot + path;
  }

  function headers() {
    return externalToken ? {Authorization: 'Bearer ' + externalToken} : operatorHeaders();
  }

  async function request(path, {method = 'GET', data, file, mediaType, write = false, binary = false} = {}) {
    const body = file || (data === undefined ? undefined : JSON.stringify(data));
    const fileDigest = file && write
      ? [...new Uint8Array(await crypto.subtle.digest('SHA-256', await file.arrayBuffer()))] : null;
    const fingerprint = write ? JSON.stringify([identity?.actor_id, path, fileDigest, mediaType, file ? null : body]) : null;
    if (fingerprint && !pendingKeys.has(fingerprint)) pendingKeys.set(fingerprint, crypto.randomUUID());
    const requestHeaders = headers();
    if (fingerprint) requestHeaders['Idempotency-Key'] = pendingKeys.get(fingerprint);
    if (file || data !== undefined) requestHeaders['Content-Type'] = file ? mediaType : 'application/json';
    const send = async () => {
      const response = await scopedFetch(apiRoot + path, {method, headers: requestHeaders, body, cache: 'no-store'});
      if (response.status === 204) return null;
      if (response.ok && binary) return response.blob();
      const result = await response.json();
      if (fingerprint && response.status < 500) pendingKeys.delete(fingerprint);
      if (!response.ok) {
        const translated = CordateI18n.locale() === 'zh-CN' && chineseErrors[result.error?.code];
        const error = Error(translated || cordateErrorText(result.error, response.statusText));
        error.status = response.status;
        throw error;
      }
      return result;
    };
    try {
      return await send();
    } catch (error) {
      if (!fingerprint || ![TypeError, SyntaxError].some(type => error instanceof type)) throw error;
      try {
        return await send();
      } catch (retry) {
        if (retry.status) throw retry;
        throw Error(t('未收到完整响应，请重试原操作。'));
      }
    }
  }

  function button(label, action, kind = 'quiet') {
    const control = el('button', kind, t(label));
    control.type = 'button';
    control.addEventListener('click', () => run(control, action));
    return control;
  }

  async function run(control, action) {
    if (control.disabled) return;
    control.disabled = true;
    try {
      hideNotice();
      await action();
    } catch (error) {
      notice(error.message, true);
    } finally {
      control.disabled = false;
    }
  }

  function binding(form, action) {
    form.addEventListener('submit', event => {
      event.preventDefault();
      run(form.querySelector('button[type=submit]'), () => action(form));
    });
  }

  function heading(container, label, value) {
    container.append(el('h3', '', t(label)), el('pre', '', value));
  }

  function fileButton(path, artifact) {
    return button(path, async () => {
      const blob = await request('/artifacts/' + encodeURIComponent(artifact), {binary: true});
      saveBlob(blob, path.split('/').pop());
    });
  }

  function taskPath(task) {
    return '/tasks/' + encodeURIComponent(task.meta.id);
  }

  async function upload(path, file, mediaType) {
    return request(path + '?filename=' + encodeURIComponent(file.name), {
      method: 'POST', file, mediaType, write: true,
    });
  }

  async function listTasks(append = false) {
    const list = $('external-list');
    const data = await request('/tasks' + (append ? '?cursor=' + encodeURIComponent(nextCursor) : ''));
    if (!append) list.replaceChildren();
    if (!append && !data.items.length) list.append(el('p', 'muted', t('暂无可见任务。')));
    for (const task of data.items) {
      const link = button(task.content.description, async () => {
        selected = task.meta.id;
        const address = new URL(location.href);
        address.searchParams.set('task', selected);
        history.replaceState(null, '', address);
        await showTask();
      }, 'external-task-link');
      link.dataset.task = task.meta.id;
      list.append(link);
    }
    nextCursor = data.next_cursor;
    $('external-more').hidden = !nextCursor;
    await showTask();
  }

  function choiceStatus(meta) {
    return t(meta.status === 'closed' ? '已关闭' : (meta.available ? '开放' : '已占用'));
  }

  function participationControls(task) {
    const meta = task.meta;
    const row = el('div', 'external-row');
    let record = participations.get(meta.id);
    if (record && Date.parse(record.expires_at) <= Date.now()) {
      participations.delete(meta.id);
      record = null;
    }
    if (meta.status !== 'open') return row;
    const path = taskPath(task);
    if (!record) {
      const start = button(meta.participation_mode === 'exclusive' ? '领取任务' : '开始报备', async () => {
        const saved = await request(path + '/participations', {
          method: 'POST', write: true, data: {task_revision: meta.task_revision},
        });
        participations.set(meta.id, saved);
        await showTask();
      }, 'primary');
      row.append(start);
      return row;
    }
    const mutate = async action => {
      const saved = await request('/participations/' + encodeURIComponent(record.participation_id) + '/' + action,
        {method: 'POST', write: true});
      if (action === 'renew') participations.set(meta.id, saved);
      else participations.delete(meta.id);
      await showTask();
    };
    row.append(el('span', 'muted', t('到期时间 {time}', {time: new Date(record.expires_at).toLocaleString(CordateI18n.locale())})),
      button('续期', () => mutate('renew')), button('释放', () => mutate('release')));
    return row;
  }

  function deliveryForm(task, submission) {
    const form = el('form', 'external-stack');
    const files = [];
    const existing = new Map((submission?.artifacts || []).map(item => [item.path, item.artifact_id]));
    for (const specification of task.output_format.files) {
      const label = el('label', '', specification.path + (existing.has(specification.path) ? ' ✓' : ''));
      const input = el('input');
      input.type = 'file';
      input.required = specification.required && !existing.has(specification.path);
      label.append(input);
      form.append(label);
      files.push([specification, input]);
    }
    let summary;
    if (submission) {
      const label = el('label', '', t('修订说明'));
      summary = el('textarea');
      summary.required = true;
      label.append(summary);
      form.append(label);
    }
    const submit = el('button', 'primary', t(submission ? '提交修订稿' : '提交成果'));
    submit.type = 'submit';
    form.append(submit);
    const staged = new WeakMap();
    binding(form, async () => {
      const path = taskPath(task);
      const claim = participations.get(task.meta.id);
      if (!submission && task.meta.participation_mode === 'exclusive' && !claim) {
        throw Error(t('独占任务需要先领取。'));
      }
      const artifacts = [];
      for (const [specification, input] of files) {
        const file = input.files[0];
        let artifactId = existing.get(specification.path);
        if (file) {
          if (!staged.has(file)) staged.set(file, await upload(path + '/artifacts', file, specification.media_type));
          artifactId = staged.get(file).artifact_id;
        }
        if (artifactId) artifacts.push({path: specification.path, artifact_id: artifactId});
      }
      if (submission) {
        await request('/submissions/' + encodeURIComponent(submission.submission_id) + '/versions', {
          method: 'POST', write: true, data: {base_version: submission.version,
            review_id: submission.latest_review_id, change_summary: summary.value, artifacts},
        });
      } else {
        const data = {task_revision: task.meta.task_revision, artifacts};
        if (claim) data.participation_id = claim.participation_id;
        await request(path + '/submissions', {method: 'POST', write: true, data});
        participations.delete(task.meta.id);
      }
      await listTasks();
      notice(t('文件已上传，成果等待审核。'));
    });
    return form;
  }

  function reviewControls(submission) {
    const section = el('section', 'external-stack');
    const label = el('label', '', t('审核意见'));
    const comment = el('textarea');
    label.append(comment);
    const buttons = el('div', 'external-row');
    for (const [decision, title] of [['accept', '通过验收'], ['request_changes', '要求修订'], ['reject', '拒绝交付']]) {
      buttons.append(button(title, async () => {
        if (decision !== 'accept' && !comment.value.trim()) throw Error(t('至少提供一条审核意见。'));
        const comments = comment.value.trim() ? [{message: comment.value.trim()}] : [];
        await request('/submissions/' + encodeURIComponent(submission.submission_id) + '/reviews', {
          method: 'POST', write: true, data: {version: submission.version, decision, comments},
        });
        await listTasks();
      }, decision === 'accept' ? 'primary' : 'quiet'));
    }
    section.append(label, buttons);
    return section;
  }

  function submissionCard(task, submission) {
    const article = el('article', 'external-stack external-submission');
    const header = el('h3', '', t('第 {version} 版', {version: submission.version}) + ' · ' +
      t(statusLabels[submission.status] || submission.status));
    const current = el('div', 'external-row');
    for (const artifact of submission.artifacts) current.append(fileButton(artifact.path, artifact.artifact_id));
    article.append(header, el('small', '', submission.submission_id), current);
    const needsRevision = identity.role === 'contributor' && submission.status === 'changes_requested';
    const details = async () => {
      const full = await request('/submissions/' + encodeURIComponent(submission.submission_id));
      const history = el('div', 'external-stack');
      for (const item of full.versions || []) {
        const row = el('div', 'external-row');
        row.append(el('span', '', t('第 {version} 版', {version: item.version})));
        for (const artifact of item.artifacts) row.append(fileButton(artifact.path, artifact.artifact_id));
        history.append(row);
        if (item.change_summary) history.append(el('p', 'muted', item.change_summary));
      }
      for (const review of full.reviews || []) {
        for (const note of review.comments || []) {
          history.append(el('p', '', t('第 {version} 版', {version: review.version}) + ' · ' +
            [note.path, note.location, note.message].filter(Boolean).join(' · ')));
        }
      }
      if (needsRevision) {
        if (full.revision_due_at) {
          const time = new Date(full.revision_due_at).toLocaleString(CordateI18n.locale());
          history.append(el('p', 'muted', t('到期时间 {time}', {time})));
        }
        history.append(deliveryForm(task, full));
      }
      article.append(history);
    };
    const feedback = button('审核意见', async () => {
      await details();
      feedback.remove();
    }, needsRevision ? 'primary' : 'quiet');
    article.append(feedback);
    if (identity.role !== 'contributor' && submission.status === 'in_review') article.append(reviewControls(submission));
    return article;
  }

  async function showTask() {
    const epoch = ++detailEpoch;
    const panel = $('external-detail');
    const submitted = $('external-submissions');
    submitted.hidden = true;
    for (const link of $('external-list').querySelectorAll('button')) {
      link.setAttribute('aria-current', String(link.dataset.task === selected));
    }
    if (!selected) {
      panel.replaceChildren(el('p', 'muted', t('请选择任务。')));
      return;
    }
    const task = await request('/tasks/' + encodeURIComponent(selected));
    if (epoch !== detailEpoch) return;
    const meta = task.meta;
    panel.replaceChildren(el('h2', '', task.content.description), el('p', 'muted',
      [t(meta.participation_mode === 'exclusive' ? '独占领取' : '并行报备'), choiceStatus(meta),
        t('报备中 {count}', {count: meta.active_reports ?? 0}),
        t('待审 {count}', {count: meta.pending_reviews ?? 0})].join(' · ')));
    const row = el('div', 'external-row');
    row.append(button('复制给智能体', async () => {
      const packet = new URL(url(taskPath(task)), location.origin);
      const openapi = new URL(url('/openapi.json'), location.origin);
      await navigator.clipboard.writeText([t('根据 Cordate API 查看任务、取得输入及交付规则，完成后通过该接口提交成果并查询审核意见。'),
        packet.href, openapi.href].join('\n'));
      notice(t('已复制。'));
    }), button('导出任务包', () => saveBlob(new Blob([JSON.stringify(task, null, 2)], {type: 'application/json'}), meta.id + '.json')));
    panel.append(row);
    heading(panel, '执行说明', task.instructions);
    heading(panel, '产出格式', JSON.stringify(task.output_format, null, 2));
    if (task.content.inputs?.length) {
      panel.append(el('h3', '', t('输入文件')));
      const input = el('div', 'external-row');
      for (const artifact of task.content.inputs) input.append(fileButton(artifact.name, artifact.artifact_id));
      panel.append(input);
    }
    if (identity?.role === 'contributor') {
      panel.append(participationControls(task));
      if (meta.status === 'open') panel.append(deliveryForm(task));
    }
    if (identity?.role === 'operator' && meta.status === 'open') {
      const close = el('form', 'external-stack');
      const field = el('label', '', t('关闭原因'));
      const reason = el('input');
      reason.required = true;
      field.append(reason);
      const send = el('button', 'quiet', t('关闭任务'));
      send.type = 'submit';
      close.append(field, send);
      binding(close, async () => {
        await request(taskPath(task) + '/close', {method: 'POST', write: true, data: {reason: reason.value}});
        await listTasks();
      });
      panel.append(close);
    }
    if (!identity) return;
    const path = identity.role === 'contributor' ? '/me/submissions?task_id=' + encodeURIComponent(meta.id)
      : taskPath(task) + '/submissions';
    const data = await request(path);
    if (epoch !== detailEpoch) return;
    submitted.replaceChildren(el('h2', '', t('成果交付')));
    if (!data.items.length) submitted.append(el('p', 'muted', t('暂无交付。')));
    for (const item of data.items) submitted.append(submissionCard(task, item));
    submitted.hidden = false;
  }

  async function listCredentials() {
    const list = $('external-credentials');
    const data = await request('/credentials');
    list.replaceChildren();
    for (const credential of data.items) {
      const row = el('div', 'external-row');
      row.append(el('span', '', credential.name + ' · ' + credential.credential_id),
        button('撤销', async () => {
          await request('/credentials/' + encodeURIComponent(credential.credential_id), {method: 'DELETE'});
          $('external-issued').hidden = true;
          $('external-issued').querySelector('input').value = '';
          await listCredentials();
        }));
      list.append(row);
    }
  }

  async function showIdentity() {
    $('external-management').hidden = identity?.role !== 'operator';
    if (identity?.role !== 'operator') {
      $('external-issued').hidden = true;
      $('external-issued').querySelector('input').value = '';
    }
    $('external-disconnect').hidden = !externalToken;
    const roles = {operator: '管理者', contributor: '贡献者', reviewer: '审核者'};
    $('external-identity').textContent = identity
      ? [t(roles[identity.role]), identity.name].filter(Boolean).join(' · ') : t('公开浏览');
    if (identity?.role === 'operator') await listCredentials();
    await listTasks();
  }

  binding($('external-auth'), async () => {
    const previousToken = externalToken;
    externalToken = $('external-token').value.trim();
    try {
      identity = await request('/identity');
    } catch (error) {
      externalToken = previousToken;
      throw error;
    }
    $('external-token').value = '';
    participations.clear();
    pendingKeys.clear();
    await showIdentity();
  });
  $('external-disconnect').addEventListener('click', () => run($('external-disconnect'), async () => {
    externalToken = '';
    identity = null;
    participations.clear();
    pendingKeys.clear();
    if (Object.keys(operatorHeaders()).length) identity = await request('/identity');
    await showIdentity();
  }));
  binding($('external-publish'), async form => {
    const fields = form.elements;
    const output = JSON.parse(fields.output.value);
    const inputs = [];
    for (const file of fields.inputs.files) {
      const artifact = await upload('/artifacts', file, file.type || 'application/octet-stream');
      inputs.push({name: file.name, artifact_id: artifact.artifact_id});
    }
    const data = {content: {description: fields.description.value, inputs}, instructions: fields.instructions.value,
      output_format: output, meta: {visibility: fields.visibility.value, participation_mode: fields.mode.value}};
    const task = await request('/tasks', {method: 'POST', write: true, data});
    selected = task.meta.id;
    form.reset();
    await listTasks();
  });
  binding($('external-issue'), async form => {
    const credential = await request('/credentials', {method: 'POST',
      data: {name: form.elements.name.value, role: form.elements.role.value}});
    const output = $('external-issued');
    output.hidden = false;
    output.querySelector('input').value = credential.token;
    output.querySelector('input').select();
    form.reset();
    await listCredentials();
  });
  $('external-refresh').addEventListener('click', () => run($('external-refresh'), () => listTasks()));
  $('external-more').addEventListener('click', () => run($('external-more'), () => listTasks(true)));

  run($('external-refresh'), async () => {
    if (Object.keys(operatorHeaders()).length || await connectLocalBrowser()) {
      try {
        identity = await request('/identity');
      } catch (error) {
        if (error.status !== 401) throw error;
        token = '';
        browserSession = '';
      }
    }
    await showIdentity();
  });
})();
