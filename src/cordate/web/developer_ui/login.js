const {t,init}=globalThis.CordateI18n;
const path = location.pathname;
const pageUrl = path + location.search;
const storageKey = 'cordate-developer-session:' + path;
const form = document.getElementById('login-form');
const file = document.getElementById('credential-file');
const password = document.getElementById('credential');
const status = document.getElementById('login-status');
const button = form.querySelector('button');
const localButton = document.getElementById('local-login');
const manual = document.getElementById('manual-login');
const ticket = new URLSearchParams(location.hash.slice(1)).get('login');
const signedOut = location.hash === '#signed-out';
if (ticket) history.replaceState(null, '', pageUrl);

function remember(session) {
  try {
    if (session) sessionStorage.setItem(storageKey, session);
    else sessionStorage.removeItem(storageKey);
  } catch { /* The open page can also use an in-memory session. */ }
}
async function post(route, data, session) {
  const headers = {'Content-Type':'application/json', 'X-Cordate-Developer':'edit'};
  if (session) headers['X-Cordate-Developer-Session'] = session;
  const response = await fetch(route, {method:'POST', credentials:'same-origin', cache:'no-store', headers, body:JSON.stringify(data)});
  const result = await response.json();
  if (!response.ok) throw Error(result.detail || result.error?.message || t('登录失败，请重试。'));
  return result;
}
async function enter(session) {
  const headers = {'X-Cordate-Developer-Session':session};
  const response = await fetch('./', {headers, credentials:'same-origin', cache:'no-store'});
  if (response.status === 401) {
    remember(null);
    throw Error(t('开发者会话已过期。'));
  }
  if (!response.ok) throw Error(t('暂时无法打开管理页面，请重试。'));
  const page = new DOMParser().parseFromString(await response.text(), 'text/html');
  if (!page.getElementById('source')) throw Error(t('未收到管理页面，请重新登录。'));
  const {startPanel} = await import('./panel.js');
  const style = document.createElement('link');
  style.rel = 'stylesheet'; style.href = 'panel.css';
  document.head.append(style);
  document.body.replaceWith(document.importNode(page.body, true));
  document.title = page.title;
  init();
  remember(session);
  if (signedOut) history.replaceState(null, '', pageUrl);
  startPanel(session, async () => {
    await post('logout', {}, session);
    remember(null);
    history.replaceState(null, '', pageUrl + '#signed-out');
    location.reload();
  });
}
async function login(data) {
  button.disabled = localButton.disabled = true;
  status.textContent = data.local ? t('正在验证本机身份…') : t('正在登录…');
  try {
    await enter((await post('session', data)).session);
    return true;
  } catch (error) {
    status.textContent = t(error.message);
    return false;
  } finally {
    button.disabled = localButton.disabled = false;
  }
}
localButton.onclick = () => login({local:true});
form.addEventListener('submit', async event => {
  event.preventDefault();
  const selected = file.files[0];
  if (selected && selected.size > 256) {status.textContent = t('请选择启动时生成的 developer.token 文件。'); return;}
  try {
    const credential = (selected ? await selected.text() : password.value).trim();
    if (!credential) {status.textContent = t('请选择凭证文件，或粘贴文件中的内容。'); return;}
    password.value = ''; file.value = '';
    await login({credential});
  } catch { status.textContent = t('无法读取文件，请重新选择。'); }
});
file.onchange = () => { if (file.files.length) password.value = ''; };
password.oninput = () => { if (password.value) file.value = ''; };
async function start() {
  if (ticket && await login({ticket})) return;
  if (signedOut) {
    status.textContent = t('已退出开发者会话。');
  } else {
    let saved;
    try { saved = sessionStorage.getItem(storageKey); } catch {}
    if (saved) {
      try { await enter(saved); return; } catch { /* Verify the local account again. */ }
    }
    if (await login({local:true})) return;
  }
  localButton.hidden = manual.hidden = false;
}
await start();
