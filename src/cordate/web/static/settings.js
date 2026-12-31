'use strict';

// The editor works on authored documents. Runtime defaults are for display only.
const projectSettings = (() => {
  const tabs=[['groups',cordateText("模型与实例"),'layers'],['schemes',cordateText("智能体方案"),'config'],['startup',cordateText("启动输入"),'archive'],['node',cordateText("节点设置"),'node'],['tokens',cordateText("Token 与权限"),'lock'],['publications',cordateText("联网发布记录"),'time']];
  const panel=$('settings-content'), dialog=$('settings-dialog'), fields=$('settings-fields'), form=$('settings-form');
  let tab='groups', snapshot=null, draft=null, loading=null, failedTab='', saving=false, opening=0;
  const documents=new Map();
  let publicationCursor=null, publicationRequest=null, publicationSignature='';
  const publicationPages=[];
  const labelRole=id=>roleDisplayName(id,snapshot.roles[id]?.name);
  const kindNames={codex:'Codex',deepseek_harness:'DeepSeek Harness',claude:'Claude Code',pi:'Pi',custom_api:cordateText("旧 Responses（需迁移）")};
  const idFrom=path=>path.split('/').pop().replace(/\.ya?ml$/,'');
  const yamlDoc=source=>{
    const doc=ConfigYaml.parseDocument(source,{schema:'core',uniqueKeys:true});
    if(doc.errors.length) throw Error(doc.errors[0].message);
    return doc;
  };
  async function read(path,version=snapshot.version) {
    await loadLibrary('config-yaml');
    const cached=documents.get(path);
    if(cached?.version===version)return cached;
    const file=await api('/api/config/file?path='+encodeURIComponent(path));
    if(file.version!==version)throw Error(cordateText("配置已更新，请刷新后再编辑。"));
    documents.set(path,file);return file;
  }
  async function openRoute(){
    const section=location.hash.slice(1).split('/')[1];
    const previous=tab;
    tab=tabs.some(([id])=>id===section)?section:'groups';
    if(['schemes','startup'].includes(tab)&&!lastStatus?.spaces)tab='groups';
    if(tab==='publications' && (localView||!lastStatus?.network?.can_publish_common))tab='groups';
    if(previous!==tab){
      resetPublicationList();
      if(tab==='publications')panel.replaceChildren();
    }
    const requested=tab;failedTab='';
    drawTabs();
    $('scheme-settings').hidden=tab!=='schemes';
    $('progress-setup').hidden=tab!=='startup'||localView;
    $('token-settings').hidden=tab!=='tokens';
    panel.hidden=localView||['tokens','schemes','startup'].includes(tab);
    try{
      if(tab==='schemes'||tab==='startup')return;
      if(tab==='tokens'){
        panel.replaceChildren();
        await openTokenSettings();
        return;
      }
      if(localView)return;
      if(tab==='publications'){await loadPublications();return;}
      if(snapshot && snapshot.version===lastStatus?.version && snapshot.section===tab){paint();return;}
      await load();
    }catch(error){
      if(tab===requested){failedTab=requested;throw error;}
    }
  }
  function retryLoad(){
    if(failedTab===tab && !dialog.open )void act(openRoute);
    else if(tab==='publications'&&!dialog.open)void loadPublications().catch(error=>notice(error.message,true));
  }
  function resetPublicationList(){
    publicationRequest=null;publicationSignature='';publicationCursor=null;publicationPages.length=0;
  }
  function loadPublications(){
    const cursor=publicationCursor;
    if(publicationRequest?.cursor===cursor)return publicationRequest.promise;
    const path='/api/config/publications'+(cursor?'?before='+encodeURIComponent(cursor):'');
    const promise=api(path).then(page=>{
      if(publicationRequest?.promise!==promise||tab!=='publications'||currentPage!=='config')return;
      if(!Array.isArray(page?.items))throw Error(cordateText("未收到完整的发布记录。"));
      const signature=JSON.stringify([cursor,page]);
      if(signature===publicationSignature)return;
      publicationSignature=signature;
      const ledger=sheet(cordateText("共同配置发布"),'time');
      panel.replaceChildren(ledger);
      for(const item of page.items){
        const row=el('article','publication-row'), info=el('div','publication-info');
        const title=item.paths.length===1?item.paths[0]:cordateText("{path} 等 {count} 个文件",{
          path:item.paths[0],count:number(item.paths.length)
        });
        const status=item.receipt.status;
        const label={pending:cordateText("等待确认"),committed:cordateText("已确认"),rejected:cordateText("被拒绝"),unknown:cordateText("结果待核对")}[status]||cordateText("结果待核对");
        const state=el('span','receipt-status',label);state.dataset.status=status;
        const meta=el('div','publication-meta'),date=el('time','',dateText(item.created_at,true));
        date.dateTime=item.created_at;meta.append(state,date);
        info.append(meta,el('strong','',title),el('code','setting-id',item.operation_id));
        if(status==='rejected'){
          const error=publicationRejection(item.receipt);
          info.append(el('p','receipt-reason',error.message+(error.details?.path?' · '+error.details.path:'')));
        }
        row.append(info,button(cordateText("查看提交文件"),()=>openSubmittedFiles(item)));ledger.append(row);
      }
      if(!page.items.length){
        const empty=el('div','setting-empty-state');
        empty.append(glyph('archive'),el('strong','',cordateText("暂无发布记录")),
          el('p','muted',cordateText("发布共同配置后，可在这里查看提交文件和确认结果。")));
        ledger.append(empty);
      }
      const pages=el('div','sheet-actions');
      if(publicationPages.length)pages.append(button(cordateText("上一页"),()=>{
        publicationCursor=publicationPages.pop();return loadPublications();
      }));
      if(page.next_cursor)pages.append(button(cordateText("更早的发布"),()=>{
        publicationPages.push(cursor);publicationCursor=page.next_cursor;return loadPublications();
      }));
      if(pages.childElementCount)ledger.append(pages);
    }).finally(()=>{if(publicationRequest?.promise===promise)publicationRequest=null;});
    publicationRequest={cursor,promise};return promise;
  }
  async function openSubmittedFiles(item){
    const request=++opening, route=pageLoad;
    const data=await api('/api/config/publications/'+encodeURIComponent(item.operation_id)+'/files');
    if(request!==opening||route!==pageLoad||currentPage!=='config'||tab!=='publications'||dialog.open)return;
    const paths=item.paths;
    if(data?.operation_id!==item.operation_id || !paths.length || paths.some(p=>typeof data.files?.[p]!=='string'))throw Error(cordateText("未取得原操作的完整提交文件。"));
    draft=null;
    fields.replaceChildren();fields.inert=false;form.reset();$('settings-scope').hidden=true;
    $('settings-context').textContent=item.operation_id;$('settings-dialog-title').textContent=cordateText("原提交文件");
    for(const path of paths){
      const input=el('textarea','settings-code');input.value=data.files[path];input.rows=12;input.readOnly=true;
      field(path,input);
      fields.append(button(cordateText("下载 ")+path,()=>saveBlob(new Blob([data.files[path]],{type:'text/plain;charset=utf-8'}),path.split('/').pop())));
    }
    $('settings-submit').hidden=true;$('settings-submit').disabled=true;
    $('settings-feedback').textContent=cordateText("提交时的文件原文");
    dialog.showModal();
  }
  async function readLegacyModelRules(listing,section){
    const settings=listing.settings;
    if(section!=='groups'||!Object.keys(settings.root.model_policies||{}).length ||
       Object.values(settings.roles).every(r=>Object.hasOwn(r,'model_policy')))return;
    // Running nodes predating policy metadata still serve versioned source documents.
    await loadLibrary('config-yaml');
    const paths=settings.role_paths;
    await Promise.all(Object.entries(settings.roles).map(async ([id,role])=>{
      const file=await read(paths[id],listing.version);
      role.model_policy=yamlDoc(file.content).get('model_policy')||null;
    }));
    await Promise.all(Object.entries(settings.flows).map(async ([id,flow])=>{
      const path=listing.files.find(f=>f.path.startsWith('flows/')&&idFrom(f.path)===id)?.path;
      const file=await read(path,listing.version);
      flow.steps=yamlDoc(file.content).toJS().steps;
    }));
  }
  function load(){
    const section=tab,version=lastStatus?.version;
    if(loading?.section===section && loading.version===version)return loading.promise;
    const promise=api('/api/config?section='+encodeURIComponent(section)).then(async listing=>{
      if(loading?.promise!==promise||section!==tab)return;
      if(typeof listing?.version!=='string'||!listing.settings)throw Error(cordateText("未收到完整的设置。"));
      await readLegacyModelRules(listing,section);
      if(loading?.promise!==promise||section!==tab)return;
      snapshot={...listing,...listing.settings,section,topicInputs:listing.topic_inputs||[]};
      if(currentPage==='config')paint();
    }).finally(()=>{if(loading?.promise===promise)loading=null;});
    loading={section,version,promise};
    return promise;
  }
  function button(text,fn,cls='settings-button'){
    const b=el('button',cls,text);b.type='button';b.onclick=()=>act(fn);return b;
  }
  function sheet(title,mark,action,variant=''){
    const section=el('section','setting-sheet '+variant),head=el('header','sheet-head');
    head.append(glyph(mark),el('h2','',title));
    if(action)head.append(action);
    section.append(head);return section;
  }
  function glyph(name){const mark=el('span','settings-glyph');mark.append(icon(name));return mark;}
  function entry(title,detail,name,fn,action=cordateText("编辑")){
    const row=el('div','settings-entry'),copy=el('div','settings-entry-copy');
    copy.append(el('strong','',title),el('small','',detail));
    row.append(glyph(name),copy,button(action,fn));return row;
  }
  function summary(parent,label,value){
    const pair=el('div');pair.append(el('dt','',label),el('dd','',value));parent.append(pair);
  }
  function allowedModels(role){
    return snapshot?.root?.model_policies?.[role?.model_policy]?.allowed_model_ids;
  }
  function allowedText(ids){
    const models=ids.filter(id=>id!=='YOUR_MODEL_ID');
    return cordateText("可选模型：")+(models.join('、')||cordateText("暂无已绑定型号"))+
      (ids.includes('YOUR_MODEL_ID')?cordateText("（另有首次绑定名额）"):'');
  }
  function roleExecution(role){
    const execution=role?.execution||{};
    return {...execution,mode:execution.mode||(execution.flow?'flow':'single_round')};
  }
  const legacyExecutionKeys=['mode','flow','session'];
  function inheritedExecution(group,role){
    const declared=roleExecution(role),override=group.execution||{};
    const mode=override.mode||(override.flow?'flow':declared.mode);
    const flow=override.flow||declared.flow;
    const session=override.session||declared.session;
    const inheritsGoalDuration=!Object.hasOwn(override,'mode');
    const maskedDuration=mode==='goal'&&declared.goal_duration_seconds!=null&&!inheritsGoalDuration;
    const legacy=mode!==declared.mode||(mode==='flow'?flow!==declared.flow:
      (session?.action||'new')!==(declared.session?.action||'new'))||maskedDuration;
    return {...declared,mode,flow,session,legacy,inheritsGoalDuration};
  }
  function groupFlow(g){
    const execution=inheritedExecution(g,snapshot.roles[g.character]);
    return execution.mode==='flow'?execution.flow:null;
  }
  function nodeIdentity(){
    return snapshot.access?.networked?(snapshot.access.can_publish_common?cordateText("发布节点"):cordateText("成员节点")):cordateText("独立节点");
  }
  function groupsByRole(){
    const byRole=new Map();
    for(const [id,group] of Object.entries(snapshot.root.deployment.instance_groups)){
      if(!byRole.has(group.character))byRole.set(group.character,[]);
      byRole.get(group.character).push([id,group]);
    }
    for(const role of Object.keys(snapshot.roles))if(!byRole.has(role))byRole.set(role,[]);
    return byRole;
  }
  function nextGroupId(role, count){
    const groups=snapshot.root.deployment.instance_groups;
    if(!count&&!Object.hasOwn(groups,role))return role;
    let n=count+1;
    for(;;n++){
      const suffix='_'+n,id=role.slice(0,128-suffix.length)+suffix;
      if(!Object.hasOwn(groups,id)&&!Object.hasOwn(snapshot.roles,id))return id;
    }
  }
  function inactiveGroup(role,source){
    if(source){
      const group={...source,[Object.hasOwn(source,'count')?'count':'max_concurrent']:0};
      const run=roleExecution(snapshot.roles[role]);
      const limits={};
      if(source.execution?.loop)limits.loop=source.execution.loop;
      if(run.mode==='goal'&&source.execution&&Object.hasOwn(source.execution,'goal_duration_seconds')){
        limits.goal_duration_seconds=source.execution.goal_duration_seconds;
      }
      if(Object.keys(limits).length)group.execution=limits;else delete group.execution;
      return group;
    }
    const triggered=Object.values(snapshot.root.triggers||{}).some(rule=>Object.hasOwn(rule.roles,role));
    const group={character:role,[triggered?'max_concurrent':'count']:0};
    const inherited=snapshot.roles[role].model||snapshot.root.deployment.defaults?.model;
    const allowed=allowedModels(snapshot.roles[role]);
    if(allowed && inherited && !allowed.includes(inherited)){
      group.model=allowed.find(model=>model!=='YOUR_MODEL_ID')||allowed[0];
    }
    return group;
  }
  function showGroups(){
    const dep=snapshot.root.deployment, defs=dep.defaults||{};
    const host=dep.execution_source==='host';
    const defaults=sheet(cordateText("节点默认值"),'config',button(cordateText("编辑默认值"),editDefaults),'runtime-defaults');
    const nodeName=lastStatus.node_names?.[dep.node_id]||dep.node_id;
    defaults.querySelector('h2').after(el('span','runtime-context',[nodeName,nodeIdentity()].filter(Boolean).join(' · ')));
    const values=el('dl','setting-values');
    summary(values,cordateText("默认模型"),defs.model==='YOUR_MODEL_ID'?cordateText("待选择"):defs.model||cordateText("按角色设置"));
    const defaultExecutor=defs.executor||soleExecutor();
    summary(values,cordateText("执行端"),host?cordateText("宿主执行"):kindNames[defaultExecutor]||defaultExecutor||cordateText("按角色设置"));
    summary(values,cordateText("思考程度"),defs.reasoning_effort||cordateText("执行端默认"));
    defaults.append(values);panel.append(defaults);

    const access=sheet(cordateText("本机执行权限"),'lock',button(cordateText("编辑"),editHostAccess),'host-access');
    const accessValues=el('dl','setting-values');
    summary(accessValues,cordateText("完全放开执行"),
      snapshot.root.deployment.allow_host_environment===true?cordateText("已允许"):cordateText("未允许"));
    access.append(accessValues,el('p','settings-hint',cordateText("开启后，设为「完全放开」的实例组可使用运行端原生 shell、文件和网络工具；仅影响本机。")));
    panel.append(access);

    const add=button(cordateText("添加实例组"),addGroup,'settings-button add-instance-group');
    const plus=el('span','','+');plus.setAttribute('aria-hidden','true');add.prepend(plus);
    const byRole=groupsByRole();
    add.disabled=!byRole.size;
    const directory=sheet(cordateText("实例组"),'layers',add);
    const table=el('table','instance-settings-table');
    table.setAttribute('aria-label',cordateText("实例组的模型与运行设置"));
    const header=table.createTHead().insertRow();
    for(const label of [cordateText("角色 / 实例组"),cordateText("运行容量"),cordateText("模型 / 执行端"),cordateText("思考程度"),cordateText("操作")]){
      const th=el('th','',label);th.scope='col';header.append(th);
    }
    for(const [roleId,entries] of byRole){
      const body=table.createTBody();
      const configured=entries.length>0;
      const rows=configured?entries:[[nextGroupId(roleId,0),inactiveGroup(roleId)]];
      for(const [id,g] of rows){
        const role=snapshot.roles[g.character]||{},standing=Object.hasOwn(g,'count');
        const model=Object.hasOwn(g,'model')?g.model:role.model||defs.model;
        const route=g.executor||role.executor||defaultExecutor;
        const legacy=host?null:snapshot.root.executors?.[route]?.options;
        const effort=g.reasoning_effort||role.reasoning_effort||defs.reasoning_effort||legacy?.reasoning_effort||legacy?.reasoning?.effort||cordateText("执行端默认");
        const row=body.insertRow(),identity=el('th','group-identity');identity.scope='row';
        row.classList.toggle('inactive-group',(g.count??g.max_concurrent)===0);
        const name=labelRole(g.character);identity.append(el('strong','',name));
        if(name!==id)identity.append(el('code','setting-id',id));
        row.append(identity);
        const capacity=el('span','capacity-tag',(standing?cordateText("常驻 "):cordateText("触发并发 "))+(g.count??g.max_concurrent??cordateText("无上限")));
        capacity.dataset.mode=standing?'standing':'trigger';row.insertCell().append(capacity);
        const modelCell=row.insertCell();
        modelCell.append(el('strong','group-model',!model||model==='YOUR_MODEL_ID'?cordateText("待选择模型"):model),
          el('small','group-executor',host?cordateText("宿主执行"):route||cordateText("待配置")));
        const allowed=allowedModels(role);
        if(allowed)modelCell.append(el('p','group-model-options',allowedText(allowed)));
        const effortCell=row.insertCell();
        effortCell.append(el('span','compact-label',cordateText("思考程度")),el('span','effort-value',effort));
        const edit=button(cordateText("编辑"),()=>editGroup(id,g,configured));
        edit.setAttribute('aria-label',cordateText("编辑实例组 ")+id);row.insertCell().append(edit);
      }
    }
    if(byRole.size)directory.append(table);
    else directory.append(el('p','sheet-note',cordateText("此方案尚未定义角色。")));
    panel.append(directory);
  }
  function soleExecutor(){const ids=Object.keys(snapshot.root.executors||{});return ids.length===1?ids[0]:'';}
  function drawTabs(){
    const nav=$('settings-tabs');
    const visible=tabs.filter(([id])=>(!['schemes','startup'].includes(id)||lastStatus?.spaces) &&
      (id!=='publications'||!localView&&lastStatus?.network?.can_publish_common));
    const signature=visible.map(([id])=>id).join(',');
    if(nav.dataset.signature!==signature){
      nav.dataset.signature=signature;nav.replaceChildren();
      for(const [id,name,mark] of visible){
        const b=button('',()=>navigate('config/'+id),'settings-tab');b.dataset.tab=id;
        b.append(icon(mark),document.createTextNode(name));nav.append(b);
      }
    }
    for(const item of nav.querySelectorAll('[data-tab]'))item.setAttribute('aria-pressed',String(item.dataset.tab===tab));
  }
  function paint(){
    drawTabs();panel.replaceChildren();
    if(tab==='groups'){showGroups();return;}
    if(tab!=='node')return;
    const dep=snapshot.root.deployment,profile=lastStatus.member_profiles?.[dep.node_id]||{};
    const name=lastStatus.node_names?.[dep.node_id]||profile.display_name||cordateText("本机节点");
    const node=sheet(cordateText("节点资料"),'node',button(cordateText("编辑资料"),editLocalNodeProfile),'node-profile-sheet');
    const intro=el('div','node-identity');intro.append(el('strong','',name),el('span','node-kind',nodeIdentity()));
    node.append(intro);
    if(profile.description)node.append(el('p','node-description',profile.description));
    const contact=el('dl','setting-values node-contact');
    for(const [label,value] of [[cordateText("联系人"),profile.owner_name],[cordateText("邮箱"),profile.owner_email],[cordateText("电话"),profile.owner_phone],[cordateText("微信"),profile.owner_wechat]]){
      if(value)summary(contact,label,value);
    }
    if(contact.childElementCount)node.append(contact);
    if(['localhost','127.0.0.1','[::1]'].includes(location.hostname)){
      const link=el('a','settings-link',cordateText("配置发现目录与新节点资料"));
      link.href=CordateI18n.withLang(projectHome().replace(/\/$/,'')+'/#maintenance');link.append(icon('chevron'));node.append(link);
    }
    panel.append(node);
    if(lastStatus.network){
      const mode=snapshot.root.project?.network?.mode||'centralized';
      const network=sheet(cordateText("共享材料同步"),'sync',button(mayPublish()?cordateText("切换"):cordateText("查看"),editSyncMode));
      const sync=el('div','sync-line'),copy=el('div');
      copy.append(el('strong','',mode==='centralized'?cordateText("中心化同步"):cordateText("非中心化同步")),
        el('p','muted',cordateText("切换经共同配置发布确认后对整个课题生效。非中心化模式允许成员协助传输。")));
      sync.append(copy,button(cordateText("导出邀请文件"),exportNodeInvitation));network.append(sync);panel.append(network);
    }
    const executors=sheet(cordateText("已配置的执行端"),'config');
    for(const [id,e] of Object.entries(snapshot.root.executors||{})){
      executors.append(entry(kindNames[e.kind]||e.kind,id,'node',()=>editExecutor(id)));
    }
    executionPicker.inventoryText(executors);panel.append(executors);
  }
  function field(title,input,hint){
    input.setAttribute('aria-label',title);
    const label=el('label','setting-field');label.append(el('span','setting-label',title),input);
    if(hint)label.append(el('small','',hint));fields.append(label);return label;
  }
  function textInput(title,path,options={}){
    const input=el('input');input.type=options.type||'text';
    if(input.type==='number'){input.min=String(options.min??0);input.step='1';}
    input.placeholder=options.placeholder||'';input.required=Boolean(options.required);
    return bind(title,path,input,options);
  }
  function selectInput(title,path,choices,options={}){
    const select=el('select');
    for(const [v,t] of choices){const o=el('option','',t);o.value=v;select.append(o);}
    const value=draft.doc.getIn(path);
    if(value!=null&&typeof value!=='object'&&![...select.options].some(o=>o.value===String(value))){
      const o=el('option','',String(value));o.value=String(value);select.append(o);
    }
    return bind(title,path,select,options);
  }
  function bind(title,path,input,opts){
    const raw=draft.doc.getIn(path);
    input.value=raw==null?'':String(raw);
    const row=field(title,input,opts.hint);
    if(opts.stepper){
      const stepper=el('div','settings-stepper');
      row.insertBefore(stepper,input);stepper.append(input);
      for(const [sign,method,aria] of [['−','stepDown',cordateText("减少")],['+','stepUp',cordateText("增加")]]){
        const b=button(sign,()=>{input[method]();input.dispatchEvent(new Event('input',{bubbles:true}));});
        b.setAttribute('aria-label',aria+title);
        if(sign==='−')stepper.prepend(b);else stepper.append(b);
      }
    }
    input.oninput=()=>{
      const value=input.type==='number'&&input.value!==''?input.valueAsNumber:input.value.trim();
      if(input.validity.badInput||Number.isNaN(value))return;
      if(value===''&&!opts.emptyAsNull)remove(path);
      else draft.doc.setIn(path,value===''?null:value);
      touch();
    };
    return input;
  }
  function remove(path){
    if(!draft.doc.hasIn(path))return;
    draft.doc.deleteIn(path);
    // Remove only empty optional execution containers left by our edit.
    for(let i=path.length-1;i>0;i--){
      const key=path[i-1], prefix=path.slice(0,i), node=draft.doc.getIn(prefix,true);
      if(!['loop','execution','session','defaults','options','node_profile'].includes(key)||!ConfigYaml.isMap(node)||node.items.length)break;
      draft.doc.deleteIn(prefix);
    }
  }
  function touch(){
    $('settings-submit').disabled=false;
    $('settings-feedback').textContent=cordateText("有未保存的修改");
    draft?.refreshImpact?.();
  }
  async function begin(path,title,context){
    await loadLibrary('config-yaml');
    if((!snapshot&&path!=='project.yaml')||dialog.open)return false;
    const version=currentPage==='config'?snapshot?.version:lastStatus.version, request=++opening;
    if(!version||version!==lastStatus.version)throw Error(cordateText("配置已更新，请刷新设置后重新打开编辑器。"));
    const file=await read(path,version);
    if(request!==opening||lastStatus.version!==version||(currentPage!=='config'&&!(path==='project.yaml'&&currentPage==='overview')))return false;
    const doc=yamlDoc(file.content);
    draft={path,version,source:file.content,doc,policy:'local'};
    fields.replaceChildren();fields.inert=false;form.reset();$('settings-scope').hidden=true;$('settings-context').textContent=context;
    $('settings-dialog-title').textContent=title;
    $('settings-submit').hidden=false;$('settings-submit').textContent=cordateText("保存更改");$('settings-submit').disabled=true;
    $('settings-feedback').textContent='';dialog.showModal();return true;
  }
  function requestCloseEditor(){
    if(saving)return;
    if(draft && !$('settings-submit').disabled && !window.confirm(cordateText("放弃未保存的配置更改？")))return;
    closeEditor();
  }
  function closeEditor(){
    if(saving)return;
    dialog.close();draft=null;fields.inert=false;
  }
  async function matchesSavedFiles(files){
    let version;
    for(const [path,content] of Object.entries(files)){
      const file=await api('/api/config/file?path='+encodeURIComponent(path));
      if(!file?.version || file.path!==path || file.content!==content || (version && file.version!==version))return false;
      version=file.version;
    }
    return Boolean(version);
  }
  $('settings-cancel').onclick=$('settings-x').onclick=requestCloseEditor;
  dialog.addEventListener('cancel',event=>{event.preventDefault();requestCloseEditor();});
  window.addEventListener('beforeunload',e=>{
    if(dialog.open&&(saving||!$('settings-submit').disabled)){
      e.preventDefault();e.returnValue='';
    }
  });
  function modelFields(parent,path,backend,options={}){
    const current=draft;
    const read=key=>current.doc.getIn([...path,key])||'';
    const write=(key,v)=>{if(v)current.doc.setIn([...path,key],v);else remove([...path,key]);touch();};
    return executionPicker.models(parent,{backend,model:()=>read('model'),effort:()=>read('reasoning_effort'),
      setModel:v=>write('model',v),setEffort:v=>write('reasoning_effort',v),...options});
  }
  function runtimeFields(path,inherited,modelOptions,{nodeDefault=false}={}){
    const edit=draft,host=snapshot.root.deployment.execution_source==='host';
    if(host&&!nodeDefault){
      modelFields(fields,path,()=>({kind:'host'}),modelOptions);
      return;
    }
    const executorPath=[...path,'executor'],explicit=edit.doc.getIn(executorPath)||'';
    const known=new Map(Object.entries(snapshot.root.executors||{})), pending=new Map();
    const select=el('select');
    select.add(new Option(nodeDefault?cordateText("自动选择"):cordateText("继承上级设置")+(inherited?' · '+inherited:''),''));
    if(nodeDefault)select.add(new Option(cordateText("宿主执行"),'@host'));
    for(const [id,spec] of known){
      if(spec.kind!=='custom_api'||id===explicit)select.add(new Option(id+' · '+(kindNames[spec.kind]||spec.kind),id));
    }
    if(explicit&&!known.has(explicit))select.add(new Option(explicit+cordateText(" · 未配置"),explicit));
    const kinds=new Set([...known.values()].map(spec=>spec.kind));
    for(const [kind,name] of Object.entries(executionPicker.names)){
      if(kind==='host'||kinds.has(kind))continue;
      const base=kind==='deepseek_harness'?'deepseek':kind;
      let id=base,n=2;while(known.has(id)||pending.has(id)||id===explicit)id=base+'_'+n++;
      pending.set(id,kind);
      select.add(new Option(name,id));
    }
    select.value=nodeDefault&&host?'@host':explicit;
    field(nodeDefault?cordateText("默认执行端"):cordateText("执行端"),select);
    const kindFor=id=>id==='@host'?'host':known.get(id)?.kind||pending.get(id);
    const reload=modelFields(fields,path,()=>{
      const id=select.value||inherited,kind=kindFor(id);
      return known.has(id)?{kind,binding:id}:{kind};
    },modelOptions);
    if(nodeDefault)executionPicker.inventoryText(fields,data=>executionPicker.annotate(select,kindFor,data));
    else executionPicker.annotate(select,kindFor);
    select.onchange=()=>{
      const id=select.value;
      if(nodeDefault){
        if(id==='@host')edit.doc.setIn(['deployment','execution_source'],'host');
        else remove(['deployment','execution_source']);
      }
      if(id!=='@host'){
        if(id)edit.doc.setIn(executorPath,id);else remove(executorPath);
      }
      touch();reload();
    };
    edit.addExecutor=async files=>{
      const id=select.value,kind=pending.get(id);
      if(!kind)return;
      const manifest='agents.yaml';
      const source=files[manifest]??(await read(manifest,edit.version)).content;
      const doc=yamlDoc(source);
      doc.setIn(['executors',id],kind==='codex'?{kind,options:{protocol:'app_server'}}:{kind});
      // Keep the old implicit route for siblings when a second binding is introduced.
      if(!nodeDefault&&known.size===1&&!doc.getIn(['deployment','defaults','executor'])){
        doc.setIn(['deployment','defaults','executor'],known.keys().next().value);
      }
      files[manifest]=doc.toString({lineWidth:0});
    };
  }
  async function editTopic(){
    if(!await begin('project.yaml',cordateText("科研题目"),cordateText("课题根目录")))return;
    textInput(cordateText("课题名称"),['name']);
    const language=el('select');
    language.add(new Option(cordateText('沿用方案默认语言'),''));
    language.add(new Option('中文','zh-CN'));
    language.add(new Option('English','en'));
    language.value=draft.doc.get('output_language')||'';
    field(cordateText('科研产出语言'),language);
    language.onchange=()=>{
      if(language.value)draft.doc.set('output_language',language.value);
      else draft.doc.delete('output_language');
      touch();
    };
    const input=el('textarea','settings-prose');input.rows=13;input.value=draft.doc.get('problem')||'';
    field(cordateText("研究问题与完成要求"),input);commonAction();
    input.oninput=()=>{draft.doc.set('problem',input.value);touch();};
  }
  async function editDefaults(){
    if(!await begin('agents.yaml',cordateText("节点执行默认值"),cordateText("本机部署")))return;
    const current=draft;
    runtimeFields(['deployment','defaults'],soleExecutor(),{modelTitle:cordateText("默认模型"),effortTitle:cordateText("默认思考程度")},{nodeDefault:true});
    const previous=snapshot.root.deployment.defaults?.model;
    const firstBinding=!previous||previous==='YOUR_MODEL_ID';
    const pendingPolicies=firstBinding?Object.entries(snapshot.root.model_policies||{}).filter(([,p])=>p.allowed_model_ids.includes('YOUR_MODEL_ID')):[];
    if(pendingPolicies.length){
      fields.append(el('p','settings-hint',cordateText("首次绑定的默认模型也将填入方案预留的模型准入名额。")));
      publicationChoice();
    }
    const impact=el('p','settings-hint default-model-impact');
    impact.setAttribute('role','status');fields.append(impact);
    function plan(){
      const value=current.doc.getIn(['deployment','defaults','model']), overrides=[], changed=[], kept=[];
      if(!value||value===previous||value==='YOUR_MODEL_ID')return {overrides,text:''};
      for(const [id,g] of Object.entries(snapshot.root.deployment.instance_groups)){
        const role=snapshot.roles[g.character], allowed=allowedModels(role), flow=groupFlow(g);
        const steps=flow?snapshot.flows[flow]?.steps||[]:[];
        if(steps.length && steps.every(s=>s.model)){
          kept.push(cordateText("{id} 使用流程步骤指定的型号（{models}）",{
            id,models:[...new Set(steps.map(s=>s.model))].join(CordateI18n.locale()==='en'?', ':'、')
          }));
          continue;
        }
        const fixed=Object.hasOwn(g,'model')||Object.hasOwn(role,'model');
        const old=Object.hasOwn(g,'model')?g.model:role.model??previous;
        const forbidden=allowed && !allowed.includes(value) && !(firstBinding&&allowed.includes('YOUR_MODEL_ID'));
        if(forbidden || fixed){
          if(forbidden && !fixed)overrides.push([id,old??null]);
          kept.push(cordateText("{id} 保留 {model}（{reason}）",{
            id,model:old&&old!=='YOUR_MODEL_ID'?old:cordateText("待选择模型"),
            reason:forbidden?cordateText("角色策略限制，")+allowedText(allowed):cordateText("已单独指定型号")
          }));
        }else changed.push(id+(steps.some(s=>s.model)?cordateText("（继承的步骤）"):''));
      }
      const lines=changed.length?[cordateText("使用 {model}：{groups}",{
        model:value,groups:changed.join(CordateI18n.locale()==='en'?', ':'、')
      })]:[];
      return {overrides,text:[...lines,...kept].join('\n')};
    }
    const restrictions=Object.entries(snapshot.root.deployment.instance_groups).flatMap(([id,g])=>{
      const allowed=allowedModels(snapshot.roles[g.character]);
      return allowed?[id+' '+allowedText(allowed)]:[];
    }).join('\n');
    current.refreshImpact=()=>{impact.textContent=plan().text||restrictions;impact.hidden=!impact.textContent;};
    current.refreshImpact();
    current.documentForSave=()=>{
      // Compute on a copy: a failed save or another selection must not leave stale group overrides in the draft.
      const doc=current.doc.clone(), {overrides,text}=plan(), value=doc.getIn(['deployment','defaults','model']);
      for(const [id,model] of overrides)doc.setIn(['deployment','instance_groups',id,'model'],model);
      for(const [id,policy] of pendingPolicies){
        if(!value||value==='YOUR_MODEL_ID'||policy.allowed_model_ids.includes(value))continue;
        const models=policy.allowed_model_ids.map(model=>model==='YOUR_MODEL_ID'?value:model);
        doc.setIn(['model_policies',id,'allowed_model_ids'],[...new Set(models)]);
      }
      current.modelChangeSummary=text;
      return doc;
    };
  }
  async function editHostAccess(){
    if(!await begin('agents.yaml',cordateText("本机执行权限"),cordateText("本机部署")))return;
    const input=el('input');input.type='checkbox';
    input.setAttribute('aria-label',cordateText("允许本机完全放开执行"));
    input.checked=draft.doc.getIn(['deployment','allow_host_environment'])===true;
    const label=el('label','setting-check');
    label.append(input,document.createTextNode(cordateText("允许本机完全放开执行")));
    fields.append(label,el('p','settings-hint',
      cordateText("开启后，设为「完全放开」的实例组可使用运行端原生 shell、文件和网络工具，并访问本节点进程账户可访问的资源。此开关只影响本机，不会随共同配置发布。")));
    input.onchange=()=>{
      if(input.checked)draft.doc.setIn(['deployment','allow_host_environment'],true);
      else remove(['deployment','allow_host_environment']);
      touch();
    };
  }
  function publicationChoice(){
    if(!mayPublish())return;
    $('settings-scope').hidden=false;
    setFileScope('local');
  }
  function setFileScope(scope){
    draft.policy=scope;
    $('settings-save-scope').value=scope;
    $('settings-submit').textContent=scope==='publish'?cordateText("发布共同配置"):cordateText("保存到本节点");
  }
  $('settings-save-scope').onchange=()=>{
    setFileScope($('settings-save-scope').value);
    $('settings-feedback').textContent=draft.policy==='publish'?cordateText("发布后由成员节点确认。"):cordateText("更改仅保存在当前节点。");
  };
  async function editSyncMode(){
    if(!await begin('agents.yaml',cordateText("共享材料同步"),cordateText("项目共同配置")))return;
    const path=['project','network','mode'];
    const choice=selectInput(cordateText("同步模式"),path,[['centralized',cordateText("中心化同步")],['decentralized',cordateText("非中心化同步")]]);
    choice.value=draft.doc.getIn(path)||'centralized';
    if(draft.doc.getIn(['project','master_node_id'])===null){
      fields.append(el('p','muted',cordateText("切换到中心化时，初始节点将担任项目主节点。")));
      draft.prepare=()=>{if(choice.value==='centralized')draft.doc.setIn(['project','master_node_id'],draft.doc.getIn(['project','network','initial_node_id']));};
    }
    commonAction();
  }
  async function editExecutor(id){
    if(!await begin('agents.yaml',kindNames[snapshot.root.executors[id].kind]||id,cordateText("执行端 · ")+id))return;
    const e=snapshot.root.executors[id],p=['executors',id];
    if(e.kind==='codex')selectInput(cordateText("通信协议"),[...p,'options','protocol'],[['',cordateText("默认协议")],['app_server','App Server'],['exec','Exec']]);
    if(e.kind==='deepseek_harness'){
      textInput(cordateText("服务地址"),[...p,'base_url'],{placeholder:cordateText("使用执行端默认地址")});
      textInput(cordateText("API 密钥环境变量名"),[...p,'api_key_env'],{placeholder:cordateText("使用执行端默认变量名")});
    }
    if(['codex','claude','deepseek_harness'].includes(e.kind))textInput(cordateText("可执行程序"),[...p,'command'],{placeholder:cordateText("使用执行端默认程序")});
    if(!fields.childElementCount)fields.append(el('p','settings-empty',cordateText("此执行端使用框架默认设置。")));
  }
  async function addGroup(){
    if(!await begin('agents.yaml',cordateText("添加实例组"),cordateText("本机部署")))return;
    $('settings-submit').hidden=true;
    fields.append(el('p','group-picker-hint',cordateText("选择角色和参考组。新组沿用参考组的可调参数，初始运行容量为 0。")));
    const choices=el('div','group-source-list');fields.append(choices);
    for(const [role,entries] of groupsByRole()){
      const section=el('section','group-source-row'),options=el('div','group-source-options');
      section.append(el('h3','',labelRole(role)),options);choices.append(section);
      for(const [sourceId,source] of entries.length?entries:[[null,null]]){
        const choose=button(sourceId||cordateText("使用角色默认值"),()=>{
          const id=nextGroupId(role,entries.length);
          fields.replaceChildren();
          $('settings-context').textContent=[labelRole(role),sourceId?cordateText("参考组 · ")+sourceId:cordateText("角色默认值")].join(' / ');
          initializeGroup(id,inactiveGroup(role,source));
        });
        choose.setAttribute('aria-label',labelRole(role)+' · '+choose.textContent);
        options.append(choose);
      }
    }
  }
  function initializeGroup(id,g){
    const edit=draft,path=['deployment','instance_groups'],groups=snapshot.root.deployment.instance_groups;
    edit.doc.setIn([...path,id],edit.doc.createNode(g));
    const name=el('input');name.value=id;name.required=true;name.maxLength=128;
    field(cordateText("实例组标识"),name,cordateText("须以英文字母或数字开头，只可使用英文字母、数字、点、短横线和下划线。"));
    name.oninput=()=>{
      const key=name.value.trim();
      name.setCustomValidity(!validSchemeName(key)?cordateText("请输入有效的实例组标识。"):
        Object.hasOwn(groups,key)?cordateText("此实例组标识已存在。"):'');
      touch();
    };
    edit.documentForSave=()=>{
      const key=name.value.trim();
      if(key===id)return edit.doc;
      const doc=edit.doc.clone(),group=doc.getIn([...path,id],true);
      doc.deleteIn([...path,id]);doc.setIn([...path,key],group);return doc;
    };
    groupFields(id,g);
    $('settings-submit').hidden=false;
    $('settings-submit').textContent=cordateText("保存实例组");
    touch();name.focus();
  }
  async function editGroup(id,g,configured){
    if(!await begin('agents.yaml',cordateText("编辑实例组"),labelRole(g.character)+' / '+id))return;
    if(configured)groupFields(id,g);
    else initializeGroup(id,g);
  }
  function runtimeLimit(parent,title,path,inherited,unit,unlimited=false,{inherits=true}={}){
    const value=draft.doc.getIn(path);
    const placeholder=inherits?cordateText("继承角色 · ")+(inherited==null?cordateText("无上限"):inherited+' '+unit):cordateText("留空 · 不限");
    const input=textInput(title,path,{type:'number',min:1,placeholder});
    parent.append(input.closest('label'));
    if(!unlimited||(inherited==null&&value!==null))return;
    const checkbox=el('input');checkbox.type='checkbox';checkbox.checked=value===null;
    const label=el('label','setting-check');
    checkbox.setAttribute('aria-label',title+cordateText("设为不限"));
    label.append(checkbox,document.createTextNode(cordateText("设为不限")));parent.append(label);
    const showUnlimited=()=>{input.disabled=checkbox.checked;input.placeholder=checkbox.checked?cordateText("无上限"):placeholder;};
    showUnlimited();
    checkbox.onchange=()=>{
      showUnlimited();input.value='';
      if(checkbox.checked)draft.doc.setIn(path,null);else remove(path);
      touch();
    };
  }
  function runtimeInterval(parent,title,path,inherited){
    const placeholder=inherited!=null&&inherited>0
      ?cordateText("继承角色 · ")+inherited+cordateText(" 秒")
      :cordateText("继承角色 · 不等待");
    const input=textInput(title,path,{type:'number',min:0,placeholder,
      hint:cordateText("0 表示不等待；留空继承角色。")});
    parent.append(input.closest('label'));
  }
  function runtimeDailyAt(parent,title,path,inherited){
    const raw=draft.doc.getIn(path);
    const inheritedText=Array.isArray(inherited)?inherited.join(', '):(inherited||'');
    const input=el('input');input.type='text';
    input.value=Array.isArray(raw)?raw.join(', '):(raw??'');
    input.placeholder=inheritedText?cordateText("继承角色 · ")+inheritedText:cordateText("继承角色 · 不定时");
    const label=field(title,input,cordateText("每天的执行节点本地时间（HH:MM），多个用逗号分隔；留空继承角色。"));
    input.oninput=()=>{
      const values=input.value.split(/[,，\s]+/).map(item=>item.trim()).filter(Boolean);
      if(!values.length)remove(path);
      else draft.doc.setIn(path,values.length===1?values[0]:values);
      touch();
    };
    parent.append(label);
  }
  function runtimeTimezone(parent,title,path,inherited){
    const placeholder=inherited?cordateText("继承角色 · ")+inherited:cordateText("继承角色 · 本机时区");
    const input=textInput(title,path,{placeholder,
      hint:cordateText("IANA 时区名，例如 Asia/Shanghai；留空按执行节点本机时区。")});
    parent.append(input.closest('label'));
  }
  function runtimeEnvironment(parent,path,inherited){
    const allowed=snapshot.root.deployment.allow_host_environment===true;
    const value=draft.doc.getIn(path)||'';
    const select=el('select');
    select.add(new Option(cordateText("继承角色 · ")+(inherited==='host'?cordateText("完全放开"):cordateText("受限")),''));
    select.add(new Option(cordateText("受限（仅 Cordate 工具）"),'isolated'));
    select.add(new Option(cordateText("完全放开（本机原生工具与网络）"),'host'));
    select.value=value;
    const warning=el('p','settings-hint settings-warning');warning.setAttribute('role','status');
    const label=field(cordateText("运行环境"),select,cordateText("实例组可覆盖角色的运行环境。"));
    parent.append(label,warning);
    const sync=()=>{
      const effective=select.value||inherited||'isolated';
      warning.hidden=effective!=='host';
      warning.textContent=effective!=='host'?'':allowed
        ?cordateText("本运行组可使用运行端原生 shell、文件和网络工具，并访问本机进程账户可访问的资源。")
        :cordateText("完全放开尚未在本机启用；请先在「本机执行权限」中允许，否则运行前会被拒绝。");
    };
    select.onchange=()=>{
      if(select.value)draft.doc.setIn(path,select.value);else remove(path);
      sync();touch();
    };
    sync();
  }
  function executionFields(path,g,role,restore){
    const execution=inheritedExecution(g,role);
    const mode={single_round:cordateText("单轮循环"),goal:'Goal',flow:'Flow'}[execution.mode]||execution.mode;
    const flowName=execution.flow&&(snapshot.flow_names?.[execution.flow]||execution.flow);
    const session=execution.mode==='flow'?cordateText("会话按流程步骤设置"):
      execution.session?.action==='resume'?cordateText("续接上一轮会话"):cordateText("每轮新建会话");
    const group=el('fieldset','group-run-settings');
    group.append(el('legend','',cordateText("运行方式")),el('p','group-run-context',
      [execution.legacy?cordateText("历史实例组覆盖"):cordateText("角色设定"),mode,execution.mode==='flow'?flowName:null,session].filter(Boolean).join(' · ')));
    fields.append(group);
    if(execution.legacy){
      const action=button(cordateText("恢复角色设定"),restore,'settings-small-action');
      action.classList.add('group-run-restore');group.append(action);
    }
    const run=[...path,'execution'];
    runtimeEnvironment(group,[...run,'environment'],execution.environment||'isolated');
    if(execution.mode==='goal')runtimeLimit(group,cordateText("Goal 时长（秒）"),[...run,'goal_duration_seconds'],execution.goal_duration_seconds,cordateText("秒"),false,
      {inherits:execution.inheritsGoalDuration});
    runtimeLimit(group,cordateText("最多运行轮次"),[...run,'loop','max_cycles'],execution.loop?.max_cycles,cordateText("轮"),true);
    runtimeInterval(group,cordateText("循环间隔（秒）"),[...run,'loop','interval_seconds'],execution.loop?.interval_seconds);
    runtimeDailyAt(group,cordateText("每日定时（本地时间）"),[...run,'loop','daily_at'],execution.loop?.daily_at);
    runtimeTimezone(group,cordateText("定时所用时区"),[...run,'loop','timezone'],execution.loop?.timezone);
  }
  function groupFields(id,g){
    const path=['deployment','instance_groups',id],dep=snapshot.root.deployment,r=snapshot.roles[g.character];
    const capacity=Object.hasOwn(g,'count')?'count':'max_concurrent';
    textInput(capacity==='count'?cordateText("常驻实例数量"):cordateText("触发并发上限"),[...path,capacity],{type:'number',required:capacity==='count',emptyAsNull:capacity==='max_concurrent',placeholder:capacity==='count'?'':cordateText("无上限"),stepper:true,hint:capacity==='count'?cordateText("设为 0 时不分配常驻实例。"):cordateText("留空表示并发不限，0 表示本节点不承接。")});
    const claimable=el('select');
    for(const [value,label] of [['',cordateText("默认（按实例组类型）")],['true',cordateText("允许")],['false',cordateText("不允许")]]){
      const option=el('option','',label);option.value=value;claimable.append(option);
    }
    claimable.value=Object.hasOwn(g,'claimable')?String(g.claimable):'';
    field(cordateText("被动认领"),claimable,cordateText("常驻组默认允许、触发并发组默认不允许；可显式覆盖。"));
    claimable.onchange=()=>{
      if(claimable.value==='')remove([...path,'claimable']);
      else draft.doc.setIn([...path,'claimable'],claimable.value==='true');
      touch();
    };
    executionFields(path,g,r,()=>{
      for(const key of legacyExecutionKeys)remove([...path,'execution',key]);
      if(roleExecution(r).mode!=='goal'){
        const original=g.execution||{},duration=[...path,'execution','goal_duration_seconds'];
        if(Object.hasOwn(original,'goal_duration_seconds'))draft.doc.setIn(duration,original.goal_duration_seconds);
        else remove(duration);
      }
      const group=draft.doc.toJS().deployment.instance_groups[id];
      fields.replaceChildren();groupFields(id,group);touch();
      const context=fields.querySelector('.group-run-context');
      context.tabIndex=-1;context.focus({preventScroll:true});
    });
    const inheritedExecutor=r.executor||dep.defaults?.executor||soleExecutor();
    const flow=groupFlow(g),steps=flow?snapshot.flows[flow]?.steps||[]:[];
    runtimeFields(path,inheritedExecutor,{
      modelTitle:cordateText("使用模型"),allowedModels:allowedModels(r),inheritModel:()=>r.model||dep.defaults?.model,
      checkInheritedModel:!steps.length||steps.some(s=>!s.model),
      modelHint:()=>cordateText("继承：")+(r.model||dep.defaults?.model||cordateText("未设置")),
      effortHint:()=>r.reasoning_effort||dep.defaults?.reasoning_effort?cordateText("继承：")+(r.reasoning_effort||dep.defaults.reasoning_effort):''});
  }
  function mayPublish(){
    return Boolean(snapshot?.access?.can_publish_common ?? lastStatus?.network?.can_publish_common);
  }
  function commonAction(){
    const networked=Boolean(lastStatus.network);
    const allowed=!networked||mayPublish();
    draft.policy=networked?'publish':'local';
    if(!allowed){
      fields.inert=true;
      $('settings-feedback').textContent=cordateText("共同规则由主节点发布。");
    }else if(networked){
      $('settings-submit').textContent=cordateText("发布共同配置");
      $('settings-feedback').textContent=cordateText("发布后由项目成员确认。");
    }
  }
  form.onsubmit=async event=>{
    event.preventDefault();
    if(!draft||saving||!form.reportValidity())return;
    const edit=draft;
    try{
      edit.prepare?.();
      const doc=edit.documentForSave?.()||edit.doc;
      const content=doc.toString({lineWidth:0});
      if(JSON.stringify(doc.toJS())===JSON.stringify(yamlDoc(edit.source).toJS())){
        closeEditor();return;
      }
      saving=true;
      $('settings-submit').disabled=true;$('settings-cancel').disabled=true;$('settings-x').disabled=true;
      fields.inert=true;$('settings-feedback').textContent=cordateText("正在校验完整配置…");
      const files={[edit.path]:content}, publish=edit.policy==='publish';
      await edit.addExecutor?.(files);
      const result=await saveConfiguration(publish?'/api/config/publish':'/api/config',
        {expected_version:edit.version,files},publish?null:()=>matchesSavedFiles(files));
      draft=null;dialog.close();snapshot=null;
      if(publish)resetPublicationList();
      let message=publish?cordateText("共同配置已确认。"):cordateText("配置已保存");
      if(result.status==='matches_current')message=cordateText("已核对当前配置，文件内容与此次修改一致。");
      if(result.status==='pending'){
        message=cordateText("共同配置已提交，正在等待确认。操作编号 ")+result.operation_id;
        navigate('config/publications');
      }
      if(edit.modelChangeSummary && result.status!=='pending')message+=cordateText("。{changes}",{changes:edit.modelChangeSummary});
      try{await refresh();if(currentPage==='overview')await showOverview();else if(currentPage==='config')await openRoute();}
      catch{message+=cordateText(" 暂时无法刷新页面。");}
      notice(message);
    }catch(error){
      const key=error.code||'';
      const help={version_conflict:cordateText("配置已有新版本。请复制需要保留的修改，关闭编辑器并刷新后重试。"),common_config_change:cordateText("这项修改涉及共同配置，需由主节点发布。"),placement_forbidden:cordateText("此角色只允许在项目指定的执行节点运行。"),identity_change:cordateText("运行中的项目或节点标识不能更改。"),restart_required:cordateText("这项修改需要重启节点。")};
      const detail=error.details?.path;
      if(key==='model_forbidden'&&detail){
        const g=snapshot?.root?.deployment?.instance_groups?.[detail];
        const allowed=error.details.allowed_model_ids||allowedModels(snapshot?.roles?.[g?.character]);
        if(allowed)help[key]=detail+cordateText(" 受角色模型策略限制。")+allowedText(allowed);
      }
      let msg=(help[key]||error.message)+(detail&&!(help[key]&&key==='model_forbidden')?' · '+detail:'');
      if(key==='common_config_change' && mayPublish() && !$('settings-scope').hidden){
        setFileScope('publish');
        msg=cordateText("这项更改涉及共同规则。点击“发布共同配置”后，成员节点将确认更新。");
      }else if(key==='no_common_change' && !$('settings-scope').hidden){
        setFileScope('local');
        msg=cordateText("这项更改仅影响本机。点击“保存到本节点”即可保存。");
      }
      if(error.operationId)msg+=cordateText(" 操作编号 ")+error.operationId;
      if(dialog.open){$('settings-feedback').textContent=msg;$('settings-submit').disabled=false;}
      else notice(msg,true);
    }finally{
      saving=false;fields.inert=false;$('settings-x').disabled=false;$('settings-cancel').disabled=false;
    }
  };
  return {openRoute,editTopic,drawTabs,retryLoad};
})();
