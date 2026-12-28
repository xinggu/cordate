import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

test('only matching built-in material labels get localized captions', () => {
  let locale = 'en';
  const i18n = {locale: () => locale, register() {}};
  const file = new URL('../src/cordate/web/static/i18n-template-materials.js', import.meta.url);
  vm.runInNewContext(readFileSync(file, 'utf8'), {CordateI18n: i18n});
  const materialName = i18n.templateMaterialName;
  const profile = {template: 'aletheia', material_labels: {candidates: '待核查的候选证明'}};
  assert.equal(materialName(profile, 'candidates', 'candidates'), 'Candidate Proofs for Review');
  assert.equal(materialName(profile, 'other', 'Display name'), 'Display name');
  assert.equal(materialName({...profile, template: 'user:custom'}, 'candidates', 'Display name'), 'Display name');
  assert.equal(materialName({...profile, material_labels: {candidates: '自定名称'}}, 'candidates', '自定名称'), '自定名称');
  assert.equal(materialName(profile, 'candidates', '自定名称'), '自定名称');
  locale = 'zh-CN';
  assert.equal(materialName(profile, 'candidates', '待核查的候选证明'), '待核查的候选证明');
  assert.equal(materialName(profile, 'candidates', 'candidates'), '待核查的候选证明');
  assert.equal(materialName(profile, 'candidates', '自定名称'), '自定名称');
});
