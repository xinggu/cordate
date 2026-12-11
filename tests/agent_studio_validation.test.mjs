import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

function draftValidation() {
  const documents = {
    'agents.yaml': {
      deployment: {instance_groups: {'审校.本机': {character: '角色_1'}}},
      triggers: {'审核': {}, '审核.全文': {}},
    },
    'characters/角色_1.yaml': {},
    'states/稿件_1.yaml': {},
    'flows/流程_1.yaml': {steps: [{id: '提交'}, {id: '步骤_2'}]},
  };
  const renames = {
    characters: {'角色_1': '审校'}, states: {'稿件_1': '完整.稿'},
    flows: {'流程_1': '论文.编排'}, steps: {'流程_1': {'步骤_2': '等待.审核'}},
  };
  const node = {append() {}, addEventListener() {}};
  const context = vm.createContext({
    documents, renames, structuredClone,
    $: () => node, el: () => ({...node}), window: node,
  });
  const code = readFileSync(new URL('../src/cordate/web/static/agent-studio.js', import.meta.url), 'utf8');
  vm.runInContext(code.replace('return {open};', `
    docs=documents;
    return {target:error=>saveIssueTarget(error,renames),message:saveIssueMessage};
  `), context);
  const studio = vm.runInContext('agentStudio', context);
  return {
    target(path, message = '') {
      const target = studio.target({details: {path}, message});
      if (!target) return null;
      const {kind, id, field, step, group} = target;
      return {kind, id, field, ...(step ? {step} : {}), ...(group ? {group} : {})};
    },
    message: studio.message,
  };
}

test('save validation finds the original editor object from its published name', () => {
  const view = draftValidation();
  assert.deepEqual(view.target('characters.审校.prompt'), {kind: 'role', id: '角色_1', field: 'prompt'});
  assert.deepEqual(view.target('states.完整.稿.status_values'), {kind: 'material', id: '稿件_1', field: 'status_values'});
  assert.deepEqual(view.target('论文.编排.等待.审核.wait_for.join'), {
    kind: 'flow', id: '流程_1', step: '步骤_2', field: 'wait_for.join',
  });
});

test('save validation uses the full handoff or group key and leaves unrelated errors in place', () => {
  const view = draftValidation();
  assert.deepEqual(view.target('triggers.审核.全文.roles.审校'), {kind: 'handoff', id: '审核.全文', field: 'roles.审校'});
  assert.deepEqual(view.target('审校.本机', 'Flow mode needs a flow ID'), {
    kind: 'role', id: '角色_1', group: '审校.本机', field: '',
  });
  assert.equal(view.target('deployment.defaults.executor'), null);
  assert.equal(view.message({message: 'Unknown fields: name', details: {path: 'triggers.审核.全文'}}), '未知字段：name');
});
