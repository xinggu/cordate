import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

class FakeNode {
  constructor(id) {
    this.id = id;
    this.tagName = String(id).toUpperCase();
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.textContent = '';
    this.attributes = {};
    this.listeners = {};
    this.focused = false;
    this.selected = false;
    this.children = [];
    this.parentElement = null;
    this.nextElementSibling = null;
  }
  append(...children) {
    for (const child of children) {
      const previous = this.children.at(-1);
      child.parentElement = this;
      if (previous) previous.nextElementSibling = child;
      this.children.push(child);
    }
  }
  after(...children) {
    if (!this.parentElement) return;
    const siblings = this.parentElement.children;
    const index = siblings.indexOf(this);
    siblings.splice(index + 1, 0, ...children);
    for (let i = 0; i < children.length; i++) {
      children[i].parentElement = this.parentElement;
      siblings[index + i].nextElementSibling = siblings[index + i + 1] ?? null;
    }
  }
  replaceChildren(...children) {
    this.children = children;
  }
  addEventListener(type, handler) {
    (this.listeners[type] ??= []).push(handler);
  }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }
  removeAttribute(name) {
    delete this.attributes[name];
  }
  getAttribute(name) {
    return this.attributes[name] ?? null;
  }
  focus() {
    this.focused = true;
  }
  select() {
    this.selected = true;
  }
  querySelector() {
    return null;
  }
  querySelectorAll() {
    return [];
  }
  closest() {
    return null;
  }
  dispatch(type, event) {
    for (const handler of this.listeners[type] ?? []) handler(event);
  }
}

function loadStudio() {
  const nodes = new Map();
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, new FakeNode(id));
    return nodes.get(id);
  };
  const document = {title: '', addEventListener() {}};
  const context = vm.createContext({
    $, document, structuredClone, TextEncoder,
    window: {addEventListener() {}, scrollTo() {}},
    setTimeout() { return 1; }, clearTimeout() {},
    crypto: globalThis.crypto,
    el: (tag, cls, text) => {
      const node = new FakeNode(tag);
      if (cls) node.className = cls;
      if (text !== undefined) node.textContent = text;
      return node;
    },
  });
  const code = readFileSync(new URL('../src/cordate/web/static/agent-studio.js', import.meta.url), 'utf8')
    .replace('return {open};', `
      return {
        open, beginTitleEdit, finishTitleEdit, titleEditable: titleIsEditable, identifierControl,
        objectNameControl, nameOf, authoredDraft, draftNameIssue, parseDailyAt, dailyAtText,
        loadData(values) {
          source = values.source;
          docs = values.docs;
          editedIdentifiers.clear();
        },
        getState: () => ({titleEditing, dirty, editingExisting, base, tab}),
        fixture(values) {
          editingExisting = values.editingExisting;
          base = values.base;
          tab = values.tab;
          source = values.source;
          docs = values.docs;
          dirty = values.dirty;
          catalog.templates = values.templates ?? [];
          catalog.profiles = [];
          $('studio-name').value = values.name ?? '';
          titleEditing = false;
          $('studio-title-input').hidden = true;
          $('studio-page-title').hidden = false;
          paintPageTitle();
        },
      };
    `);
  vm.runInContext(code, context);
  return {studio: vm.runInContext('agentStudio', context), $, document, nodes};
}

test('clicking an untitled configuration title edits and commits its name', () => {
  const {studio, $, document} = loadStudio();
  studio.fixture({tab: 'create', editingExisting: false, base: 'blank', source: {}, docs: null, name: '', dirty: false});
  assert.equal($('studio-title-button').disabled, false);
  assert.equal($('studio-title-edit-icon').hidden, false);
  assert.equal($('studio-title-text').textContent, '未命名配置');

  $('studio-title-button').onclick();
  assert.equal($('studio-title-input').hidden, false);
  assert.equal($('studio-page-title').hidden, true);
  assert.equal($('studio-title-input').focused, true);
  assert.equal($('studio-title-input').selected, true);
  assert.equal($('studio-title-input').value, '');

  $('studio-title-input').value = '实验记录与复核';
  studio.finishTitleEdit(true);
  assert.equal($('studio-title-input').hidden, true);
  assert.equal($('studio-page-title').hidden, false);
  assert.equal($('studio-name').value, '实验记录与复核');
  assert.equal($('studio-title-text').textContent, '实验记录与复核');
  assert.equal(studio.getState().dirty, true);
  assert.equal(document.title, '实验记录与复核 · Cordate 科研工作台');
});

test('personal configurations can be renamed inline while blank names and Escape keep the old title', () => {
  const {studio, $} = loadStudio();
  const fixture = name => studio.fixture({
    tab: 'create', editingExisting: true, base: 'user:profile', source: {}, docs: null, name, dirty: false,
  });

  fixture('旧名称');
  assert.equal($('studio-title-button').disabled, false);
  $('studio-title-button').onclick();
  assert.equal($('studio-title-input').value, '旧名称');
  $('studio-title-input').value = '新名称';
  let prevented = false;
  $('studio-title-input').dispatch('keydown', {key: 'Enter', preventDefault() { prevented = true; }});
  assert.equal(prevented, true);
  assert.equal($('studio-title-input').hidden, true);
  assert.equal($('studio-name').value, '新名称');
  assert.equal($('studio-title-text').textContent, '新名称');
  assert.equal($('studio-title-button').focused, true);
  assert.equal(studio.getState().dirty, true);

  fixture('新名称');
  $('studio-title-button').onclick();
  $('studio-title-input').value = '放弃的名称';
  $('studio-title-input').dispatch('keydown', {key: 'Escape', preventDefault() {}});
  assert.equal($('studio-name').value, '新名称');
  assert.equal($('studio-title-text').textContent, '新名称');
  assert.equal(studio.getState().dirty, false);

  $('studio-title-button').onclick();
  $('studio-title-input').value = '   ';
  studio.finishTitleEdit(true);
  assert.equal($('studio-name').value, '新名称');
  assert.equal($('studio-title-text').textContent, '新名称');
  assert.equal(studio.getState().dirty, false);
});

test('composition input does not commit early, and static template or library titles are not editable', () => {
  const {studio, $} = loadStudio();
  studio.fixture({tab: 'create', editingExisting: false, base: 'blank', source: {}, docs: null, name: '', dirty: false});
  $('studio-title-button').onclick();
  $('studio-title-input').value = '科研记录';
  let prevented = false;
  $('studio-title-input').dispatch('keydown', {key: 'Enter', isComposing: true, preventDefault() { prevented = true; }});
  assert.equal(prevented, false);
  assert.equal(studio.getState().titleEditing, true);
  assert.equal($('studio-name').value, '');
  $('studio-title-input').dispatch('keydown', {key: 'Enter', isComposing: false, preventDefault() {}});
  assert.equal(studio.getState().titleEditing, false);
  assert.equal($('studio-name').value, '科研记录');

  studio.fixture({
    tab: 'create', editingExisting: true, base: 'pharos', source: {}, docs: null, name: '副本',
    templates: [{id: 'pharos', name: 'Pharos 方案'}],
  });
  assert.equal($('studio-title-text').textContent, 'Pharos 方案');
  assert.equal($('studio-title-button').disabled, true);
  assert.equal($('studio-title-edit-icon').hidden, true);
  $('studio-title-button').onclick();
  assert.equal(studio.getState().titleEditing, false);

  studio.fixture({tab: 'library', editingExisting: false, base: 'blank', source: {}, docs: null, name: '草稿', dirty: false});
  assert.equal($('studio-title-text').textContent, '智能体配置库');
  assert.equal($('studio-title-button').disabled, true);
});

test('English labels for the editable title are registered', () => {
  const storage = new Map([['cordate-language', 'en']]);
  const context = vm.createContext({
    URL, URLSearchParams, Intl, location: new URL('http://127.0.0.1:18865/library/'),
    navigator: {languages: ['en-US']},
    localStorage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value)},
    sessionStorage: {getItem: () => null},
  });
  for (const file of ['i18n.js', 'i18n-library.js']) {
    vm.runInContext(readFileSync(new URL('../src/cordate/web/static/' + file, import.meta.url), 'utf8'), context);
  }
  const {t} = context.CordateI18n;
  assert.equal(t('编辑智能体配置名称'), 'Edit agent configuration name');
  assert.equal(t('点击修改名称'), 'Click to rename');
  assert.equal(t('修改名称：{name}', {name: 'Untitled Configuration'}), 'Rename: Untitled Configuration');
});

test('role identifier is rendered inline with its label, feedback, and hint instead of a distant disclosure', () => {
  const {studio} = loadStudio();
  const parent = new FakeNode('parent');
  studio.identifierControl(parent, 'characters', 'researcher');
  assert.equal(parent.children.length, 1);
  const group = parent.children[0];
  assert.equal(group.tagName, 'DIV');
  assert.equal(group.className, 'studio-identifier');
  const label = group.children[0];
  const control = label.children[0];
  assert.equal(control.getAttribute('aria-label'), '角色标识');
  assert.equal(control.value, 'researcher');
  const hint = group.children[1];
  assert.equal(hint.className, 'studio-hint');
  assert.equal(hint.textContent, '供配置和工具引用；只能用英文字母、数字及 _ . -，须以英文字母或数字开头，不能有空格，保存时同步更新已知引用。');
  assert.equal(group.children.some(child => child.tagName === 'DETAILS'), false);
});

test('optional display names default to identifiers and blank names are omitted from saved drafts', () => {
  const {studio} = loadStudio();
  const source = {
    authoredLabels: {
      'characters/researcher.yaml': {name: '研究者', steps: {}},
      'flows/flow.yaml': {name: '旧流程', steps: {step_1: '旧步骤'}},
    },
    documents: {},
  };
  const docs = {
    'agents.yaml': {deployment: {instance_groups: {}}, triggers: {}},
    'characters/researcher.yaml': {name: '', permissions: {}},
    'states/notes.yaml': {kind: 'list', name: ''},
    'flows/flow.yaml': {name: '', steps: [{id: 'step_1', name: ''}]},
  };
  studio.loadData({source, docs});
  assert.equal(studio.nameOf('characters', 'researcher'), 'researcher');
  assert.equal(studio.nameOf('states', 'notes'), 'notes');
  assert.equal(studio.nameOf('flows', 'flow'), 'flow');
  assert.equal(Object.hasOwn(studio.authoredDraft('characters/researcher.yaml'), 'name'), false);
  const flow = studio.authoredDraft('flows/flow.yaml');
  assert.equal(Object.hasOwn(flow, 'name'), false);
  assert.equal(Object.hasOwn(flow.steps[0], 'name'), false);
  assert.equal(studio.draftNameIssue(), undefined);

  const role = {permissions: {}};
  const parent = new FakeNode('role-parent');
  studio.objectNameControl(parent, '角色名称', '研究者', role, 'object', undefined, 'researcher');
  const control = parent.children[0].children[0];
  assert.equal(control.value, '研究者');
  assert.equal(control.placeholder, '不填则使用标识：researcher');
  assert.deepEqual(role.permissions, {});
});

test('daily schedule text preserves one or several comma-separated 24-hour times', () => {
  const {studio} = loadStudio();
  assert.equal(studio.dailyAtText('09:00'), '09:00');
  assert.equal(studio.dailyAtText(['09:00', '18:00']), '09:00, 18:00');
  assert.equal(JSON.stringify(studio.parseDailyAt(' 09:00，18:00 ')), '["09:00","18:00"]');
  assert.equal(studio.parseDailyAt('09:00'), '09:00');
  assert.equal(studio.parseDailyAt(' , '), '');
});
