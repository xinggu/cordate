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

test('renamed review and paper templates keep their English role and material captions', () => {
  const storage = new Map([['cordate-language', 'en']]);
  const context = vm.createContext({
    URL, Intl, location: new URL('http://127.0.0.1:8765/library/'),
    navigator: {languages: ['en-US']},
    localStorage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value)},
    sessionStorage: {getItem: () => null},
  });
  for (const file of ['i18n.js', 'i18n-templates.js', 'i18n-template-materials.js']) {
    const path = new URL('../src/cordate/web/static/' + file, import.meta.url);
    vm.runInContext(readFileSync(path, 'utf8'), context);
  }
  const {templateRoleName, templateMaterialName} = context.CordateI18n;
  assert.equal(templateRoleName('review-and-finalize', 'editor', '整理员'), 'Editor');
  assert.equal(templateRoleName('review-and-finalize', 'source_reviewer', '资料复核员'), 'Source Reviewer');
  assert.equal(templateRoleName('review-and-finalize', 'presentation_reviewer', '表达复核员'), 'Presentation Reviewer');
  assert.equal(templateMaterialName({template: 'review-and-finalize', material_labels: {final_draft: '定稿'}},
    'final_draft', 'final_draft'), 'Final Drafts');
  assert.equal(templateMaterialName({template: 'paper-simplification', material_labels: {manuscript: '论文稿件'}},
    'manuscript', 'manuscript'), 'Manuscript Drafts');
  assert.equal(templateRoleName('paper-handoffs', 'simplifier', '简化员'), 'Proof Simplifier');
  assert.equal(templateRoleName('paper-handoffs', 'reviewer', '独立审核员'), 'Independent Reviewer');
  assert.equal(templateMaterialName({template: 'paper-handoffs', material_labels: {manuscript: '论文稿件'}},
    'manuscript', 'manuscript'), 'Manuscript Drafts');
});
