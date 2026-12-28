import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

function workbench(url, {saved, languages = ['en-US'], response} = {}) {
  const storage = new Map([['cordate-language', saved]]);
  const context = vm.createContext({
    URL, URLSearchParams, Intl, location: new URL(url), navigator: {languages},
    localStorage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value)},
    sessionStorage: {getItem: () => null}, fetch: response && (() => Promise.resolve(response)),
  });
  for (const file of ['i18n.js', 'i18n-workbench.js', 'i18n-project.js', 'i18n-errors.js', 'client.js']) {
    const source = new URL('../src/cordate/web/static/' + file, import.meta.url);
    vm.runInContext(readFileSync(source, 'utf8'), context);
  }
  return {i18n: context.CordateI18n, api: context.api, storage};
}

test('links persist the chosen language and preserve a local project deep link', () => {
  const {i18n, storage} = workbench('http://127.0.0.1:8765/?lang=zh-CN#projects', {saved: 'en'});
  assert.equal(i18n.locale(), 'zh-CN');
  assert.equal(storage.get('cordate-language'), 'zh-CN');
  assert.equal(i18n.withLang('http://localhost:8787/open?setup=1#notes'), 'http://localhost:8787/open?setup=1&lang=zh-CN#notes');
  assert.equal(i18n.withLang('/library/#create'), '/library/#create');
  assert.equal(i18n.withLang('https://example.test/#project'), 'https://example.test/#project');
});

test('saved language, browser language and fallback handle existing bookmarks', () => {
  const url = 'http://127.0.0.1:8765/project/#overview';
  assert.equal(workbench(url, {saved: 'zh-CN'}).i18n.t('课题总览'), '课题总览');
  const {i18n} = workbench(url, {languages: ['es-ES', 'en-GB']});
  assert.equal(i18n.t('课题总览'), 'Project overview');
  assert.equal(i18n.t('已创建「{name}」。', {name: '观测记录'}), 'Created “观测记录”.');
  assert.equal(workbench(url, {languages: ['es-ES']}).i18n.locale(), 'zh-CN');
});

test('goal phase labels are localized only for the corresponding built-in scheme', () => {
  const {i18n} = workbench('http://127.0.0.1:8765/project/?lang=en');
  assert.equal(i18n.goalPhaseName('aletheia', '独立验证'), 'Independent verification');
  assert.equal(i18n.goalPhaseName('user:aletheia', '独立验证'), '独立验证');
  assert.equal(i18n.goalPhaseName('aletheia', '课题自定义阶段'), '课题自定义阶段');
});

test('an API error is translated without changing its code or structured details', async () => {
  const url = 'http://127.0.0.1:8765/';
  const body = {error: {code: 'unauthorized', message: '请使用本机工作台凭证连接', details: {credential_path: '/local/token'}}};
  for (const [lang, message] of [['en', 'Connect with your local workbench credential.'], ['zh-CN', body.error.message]]) {
    const response = Response.json(body, {status: 401});
    const {api} = workbench(url + '?lang=' + lang, {response});
    await assert.rejects(api('/api/workbench/settings'), {message, code: 'unauthorized', status: 401, details: body.error.details});
  }
});
