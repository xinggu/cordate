import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

function draftValidation() {
  const documents = {
    'agents.yaml': {
      deployment: {instance_groups: {'review.local': {character: 'role_1'}}},
      triggers: {'review': {}, 'review.full_text': {}},
    },
    'characters/role_1.yaml': {},
    'states/draft_1.yaml': {},
    'flows/flow_1.yaml': {steps: [{id: 'submit'}, {id: 'step_2'}]},
  };
  const renames = {
    characters: {'role_1': 'reviewer'}, states: {'draft_1': 'full.draft'},
    flows: {'flow_1': 'paper.flow'}, steps: {'flow_1': {'step_2': 'wait.review'}},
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
  assert.deepEqual(view.target('characters.reviewer.prompt'), {kind: 'role', id: 'role_1', field: 'prompt'});
  assert.deepEqual(view.target('states.full.draft.status_values'), {kind: 'material', id: 'draft_1', field: 'status_values'});
  assert.deepEqual(view.target('paper.flow.wait.review.wait_for.join'), {
    kind: 'flow', id: 'flow_1', step: 'step_2', field: 'wait_for.join',
  });
});

test('save validation uses the full handoff or group key and leaves unrelated errors in place', () => {
  const view = draftValidation();
  assert.deepEqual(view.target('triggers.review.full_text.roles.reviewer'), {kind: 'handoff', id: 'review.full_text', field: 'roles.reviewer'});
  assert.deepEqual(view.target('review.local', 'Flow mode needs a flow ID'), {
    kind: 'role', id: 'role_1', group: 'review.local', field: '',
  });
  assert.equal(view.target('deployment.defaults.executor'), null);
  assert.equal(view.message({message: 'Unknown fields: name', details: {path: 'triggers.review.full_text'}}), '未知字段：name');
});
