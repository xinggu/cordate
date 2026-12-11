import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const code = readFileSync(new URL('../src/cordate/web/static/agent-studio.js', import.meta.url), 'utf8');

function openDraft() {
  const documents = {
    'agents.yaml': {deployment: {instance_groups: {lead: {character: 'first', count: 2}}}, triggers: {}},
    'characters/first.yaml': {permissions: {}},
    'characters/second.yaml': {permissions: {}},
    'states/task.yaml': {kind: 'list', status_values: ['pending', 'accepted', 'revise']},
  };
  const access = {};
  const node = {append() {}, addEventListener() {}};
  const context = vm.createContext({documents, access, structuredClone, $: () => node, el: () => ({...node}), window: node});
  vm.runInContext(code.replace('return {open};', `
    docs=documents;rights=access;
    source={documents,authoredLabels:{},preset_limits:{},write_actions:{}};
    return {handoffRolePlan,applyHandoffRole,handoffGrantPlan,handoffResultGrant,allowHandoffResults,
      handoffWriteConflict,handoffUnusedGrants,revokeHandoffWrite,handoffEffectRows};
  `), context);
  return {documents, access, studio: vm.runInContext('agentStudio', context)};
}

const direct = role => ({material: 'task', where: {status: 'pending'}, roles: {[role]: 1}, result: ['accepted']});
const dispatch = role => ({material: 'task', where: {status: 'pending'}, roles: {[role]: 1}});

test('the displayed role plan counts local slots separately and applies the same changes', () => {
  const {documents, access, studio} = openDraft();
  const groups = documents['agents.yaml'].deployment.instance_groups;
  const groupKeys = Object.keys(groups);
  const first = studio.handoffRolePlan('first', 'task', 3, false, true, groupKeys);
  const second = studio.handoffRolePlan('second', 'task', 2, false, true, groupKeys);
  const rows = studio.handoffEffectRows({rule: dispatch('first'), recipients: [first, second], grants: [], waits: [], discuss: []});
  assert.match(rows[0][1], /每项 3 个名额.*常驻 2 → 按需并发 3/);
  assert.match(rows[1][1], /每项 2 个名额.*新增按需并发 2/);
  assert.equal(groups.lead.count, 2);
  assert.equal(access.first, undefined);
  studio.applyHandoffRole(first);
  studio.applyHandoffRole(second);
  assert.deepEqual(groups.lead, {character: 'first', max_concurrent: 3});
  assert.equal(groups[second.added].max_concurrent, 2);
  assert.equal(documents['characters/first.yaml'].permission_limits.read.task.records, 'bound_record');
  assert.equal(access.first.task.read, true);
});

test('multiple independent results consume their seats without warning about a shared source', () => {
  const {documents, studio} = openDraft();
  const triggers = documents['agents.yaml'].triggers;
  triggers.prior = direct('first');
  const rule = direct('second');
  assert.equal(studio.handoffWriteConflict({key: 'new', rule, waits: []}), true);
  rule.where.status = 'revise';
  assert.equal(studio.handoffWriteConflict({key: 'new', rule, waits: []}), false);
  rule.where.status = 'pending';
  assert.equal(studio.handoffWriteConflict({key: 'new', rule, waits: [{wait: {join: ['second']}}]}), false);
  rule.roles = {second: 2};
  assert.equal(studio.handoffWriteConflict({key: 'new', rule, waits: []}), false);
  rule.roles = {second: 1};
  documents['flows/flow.yaml'] = {steps: [{wait_for: {trigger: 'prior', join: 'first'}}]};
  assert.equal(studio.handoffWriteConflict({key: 'new', rule, waits: []}), false);
});

test('a stale conclusion grant stays until explicit withdrawal and a reused grant is protected', () => {
  const {documents, access, studio} = openDraft();
  const previous = direct('first');
  const rule = dispatch('first');
  const plan = {key: 'current', rule, previous, grants: []};
  const role = documents['characters/first.yaml'];
  const triggers = documents['agents.yaml'].triggers;
  triggers.current = previous;
  const grants = studio.handoffGrantPlan(previous, []).map(([id, outcomes])=>studio.handoffResultGrant(id, 'task', outcomes));
  assert.equal(grants[0].action, 'add');
  studio.allowHandoffResults('task', grants);
  let [review] = studio.handoffUnusedGrants(plan);
  assert.equal(review.reason, '');
  assert.equal(access.first.task.write, true);
  triggers.other = direct('first');
  [review] = studio.handoffUnusedGrants(plan);
  assert.match(review.reason, /其他交接/);
  delete triggers.other;
  role.task_completion = {material: 'task', status_in: ['accepted']};
  [review] = studio.handoffUnusedGrants(plan);
  assert.match(review.reason, /结案/);
  delete role.task_completion;
  [review] = studio.handoffUnusedGrants(plan);
  studio.revokeHandoffWrite(review);
  assert.equal(access.first.task.write, false);
  assert.equal(role.permission_limits.write.task, undefined);
});
