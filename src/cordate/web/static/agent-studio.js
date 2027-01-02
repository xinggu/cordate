'use strict';

// The draft edits ordinary source documents. Untouched files stay byte-for-byte in the base scheme.
const agentStudio=(()=>{
  const i18n=globalThis.CordateI18n;
  const t=i18n?.t??((source,values)=>values?source.replace(/\{(\w+)\}/g,(match,key)=>values[key]??match):source);
  const templateName=item=>i18n?.templateName?.(item)??item.name;
  const english=i18n?.locale()==='en',listSeparator=english?', ':'、';
  const sentences=parts=>parts.join(english?'. ':'。')+(english?'.':'。');
  const quoteName=name=>english?'“'+name+'”':'「'+name+'」';
  const apiRoot='/api/agent-profiles', storeKey='cordate-profile-draft-v1';
  const roleOutline=['输入材料','执行任务','执行方法','产出与完成条件','约束'].map(name=>'## '+name+'\n\n').join('\n');
  const catalog={templates:[],profiles:[]};
  const sections=new Map();
  const editedIdentifiers=new Map();
  const identifierLabels={characters:t('角色标识'),states:t('材料标识'),flows:t('Flow 标识'),steps:t('步骤标识')};
  const previewCache=new WeakMap(),previewChoice=new Map();
  let source, docs, rights, attachments={}, base='blank', tab='create', loading=0, busy=false;
  let renderedObject=null, creatingFolder=false, onMaterialCreated=null;
  let editing='role', workspacePanel='objects', association=null, dirty=false;
  let selectedRole='',selectedState='',selectedFlow='',selectedRule='', useProfile, taskKey;
  let flowReturn=null, activeFlowStep=null;
  let saveKey, lastSaved, loaded=false, saveTimer, pendingSave;
  let editingExisting=false, saveRevision=false, titleEditing=false;
  let startSelection=null,startGeneration=0,startSaving=false;
  const uid=()=>crypto.randomUUID().replaceAll('-','');
  const clone=structuredClone;
  const root=()=>docs['agents.yaml'];
  const groups=()=>root().deployment.instance_groups;
  const idOf=path=>path.split('/').at(-1).replace(/\.ya?ml$/,'');
  const paths=dir=>Object.keys(docs).filter(p=>p.startsWith(dir+'/')&&/\.ya?ml$/.test(p));
  const ids=dir=>paths(dir).map(idOf);
  const doc=(dir,id)=>docs[paths(dir).find(p=>idOf(p)===id)];
  const nameOf=(dir,id)=>{
    const path=paths(dir).find(p=>idOf(p)===id);
    const authored=docs[path]&&Object.hasOwn(docs[path],'name')?docs[path].name:source.authoredLabels?.[path]?.name;
    return (typeof authored==='string'?authored.trim():'')||
      (dir==='states'&&id===messageMaterial?'本机私信':dir==='states'&&docs[path]?.kind==='project_goal'?'项目目标':id);
  };
  const method=id=>doc('characters',id)?.prompt||'prompts/'+id+'.md';
  function writeMethod(id, text){
    const role=doc('characters',id),path=method(id);
    const shared=roleList().some(other=>other!==id&&method(other)===path)||
      Object.values(groups()).some(g=>g.prompt===path)||
      flowList().some(f=>doc('flows',f).steps.some(step=>step.prompt===path));
    if(shared){
      let target='prompts/'+id+'-method.md',n=1;
      while(Object.hasOwn(docs,target))target='prompts/'+id+'-method-'+(++n)+'.md';
      role.prompt=target;
    }
    docs[method(id)]=text;
  }
  const roleList=()=>ids('characters'),stateList=()=>ids('states'),flowList=()=>ids('flows');
  const projectGoal=()=>stateList().find(id=>doc('states',id).kind==='project_goal');
  const materialList=()=>stateList().filter(id=>doc('states',id).kind!=='project_goal');
  const kinds={project_goal:t('项目目标状态'),list:t('列表'),graph:t('图谱'),message_board:t('留言板'),document:t('文档'),folder:t('文件夹'),other:t('其他')};
  const hasStatusWorkflow=material=>material.kind==='project_goal'||Boolean(material.proposal);
  const fileKind=kind=>kind==='folder'||kind==='other';
  function enableFileTools(){
    for(const tool of ['shared.read','shared.write'])if(!source.tools.includes(tool))source.tools.push(tool);
  }
  const same=(a,b)=>JSON.stringify(a)===JSON.stringify(b);
  function gen(prefix,keys){let i=1;while(keys.includes(prefix+'_'+i))i++;return prefix+'_'+i;}
  function button(label,action,cls='quiet'){
    const b=el('button',cls,label);b.type='button';b.onclick=()=>act(action);return b;
  }
  function field(parent,title,control){
    control.setAttribute('aria-label',title);
    const label=el('label','',title);label.append(control);parent.append(label);return control;
  }
  function input(parent,title,value,action,{multi=false,type='text',min,placeholder}={}){
    const control=el(multi?'textarea':'input');
    if(!multi)control.type=type;else control.rows=3;
    if(min!=null){control.min=min;control.step=1;}
    if(placeholder)control.placeholder=placeholder;
    control.value=value??'';
    control.oninput=()=>{action(type==='number'&&control.value!==''?control.valueAsNumber:control.value);changed();};
    return field(parent,title,control);
  }
  function dailyAtText(value){
    return Array.isArray(value)?value.join(', '):(typeof value==='string'?value:'');
  }
  function parseDailyAt(value){
    const items=String(value||'').split(/[,，\s]+/).map(item=>item.trim()).filter(Boolean);
    return items.length?items.length===1?items[0]:items:'';
  }
  function select(parent,title,value,options,action){
    const s=el('select');for(const [id,label] of options){const o=el('option','',label);o.value=id;s.append(o);}
    s.value=value??'';s.onchange=()=>{action(s.value);changed();};return field(parent,title,s);
  }
  function tick(title,checked,action){
    const c=el('input');c.type='checkbox';c.checked=checked;c.setAttribute('aria-label',title);
    c.onchange=()=>{action(c.checked);changed();};return c;
  }
  function set(object,key,value){if(value==='')delete object[key];else object[key]=value;}
  function pair(parent){const g=el('div','studio-grid');parent.append(g);return g;}
  function bar(parent,dir,list,id,choose,add,label){
    const row=el('div','studio-subhead'),s=el('select');s.setAttribute('aria-label',label);
    list.forEach(key=>{const o=el('option','',dir?nameOf(dir,key):key);o.value=key;s.append(o);});
    s.value=id;s.onchange=()=>{choose(s.value);redraw();};row.append(s,button(t('添加{label}',{label}),()=>{add();changed();redraw();}));parent.append(row);
  }
  function differences(){
    const patches={}, switches={};
    for(const path of new Set([...Object.keys(source.documents),...Object.keys(docs)])){
      if(!same(docs[path],source.documents[path]))patches[path]=docs[path]==null?null:authoredDraft(path);
    }
    for(const [id,bits] of Object.entries(rights)){
      const path=paths('characters').find(p=>idOf(p)===id);
      // A detailed permission can be edited and then switched off again.
      // Always apply the visible switches over changes to the native permission document.
      if(!same(bits,source.permissions[id])||!same(docs[path]?.permissions,source.documents[path]?.permissions))switches[id]=bits;
    }
    return {documents:patches,permissions:switches,attachments};
  }
  function editorSource(view){
    view.authoredLabels={};
    for(const [path,document] of Object.entries(view.documents)){
      if(!/^(states|characters|flows)\//.test(path))continue;
      view.authoredLabels[path]={name:document.name,steps:{}};
      delete document.name;
      if(path.startsWith('flows/'))for(const step of document.steps){
        if(step.name)view.authoredLabels[path].steps[step.id]=step.name;
        delete step.name;
      }
    }
    return view;
  }
  function renameRequests(){
    const names={steps:Object.create(null)};
    for(const kind of ['states','characters','flows']){
      names[kind]=Object.create(null);
      for(const id of ids(kind)){
        const value=identifierValue(kind,id);
        if(value!==id)names[kind][id]=value;
        if(kind==='flows'){
          const renamed=Object.create(null);
          for(const step of doc(kind,id).steps){
            const value=identifierValue('steps',id,step.id);
            if(value!==step.id)renamed[step.id]=value;
          }
          if(Object.keys(renamed).length)names.steps[id]=renamed;
        }
      }
    }
    return names;
  }
  function identifierKey(kind,id,step){return [kind,id,step].filter(Boolean).join('/');}
  function identifierValue(kind,id,step){return editedIdentifiers.get(identifierKey(kind,id,step))??step??id;}
  function identifierError(kind,id,step){
    const original=step??id,value=identifierValue(kind,id,step);
    if(value===original)return '';
    if(!validSchemeName(value))return t('标识须以英文字母或数字开头，只可包含英文字母、数字、下划线、点和短横线，最多 128 个字符。');
    if(kind!=='steps'&&new TextEncoder().encode(value+'.yaml').length>255)return t('标识超过文件名长度限制。');
    if(kind==='states'&&value==='shared_files')return t('shared_files 是内置共享文件夹的固定标识。');
    const keys=step?doc('flows',id).steps.map(item=>item.id):ids(kind);
    if(keys.some(key=>key!==original&&identifierValue(kind,step?id:key,step?key:undefined).toLowerCase()===value.toLowerCase())){
      return t('已有同类对象使用这个标识。');
    }
    return '';
  }
  function identifierControl(parent,kind,id,step){
    if(kind==='states'&&(id==='shared_files'||id===messageMaterial&&messagesReady()))return;
    const key=identifierKey(kind,id,step),label=identifierLabels[kind];
    const group=el('div','studio-identifier');parent.append(group);
    const name=input(group,label,identifierValue(kind,id,step),value=>{
      if(value===(step??id))editedIdentifiers.delete(key);else editedIdentifiers.set(key,value);
      paint();
    });
    attachNameFeedback(name,'identifier-'+kind);
    group.append(el('p','studio-hint',t('供配置和工具引用；只能用英文字母、数字及 _ . -，须以英文字母或数字开头，不能有空格，保存时同步更新已知引用。')));
    const paint=()=>setNameIssue(name,identifierError(kind,id,step));
    paint();
  }
  function attachNameFeedback(control,key){
    const feedback=el('small','studio-name-feedback');
    feedback.id='studio-name-feedback-'+key;feedback.setAttribute('aria-live','polite');
    control.setAttribute('aria-describedby',feedback.id);control.after(feedback);
  }
  function setNameIssue(control,message){
    const feedback=globalThis.document?.getElementById?.(control.getAttribute('aria-describedby'))||control.nextElementSibling;
    if(feedback)feedback.textContent=message;
    if(message)control.setAttribute('aria-invalid','true');else control.removeAttribute('aria-invalid');
  }
  function objectNameControl(parent,label,value,object,key,update,placeholder){
    const control=input(parent,label,value??'',name=>{
      object.name=name;
      update?.();
    });
    control.maxLength=120;
    if(control.parentElement?.firstChild?.nodeType===3)control.parentElement.firstChild.textContent=label+t('（选填）');
    if(placeholder)control.placeholder=t('不填则使用标识：{id}',{id:placeholder});
    attachNameFeedback(control,key);
    return control;
  }
  function draftNameIssue(){
    for(const [kind,id,step] of [...editedIdentifiers.keys()].map(key=>key.split('/'))){
      if(step?!doc('flows',id)?.steps.some(item=>item.id===step):!ids(kind).includes(id))continue;
      const message=identifierError(kind,id,step);
      if(message)return {issue:{kind:kind==='characters'?'role':kind==='states'?'material':'flow',id,step,field:'identifier'},message};
    }
  }
  function persist(){
    if(!source||lastSaved)return;
    try{
      const draft=pendingSave?.changes||differences(),unsaved=dirty||Boolean(pendingSave);
      sessionStorage.setItem(storeKey,JSON.stringify({name:pendingSave?.name??$('studio-name').value,base,version:source.version,
        ...draft,identifier_edits:[...editedIdentifiers],request_id:saveKey,editing,workspacePanel,editingExisting,selectedRole,selectedState,selectedFlow,dirty:unsaved,
        pending_save:pendingSave?.receipt}));
      $('studio-draft').textContent=unsaved?t('草稿已暂存'):'';
    }
    catch{$('studio-feedback').textContent=t('浏览器无法暂存这份草稿，关闭页面前请保存智能体配置。');}
  }
  function rememberSave(requestId, name, revision, renames, changes){
    pendingSave={name,changes,receipt:{request_id:requestId,target:revision?base:'user:'+requestId,
      selectedRole:renames.characters[selectedRole]||selectedRole,
      selectedState:renames.states[selectedState]||selectedState,
      selectedFlow:renames.flows[selectedFlow]||selectedFlow}};
    clearTimeout(saveTimer);persist();
  }
  function storedDraft(){
    try{return JSON.parse(sessionStorage.getItem(storeKey));}catch{return null;}
  }
  function changed(){
    dirty=true;lastSaved=null;pendingSave=null;saveKey=uid();$('studio-saved').hidden=true;$('studio-feedback').textContent='';
    summary();clearTimeout(saveTimer);saveTimer=setTimeout(persist,180);
  }
  function summary(){
    if(!docs)return;
    renderObjectPicker();
    const isRole=editing==='role', id=isRole?selectedRole:selectedState;
    if(!id)return;
    const active=$(isRole?'studio-role-list':'studio-material-list').querySelector('[aria-current]');
    if(active)labelOutlineItem(active,editing,id);
    const preview=$('studio-behavior');
    if(preview)preview.textContent=behavior(id);
  }
  const triggeredBy=id=>Object.entries(root().triggers||{}).filter(([,rule])=>Object.hasOwn(rule.roles,id));
  const groupsFor=id=>Object.entries(groups()).filter(([,group])=>group.character===id);
  const linked=(id,side)=>stateList().filter(m=>rights[id]?.[m]?.[side]);
  const materialNames=keys=>keys.map(m=>quoteName(nameOf('states',m))).join(listSeparator);
  function behavior(id){
    const triggers=triggeredBy(id), gs=groupsFor(id);
    const parts=[], resident=gs.some(([,g])=>g.count>0);
    if(resident)parts.push(t('常驻运行'));
    if(triggers.length)parts.push(t('{activation}。接手条件为{conditions}',{activation:resident?t('也可接手'):t('收到任务后才启动'),conditions:triggers.map(([,rule])=>quoteName(taskHandoffCondition(rule,nameOf('states',rule.material)))).join(listSeparator)}));
    if(!parts.length)parts.push(t('尚未在本机安排运行'));
    const read=linked(id,'read').filter(m=>!triggers.some(([,rule])=>rule.material===m)), write=linked(id,'write');
    if(messagesReady()&&canReceiveMessage(id))parts.push(t('获准接收本机私信'));
    if(messagesReady()&&canSendMessage(id))parts.push(t('可发送本机私信'));
    const scientificRead=messagesReady()?read.filter(m=>m!==messageMaterial):read;
    if(scientificRead.length)parts.push(t('可读取{materials}',{materials:materialNames(scientificRead)}));
    const candidates=linked(id,'propose');if(candidates.length)parts.push(t('可向{materials}提交提案',{materials:materialNames(candidates)}));
    for(const m of write){
      if(m===messageMaterial&&messagesReady())continue;
      const actions=writeActions(id,m);
      if(boundConclusionOnly(id,m))parts.push(t('仅可为「{material}」中的本次任务提交结论',{material:nameOf('states',m)}));
      else if(actions.length===1&&actions[0]==='append')parts.push(t('可向「{material}」追加记录',{material:nameOf('states',m)}));
      else if(actions.length)parts.push(t('在「{material}」中可执行{actions}',{material:nameOf('states',m),actions:actions.map(a=>boardLabels[a]||actionLabels[a]).join(listSeparator)}));
    }
    return english?nameOf('characters',id)+': '+sentences(parts):nameOf('characters',id)+parts.join('，')+'。';
  }
  function section(key,title,paint){
    const fold=el('details','panel studio-section'),head=el('summary','',title);
    const body=el('div','studio-section-body');fold.append(head,body);
    sections.set(key,{fold,body,paint});
    fold.ontoggle=()=>{if(fold.open&&docs){body.replaceChildren();paint(body);}};
    $('studio-options').append(fold);
  }
  function foldout(parent,title){
    const fold=el('details','guide-details');fold.dataset.section=title.split(' · ')[0];
    fold.append(el('summary','',title));const body=el('div','guide-details-body');
    fold.append(body);parent.append(fold);return body;
  }
  function choose(kind,id,focus=false){
    editing=kind;
    if(kind==='role')selectedRole=id;else selectedState=id;
    if(tab==='flows'||workspacePanel!=='objects')showWorkspacePanel('objects',{repaint:false});
    redraw();
    const field=$('studio-editor').querySelector('input');
    if(field){field.focus({preventScroll:!focus});if(focus)field.select();}
  }
  function labelOutlineItem(b,kind,id){
    const role=kind==='role', name=nameOf(role?'characters':'states',id);
    if(b.getAttribute('aria-label')===name)return;
    b.setAttribute('aria-label',name);
    b.replaceChildren(el('span','',name));
    b.removeAttribute('aria-describedby');
  }
  function outline(kind,ids){
    const role=kind==='role', list=$(role?'studio-role-list':'studio-material-list');
    list.replaceChildren();
    const ordered=role?ids:ids.filter(id=>!doc('states',id).folder).flatMap(id=>[id,...ids.filter(child=>doc('states',child).folder===id)]);
    for(const id of ordered){
      const b=button('',()=>choose(kind,id),'outline-item');
      labelOutlineItem(b,kind,id);
      if(!role){
        const material=doc('states',id);
        if(material.folder)b.classList.add('outline-material-child');
        if(fileKind(material.kind))b.append(el('small','outline-material-kind',
          material.kind==='other'?t('其他'):material.scope==='node_private'?t('本机文件夹'):t('共享文件夹')));
      }
      if(editing===kind&&id===(role?selectedRole:selectedState))b.setAttribute('aria-current','true');
      list.append(b);
    }
    if(!ids.length)list.append(el('p','studio-hint',role?t('还没有角色'):t('还没有材料')));
  }
  function renderObjectPicker(){
    const picker=$('studio-object-select');
    picker.replaceChildren();
    const goal=projectGoal();
    for(const [kind,dir,label,keys] of [
      ['role','characters',t('角色'),roleList()],
      ['material','states',t('材料'),goal?[...materialList(),goal]:materialList()],
    ]){
      if(!keys.length)continue;
      const group=el('optgroup');group.label=label;
      for(const key of keys)group.append(new Option(nameOf(dir,key),kind+'/'+key));
      picker.append(group);
    }
    picker.value=editing+'/'+(editing==='role'?selectedRole:selectedState);
    picker.disabled=!picker.options.length;
    picker.onchange=()=>{
      const [kind,id]=picker.value.split('/');
      choose(kind,id);
    };
  }
  function redraw(){
    if(!docs)return;
    renderWorkspaceNavigation();
    if(tab==='flows'){const host=$('studio-flow-page');host.replaceChildren();flowPanel(host);return;}
    const roles=roleList(), materials=materialList();
    if(!roles.includes(selectedRole))selectedRole=roles[0];
    if(!stateList().includes(selectedState))selectedState=materials[0];
    if(editing==='material'&&!selectedState)editing='role';
    if(editing==='role'&&!selectedRole&&selectedState)editing='material';
    outline('role',roles);outline('material',materials);
    const parent=$('studio-editor');
    const object=editing+'/'+(editing==='role'?selectedRole:selectedState);
    const sameObject=renderedObject===object;
    const opened=sameObject?[...parent.querySelectorAll('details[data-section][open]')].map(f=>f.dataset.section):[];
    const focused=sameObject&&parent.contains(document.activeElement)?document.activeElement.getAttribute('aria-label'):null;
    renderedObject=object;parent.replaceChildren();
    const isRole=editing==='role', id=isRole?selectedRole:selectedState;
    if(id){
      const header=el('header','guide-heading'), fields=el('div','guide-heading-fields');
      const obj=doc(isRole?'characters':'states',id);
      const displayName=nameOf(isRole?'characters':'states',id);
      if(!isRole&&obj.kind==='project_goal'){
        const copy=el('div','guide-heading-copy'),heading=el('h2','',t('项目目标'));heading.tabIndex=-1;copy.append(heading);
        if(displayName!=='项目目标')copy.append(el('p','studio-hint',displayName));
        fields.append(copy);
        identifierControl(fields,'states',id);
      }else{
        identifierControl(fields,isRole?'characters':'states',id);
        const dir=isRole?'characters':'states', path=paths(dir).find(p=>idOf(p)===id);
        const authored=Object.hasOwn(obj,'name')?obj.name:(source.authoredLabels?.[path]?.name??'');
        const initial=!isRole&&id===messageMaterial&&messagesReady()?displayName:authored;
        const name=objectNameControl(fields,isRole?t('角色名称'):t('材料名称'),initial,obj,'object',undefined,id);
        name.classList.add('guide-name');
        if(!isRole&&id===messageMaterial&&messagesReady())name.readOnly=true;
      }
      header.append(fields);
      parent.append(header);
      if(isRole)rolePanel(parent);else materialPanel(parent);
    }
    if(sameObject)for(const fold of parent.querySelectorAll('details[data-section]'))fold.open=opened.includes(fold.dataset.section);
    if(focused)[...parent.querySelectorAll('[aria-label]')].find(e=>e.getAttribute('aria-label')===focused)?.focus({preventScroll:true});
    for(const s of sections.values())if(s.fold.open){s.body.replaceChildren();s.paint(s.body);}
    renderCollaboration();
    if($('studio-messages-dialog').open)renderMessages();
    summary();
  }
  function addRole(starter){
    const used=[...roleList(),...Object.keys(docs).filter(p=>p.startsWith('prompts/')).map(p=>p.slice(8,-3))];
    const stem=starter?.id||'role';
    const id=used.includes(stem)?gen(stem,used):stem;
    const gid=Object.hasOwn(groups(),id)?gen(id,Object.keys(groups())):id;
    docs['characters/'+id+'.yaml']={...(starter?.name?{name:starter.name}:{}),required_assets:['project.yaml'],permissions:{}};
    docs['prompts/'+id+'.md']=starter?.body||'';
    groups()[gid]={character:id,count:1};
    rights[id]={};
    choose('role',id,true);changed();
  }
  let templateRoles=[], selectedStarter=null, templateTarget=null, pickerGeneration=0;
  function selectStarter(row){
    selectedStarter=row;
    $('starter-name').textContent=row?t(row.name):'';
    $('starter-text').textContent=row?.body||'';
    $('starter-use').disabled=!row;
    for(const b of $('starter-list').children)b.setAttribute('aria-pressed',String(b.dataset.id===row?.id));
  }
  function filterStarters(){
    const q=$('starter-search').value.trim().toLowerCase(),category=$('starter-category').value;
    const rows=templateRoles.filter(r=>(!category||category===r.category)&&
      [r.name,r.category,t(r.name),t(r.category),r.body].some(text=>text.toLowerCase().includes(q)));
    const list=$('starter-list');list.replaceChildren();
    for(const r of rows){
      const b=button(t(r.name),()=>selectStarter(r),'starter-option');
      b.dataset.id=r.id;list.append(b);
    }
    $('starter-feedback').textContent=rows.length?'':t('没有匹配的角色。');
    selectStarter(rows.find(r=>r.id===selectedStarter?.id)||rows[0]||null);
  }
  async function openStarters(target=null){
    const generation=++pickerGeneration;
    templateTarget=target;templateRoles=[];selectStarter(null);
    $('starter-list').replaceChildren();$('starter-category').replaceChildren(new Option(t('全部分类'),''));
    $('starter-search').value='';$('starter-blank').hidden=!!target;
    $('starter-use').textContent=target?t('套用到当前角色'):t('添加此角色');
    $('starter-feedback').textContent=t('正在读取角色模板…');
    $('starter-dialog').showModal();$('starter-search').focus();
    try{
      const result=await api(apiRoot+'/role-starters');
      if(generation!==pickerGeneration||!$('starter-dialog').open)return;
      templateRoles=result.items;
      for(const group of new Set(templateRoles.map(r=>r.category)))$('starter-category').add(new Option(t(group),group));
      filterStarters();
    }catch(e){if(generation===pickerGeneration)$('starter-feedback').textContent=t(e.message);}
  }
  $('starter-search').oninput=$('starter-category').onchange=filterStarters;
  $('starter-close').onclick=()=>$('starter-dialog').close();
  $('starter-blank').onclick=()=>{
    $('starter-dialog').close();
    if(templateTarget){choose('role',templateTarget);return;}
    addRole();
  };
  $('starter-use').onclick=()=>{
    if(!selectedStarter)return;
    if(templateTarget){
      const prior=docs[method(templateTarget)]||'';
      if(prior.trim()&&prior.trim()!==roleOutline.trim()&&prior!==selectedStarter.body&&
         !window.confirm(t('用所选模板替换当前角色的工作职责？')))return;
      if(!prior.trim()||prior.trim()===roleOutline.trim())doc('characters',templateTarget).name=selectedStarter.name;
      writeMethod(templateTarget,selectedStarter.body);$('starter-dialog').close();redraw();changed();
    }else{$('starter-dialog').close();addRole(selectedStarter);}
  };
  const boardLabels={start_topic:t('发起主题'),reply:t('在全部开放主题回帖'),reply_assigned:t('仅在任务指定主题回帖'),edit_own:t('更正或撤回自己的帖子'),manage_topics:t('管理主题和隐藏帖子')};
  const actionLabels={append:t('追加'),update:t('更新业务字段'),set_status:t('更新状态'),replace:t('替换'),invalidate:t('作废')};
  function detailed(role){
    const value=role.permissions||{}, keys=Object.keys(value);
    if(!keys.length||keys.some(k=>!['read','write','propose'].includes(k)))return false;
    // Material IDs may themselves be "read" or "write". Match the native loader.
    return keys.some(k=>!stateList().includes(k)||Object.entries(value[k]).some(
      ([side,flag])=>!['read','write','propose'].includes(side)||typeof flag!=='boolean'));
  }
  function limitsFor(id){
    const role=doc('characters',id);
    if(detailed(role))return role.permissions;
    if(typeof role.permission_limits==='string')return source.preset_limits?.[id]||{};
    return role.permission_limits||{};
  }
  function editLimits(id){
    const role=doc('characters',id);
    if(detailed(role))return role.permissions;
    if(typeof role.permission_limits==='string'){
      if(!source.preset_limits?.[id])throw Error(t('请重新加载工作台以读取起始配置的权限约束。'));
      role.permission_limits=clone(limitsFor(id));
    }
    return role.permission_limits??={};
  }
  function writeActions(id,m){
    return limitsFor(id).write?.[m]?.actions??source.write_actions?.[id]?.[m]??Object.keys(actionLabels).filter(a=>a!=='update');
  }
  function boundConclusionOnly(id,material){
    return limitsFor(id).write?.[material]?.records==='bound_record'&&
      same(writeActions(id,material),['set_status']);
  }
  const permissionLabel = {read:t('读取'), write:t('写入'), propose:t('提案')};
  function enableProposals(material){
    ensureProposalSchema(doc('states',material));
  }
  function ensureProposalSchema(s){
    if(s.proposal)return;
    const values=s.status_values??=[];
    const distinct=base=>{let name=base;for(let i=2;values.includes(name);i++)name=base+'_'+i;values.push(name);return name;};
    const accepted=s.initial_status??=distinct('accepted');
    const pending=distinct('pending_review'), returned=distinct('needs_revision');
    s.proposal={pending,returned:[returned]};
    (s.status_transitions??=[]).push({from:[pending],to:accepted},{from:[pending],to:returned});
  }
  function setGrant(id,m,side,on){
    const material=doc('states',m);
    if(!on&&side==='read'&&triggeredBy(id).some(([,r])=>r.material===m))
      throw Error(t('请先在启动条件中取消这份材料的触发，再移除读取权限。'));
    if(!on&&side==='write'&&triggeredBy(id).some(([,r])=>r.material===m&&r.result))
      throw Error(t('这条交接需要承办者提交结论。请先在交接卡修改交付方式。'));
    if(on&&side==='write'&&!limitsFor(id).write?.[m]&&!source.write_actions?.[id]?.[m]){
      const kind=material.kind,limits=editLimits(id);
      (limits.write??={})[m]={actions:kind==='project_goal'?['set_status']:kind==='message_board'?['start_topic','reply']:['append']};
    }
    const newProposal=on&&side==='propose'&&!material.proposal;
    if(on&&side==='propose'){
      if(material.topic_workflow)throw Error(t('主题审核通过回帖和状态变更完成。'));
      if(material.kind==='project_goal')throw Error(t('项目目标通过切换阶段更新。'));
      if(fileKind(material.kind))throw Error(t('文件材料使用读写权限。'));
      if(newProposal)enableProposals(m);
    }
    const bits=rights[id]??={};(bits[m]??={})[side]=on;
    changed();
    return newProposal;
  }
  function accessToggle(id,m,side,refresh){
    const box=el('input');box.type='checkbox';box.checked=!!rights[id]?.[m]?.[side];
    box.setAttribute('aria-label',nameOf('characters',id)+' · '+permissionLabel[side]+' · '+nameOf('states',m));
    if(side==='write'&&box.checked&&boundConclusionOnly(id,m))box.title=t('只允许决定本次任务的结论');
    box.onchange=()=>{
      try{
        const newProposal=setGrant(id,m,side,box.checked);
        refresh(newProposal);
        if(newProposal){
          const section=sections.get('rules');
          if(section.fold.open){section.body.replaceChildren();section.paint(section.body);}
          renderCollaboration();
        }else if(m===messageMaterial)renderMessageSummary();
      }catch(e){box.checked=!!rights[id]?.[m]?.[side];notice(t(e.message),true);}
    };
    if(side==='propose'&&(doc('states',m).kind==='project_goal'||doc('states',m).topic_workflow||fileKind(doc('states',m).kind)))box.disabled=true;
    if(side==='read'&&triggeredBy(id).some(([,r])=>r.material===m)){
      box.disabled=true;box.title=t('此角色按该材料触发，需要读取来源记录');
    }
    return box;
  }
  function paintChoices(){
    const list=$('material-choices');list.replaceChildren();
    if(!association||!stateList().length)return;
    list.append(el('h3','',t('已有材料')));
    for(const m of stateList()){
      const row=el('label','material-choice');row.append(accessToggle(association.id,m,association.side,association.refresh),
        document.createTextNode(nameOf('states',m)),el('small','muted',kinds[doc('states',m).kind]));
      list.append(row);
    }
  }
  function fileLocations(){
    return [['node_private',t('本机独立目录')],['shared',t('共享独立目录')],...stateList().filter(id=>doc('states',id).kind==='folder')
      .map(id=>['folder:'+id,nameOf('states',id)+' · '+(doc('states',id).scope==='node_private'?t('本机'):t('共享'))])];
  }
  function chooseFileLocation(state,value){
    const folder=value.startsWith('folder:')?value.slice(7):'';
    state.scope=folder?(doc('states',folder).scope||'shared'):value;
    set(state,'folder',folder);
  }
  function materialLocationOptions(){
    const kind=$('new-material-kind').value;
    const show=creatingFolder||kind==='other';
    $('new-file-location-label').hidden=!show;
    $('new-material-disclosure-label').hidden=creatingFolder||kind!=='list';
    $('new-file-location-title').textContent=creatingFolder?t('文件夹类型'):t('存放位置');
    if(!show)return;
    const options=creatingFolder?[['node_private',t('本机文件夹')],['shared',t('共享文件夹')]]:fileLocations();
    $('new-file-location').replaceChildren(...options.map(([value,label])=>new Option(label,value)));
  }
  function materialDialog(side,addFolder=false,refresh,afterCreate=null){
    association=side?{id:selectedRole,side,refresh}:null;
    creatingFolder=addFolder;onMaterialCreated=afterCreate;
    $('material-dialog-form').reset();$('material-dialog-feedback').textContent='';
    $('new-material-kind').querySelector('option[value="other"]').disabled=side==='propose';
    if(afterCreate)$('new-material-kind').querySelector('option[value="other"]').disabled=true;
    $('new-material-kind-label').hidden=creatingFolder;
    $('new-material-legend').textContent=creatingFolder?t('新建文件夹'):t('新建材料');
    $('new-material-name-title').textContent=creatingFolder?t('文件夹名称'):t('材料名称');
    $('new-material-name').placeholder=creatingFolder?t('例如：原始资料（留空则使用自动标识）'):t('例如：实验记录（留空则使用自动标识）');
    $('material-dialog-title').textContent=creatingFolder?t('添加文件夹'):side?(t('选择{permission}材料',{permission:permissionLabel[side]})):t('添加材料');
    $('material-dialog-submit').textContent=creatingFolder?t('创建文件夹'):side?t('新建并关联'):t('新建材料');
    $('material-dialog-close').textContent=side?t('完成'):t('取消');
    materialLocationOptions();
    paintChoices();$('studio-material-dialog').showModal();
    if(!side||!stateList().length)$('new-material-name').focus();
  }
  function materialIdentifier(name){
    const used=stateList().map(key=>key.toLowerCase());
    return validSchemeName(name)&&new TextEncoder().encode(name+'.yaml').length<=255&&!used.includes(name.toLowerCase())&&name!=='shared_files'
      ?name:gen('material',used);
  }
  function createMaterial(e){
    e.preventDefault();const name=$('new-material-name').value.trim(), kind=creatingFolder?'folder':$('new-material-kind').value;
    if(kind==='project_goal'){
      $('material-dialog-feedback').textContent=t('请从「项目目标」配置阶段。');return;
    }
    if(name&&stateList().some(m=>nameOf('states',m).toLowerCase()===name.toLowerCase())){
      $('material-dialog-feedback').textContent=t('已有同名材料，请选择已有材料或更换名称。');return;
    }
    const m=materialIdentifier(name);
    const state={kind,domain_fields:fileKind(kind)?{}:{正文:{type:'string',description:'正文',required:true}}};
    if(name&&m!==name)state.name=name;
    if(kind==='list'&&$('new-material-disclosure').checked)state.disclose_submission_schema=true;
    if(fileKind(kind)){
      chooseFileLocation(state,$('new-file-location').value);
      const directory=(name||m).normalize('NFC').replace(/[<>:"/\\|?*\x00-\x1f]/g,'_').replace(/^\.+|[. ]+$/g,'');
      const duplicate=stateList().some(id=>{
        const other=doc('states',id);
        return other.kind===kind&&other.folder===state.folder&&(other.scope||'shared')===state.scope
          && other.directory?.toLowerCase()===directory.toLowerCase();
      });
      if(directory&&!duplicate&&!/^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(?:\.|$)/i.test(directory)
          && new TextEncoder().encode(directory).length<=255)state.directory=directory;
      enableFileTools();
    }
    docs['states/'+m+'.yaml']=state;
    if(association)setGrant(association.id,m,association.side,true);
    $('studio-material-dialog').close();
    if(onMaterialCreated){
      const resume=onMaterialCreated;onMaterialCreated=null;
      changed();renderWorkspaceNavigation();renderCollaboration();resume(m);
    }else if(association)redraw();else{choose('material',m,true);changed();}
  }
  function openProjectGoal(){
    const id=projectGoal();
    if(!id){$('studio-goal-dialog').showModal();return;}
    choose('material',id);
    $('studio-editor').querySelector('.guide-heading h2')?.focus();
  }
  function customizeProjectGoal(){
    $('studio-goal-dialog').close();
    if(!projectGoal()){
      const states=stateList(),id=states.includes('goal')?gen('goal',states):'goal';
      const roles=roleList();
      docs['states/'+id+'.yaml']={
        kind:'project_goal',domain_fields:{},
        initial_status:'准备',status_values:['准备','执行','complete'],
        phase_roles:{准备:roles,执行:[...roles]},
        status_transitions:[{from:['准备'],to:'执行'},{from:['执行'],to:'complete'}],
      };
      changed();
    }
    openProjectGoal();
  }
  const fieldLabels={id:t('记录编号'),record_type:t('记录类型'),record_state:t('有效性'),author:t('作者'),
    created_at:t('创建时间'),updated_at:t('更新时间'),updated_by:t('最近更新者'),status:t('状态'),status_note:t('状态备注'),domain:t('所有业务字段'),
    replaces:t('替换来源'),replacement_ref:t('替换引用'),relation:t('图关系'),thread_ref:t('话题'),reply_to:t('回复对象'),
    topic_title:t('主题标题'),topic_status:t('主题状态'),board_version:t('帖子版本'),board_event:t('最近处理记录'),board_removed:t('撤回或隐藏'),content_ref:t('附件'),category:t('类别')};
  function permissionDialog(id,m,side){
    const dialog=$('studio-permission-dialog'), host=$('permission-controls');
    const roleName=nameOf('characters',id), material=nameOf('states',m);
    const schema=doc('states',m), values=schema.status_values||[];
    const statuses=el('div'), fields=el('div');
    $('permission-dialog-title').textContent=material+' · '+(side==='read'?t('读取权限'):t('写入权限'));
    $('permission-role').textContent=t('角色：{name}',{name:roleName});
    host.replaceChildren();
    const grant=()=>limitsFor(id)[side]?.[m]||{};
    const canLimitStatuses=!hasStatusWorkflow(schema)||Boolean(grant().statuses);
    function rule(){
      const limits=editLimits(id), entries=limits[side]??={};
      return entries[m]??=(side==='read'?{allow_export:true}:side==='write'?{actions:[...writeActions(id,m)]}:{});
    }
    function renderStatusControls(){
      const visible=side==='write'&&canLimitStatuses&&values.length&&writeActions(id,m).includes('set_status');
      statuses.hidden=!visible;
      if(!visible){statuses.replaceChildren();return;}
      if(statuses.hasChildNodes())return;
      const choices=el('div');
      function renderChoices(){
        choices.replaceChildren();
        const selected=grant().statuses;
        if(!selected)return;
        const fieldset=el('fieldset');fieldset.append(el('legend','',t('允许写入的状态')));
        for(const value of values){
          const label=el('label','material-choice');
          label.append(tick(t('可写状态 · {status}',{status:value}),selected.includes(value),on=>{
            const chosen=new Set(rule().statuses);
            if(on)chosen.add(value);else chosen.delete(value);
            rule().statuses=values.filter(status=>chosen.has(status));
          }),document.createTextNode(value));fieldset.append(label);
        }
        choices.append(fieldset);
      }
      select(statuses,t('可写状态'),grant().statuses?'some':'all',[['all',t('所有已声明状态')],['some',t('指定状态')]],v=>{
        if(v==='some')rule().statuses=[...values];else delete rule().statuses;
        renderChoices();
      });
      statuses.append(choices);renderChoices();
    }
    if(side==='write'&&schema.kind==='message_board'){
      const group=el('fieldset');group.append(el('legend','',t('留言板权限')));
      const legacy=el('p','studio-hint',t('此旧配置另有通用替换或作废权限。修改板内权限后将按这里选择的动作执行。'));
      legacy.hidden=!writeActions(id,m).some(action=>action==='replace'||action==='invalidate');
      function explicit(){
        const actions=new Set(writeActions(id,m));
        if(actions.delete('append')){actions.add('start_topic');actions.add('reply');}
        actions.delete('replace');actions.delete('invalidate');
        return actions;
      }
      function saveActions(actions){rule().actions=[...actions];legacy.hidden=true;renderStatusControls();}
      const codes=['start_topic','edit_own','manage_topics'];
      if(schema.topic_workflow)codes.push('set_status');
      for(const code of codes){
        const label=boardLabels[code]||t('更新主题科研状态'),item=el('label','material-choice');
        item.append(tick(label,explicit().has(code),on=>{
          const actions=explicit();if(on)actions.add(code);else actions.delete(code);saveActions(actions);
        }),document.createTextNode(label));group.append(item);
      }
      const actions=explicit();
      select(group,t('回帖范围'),actions.has('reply')?'reply':actions.has('reply_assigned')?'reply_assigned':'none',
        [['none',t('不可回帖')],['reply',t('全部开放主题')],['reply_assigned',t('仅任务指定的主题')]],v=>{
          const next=explicit();next.delete('reply');next.delete('reply_assigned');if(v!=='none')next.add(v);saveActions(next);
        });
      group.append(legacy);host.append(group);
    }else if(side==='write'){
      const group=el('fieldset');group.append(el('legend','',t('允许的写入动作')));
      for(const [action,label] of Object.entries(actionLabels)){
        if(action==='update'&&(schema.kind!=='list'||schema.proposal))continue;
        if(schema.kind==='project_goal'&&action!=='set_status')continue;
        const item=el('label','material-choice');
        item.append(tick(label,writeActions(id,m).includes(action),on=>{
          const actions=new Set(writeActions(id,m));
          if(on)actions.add(action);else actions.delete(action);
          rule().actions=[...actions];
          if(action==='set_status')renderStatusControls();
        }),document.createTextNode(label));group.append(item);
      }
      host.append(group);
    }
    host.append(statuses);renderStatusControls();
    select(host,t('可操作的记录'),grant().records||'all',
      [['all',t('全部获准记录')],['own_authored',t('本角色当前实例创建的记录')],['bound_record',t('当前任务绑定的记录')],['subject',t('当前工单针对的记录')]],
      value=>{rule().records=value;});
    select(host,t('可操作的字段'),Array.isArray(grant().fields)?'some':'all',
      [['all',t('全部字段')],['some',t('指定字段')]],value=>{
        if(value==='some')rule().fields=[];else delete rule().fields;
        renderFields();
      });
    function renderFields(){
      fields.replaceChildren();
      const selected=grant().fields;
      if(!Array.isArray(selected))return;
      const options=new Map(Object.keys(schema.domain_fields||{}).map(key=>['domain.'+key,key]));
      const system=['id','domain','author','created_at','updated_at','updated_by','record_type','record_state'];
      if(schema.status_values?.length)system.push('status','status_note');
      if(schema.kind==='graph')system.push('relation');
      if(schema.kind==='message_board')system.push('thread_ref','reply_to','topic_title','topic_status','board_version','board_event','board_removed');
      if(fileKind(schema.kind)||schema.record_types?.includes('file'))system.push('content_ref');
      system.push('replaces','replacement_ref','category');
      for(const key of system)options.set(key,fieldLabels[key]||key);
      for(const key of selected)if(!options.has(key))options.set(key,key);
      const group=el('fieldset','guide-fields');group.append(el('legend','',t('允许的字段')));
      const meta=el('details','guide-details');meta.append(el('summary','',t('系统字段')));
      const boxes=new Map();
      function syncFields(){
        const paths=grant().fields;
        for(const [key,box] of boxes){
          box.disabled=paths.some(path=>key.startsWith(path+'.'));
          box.checked=box.disabled||paths.includes(key);
        }
      }
      for(const [key,label] of options){
        const item=el('label','material-choice'), box=tick(label,false,on=>{
          const selected=new Set(rule().fields);
          if(on)selected.add(key);else selected.delete(key);
          rule().fields=[...selected];syncFields();
        });
        boxes.set(key,box);item.append(box,document.createTextNode(label));(key.startsWith('domain.')?group:meta).append(item);
      }
      group.append(meta);fields.append(group);syncFields();
    }
    host.append(fields);renderFields();dialog.showModal();
  }
  function materialLinks(parent,id,side){
    const section=el('section','guide-links'), head=el('header'), chips=el('div');
    function refresh(){
      chips.replaceChildren();
      const materials=linked(id,side);
      for(const m of materials){
        const label=nameOf('states',m)+(side==='write'&&boundConclusionOnly(id,m)?t(' · 仅结论'):'');
        const link=button(label,()=>choose('material',m),'guide-chip');
        const chip=el('span','permission-chip'), settings=button('⋯',()=>permissionDialog(id,m,side),'chip-options');
        settings.setAttribute('aria-label',t('{permission}「{material}」的权限细节',{permission:permissionLabel[side],material:nameOf('states',m)}));
        settings.title=t('权限细节');chip.append(link,settings);chips.append(chip);
      }
      if(!materials.length)chips.append(el('span','studio-hint',t('尚未选择')));
    }
    head.append(el('h3','',t('{permission}材料',{permission:permissionLabel[side]})),
      button(t('选择或新建'),()=>materialDialog(side,false,refresh),'guide-action'));
    head.lastChild.setAttribute('aria-label',t('选择或新建{permission}材料',{permission:permissionLabel[side]}));
    section.append(head,chips);refresh();
    parent.append(section);
  }
  function openAdvanced(key){
    const section=sections.get(key);$('studio-options').parentElement.open=true;
    if(section.fold.open){section.body.replaceChildren();section.paint(section.body);}
    else section.fold.open=true;
    section.fold.scrollIntoView({block:'nearest'});
  }
  function schedule(parent,id){
    for(const [key,rule] of triggeredBy(id)){
      parent.append(button(t('编辑「{material}」交接',{material:nameOf('states',rule.material)}),()=>openHandoff(key)));
    }
    parent.append(button(t('为此角色添加交接'),()=>openHandoff('',{role:id})));
  }
  // Offsets from the runtime count Unicode code points. Use the trusted section
  // boundaries, so a heading inside an authored prompt never becomes framework UI.
  function promptSections(text,layout){
    let pos=0,units=0;
    function offset(end){
      while(pos<end&&units<text.length){units+=text.codePointAt(units)>0xffff?2:1;pos++;}
      return units;
    }
    return layout.map(part=>({...part,text:text.slice(offset(part.start),offset(part.end))}));
  }
  function promptProse(host,text){
    let list=null,quote=null;
    for(const line of text.split('\n')){
      if(line.startsWith('> ')){
        if(!quote){quote=el('blockquote');host.append(quote);}else quote.append('\n');
        quote.append(document.createTextNode(line.slice(2)));list=null;continue;
      }
      quote=null;
      if(line.startsWith('- ')){
        if(!list){list=el('ul');host.append(list);}
        list.append(el('li','',line.slice(2)));continue;
      }
      list=null;
      if(!line.trim())continue;
      if(line.startsWith('## '))host.append(el('h5','',line.slice(3)));
      else if(line.startsWith('### '))host.append(el('h6','',line.slice(4)));
      else if(line==='字段说明'||line==='提交结果')host.append(el('p','prompt-subtitle',t(line)));
      else host.append(el('p','',line));
    }
  }
  function showPromptText(body,row){
    if(row.system_prompt){
      body.append(el('h4','',row.unbound?t('步骤指令'):t('系统指令')));
      const layout=row.instruction_layout;
      if(!layout?.length)body.append(el('pre','studio-prompt-text',row.system_prompt));
      else for(const part of promptSections(row.system_prompt,layout)){
        const section=el('section','prompt-section');
        if(!part.source&&['材料目录','state 材料权限'].includes(part.title)){
          const split=part.text.indexOf('\n');
          section.append(el('h5','',t(part.text.slice(0,split).replace(/^## /,''))));
          promptProse(section,part.text.slice(split+1));
        }else{
          // Display the complete authored section verbatim.
          section.append(el('pre','prompt-authored',part.text));
        }
        body.append(section);
      }
    }
    if(row.prompt){
      body.append(el('h4','',t('本轮任务输入')));
      const input=el('section','prompt-section prompt-input');
      if(row.input_layout?.length){
        for(const part of promptSections(row.prompt,row.input_layout)){
          if(part.source)input.append(el('pre','prompt-authored',part.text));
          else promptProse(input,part.text);
        }
      }else input.append(el('pre','prompt-authored',row.prompt));
      body.append(input);
    }
    const raw=el('details','prompt-original');
    raw.append(el('summary','',t('查看提示词原文')));
    raw.ontoggle=()=>{
      if(raw.open&&!raw.querySelector('pre')){
        for(const [label,value] of [[t('系统指令'),row.system_prompt],[t('本轮任务输入'),row.prompt]]){
          if(value)raw.append(el('h5','',label),el('pre','studio-prompt-text',value));
        }
      }
    };
    body.append(raw);
  }
  function savedPromptPanel(parent,target){
    const block=foldout(parent,t('完整提示词（已保存）'));
    block.classList.add('studio-prompt-preview');
    block.parentElement.open=true;
    block.dataset.target=JSON.stringify(target);
    loadSavedPrompt(block);
  }
  async function loadSavedPrompt(host){
    const saved=source,target=JSON.parse(host.dataset.target);
    const pending=(!editingExisting&&base==='blank')||(target.role?
      !Object.hasOwn(saved.permissions,target.role):
      !Object.entries(saved.documents).some(([p,d])=>p.startsWith('flows/')&&idOf(p)===target.flow&&d.steps.some(s=>s.id===target.step)));
    host.replaceChildren();
    const status=el('p','studio-hint');status.setAttribute('role','status');host.append(status);
    if(pending){status.textContent=t('保存配置后显示完整提示词。');return;}
    const key=JSON.stringify(target);
    let cache=previewCache.get(saved);
    if(!cache){cache=new Map();previewCache.set(saved,cache);}
    const choice=previewChoice.get(key),requestKey=JSON.stringify([key,choice]);
    let request=cache.get(requestKey);
    if(!request){
      const query=new URLSearchParams({base,version:saved.version,...target});
      if(choice)query.set('variant',choice);
      request=api(apiRoot+'/prompt-preview?'+query);cache.set(requestKey,request);
    }
    status.textContent=t('正在读取已保存的提示词…');
    try{
      const response=await request;
      if(source!==saved||!host.isConnected||!host.contains(status))return;
      if(response.version!==saved.version)throw Error(t('提示词版本与当前编辑版本不一致。'));
      status.remove();
      const row=response.item,body=el('div','studio-prompt-body');
      if(response.variants.length>1){
        const picker=el('select');
        for(const v of response.variants){
          const label=[v.role,v.group&&v.group!==v.role?v.group:null,v.flow,v.step,v.trigger?t('触发 {id}',{id:v.trigger}):null,v.feedback?t('反馈 {id}',{id:v.feedback}):null].filter(Boolean).join(' / ');
          picker.add(new Option(label,v.key));
        }
        picker.value=row.key;picker.onchange=()=>{previewChoice.set(key,picker.value);loadSavedPrompt(host);};
        field(host,t('查看执行提示词'),picker);
      }
      host.append(body);
      if(row.unbound)body.append(el('p','studio-hint',t('此流程尚未绑定角色。这里显示已保存的步骤说明和资料，绑定角色后会一并显示目录、权限和角色指令。')));
      else if(row.after_feedback)body.append(el('p','studio-hint',t('此提示词用于收到反馈后启动的单轮。')));
      if(row.trigger)body.append(el('p','studio-hint',t('材料触发 · {trigger}。本次绑定记录使用任务编号占位。',{trigger:row.trigger})));
      if(row.session?.action==='resume')body.append(el('p','studio-hint',t('续接会话。这里展示完整配置，实际续接会沿用已传入的资料。')));
      if(row.selected_only)body.append(el('p','studio-hint',t('本步按前序选材运行，具体可读记录及字段在运行时确定。')));
      if(row.runtime_extensions)body.append(el('p','studio-hint',t('运行扩展还可以在启动时提供消息。')));
      showPromptText(body,row);
      if(row.tools.length){
        const details=el('details','studio-prompt-tools');
        details.append(el('summary','',t('配置工具（{count}）',{count:row.tools.length})));
        details.ontoggle=()=>{
          if(!details.open||details.querySelector('.prompt-tool-entry'))return;
          for(const tool of row.tools){
            const entry=el('details','prompt-tool-entry');
            const first=tool.description.split(/。|\.\s/)[0];
            entry.append(el('summary','',tool.name+' · '+(first.length>68?first.slice(0,68)+'…':first)));
            const props=tool.input_schema.properties||{},required=tool.input_schema.required||[];
            if(required.length)entry.append(el('p','',t('必填参数：{parameters}',{parameters:required.join(listSeparator)})));
            const extra=Object.keys(props).filter(k=>!required.includes(k));
            if(extra.length)entry.append(el('p','',t('可选参数：{parameters}',{parameters:extra.join(listSeparator)})));
            const raw=el('details');raw.append(el('summary','',t('完整接口定义')));
            raw.ontoggle=()=>{if(raw.open&&!raw.querySelector('pre'))raw.append(el('pre','studio-prompt-text',JSON.stringify(tool,null,2)));};
            entry.append(raw);details.append(entry);
          }
        };
        body.append(details);
      }
    }catch(e){
      if(cache.get(requestKey)===request)cache.delete(requestKey);
      if(source!==saved||!host.isConnected||!host.contains(status))return;
      status.textContent=t('提示词读取失败：{error}',{error:e.message});
      host.append(button(t('重新读取'),()=>loadSavedPrompt(host)));
    }
  }
  function rolePanel(parent){
    const id=selectedRole,role=doc('characters',id);
    const execution=foldout(parent,t('运行方式'));
    execution.parentElement.classList.add('guide-execution');
    const form=pair(execution);
    executionMode(form,role,t('运行模式'));
    select(form,t('运行环境'),role.execution?.environment||'isolated',[
      ['isolated',t('受限（仅 Cordate 工具）')],
      ['host',t('完全放开（本机原生工具与网络）')],
    ],value=>{
      if(value==='isolated'){
        if(role.execution){
          delete role.execution.environment;
          if(!Object.keys(role.execution).length)delete role.execution;
        }
      }else{
        (role.execution??={}).environment=value;
      }
      redraw();
    });
    if(role.execution?.environment==='host'){
      form.append(el('p','studio-hint studio-host-warning',t('完全放开将允许本实例使用运行端原生 shell、文件和网络工具，并访问执行节点上本进程账户可访问的资源。采用到课题后，还须在本机运行设置中开启完全放开。')));
    }
    const setLoop=(key,value)=>{
      if(value===''||value==null||(Array.isArray(value)&&!value.length)){
        if(!role.execution?.loop)return;
        delete role.execution.loop[key];
        if(!Object.keys(role.execution.loop).length)delete role.execution.loop;
        if(!Object.keys(role.execution).length)delete role.execution;
      }else{
        ((role.execution??={}).loop??={})[key]=value;
      }
    };
    input(form,t('默认运行轮次'),role.execution?.loop?.max_cycles,value=>setLoop('max_cycles',value),
      {type:'number',min:1,placeholder:t('不限')});
    input(form,t('循环间隔（秒）'),role.execution?.loop?.interval_seconds,value=>setLoop('interval_seconds',value),
      {type:'number',min:0,placeholder:t('0 = 不等待')});
    input(form,t('每日定时（本地时间）'),dailyAtText(role.execution?.loop?.daily_at),value=>setLoop('daily_at',parseDailyAt(value)),
      {placeholder:t('例如 09:00，多个用逗号分隔')});
    input(form,t('定时所用时区'),role.execution?.loop?.timezone,value=>setLoop('timezone',value),
      {placeholder:t('留空按本机时区')});
    execution.append(el('p','studio-hint',t('循环间隔在每轮或每个完整 Flow 周期结束后生效；每日定时按执行节点时区运行。')));
    execution.append(el('p','studio-hint',t('实例组、容量和运行参数可在课题的「运行设置 → 模型与实例」调整。')));
    schedule(execution,id);
    const preview=el('p','guide-preview');preview.id='studio-behavior';execution.append(preview);
    const duty=input(parent,t('工作职责'),docs[method(id)],v=>writeMethod(id,v),{multi:true,placeholder:t('描述角色负责的工作、使用的材料和完成标准')});
    duty.classList.add('guide-duty');duty.rows=6;
    const actions=el('div','duty-actions'), expand=button(t('展开工作职责'),()=>{
      const large=duty.classList.toggle('expanded');expand.textContent=large?t('收起工作职责'):t('展开工作职责');
      expand.setAttribute('aria-expanded',String(large));duty.focus();
    },'guide-action');
    expand.setAttribute('aria-expanded','false');actions.append(expand,button(t('套用角色模板'),()=>openStarters(id),'guide-action'));parent.append(actions);
    const cards=el('div','guide-access');materialLinks(cards,id,'read');materialLinks(cards,id,'write');materialLinks(cards,id,'propose');parent.append(cards);
    savedPromptPanel(parent,{role:id});
    const tools=foldout(parent,t('参考工具'));
    tools.parentElement.ontoggle=()=>{if(tools.parentElement.open&&!tools.hasChildNodes())roleTools(tools,role);};
    const assets=foldout(parent,t('参考资料'));
    roleAssets(assets,role);
    removeNewRole(parent,id);
  }
  function runtimeDefaultsPanel(parent){
    if(!source.runtime_defaults){
      parent.append(el('p','studio-hint',t('此节点仍在使用旧版方案编辑器。请从新版科研工作台首页打开智能体配置库，以保存运行默认值。')));
      return;
    }
    const agent=root(), dep=agent.deployment, defs=()=>dep.defaults||{};
    const write=(key,value)=>{
      if(value)(dep.defaults??={})[key]=value;
      else if(dep.defaults){delete dep.defaults[key];if(!Object.keys(dep.defaults).length)delete dep.defaults;}
    };
    const kind=()=>dep.execution_source==='host'?'host':agent.executors?.[defs().executor]?.kind||'';
    const picker=select(parent,t('默认执行端'),kind(),[['',t('自动选择')],...Object.entries(executionPicker.names)],v=>{
      const referenced=new Set(roleList().map(id=>doc('characters',id).executor).filter(Boolean));
      const bindings=Object.fromEntries(Object.entries(agent.executors||{}).filter(([id])=>referenced.has(id)));
      delete agent.executors;delete dep.execution_source;write('executor','');
      if(v==='host')dep.execution_source='host';
      else if(v){
        let id=Object.keys(bindings).find(k=>bindings[k].kind===v);
        if(!id){
          const stem=v==='deepseek_harness'?'deepseek':v;id=stem;
          for(let n=2;Object.hasOwn(bindings,id);n++)id=stem+'_'+n;
          bindings[id]=v==='codex'?{kind:v,options:{protocol:'app_server'}}:{kind:v};
        }
        write('executor',id);
      }
      if(Object.keys(bindings).length)agent.executors=bindings;
    });
    const reload=executionPicker.models(parent,{scheme:true,backend:()=>({kind:kind()}),
      modelTitle:t('默认模型'),effortTitle:t('默认思考程度'),model:()=>defs().model,effort:()=>defs().reasoning_effort,
      setModel:v=>{write('model',v);changed();},setEffort:v=>{write('reasoning_effort',v);changed();}});
    picker.addEventListener('change',()=>reload());
    parent.append(el('p','studio-hint',t('采用方案时使用这些执行端和模型初始值。实例组在课题运行设置中管理。')));
  }
  function roleTools(parent,role){
    const tools=el('div','studio-tool-list');parent.append(tools);
    const claimTools=new Set(['task.available','task.claim']);
    for(const key of source.tools){
      const explicit=Array.isArray(role.tools);
      const enabled=explicit?role.tools.includes(key):!claimTools.has(key);
      const c=tick(key,enabled,v=>{
        const selected=new Set(explicit?role.tools:source.tools.filter(name=>!claimTools.has(name)));
        if(v)selected.add(key);else selected.delete(key);role.tools=[...selected];
      });
      c.disabled=(role.required_tools||[]).includes(key);
      const lab=el('label','studio-inline');lab.append(c,document.createTextNode(key));tools.append(lab);
    }
  }
  function roleAssets(parent,role){
    const assetList=el('p','studio-hint',(role.reference_assets||[]).join(' · '));parent.append(assetList);
    const upload=el('input');upload.type='file';field(parent,t('附加角色参考资料'),upload);
    upload.onchange=()=>act(async()=>{
      const file=upload.files[0];if(!file)return;
      if(file.size>3*1024*1024)throw Error(t('资料较大，请通过「我的智能体配置 → 导入原生智能体配置 ZIP」携带此文件。'));
      const path='assets/resources/'+file.name;
      if(source.assets.includes(path)||Object.hasOwn(attachments,path))throw Error(t('资料文件名已存在，请更换文件名。'));
      const reader=new FileReader();
      const encoded=await new Promise((resolve,reject)=>{reader.onload=()=>resolve(reader.result.split(',')[1]);reader.onerror=()=>reject(Error(t('读取资料失败')));reader.readAsDataURL(file);});
      attachments[path]=encoded;(role.reference_assets??=[]).push(path);
      if(!source.tools.includes(source.asset_reader))source.tools.push(source.asset_reader);
      if(Array.isArray(role.tools)&&!role.tools.includes(source.asset_reader))role.tools.push(source.asset_reader);
      assetList.textContent=role.reference_assets.join(' · ');changed();
    });
  }
  function removeNewRole(parent,id){
    if(!source.documents['characters/'+id+'.yaml']&&!source.documents['characters/'+id+'.yml']){
      parent.append(button(t('移除此新增角色'),()=>{
        if(Object.values(root().triggers||{}).some(rule=>Object.hasOwn(rule.roles,id))||
            root().project?.completion?.writer_roles?.includes(id))throw Error(t('请先移除该角色的触发名额或完成权限。'));
        for(const [k,g] of Object.entries(groups()))if(g.character===id)delete groups()[k];
        for(const m of stateList()){
          const phases=doc('states',m).phase_roles;
          if(phases)for(const phase of Object.keys(phases))phases[phase]=phases[phase].filter(r=>r!==id);
        }
        delete docs['characters/'+id+'.yaml'];delete docs['prompts/'+id+'.md'];delete rights[id];
        selectedRole='';changed();redraw();
      }));
    }

  }
  const materialFieldTypes=[
    ['string',t('文字')],['integer',t('整数')],['number',t('数值')],['boolean',t('是／否')],['object',t('对象')],['record_ref',t('记录引用')],
    ['array/string',t('文字列表')],['array/integer',t('整数列表')],['array/number',t('数值列表')],
    ['array/boolean',t('是／否列表')],['array/object',t('对象列表')],['array/record_ref',t('引用列表')],
  ];
  function fieldPathMatches(path,key){
    return path==='domain.'+key||path.startsWith('domain.'+key+'.');
  }
  function fieldRemovalDependency(material,key){
    if(doc('states',material).kind==='folder'&&key==='path')return t('共享文件夹需要用 path 记录文件路径。');
    const state=doc('states',material);
    if(Object.values(state.domain_fields||{}).some(f=>f.requires?.includes(key)))return t('其他字段需要同时提交此字段。');
    if(Object.values(state.status_requirements||{}).some(r=>Object.keys(r.where||{}).some(p=>fieldPathMatches(p,key))))return t('某个结果的业务条件使用此字段。');
    if(roleList().some(id=>{const c=doc('characters',id).task_completion;return c?.material===material&&c.field===key;}))return t('角色任务完成条件使用此字段。');
    for(const id of flowList())for(const step of doc('flows',id).steps){
      const w=step.wait_for;
      if(w&&root().triggers?.[w.trigger]?.material===material&&[...(w.repeat_on||[]),...(w.finish_on||[])].some(x=>x&&typeof x==='object'&&(Object.hasOwn(x,key)||Object.hasOwn(x,'domain.'+key))))return t('等待反馈的步骤使用此字段。');
    }
    const usesCondition=rule=>rule?.material===material&&Object.keys(rule.where||{}).some(path=>fieldPathMatches(path,key));
    const trigger=Object.entries(root().triggers||{}).find(([,rule])=>usesCondition(rule));
    if(trigger)return t('触发规则「{trigger}」使用此字段。请先在「材料触发」中调整该规则。',{trigger:trigger[0]});
    const completion=root().project?.completion, receipt=completion?.receipt;
    if(usesCondition(completion))return t('项目完成条件使用此字段。请先在「结束条件与限额」中调整。');
    if(usesCondition(receipt)||(receipt?.material===material&&receipt.result_ref==='domain.'+key))
      return t('结案回执使用此字段。请先调整结案回执的配置。');
    const usesReference=where=>(where?.any_of||(where?[where]:[])).some(rule=>
      rule.material===material&&Object.hasOwn(rule,'domain.'+key));
    for(const owner of stateList()){
      const state=doc('states',owner);
      const ref=Object.entries(state.domain_fields).find(([id,field])=>
        (owner!==material||id!==key)&&usesReference(field.reference_where));
      if(ref)return t('「{material}」的字段 {field} 使用此字段作为引用条件。请先调整该引用条件。',{material:nameOf('states',owner),field:ref[0]});
      for(const [status,rule] of Object.entries(state.status_requirements||{})){
        const where=rule.evidence_where;
        if(usesReference(where)||(where?.material===material&&rule.evidence_subject===key))
          return t('「{material}」的「{status}」状态规则使用此字段。请先调整该状态规则。',{material:nameOf('states',owner),status});
      }
    }
  }
  function fieldGrants(permissions,material,key){
    return ['read','write','propose'].map(side=>permissions?.[side]?.[material]).filter(grant=>
      grant?.fields?.some(path=>fieldPathMatches(path,key)));
  }
  function removeMaterialField(material,state,key){
    const roles=roleList().filter(id=>fieldGrants(limitsFor(id),material,key).length);
    const otherPermissions=[
      ...Object.values(groups()).map(group=>group.permissions),
      ...flowList().flatMap(id=>doc('flows',id).steps.map(step=>step.permissions)),
    ].flatMap(permissions=>fieldGrants(permissions,material,key));
    const permissionNote=roles.length||otherPermissions.length?t(' 此字段也会从相应权限的字段清单中移除。'):'';
    if(!window.confirm(t('从当前草稿移除字段「{field}」？保存配置后生效。{notice}',{field:key,notice:permissionNote})))return false;
    for(const grant of [...otherPermissions,...roles.flatMap(id=>fieldGrants(editLimits(id),material,key))]){
      grant.fields=grant.fields.filter(path=>!fieldPathMatches(path,key));
    }
    delete state.domain_fields[key];
    if(state.graph_links&&Object.hasOwn(state.graph_links,key)){
      delete state.graph_links[key];
      if(!Object.keys(state.graph_links).length)delete state.graph_links;
    }
    changed();
    return true;
  }
  function materialFields(parent,material,state){
    const section=el('section','material-fields'), header=el('header','material-fields-heading');
    const title=el('h3','',t('字段')),count=el('small','material-field-count');
    const list=el('ol','material-field-list'), feedback=el('p','material-field-feedback');
    const composer=el('div','material-field-composer');
    const name=el('input');name.placeholder=t('例如：实验温度');name.setAttribute('aria-label',t('新字段名称'));
    let active=null;
    section.setAttribute('aria-labelledby','material-fields-title');title.id='material-fields-title';
    composer.hidden=true;composer.id='material-field-composer';
    feedback.setAttribute('role','status');
    const add=button(t('添加字段'),()=>{
      composer.hidden=!composer.hidden;
      add.setAttribute('aria-expanded',String(!composer.hidden));
      if(!composer.hidden)name.focus();
    },'secondary');
    add.setAttribute('aria-controls',composer.id);add.setAttribute('aria-expanded','false');
    const composerFeedback=el('p','material-field-feedback');composerFeedback.setAttribute('role','status');
    function addField(){
      const label=name.value.trim(),fields=state.domain_fields;
      if(!label){composerFeedback.textContent=t('请输入字段名称。');name.focus();return;}
      if(!validFieldName(label)){composerFeedback.textContent=t('字段名请用文字、数字、下划线或短横线。');name.focus();return;}
      const key=label;
      if(Object.hasOwn(fields,key)){
        composerFeedback.textContent=t('已有同名字段。');name.focus();return;
      }
      fields[key]={type:'string',description:label};
      name.value='';composerFeedback.textContent='';composer.hidden=true;add.setAttribute('aria-expanded','false');
      active=key;changed();paint(key,'description');
      feedback.textContent=t('已添加字段 {field}。',{field:key});
    }
    name.addEventListener('keydown',event=>{
      if(event.key==='Enter'&&!event.isComposing){event.preventDefault();addField();}
    });
    const composerActions=el('div','material-field-actions');
    composerActions.append(button(t('添加'),addField,'primary'),button(t('取消'),()=>{
      composer.hidden=true;name.value='';composerFeedback.textContent='';add.setAttribute('aria-expanded','false');add.focus();
    }));
    field(composer,t('字段名称'),name);
    composer.append(composerActions,composerFeedback);
    header.append(title,count,add);
    section.append(header,composer,list,feedback);parent.append(section);
    function paint(focusKey,focusAction){
      const fields=state.domain_fields, entries=Object.entries(fields);
      count.textContent=t('{count} 个',{count:entries.length});
      list.replaceChildren();
      if(!entries.length)list.append(el('li','material-field-empty',t('还没有字段')));
      let focusTarget;
      for(const [index,[key,f]] of entries.entries()){
        const row=el('li','material-field'), line=el('div','material-field-row');
        const copy=el('div','material-field-copy'),description=el('p','material-field-description',f.description);
        const type=f.type==='array'?'array/'+f.items:f.type;
        const kind=el('span','material-field-type',materialFieldTypes.find(([value])=>value===type)?.[1]||type);
        const required=el('span',f.required?'material-field-required':'material-field-optional',f.required?t('必填'):t('选填'));
        const actions=el('div','material-field-actions');
        const move=(label,symbol,delta)=>{
          const control=button(symbol,()=>{
            [entries[index],entries[index+delta]]=[entries[index+delta],entries[index]];
            state.domain_fields=Object.fromEntries(entries);changed();paint(key,label);
            feedback.textContent=t('已将 {field} 移到第 {position} 位。',{field:key,position:index+delta+1});
          });
          control.title=label;control.setAttribute('aria-label',label+' '+key);
          control.disabled=index+delta<0||index+delta>=entries.length;
          if(key===focusKey&&focusAction===label&&!control.disabled)focusTarget=control;
          return control;
        };
        const edit=button(active===key?t('收起'):t('编辑'),()=>{
          active=active===key?null:key;paint(key,active?'description':'edit');
        });
        edit.setAttribute('aria-label',active===key?t('收起 {field}',{field:key}):t('编辑 {field}',{field:key}));
        edit.setAttribute('aria-expanded',String(active===key));
        if(key===focusKey&&focusAction!=='description'&&focusAction!=='type'&&!focusTarget)focusTarget=edit;
        const problem=el('p','material-field-error');problem.setAttribute('role','status');
        const remove=button(t('移除'),()=>{
          const reason=fieldRemovalDependency(material,key);
          if(reason){problem.textContent=reason;return;}
          if(!removeMaterialField(material,state,key))return;
          if(active===key)active=null;
          const remaining=Object.keys(state.domain_fields);
          paint(remaining[index]||remaining[index-1],'edit');
          feedback.textContent=t('已移除字段 {field}。',{field:key});
        },'quiet material-field-remove');
        remove.setAttribute('aria-label',t('移除 {field}',{field:key}));
        copy.append(el('code','material-field-key',key),description);
        actions.append(move(t('上移'),'↑',-1),move(t('下移'),'↓',1),edit,remove);
        line.append(copy,kind,required,actions);row.append(line,problem);list.append(row);
        if(active!==key)continue;
        const editor=el('div','material-field-editor');
        const desc=input(editor,t('字段说明'),f.description,v=>{set(f,'description',v);description.textContent=v;},{multi:true});
        desc.rows=2;
        const options=pair(editor);options.classList.add('material-field-options');
        const typeSelect=select(options,t('字段类型'),type,materialFieldTypes,v=>{
          const [t,items]=v.split('/');f.type=t;if(items)f.items=items;else delete f.items;
          if(t!=='array'){delete f.uniqueItems;delete f.minItems;delete f.maxItems;}
          if(t!=='record_ref'&&items!=='record_ref'){delete f.reference_where;delete f.same_topic;if(state.graph_links)delete state.graph_links[key];}
          paint(key,'type');
        });
        const fixedPath=state.kind==='folder'&&key==='path';
        typeSelect.disabled=fixedPath;
        if(state.kind!=='project_goal'){
          const box=tick(t('必填'),!!f.required,v=>{if(v)f.required=true;else delete f.required;required.textContent=v?t('必填'):t('选填');required.className=v?'material-field-required':'material-field-optional';});
          box.disabled=fixedPath;
          const label=el('label','material-field-checkbox');label.append(box,document.createTextNode(t('必填')));options.append(label);
        }
        if(f.type==='record_ref'||f.items==='record_ref'){
          if(f.reference_where?.any_of){
            editor.append(el('p','studio-hint',t('引用条件 · {condition}',{condition:f.reference_where.any_of.map(b=>Object.entries(b).map(([k,v])=>k==='material'?nameOf('states',v):k+'='+v).join('，')).join(' 或 ')})));
          }else select(options,t('引用材料'),f.reference_where?.material,[['',t('任意可读材料')],...stateList().map(m=>[m,nameOf('states',m)])],v=>{
            set((f.reference_where??={}), 'material',v);if(!Object.keys(f.reference_where).length)delete f.reference_where;
          });
          if(state.kind==='graph')select(options,t('图中关系方向'),state.graph_links?.[key],
            [['',t('普通引用')],['incoming',t('来自所引节点')],['outgoing',t('指向所引节点')]],v=>set((state.graph_links??={}),key,v));
        }
        row.append(editor);
        if(key===focusKey&&focusAction==='description')focusTarget=desc;
        if(key===focusKey&&focusAction==='type')focusTarget=typeSelect;
      }
      if(focusAction)(focusTarget||add).focus();
    }
    paint();
  }
  function materialPanel(parent){
    const m=selectedState, s=doc('states',m), grid=pair(parent);
    if(s.kind!=='project_goal')select(grid,t('材料类型'),s.kind,Object.entries(kinds).filter(([k])=>k===s.kind||(!fileKind(s.kind)&&!['document','folder','other','project_goal'].includes(k))),v=>{
      if(v!=='graph'&&Object.keys(s.graph_links||{}).length){redraw();notice(t('请先在字段设置中解除图关系方向。'),true);return;}
      s.kind=v;redraw();
    });
    field(grid,t('在课题网页展示'),tick(t('在课题网页展示'),s.show_in_web!==false,on=>set(s,'show_in_web',on?'':false)));
    if(s.kind==='other'){
      select(grid,t('存放位置'),s.folder?'folder:'+s.folder:s.scope||'shared',fileLocations(),value=>{
        const next={};chooseFileLocation(next,value);
        if(next.scope==='node_private'&&(root().project?.completion?.material===m||
            Object.values(root().triggers||{}).some(rule=>rule.material===m))){
          redraw();notice(t('请先调整使用此材料的触发规则或完成条件。'),true);return;
        }
        chooseFileLocation(s,value);redraw();
      });
      parent.append(el('p','studio-hint',t('可存放任意格式的文件。采用配置后，在课题的「文件材料」中上传或打开目录。')));
    }else if(s.kind==='folder'){
      parent.append(el('p','studio-hint',s.scope==='node_private'?t('本机文件夹 · 文件仅在当前节点保存。'):t('共享文件夹 · 获权节点可以同步其中的文件。')));
      if(Object.keys(s.domain_fields).some(key=>key!=='path'))materialFields(parent,m,s);
    }else materialFields(parent,m,s);
    const relations=el('section','guide-relations');relations.append(el('h3','',t('角色权限')));
    const table=el('table','studio-checks'), head=table.createTHead().insertRow();
    for(const label of [t('角色'),t('读取'),t('写入'),t('提案'),...(s.kind==='message_board'?[t('板内权限')]:[])])head.append(el('th','',label));
    const targets=Object.values(root().triggers||{}).filter(rule=>rule.material===m)
      .flatMap(rule=>Object.keys(rule.roles)).filter((r,i,all)=>all.indexOf(r)===i);
    const settingsHost=el('div');
    function refreshSettings(){
      const opened=settingsHost.querySelector('details')?.open;
      settingsHost.replaceChildren();materialSettings(settingsHost,m,s,targets);
      if(opened)settingsHost.querySelector('details').open=true;
    }
    const tbody=table.createTBody();
    for(const r of roleList()){
      const row=tbody.insertRow(), name=el('th');
      name.append(button(nameOf('characters',r),()=>choose('role',r),'guide-action'));row.append(name);
      let boardSettings;
      for(const side of ['read','write','propose']){
        const cell=row.insertCell();
        if(side!=='propose'||s.kind!=='project_goal'&&!fileKind(s.kind))cell.append(accessToggle(r,m,side,newProposal=>{
          if(side==='write'&&boardSettings)boardSettings.hidden=!rights[r]?.[m]?.write;
          if(newProposal)refreshSettings();
        }));
      }
      if(s.kind==='message_board'){
        boardSettings=button(t('设置'),()=>permissionDialog(r,m,'write'));
        boardSettings.setAttribute('aria-label',t('{role}的板内权限',{role:nameOf('characters',r)}));
        boardSettings.hidden=!rights[r]?.[m]?.write;row.insertCell().append(boardSettings);
      }
    }
    if(s.kind==='project_goal')parent.append(settingsHost);
    relations.append(table);parent.append(relations);
    if(targets.length)relations.append(el('p','studio-hint',t('由此材料触发：{roles}',{roles:targets.map(r=>nameOf('characters',r)).join(listSeparator)})));
    if(s.kind!=='project_goal')parent.append(settingsHost);
    refreshSettings();
  }
  function materialSettings(parent,m,s,targets){
    if(fileKind(s.kind)&&(source.documents['states/'+m+'.yaml']||source.documents['states/'+m+'.yml']))return;
    const settings=foldout(parent,s.kind==='project_goal'?t('目标阶段与运行角色'):fileKind(s.kind)?t('材料管理'):s.proposal?t('可见范围与提案状态规则'):t('可见范围与状态')), settingsGrid=pair(settings);
    if(s.kind==='project_goal')settings.closest('details').open=true;
    if(!fileKind(s.kind)&&s.kind!=='project_goal'){
      const label=el('label','studio-inline');
      label.append(tick(t('向提交者显示可填写字段'),Boolean(s.disclose_submission_schema),on=>set(s,'disclose_submission_schema',on?true:'')),
        document.createTextNode(t('向提交者显示可填写字段')));
      label.title=t('只显示获准填写的字段与要求。读取记录仍由角色权限控制。');
      settings.append(label);
    }
    if(!source.documents['states/'+selectedState+'.yaml']&&!source.documents['states/'+selectedState+'.yml']){
      settings.append(button(s.kind==='project_goal'?t('恢复系统默认目标'):t('移除此新增材料'),()=>{
        const completion=root().project?.completion;
        if(Object.values(root().triggers||{}).some(rule=>rule.material===selectedState)||
            completion?.material===selectedState||completion?.goal===selectedState)throw Error(t('请先移除该材料的触发或完成条件。'));
        if(stateList().some(id=>doc('states',id).folder===selectedState))throw Error(t('请先将此文件夹中的其他材料移到新位置。'));
        for(const r of roleList()){
          const role=doc('characters',r),limits=limitsFor(r);
          if(typeof role.permission_limits!=='string'){
            for(const category of ['read','write','propose'])if(limits[category])delete limits[category][selectedState];
          }
          if(role.permissions)delete role.permissions[selectedState];
          if(rights[r])delete rights[r][selectedState];
        }
        delete docs['states/'+selectedState+'.yaml'];selectedState='';changed();redraw();
      }));
    }
    if(fileKind(s.kind))return;
    if(s.kind!=='project_goal')select(settingsGrid,t('可见范围'),s.scope||'shared',[['shared',t('项目共享')],['node_private',t('节点私有')],['instance_private',t('实例私有')]],v=>{
      if(v!=='shared'&&targets.length){redraw();notice(t('请先移除此材料上的触发规则。'),true);return;}
      set(s,'scope',v);
    });
    const statePath=paths('states').find(p=>idOf(p)===selectedState);
    const original=source.documents[statePath];
    const statusInput=input(settingsGrid,s.kind==='project_goal'?t('阶段名称'):t('状态值'),s.status_values?.join(', '),v=>{
      const old=s.status_values||[];
      const chain=list=>list.slice(1).map((to,i)=>({from:[list[i]],to}));
      const values=v.split(/[,，]/).map(x=>x.trim()).filter(Boolean);
      if(!original?.status_values?.length){
        if(!s.initial_status||s.initial_status===old[0])set(s,'initial_status',values[0]||'');
        if(hasStatusWorkflow(s)&&(!s.status_transitions||same(s.status_transitions,chain(old)))){
          if(values.length>1)s.status_transitions=chain(values);else delete s.status_transitions;
        }
      }
      if(s.kind==='project_goal'){
        s.phase_roles=Object.fromEntries(values.filter(v=>v!=='complete').map(v=>[v,s.phase_roles?.[v]||[]]));
      }
      if(values.length)s.status_values=values;else delete s.status_values;
    },{placeholder:s.kind==='project_goal'?t('例如 准备，执行，complete'):t('可选，例如 待处理，已完成')});
    const lifecycle=el('div');settings.append(lifecycle);
    function stateOrder(){
      lifecycle.replaceChildren();const values=s.status_values||[];if(!values.length)return;
      if(s.kind==='project_goal'){
        for(const phase of values){
          if(phase==='complete'){
            lifecycle.append(el('p','goal-terminal',t('complete · 停止全部智能体')));continue;
          }
          const row=el('fieldset','goal-roles');row.append(el('legend','',t('{phase} · 运行角色',{phase})));
          for(const id of roleList()){
            const label=el('label','studio-inline');
            label.append(tick(phase+' · '+nameOf('characters',id),s.phase_roles[phase]?.includes(id),on=>{
              const roles=s.phase_roles[phase]||[];
              s.phase_roles[phase]=on?[...new Set([...roles,id])]:roles.filter(r=>r!==id);
            }),document.createTextNode(nameOf('characters',id)));row.append(label);
          }
          lifecycle.append(row);
        }
      }
      const opts=values.map(v=>[v,v]);
      select(lifecycle,s.kind==='project_goal'?t('初始阶段'):t('新增记录的初始状态'),s.initial_status,s.kind==='project_goal'?opts.filter(([v])=>v!=='complete'):[['',t('无')],...opts],v=>set(s,'initial_status',v));
      if(!hasStatusWorkflow(s))return;
      const transitions=s.status_transitions||[];
      for(const [i,t] of transitions.entries()){
        const row=el('div','studio-subhead');row.append(el('span','',t.from.join(' / ')+' → '+t.to),
          button(t('移除转换'),()=>{transitions.splice(i,1);stateOrder();changed();}));lifecycle.append(row);
      }
      if(values.length>1){
        const row=pair(lifecycle);let from=values[0],to=values[1];
        select(row,t('从状态'),from,s.kind==='project_goal'?opts.filter(([v])=>v!=='complete'):opts,v=>{from=v;});
        select(row,t('转到状态'),to,opts,v=>{to=v;});
        lifecycle.append(button(t('添加允许的转换'),()=>{
          if(from===to||transitions.some(t=>t.to===to&&t.from.includes(from)))return;
          (s.status_transitions??=[]).push({from:[from],to});stateOrder();changed();
        }));
      }
    }
    statusInput.addEventListener('input',stateOrder);stateOrder();
  }
  function goalDuration(parent,owner){
    input(parent,t('Goal 时长（秒）'),owner.goal_duration_seconds,v=>set(owner,'goal_duration_seconds',v),
      {type:'number',min:1,placeholder:t('不限')});
  }
  function executionMode(parent,owner,label){
    const e=owner.execution||{}, local=e.mode||(e.flow?'flow':'single_round');
    const options=[['single_round',t('单轮循环')],['goal',t('Goal · 目标模式')],['flow',t('Flow · 多步流程')]];
    select(parent,label,local,options,mode=>{
      const chosen=owner.execution??={};
      chosen.mode=mode;
      if(mode!=='flow')delete chosen.flow;
      if(mode!=='goal')delete chosen.goal_duration_seconds;
      redraw();
    });
    if(local==='goal')goalDuration(parent,e);
    if(local!=='flow'){
      const choices=[['new',t('每轮新建')],['resume',t('续接上轮')]];
      select(parent,t('每轮会话'),e.session?.action||'new',choices,v=>{
        (owner.execution??={}).session={action:v};
      });
    }
    if(local==='flow'){
      const picker=select(parent,t('选择 Flow'),e.flow||'',[['',t('请选择已创建的 Flow')],...flowList().map(k=>[k,nameOf('flows',k)])],v=>{
        set(owner.execution,'flow',v);redraw();
      });
      parent.append(button(t('创建 Flow'),()=>{flowReturn={owner,role:selectedRole};createFlow();}));
      parent.append(button(t('从公共库复制 Flow'),()=>openFlowLibrary({owner,role:selectedRole})));
      if(e.flow)parent.append(button(t('编辑已选 Flow'),()=>{flowReturn={owner,role:selectedRole};selectedFlow=e.flow;setTab('flows');}));
    }
  }
  function createFlow(){
    selectedFlow=gen('flow',flowList());activeFlowStep=null;
    docs['flows/'+selectedFlow+'.yaml']={steps:[{id:'step_1'}]};
    changed();setTab('flows');
    const name=labeledControl($('studio-flow-page'),'流程名称');name.focus();name.select();
  }
  function discardUnusedDraftPrompt(path){
    if(!path||Object.hasOwn(source.documents,path)||roleList().some(r=>method(r)===path)||
      Object.values(groups()).some(g=>g.prompt===path)||
      flowList().some(f=>doc('flows',f).steps.some(s=>s.prompt===path)))return;
    delete docs[path];
  }
  function writeStepPrompt(flowId,step,text){
    const original=step.prompt;
    if(!text){delete step.prompt;discardUnusedDraftPrompt(original);return;}
    const shared=original&&(roleList().some(id=>method(id)===original)||
      Object.values(groups()).some(g=>g.prompt===original)||
      flowList().some(id=>doc('flows',id).steps.some(s=>s!==step&&s.prompt===original)));
    if(!original||shared){
      const stem='prompts/'+flowId+'-'+step.id;
      let path=stem+'.md',n=1;while(Object.hasOwn(docs,path))path=stem+'-'+(++n)+'.md';
      step.prompt=path;
    }
    docs[step.prompt]=text;
  }
  function flowDraft(){
    const draft={base,base_version:source.version,...differences()};
    // A role can enter the picker before it has a flow. Check the library copy
    // independently of that pending binding; the scheme save validates the binding.
    for(const path of ['agents.yaml',...paths('characters')]){
      const original=docs[path], copy=clone(original);
      const owners=path==='agents.yaml'?Object.values(copy.deployment.instance_groups):[copy];
      let pending=false;
      for(const owner of owners){
        if(owner.execution?.mode==='flow'&&!owner.execution.flow){delete owner.execution.mode;pending=true;}
      }
      if(pending)draft.documents[path]=copy;
    }
    return draft;
  }
  async function saveLibraryFlow(){
    const id=selectedFlow, version=source;
    const invalid=draftNameIssue();if(invalid)return showSaveIssue(invalid.issue,invalid.message);
    const renames=renameRequests();
    const saved=await api(apiRoot+'/flows',{...flowDraft(),preserve_labels:true,renames,flow:renames.flows[id]||id});
    if(source===version)$('studio-feedback').textContent=t('「{name}」已存入公共 Flow 库。',{name:saved.name});
  }
  async function openFlowLibrary(binding=null){
    const dialog=$('flow-library-dialog'), picker=$('flow-library-select'), preview=$('flow-library-preview');
    const copyButton=$('flow-library-copy'), feedback=$('flow-library-feedback');
    const generation=uid();dialog.dataset.request=generation;
    const current=()=>dialog.open&&dialog.dataset.request===generation;
    picker.replaceChildren();preview.replaceChildren();copyButton.disabled=true;
    feedback.textContent=t('正在读取公共库…');dialog.showModal();
    try{
      const {items}=await api(apiRoot+'/flows');
      if(!current())return;
      for(const item of items)picker.add(new Option(t('{name} · {count} 步 · {id}',{name:item.name,count:item.steps.length,id:item.key.slice(0,6)}),item.key));
      function show(){
        const item=items.find(f=>f.key===picker.value),mapping=new Map(),ruleMap=new Map();
        preview.replaceChildren();copyButton.disabled=!item;
        if(!item){feedback.textContent=t('公共库中还没有流程。在流程编辑器中选择「存入公共 Flow 库」即可添加。');return;}
        feedback.textContent='';preview.append(el('p','',item.steps.join(' → ')));
        for(const name of item.materials){
          const target=el('select');target.add(new Option(t('选择当前配置中的材料'),''));
          for(const id of stateList())target.add(new Option(nameOf('states',id),id));
          target.value=stateList().includes(name)?name:'';
          field(preview,t('流程材料 {material}',{material:name}),target);mapping.set(name,target);
        }
        for(const [name,material] of Object.entries(item.triggers||{})){
          const target=el('select'),materialChoice=mapping.get(material);
          const refresh=()=>{
            const rules=Object.entries(root().triggers||{}).filter(([,r])=>r.material===materialChoice.value);
            target.replaceChildren(new Option(t('选择该材料的触发规则'),''),...rules.map(([id])=>new Option(id,id)));
            if(rules.some(([id])=>id===name))target.value=name;
          };
          materialChoice.addEventListener('change',refresh);refresh();
          field(preview,t('反馈规则 {rule}',{rule:name}),target);ruleMap.set(name,target);
        }
        copyButton.onclick=async()=>{
          copyButton.disabled=true;picker.disabled=true;feedback.textContent=t('正在校验流程与目标配置…');
          try{
            const materials=Object.fromEntries([...mapping].map(([k,v])=>[k,v.value]));
            const triggers=Object.fromEntries([...ruleMap].map(([k,v])=>[k,v.value]));
            const result=await api(apiRoot+'/flows/'+item.key+'/copy',{...flowDraft(),materials,triggers});
            if(!current())return;
            Object.assign(docs,result.documents);Object.assign(attachments,result.attachments);
            selectedFlow=result.flow;activeFlowStep=null;
            if(binding){binding.owner.execution.flow=selectedFlow;flowReturn=binding;}
            dialog.close();setTab('flows');changed();
            const renamed=Object.entries(materials).filter(([from,to])=>from!==to);
            $('studio-feedback').textContent=t('「{name}」已复制到当前草稿。{notice}',{name:item.name,notice:renamed.length?t('请核对步骤提示词中的材料名称：{materials}',{materials:renamed.map(([from,to])=>from+' → '+to).join(listSeparator)}):''});
          }catch(e){if(current())feedback.textContent=[e.message,e.details?.path].filter(Boolean).join(' · ');}
          finally{if(dialog.dataset.request===generation){copyButton.disabled=false;picker.disabled=false;}}
        };
      }
      picker.disabled=false;picker.onchange=show;show();
    }catch(e){if(current())feedback.textContent=t(e.message);}
  }
  $('flow-library-close').onclick=()=>$('flow-library-dialog').close();
  const waitPolicies=[
    ['all',t('等全部工作结束')],
    ['roles',t('只等指定角色')],
    ['first',t('采用最先确认的有效结论')],
    ['majority',t('同一结论过半才继续')],
  ];
  const waitPolicy=wait=>Array.isArray(wait.join)?'roles':wait.join||'all';
  const waitRoleNames=ids=>ids.map(id=>nameOf('characters',id)).join(listSeparator);
  const waitVoters=(wait,rule)=>Array.isArray(wait.join)?wait.join:Object.keys(rule.roles);
  const waitsForEveryRole=(wait,roles)=>Array.isArray(wait.join)&&roles&&
    equalConditions([...wait.join].sort(),Object.keys(roles).sort());
  const waitJoinLabel=(wait,rule)=>waitsForEveryRole(wait,rule?.roles)?t('等全部承办结果'):
    waitPolicies.find(([value])=>value===waitPolicy(wait))?.[1]||waitPolicies[0][1];
  function describeWait(wait,rule){
    const count=Object.values(rule.roles).reduce((total,n)=>total+n,0);
    switch(waitPolicy(wait)){
      case 'roles':{
        const roles=wait.join;
        if(!roles.length)return t('请选择必须答复的角色。');
        return t('等待 {roles}。收齐这些名额的有效结论后，本步继续。有结果要求返工时先处理返工。{notice}',{roles:roles.map(id=>nameOf('characters',id)+(rule.roles[id]>1?' × '+rule.roles[id]:'')).join(listSeparator),notice:roles.length<Object.keys(rule.roles).length?t(' 其他承办者照常办理。'):''});
      }
      case 'first':
        return t('从 {count} 份分配中采用最先确认的一份有效结论。',{count});
      case 'majority':
        return t('同一项已配置的有效结论达到 {required} 票时继续，共 {count} 个名额。不同结论分别计票。',{required:Math.floor(count/2)+1,count});
      default:
        return t('上一步提交生成的这批工作全部结束，再按下方配置的结论决定如何继续。');
    }
  }
  function hasOutcomeGrant(id,material,outcomes){
    if(!rights[id]?.[material]?.write||!writeActions(id,material).includes('set_status'))return false;
    const grant=limitsFor(id).write?.[material]||{};
    if(grant.records==='own_authored'||(grant.fields&&!grant.fields.includes('status')))return false;
    return outcomes.every(status=>(!grant.statuses||grant.statuses.includes(status))&&
      (!grant.transitions||grant.transitions.some(transition=>transition.to===status)));
  }
  function hasReplyTool(role){
    return !Array.isArray(role.tools)||role.tools.includes('task.reply');
  }
  function needsDiscussionTool(id){
    const tools=doc('characters',id)?.tools;
    return Array.isArray(tools)&&!tools.includes('task.discuss');
  }
  function enableDiscussionTools(ids){
    for(const id of ids)doc('characters',id).tools.push('task.discuss');
    if(!source.tools.includes('task.discuss'))source.tools.push('task.discuss');
  }
  function waitPermissionControls(host,wait,rule){
    host.replaceChildren();
    if(!wait.join)return;
    const outcomes=[...new Set([...(wait.finish_on||[]),...(wait.repeat_on||[])].filter(value=>typeof value==='string'))];
    if(!outcomes.length||!waitVoters(wait,rule).length)return;
    const voters=waitVoters(wait,rule).filter(id=>roleList().includes(id));
    const blocked=voters.filter(id=>rights[id]?.[rule.material]?.write&&!hasOutcomeGrant(id,rule.material,outcomes));
    if(blocked.length)host.append(el('p','studio-hint',t('核对 {roles} 的材料写入权限，使其可提交配置中的结论。',{roles:waitRoleNames(blocked)})));
    const missing=voters.filter(id=>!blocked.includes(id)&&
      (!rights[id]?.[rule.material]?.write||!hasReplyTool(doc('characters',id))));
    if(!missing.length)return;
    host.append(el('p','studio-hint',t('{roles} 需要提交正式结论的权限。',{roles:waitRoleNames(missing)})));
    host.append(button(t('授予本任务的结论权限'),()=>{
      for(const id of missing){
        if(!rights[id]?.[rule.material]?.write){
          const grant={records:'bound_record',actions:['set_status'],statuses:outcomes};
          (editLimits(id).write??={})[rule.material]=grant;
          ((rights[id]??={})[rule.material]??={}).write=true;
        }
        const role=doc('characters',id);
        if(!hasReplyTool(role))role.tools.push('task.reply');
      }
      changed();waitPermissionControls(host,wait,rule);
      const confirmation=el('p','studio-hint',t('已在草稿授予当前任务的结论权限。'));
      confirmation.setAttribute('role','status');confirmation.tabIndex=-1;
      host.append(confirmation);confirmation.focus({preventScroll:true});
    }));
  }
  function waitPanel(execution,run,step,triggerChoices){
    const wait=step.wait_for;
    const groupLabel=rule=>Object.entries(rule.roles).map(([id,count])=>
      nameOf('characters',id)+(count>1?' × '+count:'')).join(listSeparator);
    const available=triggerChoices.map(([key,rule])=>[key,
      taskHandoffCondition(rule,nameOf('states',rule.material))+' → '+groupLabel(rule)]);
    select(run,t('这一步必须等哪条交接'),wait.trigger,[['',t('请选择交接')],...available],v=>{
      step.wait_for={trigger:v,...(wait.required?{required:true}:{})};redraw();
    });
    const rule=root().triggers?.[wait.trigger];
    if(!rule){
      execution.append(el('p','guide-preview',t('选择必等的一条交接。同一材料上需要独立推进的工作可以另设交接。')));
      return;
    }
    if(rule.discussion?.wake){
      const waitingRoles=roleList().filter(id=>
        (doc('characters',id)?.execution?.flow===selectedFlow||groupsFor(id).some(([,group])=>
          group.execution?.flow===selectedFlow))&&needsDiscussionTool(id));
      if(waitingRoles.length){
        const label=waitRoleNames(waitingRoles);
        execution.append(el('p','studio-hint',t('{roles} 要答复点名消息，需允许使用任务讨论。',{roles:label})));
        execution.append(button(t('允许这些角色答复讨论'),()=>{
          enableDiscussionTools(waitingRoles);changed();redraw();
        }));
      }
    }
    const schema=doc('states',rule.material), outcomes=(schema?.status_values||[]).map(v=>[v,v]);
    const supportsVotes=outcomes.length&&['list','graph','document','text'].includes(schema?.kind);
    const policyOptions=supportsVotes?waitPolicies:waitPolicies.slice(0,1);
    const policyFeedback=el('p','studio-hint');
    policyFeedback.setAttribute('role','status');
    const policy=select(run,t('什么时候继续'),waitPolicy(wait),policyOptions,v=>{
      const usingFields=[...(wait.repeat_on||[]),...(wait.finish_on||[])].some(value=>typeof value==='object');
      if(v!=='all'&&usingFields){
        policy.value=waitPolicy(wait);
        policyFeedback.textContent=t('先把使用业务字段的结果设为「继续等待」，再改用此等待方式。');
        return;
      }
      if(v==='roles')wait.join=[];
      else if(v==='all')delete wait.join;
      else wait.join=v;
      redraw();labeledControl(document,'什么时候继续')?.focus({preventScroll:true});
    });
    execution.append(policyFeedback);
    const require=el('label','studio-inline');
    require.append(tick(t('必须确认上一步已派工'),Boolean(wait.required),enabled=>{
      if(enabled)wait.required=true;else delete wait.required;
    }),document.createTextNode(t('必须确认上一步已派工')));
    execution.append(require);
    if(!supportsVotes)execution.append(el('p','studio-hint',t('独立结论需要使用可记录状态的普通科研材料。')));
    if(!wait.join){
      for(const [name,field] of Object.entries(schema?.domain_fields||{})){
        if(field.type==='string')for(const value of field.enum||[])outcomes.push([name+' · '+value,{[name]:value}]);
      }
    }
    const preview=el('p','guide-preview studio-wait-preview');
    preview.setAttribute('aria-live','polite');
    const permissions=el('div','studio-wait-permissions');
    const paint=()=>{
      const roleOption=[...policy.options].find(option=>option.value==='roles');
      if(roleOption)roleOption.textContent=waitsForEveryRole(wait,rule.roles)?t('等全部承办结果'):t('只等指定角色');
      preview.textContent=describeWait(wait,rule)+
        (rule.discussion?.wake?t(' 点名讨论可以单独唤醒一轮。答复时引用追问序号，提问方即可继续原任务。'):'')+
        (!wait.finish_on?.length&&!wait.repeat_on?.length?t(' 请在下方设置至少一种可以继续的结论。'):'');
      waitPermissionControls(permissions,wait,rule);
    };
    if(waitPolicy(wait)==='roles'){
      const fields=el('fieldset','studio-wait-roles');
      fields.append(el('legend','',t('必须答复的角色')));
      const names=Object.keys(rule.roles);
      for(const id of names){
        const label=el('label','material-choice'),name=nameOf('characters',id);
        label.append(tick(name,wait.join.includes(id),checked=>{
          const roles=new Set(wait.join);
          if(checked)roles.add(id);else roles.delete(id);
          wait.join=names.filter(role=>roles.has(role));paint();
        }),document.createTextNode(name+(rule.roles[id]>1?t(' · {count} 份',{count:rule.roles[id]}):'')));
        fields.append(label);
      }
      execution.append(fields);
    }
    execution.append(preview);
    const choices=pair(execution);
    for(const [title,status] of outcomes){
      const branch=['repeat_on','finish_on'].find(k=>wait[k]?.some(x=>same(x,status)))||'';
      const label=typeof status==='string'?conditionLabel('status',status):title;
      const outcomeControl=select(choices,t('收到「{outcome}」后',{outcome:label}),branch,[['',t('继续等待')],['repeat_on',t('处理后重新派出')],['finish_on',t('收尾并继续')]],v=>{
        for(const k of ['repeat_on','finish_on']){
          const next=(wait[k]||[]).filter(x=>!same(x,status));
          if(v===k)next.push(status);
          if(next.length)wait[k]=next;else delete wait[k];
        }
        paint();
      });
      outcomeControl.dataset.waitOutcome='';
    }
    execution.append(permissions);paint();
  }
  function flowPanel(parent){
    const list=flowList();if(!list.includes(selectedFlow))selectedFlow=list[0];
    const top=el('div','studio-subhead flow-toolbar');
    if(list.length)select(top,t('选择流程'),selectedFlow,list.map(k=>[k,nameOf('flows',k)]),v=>{selectedFlow=v;activeFlowStep=null;redraw();});
    top.append(button(t('新建 Flow'),createFlow));parent.append(top);
    const library=el('div','flow-actions');
    library.append(button(t('从公共库复制 Flow'),()=>openFlowLibrary()));
    if(selectedFlow)library.append(button(t('存入公共 Flow 库'),saveLibraryFlow));
    parent.append(library);
    if(!selectedFlow){parent.append(el('p','studio-hint',t('先创建一个 Flow，再为它添加依次执行的步骤。')));return;}
    const f=doc('flows',selectedFlow),steps=f.steps;
    const flowPath=paths('flows').find(path=>idOf(path)===selectedFlow);
    const stepName=id=>{
      const step=steps.find(step=>step.id===id);
      if(step&&Object.hasOwn(step,'name'))return (typeof step.name==='string'?step.name.trim():'')||id;
      return source.authoredLabels?.[flowPath]?.steps[id]||id;
    };
    const identity=el('div','guide-heading-fields flow-heading-fields');parent.append(identity);
    const flowLabel=Object.hasOwn(f,'name')?f.name:(source.authoredLabels?.[flowPath]?.name??'');
    identifierControl(identity,'flows',selectedFlow);
    objectNameControl(identity,t('流程名称'),flowLabel,f,'flow',()=>{
      const opt=top.querySelector('select')?.selectedOptions[0];if(opt)opt.textContent=nameOf('flows',selectedFlow);
    },selectedFlow);
    if(!steps.includes(activeFlowStep))activeFlowStep=steps[0];
    const layout=el('div','flow-layout'),overview=el('nav','flow-outline');
    overview.setAttribute('aria-label',t('流程步骤'));layout.append(overview);parent.append(layout);
    const updateOutline=()=>{
      for(const [i,b] of [...overview.children].entries()){
        const s=steps[i];
        const copy=el('span','flow-item-copy'),mode=el('small',s.mode==='goal'?'goal-label':'',s.mode==='goal'?'Goal · '+(s.goal_duration_seconds?t('{seconds} 秒',{seconds:s.goal_duration_seconds}):t('不限时')):s.wait_for?waitJoinLabel(s.wait_for,root().triggers?.[s.wait_for.trigger]):t('单轮'));
        copy.append(el('strong','',stepName(s.id)),mode);
        if(s.session?.step)copy.append(el('small','',t('续接 {step}',{step:stepName(s.session.step)})));
        b.replaceChildren(el('span','flow-number',String(i+1)),copy);
        b.setAttribute('aria-label',t('编辑步骤 {number}：{step}',{number:i+1,step:stepName(s.id)}));
      }
    };
    steps.forEach(s=>{const b=button('',()=>{activeFlowStep=s;redraw();
      parent.querySelector('.flow-outline [aria-current]')?.focus({preventScroll:true});},'flow-outline-item');
      if(s===activeFlowStep)b.setAttribute('aria-current','step');overview.append(b);});
    updateOutline();
    steps.forEach((step,i)=>{
      if(step!==activeFlowStep)return;
      const panel=el('section','studio-step');layout.append(panel);
      panel.addEventListener('input',updateOutline);panel.addEventListener('change',updateOutline);
      const title=el('h3','',stepName(step.id));panel.append(title);
      const section=label=>{const box=el('section','flow-step-section');box.append(el('h4','',label));panel.append(box);return box;};
      const execution=section(step.wait_for?t('何时继续'):t('执行设置')),run=pair(execution);
      const task=section(t('本步任务'));
      const stepIdentity=el('div','guide-heading-fields');task.append(stepIdentity);
      const stepLabel=Object.hasOwn(step,'name')?step.name:(source.authoredLabels?.[flowPath]?.steps[step.id]??'');
      identifierControl(stepIdentity,'steps',selectedFlow,step.id);
      objectNameControl(stepIdentity,t('步骤 {number} 名称',{number:i+1}),stepLabel,step,'step',()=>{title.textContent=stepName(step.id);},identifierValue('steps',selectedFlow,step.id));
      const prompt=input(task,t('步骤 {number} 提示词',{number:i+1}),step.prompt?docs[step.prompt]||'':'',v=>writeStepPrompt(selectedFlow,step,v),
        {multi:true,placeholder:t('写下本步骤的任务、输入和预期输出')});
      prompt.rows=8;
      task.append(el('p','studio-hint',t('本步提示词追加在角色和实例组说明之后；留空时沿用它们。')));
      const triggerChoices=Object.entries(root().triggers||{}).filter(([,r])=>{const s=doc('states',r.material);return s?.status_values?.length||Object.values(s?.domain_fields||{}).some(f=>f.type==='string'&&f.enum?.length);});
      const modes=[['single_round',t('单轮')],['goal',t('Goal · 目标模式')]];
      if((i>0 && !steps[i-1].wait_for && !steps[i+1]?.wait_for && triggerChoices.length) || step.wait_for)modes.push(['feedback',t('等待反馈 · 单轮')]);
      select(run,t('步骤 {number} 执行方式',{number:i+1}),step.wait_for?'feedback':step.mode||'single_round',modes,v=>{
        if(v==='goal')step.mode=v;else delete step.mode;
        if(v!=='goal')delete step.goal_duration_seconds;
        if(v==='feedback')step.wait_for={trigger:triggerChoices.length===1?triggerChoices[0][0]:''};
        else delete step.wait_for;
        redraw();
      });
      if(step.wait_for)waitPanel(execution,run,step,triggerChoices);
      if(step.mode==='goal')goalDuration(run,step);
      const context=section(t('上下文与会话')),g=pair(context),prior=steps.slice(0,i);
      const previous=select(g,t('步骤 {number} 使用前序输出',{number:i+1}),step.input_from_step||'',[['',t('无')],...prior.map(s=>[s.id,stepName(s.id)])],v=>set(step,'input_from_step',v));
      previous.disabled=!i;
      const sessionHint=el('p','studio-hint');
      const explainSession=()=>{sessionHint.textContent=step.state_input==='selected_material_only'?t('此步骤使用隔离的选材输入，运行时新建会话。'):step.session?.step?
        t('续接「{step}」的会话；执行端、模型与可读范围须相符，执行端须支持续接。',{step:stepName(step.session.step)}):
        t('新建会话独立开始；可读取本步获权的材料，也可接收左侧选中的前序输出。');};
      const session=select(g,t('步骤 {number} 会话',{number:i+1}),step.session?.step||'',[['',t('新建会话')],...prior.map(s=>[s.id,t('续接 {step}',{step:stepName(s.id)})])],v=>{step.session=v?{action:'resume',step:v}:{action:'new'};explainSession();});
      session.disabled=!i||step.state_input==='selected_material_only';
      context.append(sessionHint);
      explainSession();
      savedPromptPanel(panel,{flow:selectedFlow,step:step.id});
    });
    const actions=el('footer','flow-actions');parent.append(actions);
    actions.append(button(t('添加步骤'),()=>{activeFlowStep={id:gen('step',steps.map(s=>s.id)),...(steps.length?{input_from_step:steps.at(-1).id}:{})};steps.push(activeFlowStep);changed();redraw();}));
    if(steps.length>1)actions.append(button(t('移除末步'),()=>{discardUnusedDraftPrompt(steps.pop().prompt);changed();redraw();}));
    actions.append(button(flowReturn?t('使用此 Flow 并返回角色'):t('完成并返回角色配置'),()=>{
      if(Object.hasOwn(f,'name')&&!(typeof f.name==='string'&&f.name.trim()))delete f.name;
      if(flowReturn){const e=flowReturn.owner.execution??={};e.mode='flow';e.flow=selectedFlow;selectedRole=flowReturn.role;flowReturn=null;changed();}
      editing='role';showWorkspacePanel('objects');
    },'primary'));
  }
  function predicates(parent, material, where, label, attach=()=>{}){
    const schema=doc('states',material), domain=schema.domain_fields;
    const choices=['record_state',...(schema.status_values?.length?['status']:[]),
      ...Object.keys(domain).map(k=>'domain.'+k)];
    for(const [key,value] of Object.entries(where)){
      const row=el('div','studio-condition');parent.append(row);
      const definition=key.startsWith('domain.')?domain[key.slice(7)]:null;
      const values=key==='record_state'?(schema.proposal?['active','void','proposal']:['active','void']):key==='status'?schema.status_values:definition?.enum;
      if(values?.length){
        select(row,label+' · '+key,String(value),values.map(v=>[String(v),String(v)]),v=>{where[key]=values.find(x=>String(x)===v);});
      }else if(definition?.type==='boolean'){
        select(row,label+' · '+key,String(value),[['true',t('是')],['false',t('否')]],v=>where[key]=v==='true');
      }else{
        input(row,label+' · '+key,typeof value==='object'?JSON.stringify(value):value,v=>{
          if(typeof value==='object'){try{where[key]=JSON.parse(v);}catch{where[key]=v;}}
          else where[key]=v;
        },{type:['integer','number'].includes(definition?.type)?'number':'text'});
      }
      row.append(button(t('移除条件'),()=>{delete where[key];changed();redraw();}));
    }
    const free=choices.filter(k=>!Object.hasOwn(where,k));
    if(free.length)select(parent,t('添加匹配条件'),'',[['',t('选择字段')],...free.map(k=>[k,k])],k=>{
      if(!k)return;const def=domain[k.slice(7)];
      where[k]=k==='record_state'?'active':k==='status'?schema.status_values[0]:
        def?.enum?.[0]??(def?.type==='boolean'?true:['integer','number'].includes(def?.type)?0:'');
      attach(where);redraw();
    });
  }
  function rulesPanel(parent){
    const rules=root().triggers||{}, keys=Object.keys(rules);
    const shared=stateList().filter(m=>(doc('states',m).scope||'shared')==='shared');
    if(!keys.includes(selectedRule))selectedRule=keys[0];
    bar(parent,null,keys,selectedRule,k=>selectedRule=k,()=>{
      if(!shared.length||!roleList().length)throw Error(t('请先创建共享材料和角色。'));
      const id=gen('trigger',keys);(root().triggers??={})[id]={material:shared[0],roles:{[selectedRole||roleList()[0]]:1}};selectedRule=id;
    },t('触发规则'));
    if(!selectedRule)return;
    const rule=rules[selectedRule];
    const materialField=select(parent,t('来源材料'),rule.material,shared.map(k=>[k,nameOf('states',k)]),v=>{rule.material=v;});
    const waiting=handoffWaiters(selectedRule);
    if(waiting.length||Object.keys(rule.where||{}).length){
      materialField.disabled=true;
      parent.append(el('p','studio-hint',waiting.length?t('来源材料用于流程等待。先调整该流程，才能更改来源。'):t('更换来源前，请先移除基于原材料的条件。')));
    }
    for(const role of roleList())input(parent,t('{role} · 触发名额',{role:nameOf('characters',role)}),rule.roles[role]||0,v=>{if(v===0)delete rule.roles[role];else rule.roles[role]=v;},{type:'number',min:0});
    predicates(parent,rule.material,rule.where||{},t('触发条件'),where=>{rule.where=where;});
    parent.append(button(t('移除此触发规则'),()=>removeHandoff(selectedRule)));
    const targets=Object.keys(rule.roles);
    const hasTriggerGroup=role=>groupsFor(role).some(([,g])=>Object.hasOwn(g,'max_concurrent'));
    if(targets.some(r=>!rights[r]?.[rule.material]?.read||!hasTriggerGroup(r))){
      parent.append(button(t('补全交接所需的承办配置'),()=>{
        for(const r of targets){
          ((rights[r]??={})[rule.material]??={}).read=true;
          if(!hasTriggerGroup(r)){
            groups()[gen('trigger_group',Object.keys(groups()))]={character:r,max_concurrent:1};
          }
        }
        changed();redraw();
      }));
    }
  }
  const handoffMaterial=$('studio-handoff-material'),handoffCondition=$('studio-handoff-condition'),handoffRole=$('studio-handoff-role');
  const handoffCount=$('studio-handoff-count'),handoffResult=$('studio-handoff-result'),handoffOnly=$('studio-handoff-only');
  const handoffDialog=$('studio-handoff-dialog'),handoffPartners=$('studio-handoff-partners');
  const handoffProposer=$('studio-handoff-proposer');
  const handoffDiscussion=$('studio-handoff-discussion'),discussionHelp=$('studio-handoff-discussion-help');
  const discussionExample=$('studio-handoff-discussion-example');
  const discussionGrant=$('studio-handoff-discussion-grant'),discussionTools=$('studio-handoff-discussion-tools');
  const handoffWaitMode=$('studio-handoff-wait-mode'),handoffWaitTarget=$('studio-handoff-wait-target');
  const handoffAuthor=$('studio-handoff-author'),handoffWaitStep=$('studio-handoff-wait-step'),handoffFinal=$('studio-handoff-final');
  let editedHandoff='',lockedHandoff=false;
  let handoffWaitDrafts=[],handoffDeliveryChoices=new Map();
  const handoffCleanup=new Set();
  const discussionMode=rule=>rule.discussion?.wake?'wake':rule.discussion?'thread':'';
  function discussionLabel(rule){
    const mode=discussionMode(rule);
    return mode==='wake'?t('任务讨论 · 可点名唤醒'):mode==='thread'?t('任务讨论'):'';
  }
  function paintDiscussion(){
    const wake=handoffDiscussion.value==='wake';
    discussionHelp.textContent=wake?
      t('带等待的追问发出后，提问方挂起任务。收到指定对象对这条追问的答复后继续。点名也可唤醒等待中的对方。'):handoffDiscussion.value==='thread'?
      t('这次任务的参与者共享一个讨论串，可多轮追问、补材料。'):'';
    discussionExample.hidden=!wake;
    if(!wake)discussionExample.open=false;
    const waiting=handoffWaitDrafts.flatMap(draft=>draft.mode?draft.binding?.authors||[draft.author]:[]);
    const participants=handoffDiscussion.value?[...new Set([...handoffRoster().map(([id])=>id),...waiting].filter(Boolean))]:[];
    const missing=participants.filter(needsDiscussionTool);
    const key=JSON.stringify(missing);
    if(discussionGrant.dataset.roles!==key)discussionTools.checked=true;
    discussionGrant.dataset.roles=key;
    discussionGrant.hidden=!missing.length;
    discussionGrant.querySelector('span').textContent=t('为 {roles} 补开讨论权限',{roles:waitRoleNames(missing)});
    const allowed=discussionTools.checked?participants:participants.filter(id=>!missing.includes(id));
    if(participants.length)discussionHelp.textContent+=allowed.length?t(' 可参与讨论：{roles}。',{roles:waitRoleNames(allowed)}):t(' 尚无角色可参与讨论。');
    discussionHelp.hidden=!discussionHelp.textContent;
  }
  const handoffSources=()=>stateList().filter(id=>(doc('states',id).scope||'shared')==='shared'&&!fileKind(doc('states',id).kind));
  const rosterFields=()=>[[handoffRole,handoffCount],...[...handoffPartners.children].map(row=>[row.querySelector('select'),row.querySelector('input')])];
  const handoffRoster=()=>rosterFields().map(([role,count])=>[role.value,count.valueAsNumber]);
  const handoffParts=entries=>entries.map(([role,count])=>nameOf('characters',role)+(count>1?' × '+count:''));
  const roleFlows=id=>[...new Set([doc('characters',id)?.execution?.flow,...groupsFor(id).map(([,g])=>g.execution?.flow)].filter(Boolean))];
  const handoffWaiters=key=>flowList().filter(id=>doc('flows',id)?.steps?.some(step=>step.wait_for?.trigger===key));
  const draftWait=()=>handoffWaitDrafts[Number(handoffWaitTarget.value)||0];
  const selectedDelivery=()=>handoffDeliveryChoices.get(handoffResult.value);
  const supportedHandoffMaterial=state=>['list','graph','text','document'].includes(state?.kind);
  const handoffMode=(wait,roles)=>waitsForEveryRole(wait,roles)?'all':waitPolicy(wait);
  function equalConditions(a,b){
    if(a===b)return true;
    if(!a||!b||typeof a!=='object'||typeof b!=='object'||Array.isArray(a)!==Array.isArray(b))return false;
    const keys=Object.keys(a);
    return keys.length===Object.keys(b).length&&keys.every(key=>Object.hasOwn(b,key)&&equalConditions(a[key],b[key]));
  }
  function conditionMatch(material,condition){
    if(condition==='proposal')return {record_state:'proposal',status:handoffProposalSchema(material).proposal.pending};
    if(condition.startsWith('status:'))return {status:condition.slice(7)};
    return {};
  }
  function conditionsFor(material){
    const state=doc('states',material),options=[['new',t('有新记录时')]];
    if(state?.proposal||supportedHandoffMaterial(state))options.push(['proposal',t('有人提交新提案时')]);
    for(const status of state?.status_values||[]){
      options.push(['status:'+status,t('状态变为「{status}」时',{status:conditionLabel('status',status)})]);
    }
    return options;
  }
  function handoffMatch(){
    const original=root().triggers?.[editedHandoff];
    return lockedHandoff?handoffWhere(original):conditionMatch(handoffMaterial.value,handoffCondition.value);
  }
  function configuredProposalReview(roleId,material){
    const state=doc('states',material), completion=doc('characters',roleId)?.task_completion;
    const permission=limitsFor(roleId).write?.[material];
    return state?.proposal&&completion?.material===material&&rights[roleId]?.[material]?.write&&
      permission?.records==='bound_record'&&permission.actions?.includes('set_status')&&
      [state.initial_status,...state.proposal.returned].every(status=>
        completion.status_in?.includes(status)&&permission.statuses?.includes(status));
  }
  function handoffWhere(rule,schema){
    if(rule.result==='review'){
      const proposal=(schema||doc('states',rule.material))?.proposal;
      return {record_state:'proposal',...(proposal?{status:proposal.pending}:{}),...rule.where};
    }
    return rule.where||{};
  }
  function handoffProposalSchema(material){
    const state=doc('states',material);
    if(state.proposal)return state;
    const preview=clone(state);ensureProposalSchema(preview);return preview;
  }
  function paintHandoffProposer(){
    const material=handoffMaterial.value,previous=handoffProposer.options.length?handoffProposer.value:null;
    const show=handoffMatch().record_state==='proposal'&&!roleList().some(id=>rights[id]?.[material]?.propose);
    $('studio-handoff-proposer-label').hidden=!show;
    if(!show){handoffProposer.replaceChildren();return;}
    const roster=handoffRoster().map(([id])=>id),candidates=roleList().filter(id=>!roster.includes(id));
    handoffProposer.replaceChildren(new Option(t('人工提交'), ''),...candidates.map(id=>new Option(nameOf('characters',id),id)));
    handoffProposer.value=previous===''||candidates.includes(previous)?previous:candidates[0]||'';
  }
  function possibleDeliveryStatuses(material){
    const state=doc('states',material), blocked=handoffMatch().status??state?.initial_status;
    if(!state?.status_values?.length)return ['accepted','revise','done'];
    return state.status_values.filter(status=>status!==blocked&&(!state.status_transitions?.length||
      state.status_transitions.some(t=>t.from.includes(blocked)&&t.to===status)));
  }
  function verdictStatuses(statuses){
    const accepted=statuses.find(status=>['accepted','通过','已通过','approved','done'].includes(status));
    const revise=statuses.find(status=>['revise','退修','需返工','rejected','needs_revision'].includes(status));
    return [accepted,revise].filter(Boolean);
  }
  function handoffResultOptions(preserve=selectedDelivery()){
    const material=handoffMaterial.value,state=doc('states',material);
    const roles=handoffRoster(), single=roles.length===1&&roles[0][1]===1;
    const onProposal=handoffMatch().record_state==='proposal';
    const legacy=handoffLegacyDelivery(Object.fromEntries(roles),material);
    handoffDeliveryChoices=new Map();
    const choices=[new Option(legacy||t('仅派工'),'')];
    const option=(key,label,value)=>{
      choices.push(new Option(label,key));handoffDeliveryChoices.set(key,value);
    };
    if(onProposal&&single&&!rights[roles[0][0]]?.[material]?.propose){
      option('review',t('审核通过后进入正式材料'),'review');
    }else if(!onProposal&&supportedHandoffMaterial(state)){
      const statuses=possibleDeliveryStatuses(material),verdict=verdictStatuses(statuses);
      if(verdict.length>1)option('verdict',t('提交审核结论（{verdict}）',{verdict:deliveryLabel(verdict)}),verdict);
      for(const status of statuses)option('status:'+status,t('提交「{status}」',{status:conditionLabel('status',status)}),[status]);
    }
    if(preserve!==undefined&&!Array.from(handoffDeliveryChoices.values()).some(value=>equalConditions(value,preserve))){
      option('custom',deliveryLabel(preserve),preserve);
    }
    handoffResult.replaceChildren(...choices);
    handoffResult.value=[...handoffDeliveryChoices].find(([,value])=>equalConditions(value,preserve))?.[0]||'';
    const help=$('studio-handoff-result-help');
    const bypass=onProposal&&roleList().filter(id=>rights[id]?.[material]?.write&&
      writeActions(id,material).some(action=>['append','replace'].includes(action)));
    const separateResults=Array.isArray(selectedDelivery())&&roles.reduce((total,[,count])=>total+count,0)>1;
    help.textContent=bypass?.length?t('已有直接写入角色 {roles}。所有记录都要先审时，请在材料权限中收窄这项权限。',{roles:waitRoleNames(bypass)}):
      onProposal&&!single?t('直接入库使用一个独立审核名额。多人意见可先在普通审核材料上汇总。'):
      selectedDelivery()==='review'?t('审核员可以参考正式记录，只能决定本次提案是否通过或退回。'):
      separateResults?t('每份任务单独保存正式结论，等待条件直接使用这些结论。'):
      !onProposal&&supportedHandoffMaterial(state)&&!state.status_values?.length?t('选择审核结论会自动提供「通过」和「退修」。'):'';
    help.hidden=!help.textContent;
  }
  function deliveryLabel(result){
    if(result==='review')return t('审核通过后进入正式材料');
    return result.map(status=>conditionLabel('status',status)).join(listSeparator);
  }
  function handoffLegacyDelivery(roles,material){
    const selected=Object.keys(roles),role=selected.length===1&&selected[0];
    if(!role)return '';
    if(configuredProposalReview(role,material))return t('沿用角色的提案审核规则');
    const completion=doc('characters',role)?.task_completion;
    return completion&&(!completion.material||completion.material===material)?t('沿用角色的结案规则'):'';
  }
  function initHandoffWait(key,roles){
    handoffWaitDrafts=handoffWaiters(key).flatMap(flow=>doc('flows',flow).steps.flatMap(step=>{
      const wait=step.wait_for;
      if(wait?.trigger!==key)return [];
      return [{binding:{flow,step,authors:roleList().filter(id=>roleFlows(id).includes(flow))},
        original:wait,mode:handoffMode(wait,roles),members:Array.isArray(wait.join)?[...wait.join]:[],
        repeat:[...(wait.repeat_on||[])],finish:[...(wait.finish_on||[])]}];
    }));
    if(!handoffWaitDrafts.length)handoffWaitDrafts=[{mode:'',members:[],
      author:roleList().find(id=>!Object.hasOwn(roles,id))||'',target:'',final:'',repeat:[],finish:[]}];
    handoffWaitTarget.replaceChildren(...handoffWaitDrafts.map(({binding},index)=>
      new Option(binding?nameOf('flows',binding.flow)+' · '+handoffStepName(binding.flow,binding.step):t('本次交接'),index)));
    $('studio-handoff-wait-target-label').hidden=handoffWaitDrafts.length===1;
  }
  function waitRolesDraft(draft,roles,result){
    if(draft.mode==='roles')return draft.members;
    if(draft.mode==='first'||draft.mode==='majority')return draft.mode;
    const independent=Array.isArray(result)&&Object.values(roles).reduce((sum,n)=>sum+n,0)>1;
    if(independent||draft.original?.join)return Object.keys(roles);
    return undefined;
  }
  function availableWaitOutcomes(draft,material,result){
    const schema=doc('states',material);
    if(result==='review'){
      const proposal=handoffProposalSchema(material);
      return [proposal.initial_status,...proposal.proposal.returned];
    }
    if(Array.isArray(result))return result;
    const outcomes=[...(schema?.status_values||[])];
    if(draft.original&&!draft.original.join){
      for(const [name,field] of Object.entries(schema?.domain_fields||{})){
        if(field.type==='string')for(const value of field.enum||[])outcomes.push({[name]:value});
      }
    }
    return outcomes;
  }
  function setupDefaultOutcomes(draft,result){
    if(draft.original||draft.finish.length||draft.repeat.length)return;
    const outcomes=availableWaitOutcomes(draft,handoffMaterial.value,result);
    const [accepted,revise]=result==='review'?outcomes:verdictStatuses(outcomes);
    if(accepted||outcomes[0])draft.finish=[accepted||outcomes[0]];
    if(revise)draft.repeat=[revise];
  }
  function handoffStepName(flow,step){
    const file=paths('flows').find(path=>idOf(path)===flow);
    if(Object.hasOwn(step,'name'))return (typeof step.name==='string'?step.name.trim():'')||step.id;
    return source.authoredLabels?.[file]?.steps?.[step.id]||step.id;
  }
  function waitTargetOptions(author){
    return roleFlows(author).flatMap(flow=>{
      const steps=doc('flows',flow)?.steps||[];
      return steps.flatMap((step,index)=>index&&!step.wait_for&&!steps[index-1].wait_for&&
        (!step.mode||step.mode==='single_round')&&step.state_input!=='selected_material_only'?
        [{value:flow+'/'+step.id,label:nameOf('flows',flow)+' · '+handoffStepName(flow,step),flow,step}]:[]);
    });
  }
  function paintHandoffWait(){
    const draft=draftWait();if(!draft)return;
    const roster=Object.fromEntries(handoffRoster()),material=handoffMaterial.value;
    const result=selectedDelivery(),proposal=handoffMatch().record_state==='proposal';
    const canVote=supportedHandoffMaterial(doc('states',material))&&!proposal;
    const linkedFinal=draft.binding&&handoffFinalFromFlow(draft.binding.flow,draft.binding.step);
    const completion=root().project?.completion;
    const inherited=$('studio-handoff-completion-note');
    inherited.textContent=completion&&!linkedFinal?
      t(completion.goal?'方案已有结项条件，依据「{material}」和项目阶段验收。':'方案已有结项条件，依据「{material}」。',{material:nameOf('states',completion.material)}):'';
    inherited.hidden=!inherited.textContent;
    const modes=[...(linkedFinal?[]:[['',t('不等待，提交后继续')]]),['all',t('等全部承办结果')],...(canVote?waitPolicies.slice(1):[])];
    handoffWaitMode.replaceChildren(...modes.map(([value,label])=>new Option(label,value)));
    handoffWaitMode.value=draft.mode;
    $('studio-handoff-wait-details').hidden=!draft.mode;
    if(!draft.mode)return;
    const roles=roleList();
    handoffAuthor.replaceChildren(new Option(t('请选择提交者'),''),...roles.map(id=>new Option(nameOf('characters',id),id)));
    if(draft.binding){
      handoffAuthor.replaceChildren(new Option(draft.binding.authors.length?waitRoleNames(draft.binding.authors):nameOf('flows',draft.binding.flow),''));
    }else if(!draft.author||!roles.includes(draft.author)){
      draft.author=roles.find(id=>!Object.hasOwn(roster,id))||'';
    }
    handoffAuthor.value=draft.binding?'':draft.author;
    handoffAuthor.disabled=Boolean(draft.binding);
    const flow=Boolean(!draft.binding&&draft.author&&roleFlows(draft.author).length);
    const authorAccess=$('studio-handoff-author-access');
    const missingAppend=!draft.binding&&!flow&&!proposal&&draft.author&&rights[draft.author]?.[material]?.write&&
      !writeActions(draft.author,material).includes('append');
    authorAccess.hidden=!missingAppend;
    if(missingAppend){
      authorAccess.querySelector('p').textContent=t('{role} 当前只能修改已有记录。提交新稿需要追加权限。',{role:nameOf('characters',draft.author)});
      authorAccess.querySelector('button').onclick=()=>permissionDialog(draft.author,material,'write');
    }
    const targets=flow?waitTargetOptions(draft.author):[];
    handoffWaitStep.replaceChildren(new Option(targets.length?t('选择提交之后的一步'):t('没有可用的等待步骤'),''),
      ...targets.map(({value,label})=>new Option(label,value)));
    handoffWaitStep.value=draft.target||'';
    $('studio-handoff-wait-step-label').hidden=!flow;
    const renamesFinal=linkedFinal&&!completion?.goal;
    const canFinish=(!draft.binding&&!flow||attachableFinalStep(draft.binding))&&!proposal&&!completion;
    $('studio-handoff-final-label').hidden=!canFinish&&!renamesFinal;
    $('studio-handoff-final-title').textContent=renamesFinal?t('定稿材料名称'):t('通过后保存成果并结束课题（选填）');
    handoffFinal.value=draft.final??(renamesFinal?nameOf('states',linkedFinal):'');
    const roleHost=$('studio-handoff-wait-roles');roleHost.replaceChildren();
    if(draft.mode==='roles'){
      const set=el('fieldset','studio-wait-roles');set.append(el('legend','',t('必须答复的角色')));
      for(const [id,count] of Object.entries(roster)){
        const label=el('label','studio-inline'),name=nameOf('characters',id);
        label.append(tick(t('必须答复 · {role}',{role:name}),draft.members.includes(id),checked=>{
          const members=new Set(draft.members);
          if(checked)members.add(id);else members.delete(id);
          draft.members=Object.keys(roster).filter(role=>members.has(role));paintHandoffPreview();
        }),document.createTextNode(name+(count>1?' × '+count:'')));set.append(label);
      }
      roleHost.append(set);
    }
    const outcomeHost=$('studio-handoff-wait-outcomes');outcomeHost.replaceChildren();
    for(const status of availableWaitOutcomes(draft,material,result)){
      const label=typeof status==='string'?conditionLabel('status',status):Object.entries(status).map(pair=>pair.join(' · '))[0];
      const branch=['finish','repeat'].find(key=>draft[key].some(value=>equalConditions(value,status)))||'';
      select(outcomeHost,t('收到「{outcome}」后',{outcome:label}),branch,[['',t('继续等待')],['repeat',t('退修后重新提交')],['finish',t('继续后续步骤')]],value=>{
        for(const key of ['finish','repeat'])draft[key]=draft[key].filter(old=>!equalConditions(status,old));
        if(value)draft[value].push(status);
        paintHandoffPreview();
      });
    }
  }
  function chooseHandoffWaitMode(){
    const draft=draftWait();draft.mode=handoffWaitMode.value;
    if(draft.mode&&!selectedDelivery()&&!draft.original&&handoffDeliveryChoices.has('verdict')){
      handoffResult.value='verdict';
    }
    setupDefaultOutcomes(draft,selectedDelivery());
    refreshHandoffWait();
  }
  function refreshHandoffWait(){
    paintHandoffProposer();paintHandoffWait();paintDiscussion();paintHandoffPreview();
  }
  function updateHandoffDelivery(){
    handoffResultOptions();
    const result=selectedDelivery();
    for(const draft of handoffWaitDrafts){
      const outcomes=availableWaitOutcomes(draft,handoffMaterial.value,result);
      for(const key of ['finish','repeat'])draft[key]=draft[key].filter(status=>outcomes.some(value=>equalConditions(value,status)));
      if(draft.mode)setupDefaultOutcomes(draft,result);
    }
    refreshHandoffWait();
  }
  function syncHandoffRoles(resetLaunch=false){
    const fields=rosterFields(),reserved=fields.map(([role])=>role.value);
    for(const [role] of fields){
      for(const option of role.options)option.disabled=option.value!==role.value&&reserved.includes(option.value);
    }
    $('studio-handoff-add-role').hidden=fields.length>=roleList().length;
    const resident=reserved.some(id=>groupsFor(id).some(([,g])=>g.count>0));
    $('studio-handoff-only-label').hidden=!resident;
    if(resetLaunch)handoffOnly.checked=!resident||(!editedHandoff&&base==='blank');
    handoffResultOptions();refreshHandoffWait();
  }
  function setHandoffRoleChoices(select,id){
    select.replaceChildren(...roleList().map(role=>new Option(nameOf('characters',role),role)));
    select.value=id;
    select.onchange=()=>syncHandoffRoles(true);
  }
  function addHandoffPartner(id,count=1){
    const row=el('div','studio-handoff-recipient');
    const role=el('select'),copies=el('input');
    setHandoffRoleChoices(role,id);role.required=true;
    copies.type='number';copies.min=1;copies.step=1;copies.required=true;copies.value=count;
    copies.oninput=()=>syncHandoffRoles();
    field(row,t('角色'),role);field(row,t('每项份数'),copies);
    const remove=button(t('移除角色'),()=>{row.remove();syncHandoffRoles(true);handoffRole.focus();});
    row.append(remove);handoffPartners.append(row);
    return role;
  }
  function handoffSourceOptions(preserve=''){
    const material=handoffMaterial.value,rule=root().triggers?.[editedHandoff];
    const options=lockedHandoff?[['existing',taskHandoffCondition(rule,nameOf('states',material))]]:conditionsFor(material);
    if(preserve==='choose')options.unshift(['',t('选择触发时机')]);
    handoffCondition.replaceChildren(...options.map(([key,label])=>new Option(label,key)));
    if(preserve==='choose')handoffCondition.value='';
    else if(options.some(([key])=>key===preserve))handoffCondition.value=preserve;
    handoffResultOptions();
    paintHandoffPreview();
  }
  function renderHandoffSummary(host,rows){
    host.replaceChildren(...rows.flatMap(([label,value])=>[el('dt','',label),el('dd','',value)]));
  }
  function waitingSummary(mode,roles,members){
    if(!mode)return t('提交后继续');
    if(mode==='roles')return members.length?t('只等 {roles}',{roles:handoffParts(members.map(id=>[id,roles[id]])).join(listSeparator)}):t('请选择必须答复的角色');
    if(mode==='first')return t('采用最先确认的有效结论');
    if(mode==='majority'){
      const count=Object.values(roles).reduce((sum,n)=>sum+n,0);
      return t('同一结论达到 {required} / {count} 份才继续',{required:Math.floor(count/2)+1,count});
    }
    return t('等全部承办结果');
  }
  function discussionSummary(rule){
    return discussionMode(rule)==='wake'?t('可点名唤醒。等待中的追问收到对应答复后继续。'):
      discussionMode(rule)==='thread'?t('参与者可在任务内讨论'):t('关闭');
  }
  function deliverySummary(result,roles,material){
    return result==='review'?t('通过后进入正式材料，退回后可修订'):
      result?deliveryLabel(result):handoffLegacyDelivery(roles,material)||t('仅派工');
  }
  function handoffPublicationStep(flow,step,material){
    return doc('flows',flow).steps.find(next=>next.input_from_step===step.id&&
      next.permissions?.write?.[material]?.actions?.includes('append'));
  }
  function handoffFinalFromFlow(flow,step){
    const final=root().project?.completion?.material;
    return final&&handoffPublicationStep(flow,step,final)?final:'';
  }
  function waitingActions(wait,final){
    const labels=outcomes=>(outcomes||[]).map(status=>typeof status==='string'?conditionLabel('status',status):
      Object.entries(status).map(pair=>pair.join(' = '))[0]).join(listSeparator);
    const steps=[];
    if(labels(wait.finish_on))steps.push(final?t('{outcome}后保存到「{material}」，随后结束课题',{outcome:labels(wait.finish_on),material:final}):t('{outcome}后继续',{outcome:labels(wait.finish_on)}));
    if(labels(wait.repeat_on))steps.push(t('{outcome}后重新提交',{outcome:labels(wait.repeat_on)}));
    return steps.length?' · '+steps.join('，'):'';
  }
  function paintHandoffPreview(){
    const roster=handoffRoster(),roles=Object.fromEntries(roster),material=handoffMaterial.value,draft=draftWait();
    const trigger=handoffCondition.value?taskHandoffCondition({where:handoffMatch()},nameOf('states',material)):t('请选择触发时机');
    const waiting=waitingSummary(draft?.mode,roles,draft?.members||[]);
    const submitter=draft?.mode&&(draft.binding?waitRoleNames(draft.binding.authors):nameOf('characters',draft.author));
    const pendingFinal=!$('studio-handoff-final-label').hidden&&handoffFinal.value.trim();
    const linkedFinal=draft?.binding&&handoffFinalFromFlow(draft.binding.flow,draft.binding.step);
    const final=pendingFinal||(linkedFinal?nameOf('states',linkedFinal):'');
    const proposer=handoffProposer.value;
    renderHandoffSummary($('studio-handoff-preview'),[
      [t('派工'),(proposer?t('{role}提交 · ',{role:nameOf('characters',proposer)}):'')+trigger+' → '+handoffParts(roster).join(listSeparator)],
      [t('交付'),deliverySummary(selectedDelivery(),roles,material)],
      [t('等待'),(submitter?submitter+' · ':'')+waiting+(draft?.mode?waitingActions({finish_on:draft.finish,repeat_on:draft.repeat},final):'')],
      [t('讨论'),discussionSummary({discussion:handoffDiscussion.value==='wake'?{wake:true}:Boolean(handoffDiscussion.value)})],
    ]);
    const guide=$('studio-handoff-guidance');
    const notes=lockedHandoff?[t('这条交接沿用已有触发条件。')]:[];
    if(roster.some(([,count])=>count>1))notes.push(t('每项份数决定任务名额，本机并发可在课题运行设置中调整。'));
    if(draft?.binding&&!draft.mode)notes.push(t('保存后，所选流程将跳过这处等待。'));
    guide.textContent=notes.join(' ');guide.hidden=!notes.length;
    paintHandoffEffects();
    $('studio-handoff-feedback').textContent='';
  }
  function openHandoff(key='',preset={}){
    const choices=handoffSources();
    if(!choices.length){materialDialog(null,false,null,material=>openHandoff(key,{...preset,material}));return;}
    if(!roleList().length)return openStarters();
    const rule=root().triggers?.[key];
    if(key&&(!rule||!choices.includes(rule.material))){selectedRule=key;openAdvanced('rules');return;}
    editedHandoff=key;
    handoffCleanup.clear();
    const material=rule?.material||preset.material||choices[0];
    const match=rule&&conditionsFor(material).find(([id])=>equalConditions(conditionMatch(material,id),handoffWhere(rule)));
    lockedHandoff=Boolean(rule&&(!match||handoffWaiters(key).length));
    handoffMaterial.replaceChildren(...choices.map(id=>new Option(nameOf('states',id),id)));
    handoffMaterial.value=material;handoffMaterial.disabled=lockedHandoff;handoffCondition.disabled=lockedHandoff;
    $('studio-handoff-new-material').hidden=lockedHandoff;
    const assignments=rule?Object.entries(rule.roles):[];
    const [role,count]=assignments.shift()||[preset.role||selectedRole||roleList()[0],1];
    setHandoffRoleChoices(handoffRole,role);handoffCount.value=count;
    handoffPartners.replaceChildren();
    for(const [partner,copies] of assignments)addHandoffPartner(partner,copies);
    handoffDeliveryChoices=new Map();handoffResult.value='';handoffProposer.replaceChildren();
    initHandoffWait(key,Object.fromEntries(handoffRoster()));
    handoffDiscussion.value=discussionMode(rule||{});
    discussionTools.checked=false;
    $('studio-handoff-title').textContent=rule?t('编辑任务交接'):t('添加任务交接');
    $('studio-handoff-submit').textContent=t('保存交接');
    $('studio-handoff-remove').hidden=!rule;
    $('studio-handoff-advanced').hidden=!rule;
    handoffSourceOptions(match?.[0]||preset.condition);
    handoffResultOptions(rule?.result);syncHandoffRoles(true);
    handoffDialog.showModal();(lockedHandoff?handoffRole:handoffMaterial).focus();
  }
  $('studio-add-handoff').onclick=()=>act(()=>openHandoff());
  $('studio-handoff-new-material').onclick=()=>materialDialog(null,false,null,material=>{
    handoffMaterial.add(new Option(nameOf('states',material),material));
    handoffMaterial.value=material;handoffMaterial.onchange();handoffMaterial.focus();
  });
  $('studio-handoff-add-role').onclick=()=>{
    const selected=handoffRoster().map(([role])=>role);
    const available=roleList().find(role=>!selected.includes(role));
    if(!available)return;
    const control=addHandoffPartner(available);
    syncHandoffRoles(true);control.focus();
  };
  handoffMaterial.onchange=()=>{handoffProposer.replaceChildren();handoffDeliveryChoices=new Map();handoffSourceOptions(editedHandoff?'choose':'');updateHandoffDelivery();};
  handoffCondition.onchange=()=>{handoffDeliveryChoices=new Map();updateHandoffDelivery();};
  handoffResult.onchange=updateHandoffDelivery;
  handoffOnly.onchange=paintHandoffPreview;
  handoffDiscussion.onchange=()=>{paintDiscussion();paintHandoffPreview();};
  discussionTools.onchange=()=>{paintDiscussion();paintHandoffPreview();};
  handoffWaitTarget.onchange=refreshHandoffWait;
  handoffWaitMode.onchange=chooseHandoffWaitMode;
  handoffAuthor.onchange=()=>{const d=draftWait();d.author=handoffAuthor.value;d.target='';refreshHandoffWait();};
  handoffWaitStep.onchange=()=>{draftWait().target=handoffWaitStep.value;paintHandoffPreview();};
  handoffFinal.oninput=()=>{draftWait().final=handoffFinal.value;paintHandoffPreview();};
  handoffProposer.onchange=paintHandoffPreview;
  handoffCount.oninput=()=>syncHandoffRoles();
  $('studio-handoff-close').onclick=()=>handoffDialog.close();
  $('studio-handoff-advanced').onclick=()=>act(()=>applyHandoff('rules'));
  $('studio-handoff-remove').onclick=()=>act(()=>removeHandoff(editedHandoff,true));
  function removeHandoff(key,inDialog=false){
    const rules=root().triggers,rule=rules?.[key];
    if(!rule)return;
    const waiting=handoffWaiters(key),feedback=$(inDialog?'studio-handoff-feedback':'studio-feedback');
    if(waiting.length){
      feedback.textContent=t('流程「{workflows}」仍在等待这条交接。请先调整流程。',{workflows:waiting.map(id=>nameOf('flows',id)).join(listSeparator)});
      if(!inDialog)feedback.focus();
      return;
    }
    if(inDialog)handoffDialog.close();
    delete rules[key];selectedRule='';changed();redraw();
    feedback.textContent='';
    const status=$('studio-feedback');
    const undo=button(t('撤销'),()=>{
      rules[key]=rule;selectedRule=key;changed();redraw();
      status.textContent=t('已撤销移除。');status.focus();
    });
    status.replaceChildren(document.createTextNode(t('已从草稿移除交接。')),undo);status.focus();
  }
  function handoffRolePlan(id,material,count,readFormal,only,groupKeys){
    const roleGroups=groupsFor(id),resident=roleGroups.filter(([,group])=>group.count>0);
    const capacity=roleGroups.filter(([,group])=>Object.hasOwn(group,'max_concurrent'));
    const convert=only&&roleGroups.length===1&&resident.length&&!capacity.length;
    const added=capacity.length||convert?null:gen('handoff_group',groupKeys);
    if(added)groupKeys.push(added);
    const read=rights[id]?.[material]?.read?null:(readFormal?'formal':'bound_record');
    const readScope=read==='bound_record'?'bound_record':limitsFor(id).read?.[material]?.records;
    return {id,material,count,resident,capacity,read,readScope,
      convert:convert?resident[0][0]:null,stop:only&&!convert?resident:[],added};
  }
  function applyHandoffRole(plan){
    const {id,material,count,read,convert,stop,added}=plan;
    if(read){
      if(read==='bound_record')((editLimits(id).read??={})[material]??={}).records=read;
      ((rights[id]??={})[material]??={}).read=true;
    }
    if(convert){
      const group=groups()[convert];delete group.count;group.max_concurrent=count;
    }
    for(const [key] of stop)groups()[key].count=0;
    if(added)groups()[added]={character:id,max_concurrent:count};
  }
  function handoffGrantPlan(rule,waits){
    const result=rule.result,state=result==='review'?handoffProposalSchema(rule.material):doc('states',rule.material);
    const grants=new Map(), statuses=result==='review'?[state.initial_status,...state.proposal.returned]:result||[];
    for(const role of Object.keys(rule.roles))if(statuses.length)grants.set(role,new Set(statuses));
    for(const {wait} of waits){
      if(!wait?.join)continue;
      const outcomes=[...(wait.finish_on||[]),...(wait.repeat_on||[])].filter(value=>typeof value==='string');
      for(const role of waitVoters(wait,rule)){
        const grant=grants.get(role)||new Set();
        for(const outcome of outcomes)grant.add(outcome);
        grants.set(role,grant);
      }
    }
    return [...grants].map(([role,values])=>[role,[...values]]);
  }
  function handoffResultGrant(id,material,outcomes){
    if(!rights[id]?.[material]?.write)return {id,outcomes,action:'add'};
    if(hasOutcomeGrant(id,material,outcomes))return {id,outcomes,action:'keep'};
    const grant=limitsFor(id).write?.[material];
    if(grant?.records!=='bound_record'||!grant.actions?.includes('set_status')||!grant.statuses||grant.fields||grant.transitions){
      throw Error(t('「{role}」对该材料已有写入限制，无法授权所选结论。',{role:nameOf('characters',id)}));
    }
    return {id,outcomes,action:'extend'};
  }
  function allowHandoffResults(material,grants){
    for(const {id,outcomes,action} of grants){
      if(action==='add'){
        grantReviewFlow(id,material,'write',{records:'bound_record',actions:['set_status'],statuses:outcomes});
      }else if(action==='extend'){
        const grant=editLimits(id).write[material];
        grant.statuses=[...new Set([...grant.statuses,...outcomes])];
      }
      const role=doc('characters',id);
      if(!hasReplyTool(role))role.tools.push('task.reply');
    }
  }
  function handoffSourceWriters(rule,independent){
    const seats=Object.values(rule.roles).reduce((sum,count)=>sum+count,0);
    if(independent||Array.isArray(rule.result)&&seats>1)return 0;
    if(rule.result)return seats;
    return Object.entries(rule.roles).reduce((sum,[id,count])=>{
      const completion=doc('characters',id)?.task_completion;
      return sum+(completion?.status_in?.length&&(!completion.material||completion.material===rule.material)&&
        rights[id]?.[rule.material]?.write&&writeActions(id,rule.material).includes('set_status')?count:0);
    },0);
  }
  function handoffSourcesOverlap(first,second){
    const a={record_state:'active',...handoffWhere(first)},b={record_state:'active',...handoffWhere(second)};
    return Object.entries(a).every(([path,value])=>!Object.hasOwn(b,path)||equalConditions(value,b[path]));
  }
  function handoffWriteConflict({key,rule,waits}){
    const writers=handoffSourceWriters(rule,waits.some(({wait})=>wait?.join));
    if(writers>1)return true;
    return writers>0&&Object.entries(root().triggers||{}).some(([id,other])=>id!==key&&other.material===rule.material&&
      handoffSourcesOverlap(rule,other)&&handoffSourceWriters(other,handoffWaiters(id).some(flow=>
        doc('flows',flow).steps.some(step=>step.wait_for?.trigger===id&&step.wait_for.join)))>0);
  }
  function handoffUnusedGrants({key,rule,previous,grants}){
    const candidates=new Map(),needed=new Set(grants.map(({id})=>id));
    for(const route of [previous,rule]){
      if(!route)continue;
      const {material}=route;
      for(const id of Object.keys(route.roles)){
        const candidateKey=JSON.stringify([id,material]);
        if(candidates.has(candidateKey)||rule.material===material&&needed.has(id)||
            !rights[id]?.[material]?.write||!writeActions(id,material).includes('set_status'))continue;
        const grant=limitsFor(id).write?.[material],completion=doc('characters',id)?.task_completion;
        const projectCompletion=root().project?.completion;
        const usesGrant=permission=>permission?.write?.[material]||permission?.[material]?.write;
        let reason='';
        if(!boundConclusionOnly(id,material)||!Array.isArray(grant?.statuses)||
            Object.keys(grant).some(field=>!['records','actions','statuses'].includes(field))){
          reason=t('请在材料权限中检查这些写入限制。');
        }else if(Object.entries(root().triggers||{}).some(([other,item])=>other!==key&&item.material===material&&
            Object.hasOwn(item.roles,id))){
          reason=t('该角色还接收此材料的其他交接。');
        }else if((completion&&(!completion.material||completion.material===material))||
            (projectCompletion&&[projectCompletion.material,projectCompletion.goal,projectCompletion.receipt?.material].includes(material)&&
                (!projectCompletion.writer_roles||projectCompletion.writer_roles.includes(id)))||
            groupsFor(id).some(([,group])=>usesGrant(group.permissions))||roleFlows(id).some(flow=>
              doc('flows',flow)?.steps.some(step=>usesGrant(step.permissions)))){
          reason=t('该权限还关联结案、实例组或流程。');
        }
        candidates.set(candidateKey,{id,material,key:candidateKey,statuses:grant?.statuses,reason});
      }
    }
    return [...candidates.values()];
  }
  function revokeHandoffWrite({id,material}){
    delete editLimits(id).write[material];
    rights[id][material].write=false;
  }
  function handoffCapacityLabel(capacity){
    return capacity===null?t('不限'):String(capacity);
  }
  function handoffEffectRows({rule,recipients,grants,proposer,waits,discuss}){
    const rows=[];
    const priorRead=new Set(recipients.map(({id})=>id));
    const priorWrite=new Set(grants.map(({id})=>id));
    if(proposer)priorRead.add(proposer);
    for(const {id,read,readScope,count,resident,capacity,convert,stop,added} of recipients){
      const scope=readScope==='bound_record'?t('本次来源记录'):readScope==='own_authored'?t('本实例的记录'):readScope==='subject'?t('本次工单针对的记录'):t('获准记录');
      const effects=[(read?t('新增读取'):t('已有读取'))+' · '+scope,t('每项 {count} 个名额',{count})];
      if(convert)effects.push(t('常驻 {resident} → 按需并发 {capacity}',{resident:resident[0][1].count,capacity:count}));
      else if(stop.length)effects.push(t('停用 {count} 个常驻实例',{count:stop.reduce((sum,[,g])=>sum+g.count,0)}));
      else if(resident.length)effects.push(t('常驻 {count}',{count:resident.reduce((sum,[,g])=>sum+g.count,0)}));
      if(added)effects.push(t('新增按需并发 {count}',{count}));
      if(capacity.length)effects.push(t('已有按需并发 {count}',{count:capacity.map(([,group])=>handoffCapacityLabel(group.max_concurrent)).join(' + ')}));
      const grant=grants.find(item=>item.id===id);
      if(grant){
        const label={add:t('新增本次记录的结论写入'),extend:t('扩展本次记录的结论写入'),keep:t('使用已有结论写入')}[grant.action];
        effects.push(label+' · '+deliveryLabel(grant.outcomes));
        if(!hasReplyTool(doc('characters',id)))effects.push(t('补开提交结论工具'));
      }
      rows.push([nameOf('characters',id),sentences(effects)]);
    }
    if(proposer)rows.push([nameOf('characters',proposer),t('新增提案权限{access}。',{access:!rights[proposer]?.[rule.material]?.read?t('，并可读取本实例的记录'):''})]);
    for(const {wait,step,author,proposal,final,attachment} of waits){
      if(!wait)continue;
      const effects=[];
      if(!step){
        if(!rights[author]?.[rule.material]?.read&&!priorRead.has(author))effects.push(t('新增本实例的读取权限'));
        if(!proposal&&!rights[author]?.[rule.material]?.write&&!priorWrite.has(author))effects.push(t('新增送审材料的追加权限'));
        priorRead.add(author);
        if(!proposal)priorWrite.add(author);
      }
      if(final){
        const owner=author||attachment?.author;
        if(!rights[owner]?.[final]?.read)effects.push(t('新增成果材料的读取权限'));
        if(!rights[owner]?.[final]?.write)effects.push(t('新增成果材料的追加权限'));
      }
      if(effects.length)rows.push([nameOf('characters',author||attachment?.author),sentences(effects)]);
    }
    if(discuss.length)rows.push([t('任务讨论'),t('为 {roles} 补开讨论工具。',{roles:waitRoleNames(discuss)})]);
    return rows;
  }
  function paintHandoffEffects(){
    const rows=$('studio-handoff-effects'),conflict=$('studio-handoff-conflict'),review=$('studio-handoff-review');
    let plan;
    try{plan=buildHandoffPlan();}
    catch(error){
      renderHandoffSummary(rows,[[t('待补齐'),error.message]]);conflict.hidden=true;review.hidden=true;return;
    }
    renderHandoffSummary(rows,handoffEffectRows(plan));
    conflict.hidden=!handoffWriteConflict(plan);
    const candidates=handoffUnusedGrants(plan);
    for(const key of handoffCleanup)if(!candidates.some(candidate=>candidate.key===key&&!candidate.reason))handoffCleanup.delete(key);
    review.hidden=!candidates.length;
    const list=$('studio-handoff-revocations');list.replaceChildren();
    for(const {id,material,key,statuses,reason} of candidates){
      const role=nameOf('characters',id),label=role+' · '+nameOf('states',material);
      if(reason){list.append(el('li','',t('{label} · 已有结论写入。{reason}',{label,reason})));continue;}
      const item=el('li'),option=el('label','studio-handoff-toggle');
      const title=t('撤回 {label} 的结论写入',{label});
      option.append(tick(title,handoffCleanup.has(key),checked=>{
        if(checked)handoffCleanup.add(key);else handoffCleanup.delete(key);
      }),document.createTextNode(title+(statuses?.length?'（'+deliveryLabel(statuses)+'）':'')));
      item.append(option);list.append(item);
    }
  }
  function buildHandoffPlan(){
    const material=handoffMaterial.value,result=selectedDelivery(),roster=handoffRoster();
    if(!material||!handoffCondition.value||roster.some(([id,n])=>!id||!Number.isSafeInteger(n)||n<1)){
      throw Error(t('请选择材料、触发时机和承办名额。'));
    }
    const roles=Object.fromEntries(roster),review=result==='review';
    if(Object.keys(roles).length!==roster.length)throw Error(t('每个角色只需选一次。用份数安排同一角色接多份工作。'));
    const match=handoffMatch(),state=doc('states',material),proposal=match.record_state==='proposal';
    if(review&&(!proposal||roster.length!==1||roster[0][1]!==1||
        rights[roster[0][0]]?.[material]?.propose))throw Error(t('请选择一个不提交该材料提案的独立审核名额。'));
    if(Array.isArray(result)&&(!supportedHandoffMaterial(state)||
        !result.every(status=>possibleDeliveryStatuses(material).includes(status)))){
      throw Error(t('这份材料暂时不能提交所选结论。请选可用的交付结果。'));
    }
    const rules=root().triggers||{},previous=rules[editedHandoff],key=editedHandoff||gen('handoff',Object.keys(rules));
    const overlap=Object.entries(rules).some(([id,rule])=>id!==editedHandoff&&rule.material===material&&
      equalConditions(handoffWhere(rule),match)&&roster.some(([role])=>Object.hasOwn(rule.roles,role)));
    if(overlap)throw Error(t('同一材料和条件已安排了部分所选角色，请编辑已有交接。'));
    const discussion=handoffDiscussion.value==='wake'?{wake:true}:handoffDiscussion.value==='thread'?true:undefined;
    const rule={material,roles,...(Object.keys(match).length&&!review?{where:match}:{}),
      ...(review&&lockedHandoff&&!equalConditions(match,conditionMatch(material,'proposal'))?{where:match}:{}),
      ...(result?{result}:{}),...(discussion?{discussion}:{})};
    const waits=handoffWaitDrafts.map(draft=>validateHandoffWait(draft,key,rule));
    const independent=waits.some(({wait})=>wait?.join);
    const changedRoster=!previous||previous.material!==material||!equalConditions(previous.roles,roles);
    if(!result&&!independent&&changedRoster&&roster.some(([id,n])=>{
      const completion=doc('characters',id).task_completion;
      return n>1&&completion?.status_in?.length&&(!completion.material||completion.material===material);
    }))throw Error(t('请为各承办名额选择独立交付结论，避免共用记录的结案状态。'));
    const grants=handoffGrantPlan(rule,waits).map(([id,outcomes])=>handoffResultGrant(id,material,outcomes));
    const groupKeys=Object.keys(groups());
    const recipients=roster.map(([id,count])=>handoffRolePlan(id,material,count,review,handoffOnly.checked,groupKeys));
    const discuss=discussion&&discussionTools.checked?[...new Set([
      ...Object.keys(roles),...waits.flatMap(({draft,wait})=>wait?draft.binding?.authors||[draft.author]:[]),
    ])].filter(needsDiscussionTool):[];
    return {key,rule,previous,proposal,proposer:proposal?handoffProposer.value:'',waits,grants,recipients,discuss};
  }
  function applyHandoff(next){
    if(!$('studio-handoff-form').reportValidity())return;
    let plan;
    try{plan=buildHandoffPlan();}
    catch(error){$('studio-handoff-feedback').textContent=t(error.message);return;}
    const {key,rule,previous,proposal,proposer,waits,grants,recipients,discuss}=plan;
    const {material,result}=rule,state=doc('states',material);
    const revoked=handoffUnusedGrants(plan).filter(candidate=>!candidate.reason&&handoffCleanup.has(candidate.key));
    if(discuss.length)enableDiscussionTools(discuss);
    if(Array.isArray(result)&&!state.status_values?.length){
      state.status_values=['pending',...result];state.initial_status='pending';
    }
    if(proposal){
      enableProposals(material);
      if(proposer){
        grantReviewFlow(proposer,material,'propose',{});
        if(!rights[proposer]?.[material]?.read)grantReviewFlow(proposer,material,'read',{records:'own_authored'});
      }
    }
    selectedRule=key;(root().triggers??={})[key]=rule;
    for(const recipient of recipients)applyHandoffRole(recipient);
    allowHandoffResults(material,grants);
    for(const entry of waits)applyHandoffWait(entry,rule);
    for(const candidate of revoked)revokeHandoffWrite(candidate);
    handoffDialog.close();changed();redraw();
    $('studio-feedback').textContent=(previous?t('已在草稿更新交接。'):t('已在草稿添加交接。'))+
      (revoked.length?t('已撤回 {count} 项结论写入权限。',{count:revoked.length}):'');
    if(next){
      openAdvanced(next);
      sections.get(next).fold.querySelector('summary').focus({preventScroll:true});
    }else{
      $('studio-feedback').focus();
    }
  }
  $('studio-handoff-form').onsubmit=event=>{
    event.preventDefault();
    act(()=>applyHandoff());
  };
  function finishPanel(parent){
    const agent=root(),completion=agent.project?.completion;
    const materials=stateList().filter(id=>(doc('states',id).scope||'shared')==='shared');
    select(parent,t('完成依据'),completion?.material,[['',t('手动或按运行上限结束')],...materials.map(id=>[id,nameOf('states',id)])],m=>{
      agent.project??={};
      if(!m)delete agent.project.completion;
      else{
        const state=doc('states',m),key=Object.keys(state.domain_fields)[0];
        const where=state.status_values?.length?{status:state.status_values.at(-1)}:key?{['domain.'+key]:''}:{record_state:'active'};
        agent.project.completion={...completion,material:m,where,writer_roles:roleList().filter(id=>rights[id]?.[m]?.write)};
      }
      redraw();
    });
    if(completion){
      predicates(parent,completion.material,completion.where,t('完成条件'));
      const goal=materials.find(id=>doc('states',id).kind==='project_goal');
      if(goal&&goal!==completion.material){
        const label=el('label','studio-inline');
        label.append(tick(t('保存验收结果时确认项目目标完成'),completion.goal===goal,on=>{
          if(on)completion.goal=goal;else{delete completion.goal;delete completion.receipt;}
          redraw();
        }),document.createTextNode(t('在目标验收阶段保存结果并确认完成')));parent.append(label);
        if(completion.receipt)parent.append(el('p','studio-hint',t('最终结案回执：{material}，须关联已保存的验收结果。',{material:nameOf('states',completion.receipt.material)})));
      }
      parent.append(el('p','studio-hint',t('可以确认完成的角色')));
      for(const r of roleList()){
        const label=el('label','studio-inline');label.append(tick(nameOf('characters',r),completion.writer_roles.includes(r),v=>{
          completion.writer_roles=v?[...new Set([...completion.writer_roles,r])]:completion.writer_roles.filter(k=>k!==r);
        }),document.createTextNode(nameOf('characters',r)));parent.append(label);
      }
    }
    const grid=pair(parent);
    for(const [key,label] of [['token_limit',t('项目 Token 上限')],['execution_time_limit',t('执行时长上限（秒）')]]){
      input(grid,label,agent.project?.limits?.[key],v=>{agent.project??={};set((agent.project.limits??={}),key,v);},{type:'number',min:1,placeholder:t('无额外上限')});
    }
  }
  const messageMaterial='user_messages',messageTool='agent.send',messageTools=[messageTool,'agent.peers'];
  const messageFields={
    content:'消息正文。发送身份和时间由框架记录。',
    target_instance_id:'接收消息的实例。',
    target_node_id:'接收方所在节点。',
    delivery_mode:'接收方的下一轮开始时投递。'
  };
  function messagesReady(){
    const material=doc('states',messageMaterial);
    const fields=material?.domain_fields||{};
    return material?.scope==='node_private'&&material.kind==='list'&&!material.proposal&&
      Object.keys(messageFields).every(key=>fields[key]?.type==='string')&&
      Object.entries(fields).every(([key,field])=>!field.required||key==='delivery_state'||Object.hasOwn(messageFields,key))&&
      (!fields.delivery_mode.enum||fields.delivery_mode.enum.includes('next_round'))&&
      (!fields.delivery_state||(fields.delivery_state.type==='string'&&
        (!fields.delivery_state.enum||fields.delivery_state.enum.includes('saved'))));
  }
  function boundedMailbox(id,side){
    const grant=limitsFor(id)[side]?.[messageMaterial],fields=grant?.fields;
    const necessary=Object.keys(messageFields);
    if(side==='write'&&doc('states',messageMaterial)?.domain_fields?.delivery_state)necessary.push('delivery_state');
    return (side==='read'&&grant?.records&&grant.records!=='all')||
      (fields&&!fields.includes('domain')&&!necessary.every(key=>fields.includes('domain.'+key)));
  }
  function canReceiveMessage(id){
    return !!rights[id]?.[messageMaterial]?.read&&!boundedMailbox(id,'read');
  }
  function canSendMessage(id){
    const role=doc('characters',id);
    return !!rights[id]?.[messageMaterial]?.write&&!boundedMailbox(id,'write')&&writeActions(id,messageMaterial).includes('append')&&
      (!Array.isArray(role.tools)||role.tools.includes(messageTool));
  }
  function newMessageMaterial(){
    return {kind:'list',scope:'node_private',show_in_web:false,domain_fields:Object.fromEntries(
      Object.entries(messageFields).map(([key,description])=>[key,{type:'string',description,required:true}])
    )};
  }
  function setMessagePermission(id,side,enabled){
    if(!messagesReady()){
      if(doc('states',messageMaterial))throw Error(t('现有消息材料不支持本机私信。'));
      docs['states/'+messageMaterial+'.yaml']=newMessageMaterial();
    }
    const role=doc('characters',id);
    const recipient=(rights[id]??={})[messageMaterial]??={};
    if(side==='read'&&enabled&&!limitsFor(id).read?.[messageMaterial]){
      (editLimits(id).read??={})[messageMaterial]={};
    }
    if(side==='write'){
      if(enabled){
        const grants=editLimits(id).write??={};
        const grant=grants[messageMaterial]??={};
        grant.actions=[...new Set([...(grant.actions||source.write_actions?.[id]?.[messageMaterial]||[]),'append'])];
        for(const tool of messageTools){
          if(Array.isArray(role.tools)&&!role.tools.includes(tool))role.tools.push(tool);
          if(!source.tools.includes(tool))source.tools.push(tool);
        }
      }else if(Array.isArray(role.tools)){
        role.tools=role.tools.filter(name=>!messageTools.includes(name));
      }
    }
    recipient[side]=enabled;
    changed();redraw();
  }
  function messagePanel(parent){
    const material=doc('states',messageMaterial);
    parent.append(el('p','studio-hint',t('私信发给本节点已有的实例，对方下一轮收到。已承接同一次提交的角色可以查找有收信权限的同伴。')));
    if(material&&!messagesReady()){
      const reason=(material.scope||'shared')==='shared'?t('当前方案使用项目共享的用户消息。改成私信会影响已有消息和权限。'):
        t('当前方案的用户消息字段与本机私信不兼容，请在 YAML 核对其范围和字段。');
      parent.append(el('p','studio-hint',reason));return;
    }
    const table=el('table','studio-checks');
    const heading=table.createTHead().insertRow();
    for(const text of [t('角色'),t('发送'),t('接收')]){
      const cell=el('th','',text);cell.scope='col';heading.append(cell);
    }
    const body=table.createTBody();
    for(const id of roleList()){
      const role=doc('characters',id),name=nameOf('characters',id),row=body.insertRow();
      const first=el('th','',name);first.scope='row';row.append(first);
      for(const [side,label] of [['write',t('可以发送')],['read',t('可以接收')]]){
        const checked=messagesReady()&&(side==='read'?canReceiveMessage(id):canSendMessage(id));
        const box=el('input');box.type='checkbox';box.checked=checked;
        const cell=row.insertCell(),accessibleName=t('{name} · {action}本机私信',{name,action:label});
        box.setAttribute('aria-label',accessibleName);cell.append(box);
        if(messagesReady()&&boundedMailbox(id,side)){
          box.disabled=true;
          cell.append(el('small','studio-mailbox-warning',t('需检查高级权限')));
          continue;
        }
        if(side==='write'&&checked&&messageTools.some(tool=>(role.required_tools||[]).includes(tool))){
          box.disabled=true;box.title=t('该角色已将私信工具设为必需。');
        }
        box.onchange=()=>act(()=>{
          setMessagePermission(id,side,box.checked);
          [...parent.querySelectorAll('input')].find(input=>input.getAttribute('aria-label')===accessibleName)?.focus({preventScroll:true});
        });
      }
    }
    parent.append(table);
  }
  function renderMessages(){
    const body=$('studio-messages-body');
    body.replaceChildren();
    messagePanel(body);
  }
  $('studio-open-messages').onclick=()=>{
    renderMessages();
    $('studio-messages-dialog').showModal();
  };
  $('studio-messages-close').onclick=()=>$('studio-messages-dialog').close();
  function grantReviewFlow(id,material,side,grant){
    const settings=editLimits(id);
    (settings[side]??={})[material]=grant;
    ((rights[id]??={})[material]??={})[side]=true;
  }
  function reviewStepScope(id,final,onlyFinal=false){
    const grant=limitsFor(id),result={};
    for(const material of stateList())for(const side of ['read','write','propose']){
      if(!rights[id]?.[material]?.[side]||side==='write'&&(onlyFinal?material!==final:material===final))continue;
      (result[side]??={})[material]=clone(grant[side]?.[material]||
        (side==='write'?{actions:writeActions(id,material)}:{}));
    }
    return result;
  }
  function attachableFinalStep(binding){
    if(binding?.authors.length!==1)return null;
    const author=binding.authors[0],flow=binding.flow;
    if(roleFlows(author).length!==1)return null;
    const steps=doc('flows',flow).steps,index=steps.indexOf(binding.step);
    const following=steps.slice(index+1);
    if(following.length>1||following.some(step=>step.input_from_step!==binding.step.id||step.wait_for))return null;
    return {author,flow,earlier:steps.slice(0,index+1),publish:following[0]};
  }
  function validateHandoffFinal(final,material,author,wait){
    const existing=final&&doc('states',final);
    const finalField=existing?Object.keys(existing.domain_fields).find(field=>existing.domain_fields[field].type==='string'):'正文';
    if(final&&(final===material||!validSchemeName(final)))throw Error(t('请填写与送审材料不同的成果名称。'));
    if(existing&&(existing.kind!=='list'||!finalField||(existing.scope||'shared')!=='shared'||existing.proposal)){
      throw Error(t('请将最终成果保存到可填写正文的共享列表，或输入一个新名称。'));
    }
    if(final&&!wait.finish_on?.length)throw Error(t('要保存最终成果，请先设置通过后继续。'));
    if(final&&rights[author]?.[final]?.write&&!writeActions(author,final).includes('append')){
      throw Error(t('所选提交者无法向该成果材料追加正文。'));
    }
    return finalField;
  }
  function finalMaterialIdentifier(name){
    if(!name)return '';
    const lower=name.toLowerCase();
    return stateList().find(id=>id.toLowerCase()===lower||nameOf('states',id).toLowerCase()===lower)||materialIdentifier(name);
  }
  function configureFinalMaterial(author,final,displayName){
    if(!doc('states',final))docs['states/'+final+'.yaml']={kind:'list',disclose_submission_schema:true,domain_fields:{
      正文:{type:'string',required:true,description:'已通过审核的最终交付全文。'},
    },...(displayName!==final?{name:displayName}:{})};
    if(!rights[author]?.[final]?.write)grantReviewFlow(author,final,'write',{actions:['append']});
    if(!rights[author]?.[final]?.read)grantReviewFlow(author,final,'read',{records:'own_authored'});
    (root().project??={}).completion={material:final,where:{record_state:'active'},writer_roles:[author]};
  }
  function instructFinalStep(flow,step,final,field,material){
    const authored=docs[step.prompt];
    writeStepPrompt(flow,step,(authored?authored.trim()+'\n\n':'')+
      '按已确认结果制作最终交付。用 state.append 将完整成果保存到「'+final+'」的 '+field+' 字段。'+
      '如果前一步未提供全文，请参考最近一份已获确认的「'+material+'」。确认保存后结束。');
  }
  function validateHandoffWait(draft,key,rule){
    if(!draft.mode){
      if(draft.binding&&handoffFinalFromFlow(draft.binding.flow,draft.binding.step)){
        throw Error(t('这处等待控制最终成果的保存。请保留一种等待方式。'));
      }
      return {draft};
    }
    const {material,result,roles}=rule;
    const state=doc('states',material),proposal=handoffMatch().record_state==='proposal';
    const join=waitRolesDraft(draft,roles,result);
    if(Array.isArray(join)&&(!join.length||join.some(role=>!Object.hasOwn(roles,role)))){
      throw Error(t('请选择仍在承办这项任务的必等角色。'));
    }
    if(join&&proposal)throw Error(t('直接审核提案时请选择「等全部承办结果」。'));
    const outcomes=availableWaitOutcomes(draft,material,result);
    const chosen=[...draft.finish,...draft.repeat];
    if(!chosen.length||chosen.some(status=>!outcomes.some(value=>equalConditions(status,value)))){
      throw Error(t('请为这次等待选择至少一种有效结论及后续动作。'));
    }
    if(join&&chosen.some(status=>typeof status!=='string')){
      throw Error(t('独立结论请用材料状态。已有业务字段条件可在「等全部承办结果」下继续使用。'));
    }
    const wait={trigger:key,...(join?{join}:{}),
      ...(draft.finish.length?{finish_on:draft.finish}:{}),...(draft.repeat.length?{repeat_on:draft.repeat}:{}),
      ...(!draft.original||draft.original.required?{required:true}:{})};
    if(draft.binding){
      const completion=root().project?.completion;
      const finalMaterial=handoffFinalFromFlow(draft.binding.flow,draft.binding.step);
      let renameFinal;
      if(finalMaterial&&!completion?.goal&&draft.final!==undefined){
        const name=draft.final.trim();
        if(!name)throw Error(t('请为定稿材料填写名称。'));
        if(stateList().some(id=>id!==finalMaterial&&[id,nameOf('states',id)].some(label=>label.toLowerCase()===name.toLowerCase()))){
          throw Error(t('已有同名材料，请换一个定稿名称。'));
        }
        if(name!==nameOf('states',finalMaterial))renameFinal={material:finalMaterial,name};
      }
      const attachment=!proposal&&!completion&&attachableFinalStep(draft.binding);
      const finalName=attachment&&draft.final?.trim(),final=finalMaterialIdentifier(finalName);
      const finalField=final&&validateHandoffFinal(final,material,attachment.author,wait);
      return {draft,wait,step:draft.binding.step,final,finalName,finalField,attachment,renameFinal};
    }
    const author=draft.author;
    if(!roleList().includes(author))throw Error(t('请选择提交任务并等待结果的角色。'));
    if(proposal&&author!==handoffProposer.value&&!rights[author]?.[material]?.propose){
      throw Error(t('请让选中的提交者获得本材料的提案权限。'));
    }
    if(!supportedHandoffMaterial(state))throw Error(t('创建等待步骤时请选择支持交付结论的科研材料。'));
    const configured=roleFlows(author);
    if(configured.length){
      const target=waitTargetOptions(author).find(item=>item.value===draft.target);
      if(!target)throw Error(t('请选择已有流程中紧接提交的一步。'));
      return {draft,wait,step:target.step};
    }
    const finalName=proposal||root().project?.completion?'':draft.final.trim(),final=finalMaterialIdentifier(finalName);
    const finalField=validateHandoffFinal(final,material,author,wait);
    if(!proposal&&rights[author]?.[material]?.write&&!writeActions(author,material).includes('append')){
      throw Error(t('提交新稿需要追加权限。请在此打开提交者的写入权限，或选择另一份送审材料。'));
    }
    return {draft,wait,author,proposal,final,finalName,finalField};
  }
  function applyHandoffWait(plan,rule){
    const {draft,step,wait,author,proposal,final,finalName,finalField,attachment,renameFinal}=plan;
    if(!wait){
      if(draft.binding)delete draft.binding.step.wait_for;
      return;
    }
    if(step){
      step.wait_for=wait;
      if(renameFinal)doc('states',renameFinal.material).name=renameFinal.name;
      if(final&&attachment){
        const {author,flow,earlier}=attachment;
        const publish=attachment.publish||{id:gen('publish_final',earlier.map(s=>s.id)),input_from_step:step.id};
        configureFinalMaterial(author,final,finalName);
        for(const previous of earlier){
          previous.permissions??=reviewStepScope(author,final);
          if(previous.permissions.write)delete previous.permissions.write[final];
        }
        publish.permissions??=reviewStepScope(author,final,true);
        (publish.permissions.write??={})[final]=clone(limitsFor(author).write?.[final]||{actions:['append']});
        instructFinalStep(flow,publish,final,finalField,rule.material);
        if(!attachment.publish)doc('flows',flow).steps.push(publish);
      }
      return;
    }
    const material=rule.material,role=doc('characters',author);
    if(!rights[author]?.[material]?.read)grantReviewFlow(author,material,'read',{records:'own_authored'});
    if(!proposal&&!rights[author]?.[material]?.write)grantReviewFlow(author,material,'write',{actions:['append']});
    if(final)configureFinalMaterial(author,final,finalName);
    const dispatch={id:'submit_for_review'},reply={id:'await_review',wait_for:wait},steps=[dispatch,reply];
    const publish=final?{id:'save_final_draft',input_from_step:reply.id}:null;
    if(publish){
      dispatch.permissions=reviewStepScope(author,final);
      reply.permissions=reviewStepScope(author,final);
      publish.permissions=reviewStepScope(author,final,true);
      steps.push(publish);
    }
    const flow=gen('review_and_finalize',flowList());
    docs['flows/'+flow+'.yaml']={steps};
    role.execution={...role.execution,mode:'flow',flow,loop:{...role.execution?.loop,max_cycles:1}};
    const route=JSON.stringify(wait.trigger),submission=material;
    writeStepPrompt(flow,dispatch,
      '按角色职责准备本次提交。用 task.delegate 选择规则 '+route+'，将「'+submission+'」的业务字段填入 fields。确认提交后结束本轮。');
    writeStepPrompt(flow,reply,
      '先检查本轮输入。若收到点名追问，用 task.discuss 逐条以 reply_to 引用该问题的序号答复，再结束当前讨论轮。'+
      '收到正式结果时，匹配退修分支就按意见用 task.delegate 重新提交。'+
      (proposal?'用 state.get 读出当前提案的 proposal_revision，重交时以 replace_id 引用原提案编号，以 expected_revision 填入这个版本。':'请提交一份完整的新稿。')+
      (final?'符合继续条件时，将审核通过的完整内容交下一步保存。':'符合继续条件时，按角色职责继续工作。'));
    if(publish)instructFinalStep(flow,publish,final,finalField,material);
  }
  function acceptanceCondition(where){
    if(Array.isArray(where?.any_of))return where.any_of.map(item=>'（'+acceptanceCondition(item)+'）').join(t(' 或 '));
    return Object.entries(where||{}).map(([key,value])=>{
      if(key==='material')return t('来自「{material}」',{material:nameOf('states',value)});
      const choices=Array.isArray(value)?value:[value];
      if(key==='author.role_id')return t('作者为 {authors}',{authors:choices.map(id=>nameOf('characters',id)).join(t(' 或 '))});
      if(key==='status')return t('状态为 {statuses}',{statuses:choices.map(item=>conditionLabel('status',item)).join(t(' 或 '))});
      return conditionLabel(key,value);
    }).join(listSeparator);
  }
  function renderAcceptanceOverview(){
    const host=$('studio-acceptance'),entries=[];
    for(const material of stateList()){
      const statuses=Object.entries(doc('states',material).status_requirements||{}).flatMap(([status,rule])=>{
        const evidence=acceptanceCondition(rule.evidence_where);
        const conditions=[
          rule.where?acceptanceCondition(rule.where):null,
          rule.reason?t('填写理由'):null,
          evidence?t('引用符合条件的证据（{evidence}）',{evidence}):rule.evidence_refs?t('提供证据引用'):null,
          rule.evidence_subject?t('证据的「{field}」指向当前记录',{field:rule.evidence_subject}):null,
        ].filter(Boolean);
        return conditions.length?[[conditionLabel('status',status),conditions.join(' · ')]]:[];
      });
      if(statuses.length)entries.push([material,nameOf('states',material),statuses]);
    }
    const completion=root().project?.completion;
    if(completion){
      const {material,where,writer_roles,goal,receipt}=completion;
      const requirements=[
        [t('条件'),'「'+nameOf('states',material)+'」 · '+acceptanceCondition(where)],
        [t('负责角色'),waitRoleNames(writer_roles||[])],
      ];
      if(goal)requirements.push([t('项目目标'),nameOf('states',goal)]);
      if(receipt)requirements.push([t('回执'),t('「{material}」 · {condition} · 通过「{field}」关联成果',{material:nameOf('states',receipt.material),condition:acceptanceCondition(receipt.where),field:receipt.result_ref.replace(/^domain\./,'')})]);
      entries.push([material,t('项目结项'),requirements]);
    }
    host.hidden=!entries.length;
    if(!entries.length){host.replaceChildren();return;}
    const cards=entries.map(([material,title,requirements])=>{
      const card=el('div','studio-acceptance-card'),head=el('div','studio-acceptance-card-heading');
      const open=button(t('查看材料'),()=>choose('material',material),'guide-action');
      open.setAttribute('aria-label',t('查看材料 {material}',{material:nameOf('states',material)}));
      head.append(el('h4','',title),open);
      const copy=el('dl','studio-handoff-summary');renderHandoffSummary(copy,requirements);
      card.append(head,copy);return card;
    });
    host.replaceChildren(el('h3','',t('验收与结项')),...cards);
  }
  function workflowTaskEntries(){
    const workflow=root().workflow;
    return workflow&&typeof workflow==='object'&&workflow.tasks&&typeof workflow.tasks==='object'?Object.entries(workflow.tasks):[];
  }
  function renderWorkflowOverview(){
    const workflow=root().workflow;
    const entries=workflowTaskEntries().filter(([,def])=>def&&typeof def==='object');
    if(!workflow||typeof workflow!=='object'||!entries.length)return [];
    const nextLabel=target=>target==='finish'?t('结项'):target==='wait'?t('等待人工处理'):String(target);
    const watchers=workflow.watchers&&typeof workflow.watchers==='object'?Object.entries(workflow.watchers):[];
    const taskIds=new Set(entries.map(([id])=>id));
    const connected=new Set();
    for(const [,w] of watchers)if(w?.open&&taskIds.has(w.open))connected.add(w.open);
    for(const [id,def] of entries){
      for(const target of Object.values(def.on_result||{})){
        if(target==='finish'||taskIds.has(target)){
          connected.add(id);
          if(taskIds.has(target))connected.add(target);
        }
      }
    }
    const chainEntries=entries.filter(([id])=>connected.has(id));
    const poolEntries=entries.filter(([id])=>!connected.has(id));

    const buildCard=([id,def])=>{
      const card=el('div','studio-wf-card');
      const head=el('div','studio-wf-card-head');
      head.append(el('strong','',id));
      if(def.claim==='passive'){
        const cap=typeof def.max_claims==='number'?t('被动申领')+' · '+def.max_claims:t('被动申领');
        head.append(el('span','studio-wf-pill',cap));
      }
      card.append(head);
      const meta=el('div','studio-wf-card-meta');
      meta.append(el('span','',t('接手')+' · '+nameOf('characters',def.assignee)));
      if(def.subject)meta.append(el('span','',t('针对 {material}',{material:nameOf('states',def.subject)})));
      card.append(meta);
      const outcomes=Array.isArray(def.outcomes)&&def.outcomes.length?def.outcomes:['done'];
      const outs=el('div','studio-wf-outcomes');
      for(const outcome of outcomes){
        const target=def.on_result?.[outcome];
        const cls=target==='finish'?'is-finish':target==='wait'?'is-wait':'';
        outs.append(el('span','studio-wf-outcome '+cls,target?outcome+' → '+nextLabel(target):outcome));
      }
      card.append(outs);
      return card;
    };

    const previewLi=el('li','studio-wf-preview-item');
    const preview=el('div','studio-wf-preview');

    if(chainEntries.length){
      const lane=el('div','studio-wf-lane');
      if(poolEntries.length)lane.append(el('span','studio-wf-lane-label',t('交接链路')));
      const row=el('div','studio-wf-row');
      for(const [wid,item] of watchers){
        const wbox=el('div','studio-wf-watcher');
        const where=item?.where&&typeof item.where==='object'?Object.entries(item.where).map(([k,v])=>k+'='+v).join(', '):'';
        wbox.append(el('strong','',t('值守')+' · '+nameOf('states',item?.material||wid)),
          el('small','',where?where+' → '+(item?.open||''):'→ '+(item?.open||'')));
        row.append(wbox,el('span','studio-wf-arrow','→'));
      }
      let hasFinish=false;
      chainEntries.forEach((entry,idx)=>{
        const [id,def]=entry;
        if(idx>0){
          const [prevId,prevDef]=chainEntries[idx-1];
          const fwd=Object.entries(prevDef.on_result||{}).filter(([,tgt])=>tgt===id).map(([o])=>o);
          const bwd=Object.entries(def.on_result||{}).filter(([,tgt])=>tgt===prevId).map(([o])=>o);
          if(fwd.length||bwd.length){
            const conn=el('span','studio-wf-conn');
            if(fwd.length)conn.append(el('small','',fwd.join('/')));
            conn.append(el('span','studio-wf-arrow',fwd.length&&bwd.length?'⇄':fwd.length?'→':'←'));
            if(bwd.length)conn.append(el('small','',bwd.join('/')));
            row.append(conn);
          }
        }
        if(Object.values(def.on_result||{}).includes('finish'))hasFinish=true;
        row.append(buildCard(entry));
      });
      if(hasFinish){
        row.append(el('span','studio-wf-arrow','→'),el('span','studio-wf-finish',t('结项')));
      }
      lane.append(row);
      preview.append(lane);
    }

    if(poolEntries.length){
      const lane=el('div','studio-wf-lane');
      lane.append(el('span','studio-wf-lane-label',t('开放工单池')));
      const row=el('div','studio-wf-row');
      for(const entry of poolEntries)row.append(buildCard(entry));
      lane.append(row);
      preview.append(lane);
    }

    previewLi.append(preview);
    const hint=el('li','studio-hint',t('workflow 由 YAML 编辑；运行时编译为工单材料、派工规则与结项条件。'));
    return [previewLi,hint];
  }
  function renderCollaboration(){
    const entries=Object.entries(root().triggers||{}),list=$('studio-handoff-list');
    const workflowRows=renderWorkflowOverview(),hasWorkflow=workflowRows.length>0;
    const add=$('studio-add-handoff'),hasMaterials=handoffSources().length>0;
    const hasRoles=roleList().length>0;
    add.textContent=!hasMaterials?t('添加共享材料'):!hasRoles?t('添加接手角色'):t('添加交接');
    $('studio-handoff-summary').textContent=entries.length||hasWorkflow?'':!hasMaterials?
      t('先建一份共享材料，用它决定何时派工。'):!hasRoles?t('选一个角色来接手工作。'):t('选择何时派工，以及谁来办理。');
    $('studio-handoff-summary').hidden=entries.length>0||hasWorkflow;
    list.hidden=!entries.length&&!hasWorkflow;
    const rows=[...workflowRows,...entries.map(([key,rule])=>{
      const row=el('li'),copy=el('dl','studio-collab-rule studio-handoff-summary');
      const triggers=taskHandoffCondition({where:handoffWhere(rule)},nameOf('states',rule.material));
      const targets=handoffParts(Object.entries(rule.roles));
      const waits=handoffWaiters(key).flatMap(flow=>{
        const authors=roleList().filter(id=>roleFlows(id).includes(flow));
        return doc('flows',flow).steps.filter(step=>step.wait_for?.trigger===key).map(step=>{
          const label=waitRoleNames(authors)||nameOf('flows',flow),wait=step.wait_for;
          const final=handoffFinalFromFlow(flow,step);
          return label+' · '+waitingSummary(handoffMode(wait,rule.roles),rule.roles,wait.join)+
            waitingActions(wait,final?nameOf('states',final):'');
        });
      });
      renderHandoffSummary(copy,[
        [t('派工'),triggers+' → '+targets.join(listSeparator)],
        [t('交付'),deliverySummary(rule.result,rule.roles,rule.material)+(waits.length?'':t(' · 不等待'))],
        ...(waits.length?[[t('等待'),waits.join(' / ')]]:[]),
        ...(rule.discussion?[[t('讨论'),discussionSummary(rule)]]:[]),
      ]);
      const edit=button(t('编辑交接'),()=>openHandoff(key));
      edit.setAttribute('aria-label',t('编辑交接 · {conditions} · {roles}',{conditions:triggers,roles:targets.join(listSeparator)}));
      row.append(copy,edit);return row;
    })];
    list.replaceChildren(...rows);
    renderAcceptanceOverview();
    renderMessageSummary();
    $('studio-open-messages').disabled=!hasRoles;
  }
  function renderMessageSummary(){
    const names=ids=>ids.map(id=>nameOf('characters',id)).join(listSeparator);
    const roles=roleList(),senders=roles.filter(canSendMessage),receivers=roles.filter(canReceiveMessage);
    const unavailable=doc('states',messageMaterial)&&!messagesReady();
    $('studio-message-summary').textContent=unavailable?t('此方案已有用户消息设置。'):!senders.length&&!receivers.length?
      t('为角色选择发送和接收权限。'):[
        senders.length?t('发送 {roles}',{roles:names(senders)}):t('尚无发送角色'),
        receivers.length?t('接收 {roles}',{roles:names(receivers)}):t('尚无接收角色'),
      ].join(' · ');
  }

  function renderCatalog(){
    const picker=$('studio-base');picker.replaceChildren();
    const existing=$('studio-edit-base'), previous=existing.value;
    existing.replaceChildren(new Option(t('请选择已有配置'),''));
    const basic=el('option','',t('从零创建'));basic.value='blank';picker.append(basic);
    for(const [label,items] of [[t('内置智能体配置'),catalog.templates.filter(item=>!item.path)],[t('发现目录'),catalog.templates.filter(item=>item.path)],[t('我的智能体配置'),catalog.profiles]]){
      if(!items.length)continue;
      const group=el('optgroup');group.label=label;
      for(const item of items){const o=el('option','',configurationLabel(item));o.value=item.id;group.append(o);}
      picker.append(group);
      if(items===catalog.profiles)existing.firstElementChild.after(group.cloneNode(true));
      else existing.append(group.cloneNode(true));
    }
    picker.value=base;
    existing.value=[...existing.options].some(o=>o.value===previous)?previous:'';
    $('studio-library-count').textContent=String(catalog.profiles.length+catalog.templates.length);
    renderStartingChoices();
  }
  const recommendedStarts=[
    ['review-and-finalize',t('复核与定稿'),t('整理员提交完整稿，两位复核员分别给出结论。通过后保存定稿，退回则重送。')],
    ['paper-simplification',t('简化数学论文'),t('逐节检查能否缩短证明，把修订稿交给独立审核员。')],
    ['danus',t('Danus 数学研究'),t('协调员和研究员持续推进，有待审核的数学结论时才派发核验工作。')],
  ];
  const conditionNames={
    pending:t('待处理'),pending_review:t('待审核'),accepted:t('通过'),revise:t('退修'),author_input:t('待作者答复'),
    active:t('有效记录'),proposal:t('新提案'),void:t('已作废'),editing:t('编辑中'),
    review:t('整稿送审'),completion:t('成果验收'),done:t('已完成'),verified:t('已核验'),
    rejected:t('未通过'),needs_revision:t('需要修订'),withdrawn:t('已撤回')
  };
  const commonMaterialNames={
    facts:t('事实图谱'),glossary:t('术语与定义'),recheck_tasks:t('依赖变更复查'),
    helper_tasks:t('研究辅助任务'),project_status:t('课题进展'),goal:t('课题目标')
  };
  function conditionLabel(key,value){
    if(value===null)return key==='domain.stage'?t('尚未登记后续阶段'):t('{field}尚未填写',{field:key.replace(/^domain\./,'')});
    const word=typeof value==='boolean'?(value?t('是'):t('否')):Object.hasOwn(conditionNames,value)?conditionNames[value]:String(value);
    if(['record_state','status'].includes(key))return word;
    if(['domain.stage','domain.kind'].includes(key)&&Object.hasOwn(conditionNames,value))return word;
    return t('{field}为{value}',{field:key.replace(/^domain\./,''),value:word});
  }
  function taskHandoffCondition(rule,material,schema){
    const filters=Object.entries(handoffWhere(rule,schema)).map(([key,value])=>conditionLabel(key,value));
    return filters.length?material+' · '+filters.join(listSeparator):t('{material}有新记录',{material});
  }
  function renderStartingChoices(){
    const cards=$('studio-start-choices'),more=$('studio-start-more');
    cards.replaceChildren($('studio-from-scratch'));
    const spotlight=new Set();
    for(const [id,title,description] of recommendedStarts){
      const item=catalog.templates.find(t=>t.id===id);
      if(!item)continue;
      spotlight.add(id);
      const control=button('',()=>chooseStartingTemplate(item),'studio-start-choice');
      control.dataset.template=id;
      control.setAttribute('aria-pressed',String(startSelection?.item.id===id));
      control.append(el('strong','',title),el('span','',description));
      cards.append(control);
    }
    const rest=catalog.templates.filter(item=>!spotlight.has(item.id));
    more.replaceChildren(new Option(t('选择方案'),''),...rest.map(t=>new Option(configurationLabel(t),t.id)));
    $('studio-start-more-label').hidden=!rest.length;
    more.value=rest.some(t=>t.id===startSelection?.item.id)?startSelection.item.id:'';
  }
  function renderStartingPlan(view,item){
    const manifest=view.documents['agents.yaml'];
    const names=new Map(Object.entries(view.documents).filter(([p])=>/^(states|characters)\/[^/]+\.ya?ml$/.test(p))
      .map(([p,v])=>[p.split('/')[0]+'/'+idOf(p),v.name]));
    const materialDocs=new Map(Object.entries(view.documents).filter(([path])=>path.startsWith('states/')).map(([path,value])=>[idOf(path),value]));
    const displayName=name=>!item.path&&recommendedStarts.some(([id])=>id===item.id)?t(name):name;
    const roleName=id=>{
      const label=names.get('characters/'+id)||id;
      return (!item.path&&i18n?.templateRoleName?.(item.id,id,label))||label;
    };
    const materialName=id=>displayName(names.get('states/'+id))||(materialDocs.get(id)?.kind==='project_goal'?t('项目目标'):
      Object.hasOwn(commonMaterialNames,id)?commonMaterialNames[id]:id);
    const host=$('studio-start-plan');host.replaceChildren();
    const roles=el('div','studio-start-roles');host.append(el('h3','',t('角色分工')),roles);
    const roleDocs=new Map(Object.entries(view.documents).filter(([p])=>p.startsWith('characters/')).map(([p,v])=>[idOf(p),v]));
    const instanceGroups=Object.values(manifest.deployment.instance_groups);
    for(const id of new Set([...instanceGroups.map(g=>g.character),...roleDocs.keys()])){
      const role=roleDocs.get(id);
      if(!role)continue;
      const group=instanceGroups.filter(g=>g.character===id);
      const resident=group.some(g=>g.count>0), onDemand=group.some(g=>Object.hasOwn(g,'max_concurrent')&&g.max_concurrent!==0);
      const activation=resident&&onDemand?t('常驻，也可接新任务'):resident?t('课题启动后开工'):onDemand?t('有对应任务才启动'):t('当前未安排自动运行');
      const flow=role.execution?.flow;
      const item=el('div','studio-start-role');
      item.append(el('strong','',roleName(id)),el('span','',activation));
      if(flow){
        const path=Object.keys(view.documents).find(p=>p.startsWith('flows/')&&idOf(p)===flow);
        const steps=view.documents[path]?.steps;
        if(steps?.length)item.append(el('small','',steps.map(s=>displayName(s.name||s.id)).join(' → ')));
      }
      roles.append(item);
    }
    const handoffs=Object.entries(manifest.triggers||{});
    if(handoffs.length){
      const list=el('ul','studio-start-handoffs');
      for(const [id,rule] of handoffs){
        const result=Object.entries(rule.roles).map(([id,n])=>roleName(id)+(n>1?t('（每次 {count} 份）',{count:n}):''));
        const li=el('li');
        li.append(el('span','',taskHandoffCondition(rule,materialName(rule.material),materialDocs.get(rule.material))),el('span','studio-arrow','→'),el('strong','',result.join(listSeparator)));
        if(rule.discussion)li.append(el('span','studio-hint',discussionLabel(rule)));
        for(const [path,flow] of Object.entries(view.documents)){
          if(!path.startsWith('flows/'))continue;
          for(const step of flow.steps.filter(step=>step.wait_for?.trigger===id)){
            li.append(el('span','',t('「{step}」{policy}',{step:displayName(step.name||step.id),policy:waitJoinLabel(step.wait_for,rule)})));
          }
        }
        list.append(li);
      }
      host.prepend(el('h3','',t('任务怎样交接')),list);
    }
    const finish=manifest.project?.completion;
    if(finish){
      const filters=Object.entries(finish.where||{}).map(([k,v])=>conditionLabel(k,v));
      const writers=(finish.writer_roles||[]).map(roleName);
      const outcome=filters.length?quoteName(filters.join(listSeparator)):t('验收要求');
      host.append(el('h3','',t('何时结束')),el('p','studio-start-finish',
        t('{material}符合{requirements}{approval}',{material:materialName(finish.material),requirements:outcome,approval:writers.length?t('，由{roles}确认。',{roles:writers.join(listSeparator)}):t('时结束。')})));
    }
  }
  async function chooseStartingTemplate(item){
    const generation=++startGeneration,feedback=$('studio-start-feedback');
    $('studio-start-preview').hidden=true;$('studio-start-saved').hidden=true;
    $('studio-start-copy').open=false;
    startSelection={item,requestId:uid()};renderStartingChoices();
    feedback.textContent=t('正在读取方案…');
    try{
      const view=await api(apiRoot+'/source?base='+encodeURIComponent(item.id));
      if(generation!==startGeneration)return;
      startSelection.view=view;
      renderStartingPlan(view,item);
      $('studio-start-name').textContent=templateName(item);$('studio-start-save-name').value=item.name;
      $('studio-start-preview').hidden=false;feedback.textContent='';
      $('studio-start-name').focus();
    }catch(error){
      if(generation===startGeneration)feedback.textContent=t(error.message);
    }
  }
  $('studio-start-more').onchange=()=>{
    const item=catalog.templates.find(t=>t.id===$('studio-start-more').value);
    if(item)act(()=>chooseStartingTemplate(item));
  };
  $('studio-start-save-name').oninput=()=>{if(startSelection)startSelection.requestId=uid();};
  $('studio-start-save').onsubmit=async event=>{
    event.preventDefault();
    const selected=startSelection,form=$('studio-start-save'),name=$('studio-start-save-name').value.trim();
    if(!selected?.view||startSaving||!form.reportValidity())return;
    if(!name){$('studio-start-save-name').setCustomValidity(t('请填写智能体名称。'));form.reportValidity();$('studio-start-save-name').setCustomValidity('');return;}
    startSaving=true;$('studio-start').inert=true;
    const feedback=$('studio-start-feedback');feedback.textContent=t('正在校验和保存…');
    try{
      const result=await api(apiRoot,{name,base:selected.item.id,base_version:selected.view.version,request_id:selected.requestId});
      catalog.profiles=[...catalog.profiles.filter(p=>p.id!==result.id),result];renderCatalog();
      const saved=$('studio-start-saved'),heading=el('h2','',t('已保存「{name}」',{name:result.name}));heading.tabIndex=-1;
      const actions=el('div','studio-actions');actions.append(button(t('用于新课题'),()=>openTask(result),'primary'),
        button(t('详细配置'),()=>editProfile(result.id)),button(t('在配置库中查看'),()=>setTab('library')));
      saved.replaceChildren(heading,actions);saved.hidden=false;feedback.textContent='';
      $('studio-start-preview').hidden=true;$('studio-start').inert=false;heading.focus();
    }catch(error){
      feedback.textContent=t(error.message);
    }finally{startSaving=false;$('studio-start').inert=false;}
  };
  $('studio-start-edit').onclick=()=>act(async()=>{
    const selected=startSelection;
    if(!selected?.view||!canReplace())return;
    const name=$('studio-start-save-name').value.trim();
    await swap(selected.item.id);
    if(base!==selected.item.id)return;
    $('studio-name').value=name;
    persist();setTab('create');choose('role',selectedRole,true);
  });
  const yamlDialog=$('studio-yaml-dialog'),yamlPicker=$('studio-yaml-file'),yamlContent=$('studio-yaml-content');
  const yamlName=$('studio-yaml-name'),yamlLeave=$('studio-yaml-leave');
  let yamlEdit=null;
  function yamlHasEdits(){
    return yamlEdit&&(yamlName.value.trim()!==yamlEdit.name||
      [...yamlEdit.patches].some(([path,value])=>value!==yamlEdit.text.get(path)));
  }
  function returnFromYaml(){
    if(busy)return;
    if(!yamlHasEdits()){yamlDialog.close();return;}
    yamlLeave.hidden=false;
    $('studio-yaml-continue').focus();
  }
  function resumeYaml(){
    yamlLeave.hidden=true;
    yamlContent.focus();
  }
  function authoredDraft(path){
    const value=clone(docs[path]),labels=source.authoredLabels?.[path];
    if(Object.hasOwn(value,'name')&&!(typeof value.name==='string'&&value.name.trim()))delete value.name;
    else if(labels?.name&&!Object.hasOwn(value,'name'))value.name=labels.name;
    if(path.startsWith('flows/'))for(const step of value.steps){
      if(Object.hasOwn(step,'name')&&!(typeof step.name==='string'&&step.name.trim()))delete step.name;
      else if(labels?.steps[step.id]&&!Object.hasOwn(step,'name'))step.name=labels.steps[step.id];
    }
    return value;
  }
  async function openYaml(){
    const requested=source, stamp=saveKey;
    await loadLibrary('config-yaml');
    if(!docs||source!==requested)return;
    const invalid=draftNameIssue();if(invalid)return showSaveIssue(invalid.issue,invalid.message);
    if(yamlEdit?.source!==source||yamlEdit.stamp!==stamp){
      const draft=differences();
      const files=await api(apiRoot+'/yaml-draft',{base,base_version:source.version,...draft});
      if(source!==requested||saveKey!==stamp)return;
      const paths=Object.keys(files).filter(path=>path!=='agents.yaml').sort();
      const text=new Map(['agents.yaml',...paths].map(path=>[path,files[path]]));
      const name=(editingExisting&&!base.startsWith('user:')?baseName():$('studio-name').value|| (base==='blank'?'':baseName())).trim();
      yamlEdit={source,base,stamp,name,requestId:uid(),text,patches:new Map(),revision:editingExisting&&base.startsWith('user:')};
      yamlName.value=name;
    }
    yamlPicker.replaceChildren(...Array.from(yamlEdit.text.keys(),path=>new Option(path,path)));
    $('studio-yaml-feedback').textContent='';$('studio-yaml-add').open=false;yamlLeave.hidden=true;yamlPicker.onchange();
    $('studio-yaml-permission-note').hidden=!Object.keys(differences().permissions).length;
    $('studio-yaml-submit').textContent=t('校验并保存，返回表单');
    $('studio-yaml-download').hidden=!yamlEdit.revision;
    yamlDialog.showModal();yamlContent.focus();
  }
  $('studio-open-yaml').onclick=()=>act(openYaml);
  $('studio-yaml-close').onclick=returnFromYaml;
  $('studio-yaml-continue').onclick=resumeYaml;
  $('studio-yaml-discard').onclick=()=>{
    if(busy)return;
    yamlEdit=null;yamlDialog.close();
  };
  $('studio-yaml-new-file').onclick=()=>{
    const feedback=$('studio-yaml-feedback'),file=$('studio-yaml-filename');
    const kind=$('studio-yaml-kind').value,extension=kind==='prompts'?'.md':'.yaml';
    const stem=file.value.trim().replace(/\.(?:ya?ml|md)$/i,'');
    const valid=kind==='prompts'?/^[\p{L}\p{N}][\p{L}\p{N}_.-]*$/u.test(stem):validSchemeName(stem);
    if(!valid){
      feedback.textContent=t(kind==='prompts'?'文件名请使用文字、数字、下划线、短横线或点，并以文字或数字开头。':'标识须以英文字母或数字开头，只可包含英文字母、数字、下划线、点和短横线，最多 128 个字符。');file.focus();return;
    }
    const path=kind+'/'+stem+extension;
    if([...yamlEdit.text.keys()].some(other=>other.toLowerCase().replace(/\.yml$/i,'.yaml')===path.toLowerCase())){
      feedback.textContent=t('已有同名文件。请从文件列表选择。');file.focus();return;
    }
    yamlEdit.text.set(path,undefined);yamlEdit.patches.set(path,kind==='prompts'?'':'{}\n');
    yamlEdit.requestId=uid();
    yamlPicker.add(new Option(path,path));yamlPicker.value=path;
    file.value='';$('studio-yaml-add').open=false;feedback.textContent=t('已添加到草稿，填写文件后一起保存。');
    yamlPicker.onchange();yamlContent.focus();
  };
  $('studio-yaml-discard-file').onclick=()=>{
    const path=yamlPicker.value;
    if(yamlEdit.text.get(path)!==undefined)return;
    yamlEdit.text.delete(path);yamlEdit.patches.delete(path);yamlEdit.requestId=uid();
    yamlPicker.selectedOptions[0].remove();
    yamlPicker.value='agents.yaml';yamlPicker.onchange();yamlPicker.focus();
  };
  $('studio-yaml-download').onclick=async()=>{
    const feedback=$('studio-yaml-feedback');
    try{
      const response=await scopedFetch(apiRoot+'/'+encodeURIComponent(yamlEdit.base)+'/archive',{headers:operatorHeaders()});
      if(!response.ok){
        const data=await response.json().catch(()=>({}));
        throw Error(data.error?.message||t('无法下载这份已保存的配置。'));
      }
      saveBlob(await response.blob(),baseName()+'.zip');
    }catch(error){feedback.textContent=t(error.message);}
  };
  yamlDialog.oncancel=event=>{
    event.preventDefault();
    if(busy)return;
    if(yamlLeave.hidden)returnFromYaml();else resumeYaml();
  };
  globalThis.document?.addEventListener('cordate:language-change',()=>{if(dirty){clearTimeout(saveTimer);persist();}});
  window.addEventListener('beforeunload',event=>{
    if(!yamlDialog.open||!yamlHasEdits())return;
    event.preventDefault();event.returnValue='';
  });
  yamlContent.oninput=()=>{
    yamlEdit.patches.set(yamlPicker.value,yamlContent.value);yamlEdit.requestId=uid();
    yamlLeave.hidden=true;
    $('studio-yaml-feedback').textContent='';
  };
  yamlName.oninput=()=>{yamlEdit.requestId=uid();yamlLeave.hidden=true;};
  yamlPicker.onchange=()=>{
    const path=yamlPicker.value;
    yamlContent.value=yamlEdit.patches.get(path)??yamlEdit.text.get(path)??'';
    $('studio-yaml-discard-file').hidden=yamlEdit.text.get(path)!==undefined;
    yamlContent.parentElement.firstChild.textContent=path.startsWith('prompts/')?t('提示词内容'):t('YAML 内容');
  };
  $('studio-yaml-form').onsubmit=async event=>{
    event.preventDefault();
    const yaml=yamlEdit,form=$('studio-yaml-form'),feedback=$('studio-yaml-feedback');
    if(busy||source!==yaml?.source||base!==yaml.base||!form.reportValidity())return;
    const name=$('studio-yaml-name').value.trim();
    if(!name){feedback.textContent=t('请填写智能体名称。');return;}
    const changes=differences(),renames=renameRequests();
    const previousPanel=tab==='flows'?'flows':workspacePanel;
    const selection={editing,selectedRole,selectedState,selectedFlow,step:activeFlowStep?.id};
    let path;
    busy=true;form.inert=true;
    try{
      for(const [editedPath,text] of yaml.patches){
        if(text===yaml.text.get(editedPath))continue;
        path=editedPath;
        if(path.startsWith('prompts/')){changes.documents[path]=text;continue;}
        const parsed=ConfigYaml.parseDocument(text,{schema:'core',uniqueKeys:true});
        if(parsed.errors.length)throw Error(parsed.errors[0].message);
        const value=parsed.toJS(),original=yaml.text.get(path);
        const prior=original===undefined?{}:ConfigYaml.parseDocument(original,{schema:'core'}).toJS();
        if(!value||typeof value!=='object'||Array.isArray(value))throw Error(t('请保留 YAML 文件顶层的字段映射。'));
        if(original!==undefined&&same(value,prior))continue;
        changes.documents[path]=value;
        const [kind]=path.split('/'),id=idOf(path);
        if(kind==='characters'&&(!same(value.permissions,prior.permissions)||!same(value.permission_limits,prior.permission_limits))){
          delete changes.permissions[id];
        }
      }
      path='';
      feedback.textContent=t('正在校验原生配置…');
      const endpoint=yaml.revision?apiRoot+'/'+encodeURIComponent(base)+'/revisions':apiRoot;
      rememberSave(yaml.requestId,name,yaml.revision,renames,changes);
      const result=await api(endpoint,{request_id:yaml.requestId,name,base,base_version:source.version,...changes,preserve_labels:true,renames});
      catalog.profiles=[...catalog.profiles.filter(p=>p.id!==result.id),result];
      renderCatalog();
      clearTimeout(saveTimer);sessionStorage.removeItem(storeKey);dirty=false;
      yamlDialog.close();await swap(result.id);
      editingExisting=true;$('studio-name').value=result.name;
      editing=selection.editing;
      selectedRole=renames.characters[selection.selectedRole]||selection.selectedRole;
      selectedState=renames.states[selection.selectedState]||selection.selectedState;
      selectedFlow=renames.flows[selection.selectedFlow]||selection.selectedFlow;
      const step=renames.steps[selection.selectedFlow]?.[selection.step]||selection.step;
      activeFlowStep=doc('flows',selectedFlow)?.steps.find(item=>item.id===step)||null;
      showWorkspacePanel(previousPanel);
      $('studio-feedback').textContent=t('已保存「{name}」。',{name:result.name});$('studio-feedback').focus();
    }catch(error){
      const configPath=error.details?.path;
      if(!path&&configPath){
        path=[...yaml.text.keys()].find(file=>{
          const [directory]=file.split('/'),prefix=directory+'.'+idOf(file);
          return configPath===prefix||configPath.startsWith(prefix+'.');
        })||'';
      }
      const message=error.message.replace(/^Unknown fields: /,t('未知字段：')).replace(/^Missing fields: /,t('缺少必要字段：'));
      feedback.textContent=[path||configPath,message].filter(Boolean).join(' · ');
      if(path){yamlPicker.value=path;yamlPicker.onchange();}
    }finally{busy=false;form.inert=false;if(feedback.textContent&&yamlDialog.open)feedback.focus();}
  };
  function baseName(){
    const item=[...catalog.profiles,...catalog.templates].find(p=>p.id===base);
    return item?.name||source?.documents['agents.yaml']?.name||base;
  }
  function displayedBaseName(){
    const template=catalog.templates.find(item=>item.id===base);
    return template?templateName(template):baseName();
  }
  function configurationNameForTitle(){
    return editingExisting&&!base.startsWith('user:')?displayedBaseName():
      $('studio-name').value.trim()||t('未命名配置');
  }
  function titleIsEditable(){
    return Boolean(source&&(tab==='create'||tab==='flows')&&(!editingExisting||base.startsWith('user:')));
  }
  function paintPageTitle(){
    const editor=tab==='create'||tab==='flows',editTab=tab==='edit'||(tab==='create'&&editingExisting);
    const title=editor?configurationNameForTitle():
      editTab?t('编辑已有智能体'):tab==='start'?t('创建智能体配置'):t('智能体配置库');
    const editable=titleIsEditable(),button=$('studio-title-button');
    $('studio-title-text').textContent=title;
    button.disabled=!editable;
    $('studio-title-edit-icon').hidden=!editable;
    if(editable){
      button.setAttribute('aria-label',t('修改名称：{name}',{name:title}));
      button.title=t('点击修改名称');
    }else{
      button.removeAttribute('aria-label');
      button.removeAttribute('title');
    }
    document.title=t('{title} · Cordate 科研工作台',{title});
  }
  function beginTitleEdit(){
    if(titleEditing||busy||!titleIsEditable())return;
    titleEditing=true;
    const input=$('studio-title-input');
    input.value=$('studio-name').value.trim();
    $('studio-page-title').hidden=true;
    input.hidden=false;
    input.focus();input.select();
  }
  function finishTitleEdit(commit,{refocus=false}={}){
    if(!titleEditing)return;
    const input=$('studio-title-input'),next=input.value.trim(),current=$('studio-name').value.trim();
    titleEditing=false;
    input.hidden=true;$('studio-page-title').hidden=false;
    if(commit&&next!==current&&(next||!(editingExisting&&base.startsWith('user:')))){
      $('studio-name').value=next;
      changed();
    }
    paintPageTitle();
    if(refocus)$('studio-title-button').focus();
  }
  function renderWorkspaceNavigation(){
    const panel=tab==='flows'?'flows':workspacePanel;
    const counts=[roleList().length,materialList().length,Object.keys(root().triggers||{}).length+workflowTaskEntries().length,flowList().length];
    for(const [id,key] of [['studio-view-objects','objects'],['studio-view-collaboration','collaboration'],['studio-flows','flows']]){
      $(id).setAttribute('aria-pressed',String(panel===key));
    }
    $('studio-objects-count').textContent=t('{roles} 个角色 · {materials} 份材料',{roles:counts[0],materials:counts[1]});
    $('studio-collaboration-count').textContent=counts[2]?t('{count} 项交接',{count:counts[2]}):t('按需添加');
    $('studio-flows-count').textContent=counts[3]?t('{count} 条流程',{count:counts[3]}):t('按需添加');
    $('studio-workbench').hidden=panel!=='objects';
    $('studio-collaboration').hidden=panel!=='collaboration';
    $('studio-flow-page').hidden=panel!=='flows';
    $('studio-options').parentElement.hidden=panel==='flows';
    const goal=$('studio-project-goal'),active=editing==='material'&&selectedState&&selectedState===projectGoal();
    if(active)goal.setAttribute('aria-current','true');else goal.removeAttribute('aria-current');
  }
  function showWorkspacePanel(panel,{repaint=true}={}){
    if(panel!=='flows')workspacePanel=panel;
    setTab(panel==='flows'?'flows':'create',repaint);
    persist();
  }
  function setTab(value,repaint=true){
    if(titleEditing)finishTitleEdit(true);
    tab=value;
    const editor=value==='create'||value==='flows', modifying=editingExisting&&editor;
    const personal=modifying&&base.startsWith('user:');
    const editTab=value==='edit'||(value==='create'&&editingExisting);
    paintPageTitle();
    const route=value==='library'?'':value==='start'?'#create':value==='create'?(editingExisting?'#edit/'+encodeURIComponent(base):'#design'):'#'+value;
    if(location.hash!==route)history.replaceState(null,'',location.pathname+(location.search||'')+route);
    $('studio-create').setAttribute('aria-pressed',String(value==='start'||(editor&&!editingExisting)));
    $('studio-edit').setAttribute('aria-pressed',String(editTab||modifying));
    $('studio-library').setAttribute('aria-pressed',String(value==='library'));
    $('studio-edit-picker').hidden=value!=='edit';
    $('studio-start').hidden=value!=='start';
    $('studio-form').hidden=!editor;
    $('studio-base-label').hidden=modifying;
    $('studio-save-copy').hidden=!personal;
    $('studio-save').textContent=personal?t('保存修改'):t('命名并保存');
    if(docs&&editor){if(repaint)redraw();else renderWorkspaceNavigation();}
    $('studio-library-list').hidden=value!=='library';
    $('studio-saved').hidden=value!=='library'||!lastSaved;
    if(value==='library')libraryRows();
  }
  async function editProfile(id){
    if(editingExisting&&source&&base===id&&!lastSaved){setTab('create');return;}
    const saved=!source&&storedDraft();
    if(saved?.editingExisting&&saved.base===id){
      await prepareDraft();setTab('create');return;
    }
    if(!canReplace())return;
    await swap(id);
    if(base!==id)return;
    editingExisting=true;
    $('studio-name').value=baseName();
    persist();setTab('create');choose('role',selectedRole,true);
  }
  function profileButtons(profile,feedback){
    const actions=el('div','studio-actions');
    actions.append(button(t('用于新课题'),()=>openTask(profile),'primary'),
      button(t('编辑智能体配置'),()=>editProfile(profile.id)));
    if(catalog.can_open_folders)actions.append(localFolders.button({target:'agent_profile',key:profile.id},feedback));
    actions.append(button(t('删除智能体配置'),async()=>{
      const draft=storedDraft(), active=base===profile.id;
      const draftWarning=(active&&dirty)||(draft?.base===profile.id&&draft.dirty)?t('此配置的未保存草稿也会清除。'):'';
      if(!window.confirm(t('确定从配置库删除「{name}」？此操作无法撤销。{notice}',{name:profile.name,notice:draftWarning})))return;
      await api(apiRoot+'/'+encodeURIComponent(profile.id),{updated_at:profile.updated_at},'DELETE');
      catalog.profiles=catalog.profiles.filter(item=>item.id!==profile.id);
      if(lastSaved?.id===profile.id)lastSaved=null;
      if(base===profile.id){clearTimeout(saveTimer);source=null;base='blank';dirty=false;editingExisting=false;}
      if(storedDraft()?.base===profile.id){try{sessionStorage.removeItem(storeKey);}catch{}}
      renderCatalog();setTab('library');notice(t('已删除「{name}」。',{name:profile.name}));
    }));
    return actions;
  }
  function libraryRows(){
    const host=$('studio-library-list');host.replaceChildren();
    const importer=el('input');importer.type='file';importer.accept='.zip';importer.hidden=true;
    host.append(button(t('导入原生智能体配置 ZIP'),()=>importer.click(),'secondary'),importer);
    importer.onchange=()=>act(async()=>{
      const file=importer.files[0];if(!file)return;
      const q=new URLSearchParams({request_id:uid(),name:file.name.replace(/\.zip$/i,'')||'导入智能体配置'});
      const response=await scopedFetch(apiRoot+'/import?'+q,{method:'POST',headers:{...operatorHeaders(),'Content-Type':'application/zip'},body:file});
      const result=await response.json();if(!response.ok)throw Error(result.error?.message||t('导入失败'));
      catalog.profiles.push(result);renderCatalog();libraryRows();notice(t('已导入「{name}」。',{name:result.name}));
    });
    host.append(el('h2','',t('我的智能体配置')));
    for(const profile of catalog.profiles){
      const card=el('article','panel studio-library-card'),copy=el('div');
      const details=[t('{count} 个角色',{count:profile.roles}),t('{count} 份材料',{count:profile.materials})];
      if(profile.flows)details.push(t('{count} 个固定流程',{count:profile.flows}));
      if(profile.triggers)details.push(t('{count} 条触发规则',{count:profile.triggers}));
      const dates=el('p','profile-dates');
      for(const [label,stamp] of [[t('创建时间'),profile.created_at],[t('最近保存'),profile.updated_at]]){
        const item=el('span','',label+' '), date=new Date(stamp);
        if(stamp&&Number.isFinite(date.getTime())){
          const time=el('time','',date.toLocaleString(i18n?.locale()||'zh-CN',{hour12:false}));
          time.dateTime=stamp;item.append(time);
        }else item.append(t('未记录'));
        dates.append(item);
      }
      const feedback=el('p','profile-folder-feedback');feedback.setAttribute('role','status');
      copy.append(el('h3','',profile.name),el('p','',details.join(' · ')),dates,feedback);
      card.append(copy,profileButtons(profile,feedback));host.append(card);
    }
    if(!catalog.profiles.length)host.append(el('p','empty panel',t('尚未保存自己的智能体配置。')));
    for(const [label,items] of [[t('内置智能体配置'),catalog.templates.filter(t=>!t.path)],[t('发现目录'),catalog.templates.filter(t=>t.path)]]){
      if(!items.length)continue;
      host.append(el('h2','',label));
      const options=el('div','template-options');
      for(const template of items){
        options.append(button(configurationLabel(template),()=>editProfile(template.id)));
      }
      options.setAttribute('aria-label',t('选择智能体配置作为起点'));host.append(options);
    }
  }
  function canReplace(){
    if(lastSaved)return true;
    let unsaved=dirty;
    if(!source)unsaved=storedDraft()?.dirty;
    return !unsaved||window.confirm(t('当前草稿有未保存的修改。放弃这些修改并加载其他配置？'));
  }
  async function swap(id,restored){
    const generation=++loading, oldBase=base, form=$('studio-form');
    form.inert=true;$('studio-feedback').textContent=t('正在读取起始智能体配置…');
    try{
      const receipt=restored?.pending_save;
      const savedCopy=receipt?.target==='user:'+receipt?.request_id&&receipt.target!==id;
      const getSource=key=>api(apiRoot+'/source?base='+encodeURIComponent(key));
      let next;
      if(savedCopy&&catalog.profiles.some(profile=>profile.id===receipt.target)){
        try{next=await getSource(receipt.target);id=receipt.target;}
        catch(error){if(error.code!=='unknown_template')throw error;}
      }
      const committedCopy=!!next;
      next??=await getSource(id);
      if(generation!==loading)return;
      const requestId=receipt?.request_id||restored?.request_id;
      const confirmed=committedCopy||Boolean(requestId&&next.save_request_id===requestId);
      source=editorSource(next);docs=clone(source.documents);rights=clone(next.permissions);attachments={};base=id;lastSaved=null;
      editedIdentifiers.clear();
      editingExisting=confirmed||restored?.editingExisting===true;
      pendingSave=!confirmed&&receipt?{receipt}:null;
      for(const item of sections.values())item.fold.open=false;
      $('studio-options').parentElement.open=false;renderedObject=null;$('studio-draft').textContent='';
      flowReturn=null;selectedRole='';selectedState='';selectedFlow='';selectedRule='';editing='role';dirty=false;saveKey=uid();
      workspacePanel=restored?.workspacePanel==='collaboration'?'collaboration':'objects';
      if(restored&&!confirmed){
        for(const [key,value] of restored.identifier_edits||[])editedIdentifiers.set(key,value);
        for(const [p,v] of Object.entries(restored.documents||{})){
          if(v===null){delete docs[p];continue;}
          // Earlier editors let a goal draft have an empty display name.
          if(p.startsWith('states/')&&v.kind==='project_goal'&&typeof v.name==='string'&&!v.name.trim())delete v.name;
          docs[p]=v;
        }
        Object.assign(rights,restored.permissions||{});attachments=restored.attachments||{};saveKey=restored.request_id||saveKey;
        if(Object.keys(attachments).length&&!source.tools.includes(source.asset_reader))source.tools.push(source.asset_reader);
        if(stateList().some(id=>fileKind(doc('states',id).kind)))enableFileTools();
      }
      $('studio-base').value=base;
      if(base==='blank'&&!restored){
        delete docs['states/notes.yaml'];
        doc('characters','researcher').permissions={};rights.researcher={};
        docs[method('researcher')]='';
      }
      if(restored){
        editing=restored.editing==='material'?'material':'role';
        const selection=confirmed&&receipt?receipt:restored;
        selectedRole=selection.selectedRole;selectedState=selection.selectedState;selectedFlow=selection.selectedFlow;
        if(confirmed){$('studio-name').value=baseName();persist();$('studio-draft').textContent=t('已保存');}
        else{dirty=restored.dirty??true;$('studio-draft').textContent=dirty?t('已恢复草稿'):'';}
      }
      $('studio-feedback').textContent=confirmed?t('已保存「{name}」。',{name:baseName()}):
        restored&&restored.version!==source.version?t('起始智能体配置已更新。已恢复你的修改，请核对后保存。'):'';
      $('studio-saved').hidden=true;redraw();
    }catch(e){if(generation===loading){$('studio-base').value=oldBase;$('studio-feedback').textContent=t(e.message);}throw e;}
    finally{if(generation===loading)form.inert=false;}
  }
  async function prepareDraft(){
    if(lastSaved){await editProfile(lastSaved.id);return;}
    if(source)return;
    const saved=storedDraft();
    $('studio-name').value=saved?.name||'';
    await swap(saved?.base||'blank',saved);
  }
  async function open(){
    const requested=location.hash.startsWith('#edit/')?decodeURIComponent(location.hash.slice(6)):'';
    const view=requested||location.hash==='#edit'?'edit':location.hash==='#flows'?'flows':
      location.hash==='#create'?'start':location.hash==='#design'?'create':'library';
    if(!loaded||view==='library'||view==='edit'){Object.assign(catalog,await api(apiRoot));renderCatalog();loaded=true;}
    if(view==='create'||view==='flows')await prepareDraft();
    $('agent-studio').hidden=false;
    if(requested){
      const saved=storedDraft();
      if([...$('studio-edit-base').options].some(opt=>opt.value===requested)||
         (saved?.dirty&&saved.editingExisting&&saved.base===requested)){
        setTab('edit');await editProfile(requested);return;
      }
      notice(t('这份配置已更新或不在当前配置库中，请选择要编辑的配置。'));
    }
    setTab(view);
    if(view==='create'&&workspacePanel==='objects')$('studio-editor').querySelector('.guide-name')?.focus({preventScroll:true});
  }
  function openTask(profile){
    useProfile=profile;taskKey=uid();
    const form=$('studio-use-form');form.reset();
    $('studio-use-profile').textContent=profile.name;
    showSchemeRuntime($('studio-use-runtime'),profile.id);
    $('studio-use-submit').disabled=false;$('studio-use-feedback').textContent='';
    $('studio-use-dialog').showModal();$('studio-task-name').focus();
  }
  $('studio-use-close').onclick=()=>$('studio-use-dialog').close();
  $('studio-use-form').onsubmit=async e=>{
    e.preventDefault();
    if(!$('studio-use-form').reportValidity())return;
    const submit=$('studio-use-submit');submit.disabled=true;
    const data={request_id:taskKey,name:$('studio-task-name').value.trim(),problem:$('studio-task-problem').value.trim()};
    const language=$('studio-task-output-language').value;
    if(language)data.output_language=language;
    const feedback=$('studio-use-feedback');feedback.textContent=t('正在创建课题目录…');
    try{
      const result=await api(apiRoot+'/'+encodeURIComponent(useProfile.id)+'/projects',data);
      const quote=s=>"'"+s.replaceAll("'","'\"'\"'")+"'";
      feedback.textContent=t('已创建课题：{directory}\n启动工作台：cordate run {command}',{directory:result.directory,command:quote(result.directory)});
    }catch(err){feedback.textContent=t(err.message);submit.disabled=false;}
  };
  $('studio-add-role').onclick=()=>act(()=>addRole());
  $('studio-role-template').onclick=()=>openStarters();
  $('studio-add-material').onclick=()=>materialDialog(null);
  $('studio-add-folder').onclick=()=>materialDialog(null,true);
  $('new-material-kind').onchange=materialLocationOptions;
  $('material-dialog-form').onsubmit=createMaterial;
  $('material-dialog-close').onclick=()=>$('studio-material-dialog').close();
  $('permission-close').onclick=()=>$('studio-permission-dialog').close();
  $('studio-permission-dialog').addEventListener('close',()=>{
    if(handoffDialog.open)refreshHandoffWait();
  });
  $('studio-name-dialog').oncancel=e=>{if(busy)e.preventDefault();};
  $('studio-name-dialog').addEventListener('close',()=>{if(!titleEditing)paintPageTitle();});
  $('studio-name-cancel').onclick=()=>$('studio-name-dialog').close();

  function savePathTarget(path, ids, prefixes=[''], renames={}){
    let best;
    for(const id of ids)for(const name of new Set([id,renames?.[id]])){
      if(!name)continue;
      for(const prefix of prefixes){
        const start=prefix+name;
        if((path===start||path.startsWith(start+'.'))&&(!best||start.length>best.length)){
          best={id,field:path.slice(start.length+1),length:start.length};
        }
      }
    }
    return best;
  }
  function saveIssueTarget(error,renames){
    const path=error.details?.path;if(typeof path!=='string'||!path)return null;
    const handoff=savePathTarget(path,Object.keys(root().triggers||{}),['triggers.']);
    if(handoff)return {...handoff,kind:'handoff'};
    const group=savePathTarget(path,Object.keys(groups()),['groups.','deployment.instance_groups.']);
    const role=savePathTarget(path,roleList(),['characters.'],renames.characters);
    const material=savePathTarget(path,stateList(),['states.'],renames.states);
    if(group)return {kind:'role',id:groups()[group.id].character,group:group.id,field:group.field};
    if(role)return {...role,kind:'role'};
    if(material)return {...material,kind:'material'};
    const explicitFlow=savePathTarget(path,flowList(),['flows.'],renames.flows);
    const flow=explicitFlow||savePathTarget(path,flowList(),[''],renames.flows);
    if(flow){
      const steps=doc('flows',flow.id).steps;
      const step=savePathTarget(flow.field,steps.map(item=>item.id),['','steps.'],renames.steps[flow.id]);
      if(step||explicitFlow)return {...flow,kind:'flow',step:step?.id,field:step?.field??flow.field};
    }
    const bareGroup=savePathTarget(path,Object.keys(groups()));
    if(bareGroup&&(/^(?:count|max_concurrent|execution|step)(?:\.|$)/.test(bareGroup.field)||
        /^(?:Unknown (?:group character|selected flow)|Flow mode needs)/.test(error.message))){
      return {kind:'role',id:groups()[bareGroup.id].character,group:bareGroup.id,field:bareGroup.field};
    }
    const bareRole=savePathTarget(path,roleList(),[''],renames.characters);
    if(bareRole&&(!flow||bareRole.length>=flow.length))return {...bareRole,kind:'role'};
    if(flow)return {...flow,kind:'flow'};
    if(bareGroup)return {kind:'role',id:groups()[bareGroup.id].character,group:bareGroup.id,field:bareGroup.field};
    if(path==='triggers')return {kind:'handoff',field:''};
    return null;
  }
  function labeledControl(host,label){
    return [...(host?.querySelectorAll('[aria-label]')||[])].find(control=>control.getAttribute('aria-label')===t(label));
  }
  function showSaveIssue(issue,message){
    let feedback=$('studio-feedback'),control;
    const {kind,id,field}=issue;
    if(kind==='handoff'){
      showWorkspacePanel('collaboration');
      const available=id&&handoffSources().includes(root().triggers[id].material);
      if(available)openHandoff(id);
      if(handoffDialog.open){
        const key=field.split('.')[0];
        const fields={material:handoffMaterial,where:handoffCondition,roles:handoffRole,
          result:handoffResult,discussion:handoffDiscussion};
        control=Object.hasOwn(fields,key)?fields[key]:null;
        if(key==='where'&&control?.disabled){
          handoffDialog.close();selectedRule=id;openAdvanced('rules');
          control=labeledControl(sections.get('rules').body,'触发规则');
        }else feedback=$('studio-handoff-feedback');
      }else control=$('studio-add-handoff');
    }else if(kind==='flow'){
      selectedFlow=id;flowReturn=null;
      const steps=doc('flows',id).steps;
      activeFlowStep=steps.find(step=>step.id===issue.step)||null;
      showWorkspacePanel('flows');
      const panel=$('studio-flow-page'),index=steps.indexOf(activeFlowStep)+1;
      const label=field==='identifier'?identifierLabels[issue.step?'steps':'flows']:
        field.startsWith('wait_for.join')?'什么时候继续':field.startsWith('wait_for')?'这一步必须等哪条交接':
        issue.step?(field.startsWith('prompt')?t('步骤 {number} 提示词',{number:index}):t('步骤 {number} 名称',{number:index})):'流程名称';
      const outcome=field.startsWith('wait_for')&&/唤醒状态|反馈条件/.test(message)&&panel.querySelector('[data-wait-outcome]');
      control=outcome||labeledControl(panel,label)||panel.querySelector('.flow-outline [aria-current]')||labeledControl(panel,'选择流程');
    }else{
      editing=kind;
      if(kind==='role')selectedRole=id;else selectedState=id;
      showWorkspacePanel('objects');
      const editor=$('studio-editor'),choosingFlow=issue.flow||/flow/i.test(message);
      if(issue.group){
        message+=t('\n检查已有部署时可用 YAML 查看组「{group}」。采用方案后，组参数在课题运行设置中调整。',{group:issue.group});
      }else if(field==='identifier'){
        control=labeledControl(editor,identifierLabels[kind==='role'?'characters':'states']);
      }else if(kind==='role'){
        control=choosingFlow?labeledControl(editor,'选择 Flow')||labeledControl(editor,'运行模式'):
          field==='execution.environment'?labeledControl(editor,t('运行环境')):
          field==='execution.loop.interval_seconds'?labeledControl(editor,t('循环间隔（秒）')):
          field==='execution.loop.daily_at'?labeledControl(editor,t('每日定时（本地时间）')):
          field==='execution.loop.timezone'?labeledControl(editor,t('定时所用时区')):
          field.startsWith('execution.loop')?labeledControl(editor,'默认运行轮次'):
          field.startsWith('permission')?labeledControl(editor,t('选择或新建{permission}材料',{permission:permissionLabel.write})):
          editor.querySelector(field.startsWith('prompt')?'.guide-duty':'.guide-name');
      }else{
        const materialField=savePathTarget(field,Object.keys(doc('states',id).domain_fields||{}),['domain_fields.','graph_links.']);
        if(materialField){
          labeledControl(editor,t('编辑 {field}',{field:materialField.id}))?.click();
          const wanted=materialField.field==='description'?'字段说明':'字段类型';
          control=labeledControl(editor.querySelector('.material-field-editor'),wanted);
        }
        const goal=doc('states',id)?.kind==='project_goal';
        const label=goal?'阶段名称':field.startsWith('status')?'状态值':field==='kind'?'材料类型':'材料名称';
        control||=labeledControl(editor,label);
      }
    }
    feedback.textContent=t(message);
    if(control&&!control.disabled&&!control.closest('[hidden]')){
      for(let fold=control.closest('details');fold;fold=fold.parentElement.closest('details'))fold.open=true;
      if((field==='identifier'||field==='name')&&control.hasAttribute('aria-describedby'))setNameIssue(control,message);
      if(field==='name'&&(kind==='role'||kind==='material')){
        const entered=doc(kind==='role'?'characters':'states',id)?.name;
        if(entered!==undefined)control.value=entered;
      }
      control.focus();
    }else{feedback.tabIndex=-1;feedback.focus();}
  }
  function saveIssueMessage(error){
    const message=error.message||t('无法保存本次修改。');
    const translations={
      'Triggers require shared material':t('请为交接选择一份共享材料。'),
      'Trigger where must be an equality mapping':t('请重新设置交接的触发条件。'),
      'Unknown trigger role':t('请选择已经创建的承办角色。'),
      'Trigger roles must be a nonempty role/count mapping':t('请为交接添加至少一位承办角色。'),
      'Triggered role must be allowed to read the source material':t('请给承办角色补上读取来源材料的权限。'),
      'Unknown role flow':t('请选择一个现有 Flow，或创建一个新 Flow。'),
      'Unknown selected flow':t('请选择一个现有 Flow，或创建一个新 Flow。'),
      'Flow mode needs a flow ID':t('请选择一个现有 Flow，或创建一个新 Flow。'),
      'Prompt must name a package prompts file':t('请为这个角色或步骤填写提示词。'),
      'Role name must be nonempty text':t('请填写角色名称。'),
      'Flow name must be nonempty text':t('请填写流程名称。'),
      'Step name must be nonempty text':t('请填写步骤名称。'),
      'Flow must have steps':t('请给这个流程添加至少一个步骤。'),
      'Expected an object':t('这里需要一组配置字段，请检查填写内容。'),
      'Expected a list of nonempty strings':t('请检查列表中的各项，并移除空值。'),
      'Duplicate list item':t('请移除重复项。'),
    };
    return Object.hasOwn(translations,message)?translations[message]:
      message.replace(/^Unknown fields: /,t('未知字段：')).replace(/^Missing fields: /,t('缺少必要字段：'));
  }

  $('studio-form').onsubmit=e=>{
    e.preventDefault();if(!source||busy)return;
    const invalid=draftNameIssue();if(invalid)return showSaveIssue(invalid.issue,invalid.message);
    for(const id of roleList()){
      const needsDuty=base==='blank'||!Object.hasOwn(source.documents,method(id))||docs[method(id)]!==source.documents[method(id)];
      const roleText=String(docs[method(id)]||'').trim();
      if(needsDuty&&(!roleText||roleText===roleOutline.trim())){
        return showSaveIssue({kind:'role',id,field:'prompt'},t('请填写这个角色的工作职责。'));
      }
    }
    for(const id of roleList()){
      const execution=doc('characters',id).execution;
      if(execution?.mode==='flow'&&!flowList().includes(execution.flow)){
        return showSaveIssue({kind:'role',id,field:'execution.flow',flow:true},t('请选择一个现有 Flow，或创建一个新 Flow。'));
      }
    }
    $('studio-save-feedback').textContent='';
    saveRevision=editingExisting&&base.startsWith('user:')&&e.submitter!==$('studio-save-copy');
    if(editingExisting){
      const name=$('studio-name').value.trim()||baseName();
      $('studio-name').value=saveRevision?name:name.slice(0,115)+' · 副本';
    }else if(!$('studio-name').value.trim()&&roleList().length===1){
      const [id]=roleList();
      const name=doc('characters',id).name?.trim();
      if(name)$('studio-name').value=name.slice(0,120);
    }
    paintPageTitle();
    $('studio-name-title').textContent=saveRevision?t('保存修改'):editingExisting?t('保存为新配置'):t('保存智能体配置');
    $('studio-name-dialog').showModal();$('studio-name').focus();
  };
  $('studio-name-form').onsubmit=async e=>{
    e.preventDefault();if(!source||busy||!$('studio-name-form').reportValidity())return;
    busy=true;$('studio-form').inert=true;
    const form=$('studio-name-form'),feedback=$('studio-save-feedback');form.inert=true;feedback.textContent=t('正在校验配置…');
    let renames;
    try{
      const endpoint=saveRevision?apiRoot+'/'+encodeURIComponent(base)+'/revisions':apiRoot;
      renames=renameRequests();
      const oldFlow=selectedFlow, oldStep=activeFlowStep?.id;
      const owner=flowReturn?.owner, group=Object.entries(groups()).find(([,g])=>g===owner)?.[0];
      const scroll=[window.scrollX,window.scrollY];
      const changes=differences(),name=$('studio-name').value.trim();
      rememberSave(saveKey,name,saveRevision,renames,changes);
      const {source:view,...result}=await api(endpoint,{request_id:saveKey,name,base,
        base_version:source.version,...changes,preserve_labels:true,renames,return_source:true});
      catalog.profiles=[...catalog.profiles.filter(p=>p.id!==result.id),result];
      source=editorSource(view);
      const repaint=!same(docs,view.documents)||!same(rights,view.permissions);
      if(repaint){docs=clone(view.documents);rights=clone(view.permissions);}
      editedIdentifiers.clear();
      attachments={};
      selectedRole=renames.characters[selectedRole]||selectedRole;
      selectedState=renames.states[selectedState]||selectedState;
      selectedFlow=renames.flows[oldFlow]||oldFlow;
      const stepName=renames.steps[oldFlow]?.[oldStep]||oldStep;
      activeFlowStep=doc('flows',selectedFlow)?.steps.find(step=>step.id===stepName)||null;
      if(flowReturn){
        const role=renames.characters[flowReturn.role]||flowReturn.role;
        flowReturn={role,owner:group?groups()[group]:doc('characters',role)};
      }
      base=result.id;editingExisting=true;dirty=false;lastSaved=null;pendingSave=null;saveKey=uid();
      renderedObject=editing+'/'+(editing==='role'?selectedRole:selectedState);
      renderCatalog();$('studio-base').value=base;$('studio-name').value=result.name;
      feedback.textContent='';$('studio-name-dialog').close();setTab(tab,repaint);
      if(!repaint){const editor=$(tab==='flows'?'studio-flow-page':'studio-editor');editor.querySelectorAll('.studio-prompt-preview').forEach(loadSavedPrompt);}
      $('studio-feedback').textContent=t('已保存「{name}」。',{name:result.name});$('studio-draft').textContent=t('已保存');
      persist();window.scrollTo(...scroll);
    }catch(err){
      const issue=renames&&saveIssueTarget(err,renames),message=saveIssueMessage(err);
      form.inert=false;$('studio-form').inert=false;
      if(issue){
        $('studio-name-dialog').close();
        pendingSave=null;
        showSaveIssue(issue,message);
      }else{feedback.textContent=t(message);feedback.focus();}
    }
    finally{busy=false;form.inert=false;$('studio-form').inert=false;}
  };
  $('studio-name').oninput=()=>{changed();paintPageTitle();};
  $('studio-title-button').onclick=beginTitleEdit;
  $('studio-title-input').addEventListener('keydown',event=>{
    if(event.isComposing||event.keyCode===229)return;
    if(event.key==='Enter'){event.preventDefault();finishTitleEdit(true,{refocus:true});}
    else if(event.key==='Escape'){event.preventDefault();finishTitleEdit(false,{refocus:true});}
  });
  $('studio-title-input').addEventListener('blur',()=>finishTitleEdit(true));
  $('studio-base').onchange=()=>act(async()=>{
    const next=$('studio-base').value;if(!canReplace()){$('studio-base').value=base;return;}
    await swap(next);changed();
  });
  $('studio-create').onclick=()=>{persist();setTab('start');};
  $('studio-from-scratch').onclick=()=>act(async()=>{
    const draft=storedDraft();
    if((source&&base==='blank'&&!editingExisting)||(!source&&draft?.base==='blank')){
      await prepareDraft();
    }else{
      if(!canReplace())return;
      await swap('blank');$('studio-name').value='';persist();
    }
    setTab('create');choose('role',selectedRole,true);
  });
  $('studio-edit').onclick=()=>act(async()=>{persist();Object.assign(catalog,await api(apiRoot));renderCatalog();setTab('edit');$('studio-edit-base').focus();});
  $('studio-edit-picker').onsubmit=e=>{
    e.preventDefault();
    const id=$('studio-edit-base').value;if(id)act(()=>editProfile(id));
  };
  $('studio-library').onclick=()=>act(async()=>{persist();Object.assign(catalog,await api(apiRoot));renderCatalog();setTab('library');});
  $('studio-view-objects').onclick=()=>showWorkspacePanel('objects');
  $('studio-view-collaboration').onclick=()=>showWorkspacePanel('collaboration');
  $('studio-flows').onclick=()=>showWorkspacePanel('flows');
  $('studio-project-goal').onclick=()=>act(openProjectGoal);
  $('studio-goal-close').onclick=()=>$('studio-goal-dialog').close();
  $('studio-goal-customize').onclick=()=>act(customizeProjectGoal);
  section('runtime',t('方案运行默认值'),runtimeDefaultsPanel);
  section('rules',t('材料触发'),rulesPanel);
  section('finish',t('结束条件与限额'),finishPanel);
  window.addEventListener('pagehide',persist);
  return {open};
})();
