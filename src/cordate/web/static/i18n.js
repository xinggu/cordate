'use strict';

(() => {
  const preferenceKey = 'cordate-language';
  const messages = new Map();
  let selected;

  function normalize(value) {
    const primary = String(value || '').toLowerCase().split(/[-_]/)[0];
    return primary === 'en' ? 'en' : primary === 'zh' ? 'zh-CN' : undefined;
  }

  function save(value) {
    try { globalThis.localStorage?.setItem(preferenceKey, value); } catch { /* storage is optional */ }
  }

  function locale() {
    if (selected) return selected;
    const address = globalThis.location?.search;
    const linked = address && normalize(new URLSearchParams(address).get('lang'));
    if (linked) {
      save(linked);
      return selected = linked;
    }
    let saved;
    try { saved = normalize(globalThis.localStorage?.getItem(preferenceKey)); } catch { /* storage is optional */ }
    const languages = globalThis.navigator?.languages || [globalThis.navigator?.language];
    return selected = saved || languages.map(normalize).find(Boolean) || 'zh-CN';
  }

  function t(source, values) {
    const text = locale() === 'en' ? messages.get(source) ?? source : source;
    return values ? text.replace(/\{(\w+)\}/g, (token, key) => Object.hasOwn(values, key) ? String(values[key]) : token) : text;
  }

  function withLang(destination) {
    if (!globalThis.location?.href) return destination;
    const current = new URL(location.href);
    const target = new URL(destination, current);
    const local = url => url.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname);
    if (target.origin !== current.origin && local(current) && local(target)) {
      target.searchParams.set('lang', locale());
      return target.href;
    }
    return destination;
  }

  // Capture the server's initial markup before workbench scripts render API data.
  // Keep the source on each record and touch it only while it still owns its value.
  const markup = [];
  let initialBody;

  function translateMarkup() {
    if (locale() !== 'en') return;
    for (const entry of markup) {
      const {read, write, source} = entry;
      if (read() !== source) continue;
      const key = source.trim();
      const text = t(key);
      if (key !== text) write(source.replace(key, () => text));
    }
  }

  function register(dictionary) {
    for (const [source, text] of Object.entries(dictionary)) messages.set(source, text);
    translateMarkup();
  }

  function init() {
    const doc = globalThis.document;
    if (!doc?.body || !doc.createTreeWalker || initialBody === doc.body) return;
    initialBody = doc.body;
    markup.length = 0;
    doc.documentElement.lang = locale();
    const walker = doc.createTreeWalker(doc.documentElement, 4);
    while (walker.nextNode()) {
      const node = walker.currentNode;
      if (/\p{Script=Han}/u.test(node.data) && !node.parentElement?.closest('script,style,code,pre,textarea,[data-keep-language]')) {
        const option = node.parentElement?.closest('option');
        if (option && !option.hasAttribute('value')) option.setAttribute('value', option.value);
        markup.push({source: node.data, read: () => node.data, write: value => { node.data = value; }});
      }
    }
    for (const name of ['aria-label', 'alt', 'title', 'placeholder']) {
      for (const element of doc.querySelectorAll(`[${name}]`)) {
        if (element.closest('[data-keep-language]')) continue;
        const source = element.getAttribute(name);
        if (/\p{Script=Han}/u.test(source)) {
          markup.push({source, read: () => element.getAttribute(name), write: value => element.setAttribute(name, value)});
        }
      }
    }
    translateMarkup();
    const outlet = doc.querySelector('[data-language-menu]') || doc.querySelector('.home-header, .topbar, .top');
    if (!outlet) return;
    const control = doc.createElement('select');
    control.className = 'cordate-language';
    control.setAttribute('aria-label', locale() === 'en' ? 'Interface language' : '界面语言');
    for (const [value, label] of [['zh-CN', '中文'], ['en', 'English']]) {
      const option = doc.createElement('option');
      option.value = value;
      option.lang = value;
      option.textContent = label;
      control.append(option);
    }
    control.value = locale();
    control.addEventListener('change', () => {
      const value = control.value;
      const event = new CustomEvent('cordate:language-change', {cancelable: true, detail: {locale: value}});
      const openForm = doc.querySelector('dialog[open]');
      if (!doc.dispatchEvent(event) || (openForm && !confirm(t('切换语言会重新加载页面。要继续吗？')))) {
        control.value = locale();
        return;
      }
      const target = new URL(location.href);
      target.searchParams.set('lang', value);
      save(value);
      location.replace(target.href);
    });
    outlet.append(control);
  }

  globalThis.CordateI18n = {
    t, locale, register, withLang, init,
    date: (value, options) => new Intl.DateTimeFormat(locale(), options).format(value),
    number: (value, options) => new Intl.NumberFormat(locale(), options).format(value),
  };
  globalThis.cordateText = t;
  register({'切换语言会重新加载页面。要继续吗？': 'Changing the language reloads this page. Continue?'});
  init();
})();
