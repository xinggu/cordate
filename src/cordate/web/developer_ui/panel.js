export function startPanel(session = '', logout = null) {
const $=id=>document.getElementById(id);
const {t,withLang,templateName}=globalThis.CordateI18n;
let source='', rows=[], row=null, pending=false, loading=0, canPublish=false;
let view='roles', role='', part='角色提示词', recordedRoles={};
const categories=['材料目录','state 材料权限','角色提示词'];
const roleFields=['输入材料','执行任务','执行方法','产出与完成条件','约束'];
const scheme=()=>source==='project'||source.startsWith('scheme/');
const recordRole=r=>source==='wire'?r.scheme+'/'+r.role:r.role;
const schemeName=r=>templateName({id:r.scheme,name:r.scheme_name});
const visibleRows=()=>!scheme()?((source==='wire'||source==='executions')&&role?rows.filter(r=>recordRole(r)===role):rows):view==='files'?rows.filter(r=>r.kind!=='组装预览'):
  rows.filter(r=>r.kind==='组装预览'&&r.role===role);
function element(tag,text){const e=document.createElement(tag);e.textContent=text;return e;}
function roleControls(preferred){
  const recordList=source==='wire'||source==='executions';
  const names=recordList?new Map([['',t('全部角色')],...rows.map(r=>[recordRole(r),source==='wire'?schemeName(r)+' / '+r.role:r.role])]):
    new Map(rows.filter(r=>r.kind==='组装预览').map(r=>[r.role,r.role_name]));
  if(source==='executions'&&preferred&&!names.has(preferred))names.set(preferred,preferred);
  role=names.has(preferred)?preferred:names.has(role)?role:(names.keys().next().value||'');
  $('preview-role').replaceChildren(...Array.from(names,([id,name])=>new Option(recordList||name===id?name:name+' · '+id,id)));
  $('preview-role').value=role;$('view-mode').value=view;
  $('search').placeholder=scheme()&&view==='roles'?t('当前角色的实例组、步骤或正文'):t('名称、角色、步骤或正文');
  $('scheme-controls').hidden=!scheme()&&!recordList;$('view-field').hidden=!scheme();$('role-field').hidden=scheme()&&view!=='roles';
}
function editSource(path){
  const file=rows.find(r=>r.name===path&&r.editable);
  if(!file||!canLeave())return;
  view='files';roleControls(role);$('search').value='';select(file);$('text').focus();
}
function renderRole(root,text){
  // Keep custom and archived prose intact; only recognize the exact five authored headings outside fences.
  const lines=text.split('\n'), found=[];let fence='';
  for(let i=0;i<lines.length;i++){
    const mark=lines[i].match(/^ {0,3}(`{3,}|~{3,})/);
    if(mark){if(!fence)fence=mark[1];else if(mark[1][0]===fence[0]&&mark[1].length>=fence.length)fence='';continue;}
    if(!fence&&lines[i]==='## '+roleFields[found.length])found.push(i);
  }
  if(found.length!==roleFields.length){root.append(element('pre',text));return;}
  const lead=lines.slice(0,found[0]).join('\n').trim();
  if(lead)root.append(element('pre',lead));
  found.forEach((start,i)=>{
    const detail=document.createElement('details');detail.className='role-section';detail.open=i===0;
    detail.append(element('summary',t(roleFields[i])),element('pre',lines.slice(start+1,found[i+1]??lines.length).join('\n')));
    root.append(detail);
  });
}
function directoryView(root,text){
  const names=['科研项目根目录','智能体私有目录','artifacts 目录'];
  const lines=text.split('\n'), paths=names.map(n=>lines.find(line=>line.startsWith('- '+n+'：')));
  if(paths.some(x=>!x)){root.append(element('pre',text));return;}
  const list=document.createElement('dl');
  names.forEach((n,i)=>list.append(element('dt',t(n)),element('dd',paths[i].slice(n.length+3))));
  root.append(list);
  const notes=lines.filter(l=>!paths.includes(l)).join('\n').trim();
  if(notes)root.append(element('pre',notes));
}
function permissionsView(root,text){
  const starts=Array.from(text.matchAll(/^### (.+（.+，.+）)$/gm));
  if(!starts.length){root.append(element('pre',text));return;}
  root.append(element('h3',t('可操作材料（{count}）',{count:starts.length})));
  const common=text.slice(0,starts[0].index).trim();
  if(common){const d=document.createElement('details');d.append(element('summary',t('通用字段说明')),element('pre',common));root.append(d);}
  starts.forEach((m,i)=>{
    const d=document.createElement('details');d.className='role-section';d.open=i===0;
    d.append(element('summary',m[1]),element('pre',text.slice(m.index+m[0].length,starts[i+1]?.index).trim()));
    root.append(d);
  });
}
function classify(){
  const sections=row?.sections||[];const enabled=sections.length>0;
  $('classified').hidden=!enabled;$('raw-toggle').hidden=!enabled;
  $('text').hidden=enabled;$('text-label').hidden=enabled;
  if(!enabled)return;
  $('raw-toggle').textContent=source==='wire'?t('查看完整请求 JSON'):source==='executions'?t('查看执行端输入 JSON'):t('查看合并正文');
  const nav=$('categories');nav.replaceChildren();
  for(const title of categories){
    const b=element('button',title==='角色提示词'?t(title):t('{title}（自动插入）',{title:t(title)}));b.type='button';
    b.setAttribute('aria-pressed',String(title===part));b.onclick=()=>{part=title;classify();};nav.append(b);
  }
  const current=sections.find(s=>s.title===part),raw=current?.text||'',prefix='## '+part+'\n\n';
  const content=raw.startsWith(prefix)?raw.slice(prefix.length):raw;
  $('part-origin').textContent=current?.source|| (part==='角色提示词'?t('本轮角色指令'):t('由框架按配置生成'));
  const target=$('part-text');target.replaceChildren();
  if(part==='角色提示词')renderRole(target,content);
  else if(part==='材料目录')directoryView(target,content);
  else permissionsView(target,content);
  $('edit-part').hidden=!current?.source||!rows.some(r=>r.name===current.source&&r.editable);
  $('edit-part').onclick=()=>editSource(current.source);
  const extra=$('attachments');extra.replaceChildren();
  const other=[...sections.filter(s=>!categories.includes(s.title)),...(row.task_inputs||[])];
  for(const s of other){
    const d=document.createElement('details');d.append(element('summary',t(s.title)+(s.source?' · '+s.source:'')),element('pre',s.text));
    if(s.source&&rows.some(r=>r.name===s.source&&r.editable)){const b=element('button',t('编辑来源文件'));b.type='button';b.onclick=()=>editSource(s.source);d.append(b);}
    extra.append(d);
  }
}
$('raw-toggle').onclick=()=>{
  const reveal=$('text').hidden;$('text').hidden=!reveal;$('text-label').hidden=!reveal;
  $('raw-toggle').textContent=reveal?t('收起原文'):source==='wire'?t('查看完整请求 JSON'):source==='executions'?t('查看执行端输入 JSON'):t('查看合并正文');
};
$('view-mode').onchange=()=>{
  if(!canLeave()){$('view-mode').value=view;return;}
  view=$('view-mode').value;roleControls(role);$('search').value='';select(visibleRows()[0]);
};
$('preview-role').onchange=()=>{
  role=$('preview-role').value;$('search').value='';select(visibleRows()[0]);
};
function displayLabel(item){
  if(source==='starters'||source==='framework')return t(item.label);
  if(source==='wire'){
    const parts=item.label.split(' · ');
    const action=parts.pop();
    const label=parts.join(' · ');
    const prefix=item.scheme_name+' / ';
    const summary=label.startsWith(prefix)?schemeName(item)+label.slice(item.scheme_name.length):label;
    return [summary,t(action)].filter(Boolean).join(' · ');
  }
  return item.label;
}
function say(message,error=false){$('feedback').textContent=t(message);$('feedback').dataset.error=String(error);}
async function api(route,data){
  const headers=session?{'X-Cordate-Developer-Session':session}:{};
  const options={headers,cache:'no-store',credentials:session?'omit':'same-origin'};
  if(data!==undefined){
    Object.assign(headers,{'Content-Type':'application/json','X-Cordate-Developer':'edit'});
    Object.assign(options,{method:'POST',body:JSON.stringify(data)});
  }
  const res=await fetch(route,options);
  if(res.status===401&&session)throw Error(t('登录已过期，请保留草稿并重新登录。'));
  const result=await res.json();
  if(!res.ok)throw Error(result.error?.message||result.detail||t('读取失败'));
  return result;
}
const dirty=()=>row?.editable&&$('text').value!==row.text;
const canLeave=()=>!pending&&(!dirty()||confirm(t('放弃当前未保存的修改？')));
function controls(){
  $('save').disabled=pending||!dirty();$('publish').disabled=pending||!dirty();
  $('restore').disabled=pending;$('text').readOnly=pending||!row?.editable;
  $('source').disabled=pending;$('reload').disabled=pending;
}
function list(){
  const q=$('search').value.trim().toLowerCase(), box=$('entries');
  const available=visibleRows();
  const matches=available.filter(item=>[item.name,item.label,displayLabel(item),item.kind,t(item.kind),...item.uses,item.text].some(s=>s.toLowerCase().includes(q)));
  $('count').textContent=t('{matches} / {total} 项',{matches:matches.length,total:available.length});
  const fragment=document.createDocumentFragment();
  for(const item of matches){
    const b=document.createElement('button');b.type='button';b.textContent=displayLabel(item);
    b.title=item.name; b.setAttribute('aria-current',String(item===row));
    b.onclick=()=>{if(item!==row&&canLeave())select(item);};fragment.append(b);
  }
  box.replaceChildren(fragment);
}
function select(item){
  row=item;$('empty').hidden=!!item;$('detail').hidden=!item;say('');
  if(item){
    $('title').textContent=displayLabel(item);$('kind').textContent=t(item.kind);
    $('path').textContent=item.name;$('uses').textContent=item.uses.length?t('使用位置 · {locations}',{locations:item.uses.map(use=>t(use)).join(' / ')}):t('未被配置直接引用');
    const sample=recordedRoles[source.slice('scheme/'.length)+'/'+item.role];
    $('related-wire').hidden=!source.startsWith('scheme/')||!sample||item.kind!=='组装预览';
    $('related-wire').onclick=()=>{$('source').value='wire';$('search').value='';load('wire',sample);};
    $('related-execution').hidden=source!=='project'||item.kind!=='组装预览';
    $('related-execution').onclick=()=>{$('source').value='executions';$('search').value='';load('executions',null,item.role);};
    $('download').hidden=source!=='wire'&&source!=='executions'&&item.kind!=='组装预览';
    $('download').textContent=item.kind==='组装预览'?t('下载角色组装预览 JSON'):t('下载完整 JSON');$('text-label').textContent=source==='wire'?t('完整请求 JSON'):source==='executions'?t('执行端输入 JSON'):t('完整正文');
    $('wire-messages').open=false;$('wire-messages').hidden=source!=='wire';$('wire-contents').replaceChildren();
    $('text').wrap=source==='wire'?'off':'soft';$('text').value=item.text;$('mode').textContent=item.editable?(item.modified?t('本机已调整'):t('可编辑')):t('只读');
    $('save').hidden=!item.editable;$('publish').hidden=!item.editable||!canPublish;
    $('restore').hidden=!item.modified;$('original-wrap').hidden=!item.modified;
    $('original-wrap').open=false;$('original').textContent=item.original||'';
    $('sample-wrap').open=false;$('sample-wrap').hidden=!item.sample;
    $('sample').textContent='';
    const impact=source==='framework'?t('保留 {{内容}}。保存后，本机后续会话在此处插入实际目录、权限或角色说明。'):
      source==='starters'?t('保存后，下一次选用此模板时会复制新正文。'):
      source==='project'?t('修改当前课题方案，后续执行读取新版本。'):
      t('保存到本机方案模板，随后新建、复制或采用该方案时生效。');
    classify();
    $('impact').textContent=item.editable?impact:(source==='wire'?t('来自隔离测试课题的接口实录，含全部消息、工具定义和调用参数。测试端返回固定答复。'):source==='executions'?t('执行准备时组装的消息；可在当前课题方案中调整其来源。'):item.kind==='组装预览'?t('配置预览。材料权限按配置上限显示，实际执行还会核对节点、实例、绑定记录和选材范围。')+(item.selected_only?t(' 本步骤只读取前序步骤选中的记录和字段。'):''):t('该项作为输入或归档原文提供。'));
  }else{$('empty').textContent=source==='executions'?t('当前选择范围内没有保留完整输入的执行轮次。'):t('该来源没有提示词。');}
  list();controls();
}
async function load(key,keep,preferredRole){
  const seq=++loading;source=key;rows=[];select(null);say(t('正在读取…'));
  try{
    const result=await api('documents?source='+encodeURIComponent(key));
    if(seq!==loading)return;
    rows=result.items;canPublish=result.can_publish===true;
    const kept=rows.find(r=>r.name===keep);
    roleControls(kept&&source==='wire'?recordRole(kept):preferredRole);const choices=visibleRows();select(choices.find(r=>r.name===keep)||choices[0]||null);
  }catch(e){if(seq===loading)say(e.message,true);}
}
async function save(reset=false,publish=false){
  if(!row?.editable||pending)return;
  if(reset&&!confirm(t('恢复此提示词的默认原文？')))return;
  if(publish&&!confirm(t('将此修改发布到当前课题的共同方案？')))return;
  const key=row.name;pending=true;controls();say(t('正在保存…'));
  try{
    const result=await api('documents',{source,name:key,version:row.version,text:reset?null:$('text').value,publish});
    if(result.status==='rejected')throw Error(result.error?.message||t('共同配置拒绝了此次发布'));
    if(publish){
      if(!['pending','committed'].includes(result.status)||!result.operation_id)throw Error(t('未收到完整发布回执，请核对发布记录。'));
      if(result.status==='pending'){say(t('已提交，等待共同配置发布回执。编号 {id}',{id:result.operation_id}));return;}
    }
    // Read back through the normal source route so step previews and versions
    // reflect the committed configuration. Keep the draft if this read fails.
    const current=await api('documents?source='+encodeURIComponent(source));
    const saved=current.items.find(item=>item.name===key);
    if(!saved)throw Error(t('无法读取保存后的提示词，请核对当前版本。'));
    const wanted=reset?row.original:$('text').value;
    if(saved.text!==wanted){
      say(publish?t('已提交发布，当前节点尚未显示此次正文。'):t('当前正文已变化，请核对版本；编辑框保留本次修改。'),true);
      return;
    }
    rows=current.items;canPublish=current.can_publish===true;roleControls(role);select(saved);
    say(reset?t('已恢复默认原文。'):t('已保存。'));
  }catch(e){say(e.message,true);}finally{pending=false;controls();}
}
$('wire-messages').ontoggle=()=>{
  const box=$('wire-contents');
  if(!$('wire-messages').open||source!=='wire'||!row||box.childElementCount)return;
  const body=JSON.parse(row.text);
  function show(role,value){
    const heading=document.createElement('h3'),pre=document.createElement('pre');
    heading.textContent=role;
    const blocks=Array.isArray(value)?value:[value];
    pre.textContent=blocks.map(v=>typeof v==='string'?v:v.text??JSON.stringify(v,null,2)).join('\n');
    box.append(heading,pre);
  }
  if(body.instructions)show('instructions',body.instructions);
  if(body.system)show('system',body.system);
  for(const m of body.messages||body.input||[])if(m.role)show(m.role,m.content);
};
$('download').onclick=()=>{
  if(!row)return;
  let text=row.text,name=row.name;
  if(row.kind==='组装预览'){
    const preview={kind:'configuration_preview',scheme:source,role:row.role,group:row.group,step:row.step,
      sections:row.sections,task_inputs:row.task_inputs,configured_tools:row.configured_tools,
      runtime_inputs:t('实例身份、节点和实例授权、任务绑定及选材在执行时填入。')};
    text=JSON.stringify(preview,null,2);name=[row.role,row.group,row.step,'preview'].filter(Boolean).join('-')+'.json';
  }else if(!['wire','executions'].includes(source))return;
  const url=URL.createObjectURL(new Blob([text],{type:'application/json'}));
  const link=document.createElement('a');link.href=url;link.download=name.endsWith('.json')?name:name+'.json';link.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
};
$('save').onclick=()=>save();$('publish').onclick=()=>save(false,true);$('restore').onclick=()=>save(true);
function showSample(){
  if(row?.sample&&$('sample-wrap').open)$('sample').textContent=$('text').value.replace('{{内容}}',()=>row.sample);
}
$('sample-wrap').ontoggle=showSample;
$('text').oninput=()=>{controls();showSample();};$('search').oninput=list;
$('source').onchange=()=>{if(canLeave()){$('search').value='';view='roles';role='';load($('source').value);}else $('source').value=source;};
$('reload').onclick=()=>{if(canLeave())load(source,row?.name);};
let switchingLanguage=false;
document.addEventListener('cordate:language-change',event=>{
  if(canLeave())switchingLanguage=true;
  else event.preventDefault();
});
window.addEventListener('beforeunload',event=>{
  if(!switchingLanguage&&dirty()){event.preventDefault();event.returnValue='';}
});
function projectLink(p){
  const b=document.createElement('button');b.type='button';b.textContent=p.url?p.name:t('{name} · 启动并打开',{name:p.name});
  b.onclick=async()=>{
    if(!canLeave())return;
    try{b.disabled=true;const url=p.url||(await api('open',{key:p.key})).url.replace(/\/$/,'')+p.suffix+'/developer/';
      location.assign(withLang(url));}catch(e){say(e.message,true);}finally{b.disabled=false;}
  };return b;
}
(async()=>{
  try{
    const data=await api('catalog'),groups=new Map();recordedRoles=data.recorded_roles||{};
    for(const s of data.sources){
      if(!groups.has(s.group)){const g=document.createElement('optgroup');g.label=t(s.group);groups.set(s.group,g);$('source').append(g);}
      const name=s.group==='方案模板'?templateName({id:s.id.slice('scheme/'.length),name:s.name}):
        s.group==='当前课题方案'||s.group==='已保存方案'?s.name:t(s.name);
      groups.get(s.group).append(new Option(name,s.id));
    }
    $('project-list').replaceChildren(...data.projects.map(projectLink));$('projects').hidden=!data.projects.length;
    const params=new URLSearchParams(location.search), requested=params.get('request');
    const preferred=requested?'wire':params.has('scheme')?'scheme/'+params.get('scheme'):
      data.sources.some(s=>s.id==='project')?'project':'scheme/research';
    if(data.sources.some(s=>s.id===preferred))$('source').value=preferred;
    await load($('source').value,requested,params.get('role'));
  }catch(e){say(e.message,true);}
})();
if(logout){
  $('logout').hidden=false;
  $('logout').onclick=async()=>{if(canLeave()){try{await logout();}catch(e){say(e.message,true);}}};
}
}
if(document.getElementById('source')&&import.meta.url.endsWith('/panel.js'))startPanel();
