'use strict';
const loopbackHosts=['127.0.0.1','localhost','[::1]'];
let libraryReconnect;
async function scopedFetch(path, options){
  const prefix=location.pathname.match(/^\/s\/[^/]+/);
  const url=prefix && path.startsWith('/api/') ? prefix[0]+path : path;
  const response=await fetch(url,options);
  if(response.status!==401 || !location.pathname.endsWith('/library/') || !loopbackHosts.includes(location.hostname) ||
     !(path.startsWith('/api/agent-profiles') || path==='/api/workbench/folders/open'))return response;
  const headers={...options?.headers};
  if(!headers.Authorization&&!headers['X-Workbench-Session'])return response;
  // These routes authenticate before doing any work. Renew once only on an
  // explicit authentication rejection; a network failure has an unknown outcome.
  if(!browserSession||headers['X-Workbench-Session']===browserSession||headers.Authorization){
    libraryReconnect??=connectLocalBrowser().finally(()=>{libraryReconnect=null;});
    if(!await libraryReconnect)return response;
  }
  if(token&&headers.Authorization==='Bearer '+token){
    token='';sessionStorage.removeItem('cordate-token');
  }
  delete headers.Authorization;
  headers['X-Workbench-Session']=browserSession;
  return fetch(url,{...options,headers});
}
const $ = (id) => document.getElementById(id);
let token = sessionStorage.getItem('cordate-token') || '';
let browserSession='';
let triedLocalSession=false;
function operatorHeaders(){
  if(token)return {Authorization:'Bearer '+token};
  return browserSession?{'X-Workbench-Session':browserSession}:{};
}
async function connectLocalBrowser(){
  triedLocalSession=true;
  if(!loopbackHosts.includes(location.hostname))return false;
  const response=await scopedFetch('/api/workbench/session',{method:'POST',headers:{'X-Workbench-Client':'browser'}});
  if(!response.ok)return false;
  const result=await response.json();
  browserSession=result.session||'';
  return Boolean(browserSession);
}
function notice(text, error=false){const e=$('notice');e.textContent=text;e.className='notice'+(error?' error':'');}
function hideNotice(){$('notice').classList.add('hidden');}
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e;}
const libraries=new Map();
function loadLibrary(name){
  if(!libraries.has(name)){
    const result=new Promise((resolve,reject)=>{
      const script=document.createElement('script');script.src='/static/'+name+'.min.js';
      script.onload=resolve;script.onerror=()=>{libraries.delete(name);script.remove();reject(Error(cordateText("组件未能加载，请重试。")));};
      document.head.append(script);
    });
    libraries.set(name,result);
  }
  return libraries.get(name);
}
// Keep integer tokens exact in scientific records. Prefix all string values
// during the conversion so arbitrary user strings cannot be mistaken for counts.
const materialJSON={
  parse(source){
    const value=JSON.parse(source);
    if(!/\d{16}/.test(source))return value;
    const tokens=/("(?:\\[\s\S]|[^"\\])*")(\s*:)?|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g;
    const marked=source.replace(tokens,(token,quoted,key)=>{
      if(quoted)return key?token:'"s'+quoted.slice(1);
      return /^-?\d+$/.test(token)&&!Number.isSafeInteger(Number(token))?'"i'+token+'"':token;
    });
    return JSON.parse(marked,(_,v)=>typeof v!=='string'?v:v.startsWith('i')?BigInt(v.slice(1)):v.slice(1));
  },
  stringify(value,space){
    const marked=JSON.stringify(value,(_,v)=>{
      if(typeof v==='number'&&!Number.isFinite(v))throw Error(cordateText("材料中的数值必须有限"));
      // A large binary float can stringify to a rounded integer token. Keep
      // its exponent so a reader with exact integers still decodes it as a float.
      if(typeof v==='number'&&Number.isInteger(v)&&!Number.isSafeInteger(v))return 'i'+v.toExponential();
      return typeof v==='bigint'?'i'+v:typeof v==='string'?'s'+v:v;
    },space);
    return marked.replace(/("(?:\\[\s\S]|[^"\\])*")(\s*:)?/g,(token,quoted,key)=>{
      if(key)return token;
      return quoted.startsWith('"i')?quoted.slice(2,-1):'"'+quoted.slice(2);
    });
  },
};
async function api(path,body,method,extraHeaders={},codec=JSON){
  const response=await scopedFetch(path,{
    method:method||(body===undefined?'GET':'POST'),
    cache:'no-store',
    headers:{...operatorHeaders(),...(body===undefined?{}:{'Content-Type':'application/json'}),...extraHeaders},
    body:body===undefined?undefined:codec.stringify(body),
  });
  let value;
  try{value=codec===JSON?await response.json():codec.parse(await response.text());}
  catch{
    const error=Error(cordateText("未收到服务器的完整响应。"));
    error.status=response.status;error.code='incomplete_response';throw error;
  }
  if(!response.ok){
    const error=Error(cordateErrorText(value?.error,response.statusText));
    error.status=response.status;error.code=value?.error?.code;error.details=value?.error?.details;throw error;
  }
  return value;
}
function publicationRejection(receipt){
  const rejection=receipt.error||{};
  const detail=(rejection.code==='candidate_rejected' && Array.isArray(rejection.details)
    && rejection.details.find(reason=>reason?.code))||rejection;
  const reason=detail.code==='config_busy'?cordateText("请等待尚在运行的执行结束后再发布。"):cordateErrorText(detail);
  const error=Error(reason?cordateText('共同配置发布被拒绝。{reason}',{reason}):cordateText("共同配置发布被拒绝。"));
  error.code=detail.code;error.details=detail.details;error.operationId=receipt.operation_id;
  return error;
}
async function saveConfiguration(path,body,readCurrent){
  let receipt,failure;
  try{receipt=await api(path,body);}
  catch(error){
    if(error.code && error.code!=='incomplete_response' && error.code!=='version_conflict')throw error;
    if(error.status>=400 && error.status<500 && error.code!=='version_conflict')throw error;
    failure=error;
  }
  if(['committed','pending'].includes(receipt?.status) && typeof receipt.operation_id==='string' && receipt.operation_id)return receipt;
  if(['adopted_at_controllable_boundary','unchanged'].includes(receipt?.status) && typeof receipt.version==='string' && receipt.version)return receipt;
  if(receipt?.status==='rejected')throw publicationRejection(receipt);
  if(readCurrent){
    // A lost response can follow a committed write. Compare the current state without resubmitting.
    try{if(await readCurrent())return {status:'matches_current'};}catch{/* The read may also be offline. */}
  }
  if(failure?.code==='version_conflict')throw failure;
  const error=Error(cordateText("未能确认保存结果，已保留草稿。请核对当前配置后再提交。"));
  error.operationId=receipt?.operation_id;throw error;
}
function materialAPI(path,body,method,headers={}){
  return api(path,body,method,headers,materialJSON);
}
async function act(fn){hideNotice();try{await fn();}catch(e){notice(e.message,true);}}
function saveBlob(blob,name){const url=URL.createObjectURL(blob),anchor=el('a');anchor.href=url;anchor.download=name;document.body.append(anchor);anchor.click();anchor.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);}
async function downloadFile(path,name){const response=await scopedFetch(path,{headers:operatorHeaders()});if(!response.ok){const value=await response.json();throw Error(cordateErrorText(value.error,response.statusText));}saveBlob(await response.blob(),name);}

function configurationLabel(item){return item.path ? item.name+' · '+item.path : globalThis.CordateI18n?.templateName?.(item) ?? item.name;}

function translatedRoleName(id, name, profile) {
  return globalThis.CordateI18n?.templateRoleName?.(profile?.template,id,profile?.role_labels?.[id]??name);
}
function roleDisplayName(id, name, profile) {
  const translated=translatedRoleName(id,name,profile);
  return translated ? translated+' · '+id : id;
}

function validSchemeName(name) {
  return typeof name==='string' && /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/.test(name);
}

function validFieldName(name) {
  return typeof name==='string' && /^[\p{L}\p{N}][\p{L}\p{N}_-]{0,127}$/u.test(name);
}

function runtimeDefaultsText(d){
  return cordateText('执行端 {executor} · 模型 {model} · 思考程度 {effort}',{
    executor:d.executor||cordateText('待选择'),
    model:d.model||cordateText('待选择'),
    effort:d.reasoning_effort||cordateText('执行端默认'),
  });
}
async function showSchemeRuntime(container,base){
  if(!container)return;
  const request=Symbol();container.runtimeRequest=request;
  container.textContent=base?cordateText("正在读取方案运行默认值…"):'';
  if(!base)return;
  try{
    const d=await api('/api/agent-profiles/runtime-defaults?base='+encodeURIComponent(base));
    if(container.runtimeRequest!==request)return;
    const groups=Object.entries(d.groups).map(([name,g])=>{
      const capacity=g.count!=null?cordateText("常驻 ")+g.count:cordateText("并发 ")+(g.max_concurrent??cordateText("不限"));
      return name+' '+capacity+(g.reasoning_effort?' · '+g.reasoning_effort:'');
    });
    container.replaceChildren(el('strong','',cordateText("方案运行默认值")),
      el('p','',runtimeDefaultsText(d)));
    if(groups.length)container.append(el('p','',new Intl.ListFormat(CordateI18n.locale(),{style:'short'}).format(groups)));
    container.append(el('p','muted',cordateText(d.hint||'')));
  }catch(error){
    if(container.runtimeRequest===request)container.textContent=error.status===404
      ?cordateText("此节点尚未加载新版方案默认值。请从新版工作台首页创建课题，或在当前执行结束后重新打开此节点。")
      :cordateText("未能读取方案运行默认值。")+error.message;
  }
}
