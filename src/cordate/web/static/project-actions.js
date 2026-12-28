'use strict';
(()=>{
  const dialog=$('project-dialog'),form=$('project-form'),feedback=$('project-feedback'),submit=$('project-submit');
  const select=$('project-configuration'),problem=$('project-problem'),invite=$('project-invite');
  const outputLanguage=$('project-output-language');
  let mode, requestId, reopenKey, busy=false, generation=0;

  function requireCredential(error){
    if(error.status!==401)return false;
    token='';browserSession='';sessionStorage.removeItem('cordate-token');
    $('project-auth').hidden=false;
    const path=error.details?.credential_path;
    $('project-auth-hint').textContent=path?cordateText("凭证文件位于 ")+path:cordateText("请输入本机工作台的操作员凭证。");
    $('project-credential').focus();
    return true;
  }
  async function authorize(){
    if(!token&&!browserSession&&!triedLocalSession)await connectLocalBrowser();
    const field=$('project-credential');
    if(!field.closest('label').hidden&&field.value.trim())token=field.value.trim();
  }
  let topicRules=[], displayedScheme;
  function suggested(){
    const first=select.querySelector('optgroup option');
    if(!first)return '';
    const match=topicRules.find(rule=>rule.patterns.some(pattern=>pattern.test(problem.value)));
    const preferred=match?match.template:first.value;
    const choices=[...select.options];
    const choice=choices.find(o=>o.value===preferred)||(match?null:first);
    select.options[0].textContent=choice?cordateText("按题目推荐 · ")+choice.textContent:(match?.name||cordateText("推荐方案"))+cordateText(" 未安装，请手动选择");
    select.setCustomValidity(select.value==='@auto'&&!choice?cordateText("请选择可用的智能体配置。"):'');
    const selected=select.value==='@auto'?choice?.value:select.value;
    if(selected!==displayedScheme){displayedScheme=selected;showSchemeRuntime($('create-runtime'),selected);}
    return choice?.value||'';
  }
  async function configurations(seq){
    const [catalog,rule]=await Promise.all([
      api('/api/agent-profiles'),
      fetch('/static/project-defaults.json').then(r=>{
        if(!r.ok)throw Error(cordateText("无法读取方案推荐规则"));
        return r.json();
      }).catch(()=>null)
    ]);
    if(seq!==generation)return;
    topicRules=rule?[rule,...(rule.teams||[])].map(item=>({...item,patterns:item.patterns.map(pattern=>new RegExp(pattern,'i'))})):[];
    const previous=select.value;
    select.replaceChildren(new Option(cordateText("按题目推荐"),'@auto'));
    for(const [label,items] of [[cordateText("我的智能体配置"),catalog.profiles],[cordateText("发现目录"),catalog.templates.filter(item=>item.path)],[cordateText("内置智能体配置"),catalog.templates.filter(item=>!item.path)]]){
      if(!items.length)continue;
      const group=document.createElement('optgroup');group.label=label;
      items.forEach(item=>group.append(new Option(configurationLabel(item),item.id)));select.append(group);
    }
    if(select.options.length===1)throw Error(cordateText("本机还没有可用的智能体配置。"));
    if(previous&&[...select.options].some(o=>o.value===previous))select.value=previous;
    suggested();
    $('project-auth').hidden=true;
  }
  async function open(action,key){
    const seq=++generation;mode=action;reopenKey=key;requestId=crypto.randomUUID().replaceAll('-','');
    displayedScheme=null;form.reset();feedback.textContent='';select.setCustomValidity('');select.replaceChildren();$('project-auth').hidden=true;
    const title={create:cordateText("创建项目"),join:cordateText("加入项目"),reopen:cordateText("打开项目")}[mode];
    $('project-action-title').textContent=title;submit.textContent=mode==='create'?cordateText("确认并创建"):title;
    for(const [id,show] of [['create-fields',mode==='create'],['join-fields',mode==='join']]){
      $(id).hidden=!show;$(id).disabled=!show;
    }
    $('storage-parent-field').hidden=mode==='reopen';
    submit.disabled=true;dialog.showModal();
    if(mode==='create')problem.focus();
    await prepare(seq);
  }
  async function prepare(seq){
    submit.disabled=true;
    try{
      await authorize();
      if(seq!==generation)return;
      if(mode==='create')await configurations(seq);
      if(seq!==generation)return;
      if(mode!=='reopen'){
        const data=await api('/api/workbench/project-directories');if(seq!==generation)return;
        const parent=$('storage-parent');parent.replaceChildren(...data.locations.parents.map(p=>new Option(p,p)));
        parent.value=data.locations.default;
      }
      $('project-auth').hidden=true;submit.disabled=false;
      if(mode==='reopen')form.requestSubmit();else if(mode==='join')invite.focus();
    }catch(error){if(seq===generation&&!requireCredential(error))feedback.textContent=error.message;}
  }
  $('create-project').onclick=()=>open('create');
  $('join-project').onclick=()=>open('join');
  window.reopenResearchProject=key=>open('reopen',key);
  select.onchange=problem.oninput=()=>{suggested();requestId=crypto.randomUUID().replaceAll('-','');};
  outputLanguage.onchange=()=>{requestId=crypto.randomUUID().replaceAll('-','');};
  for(const option of form.elements.participation){
    option.onchange=()=>{requestId=crypto.randomUUID().replaceAll('-','');};
  }
  $('project-cancel').onclick=()=>dialog.close();
  dialog.oncancel=event=>{if(busy)event.preventDefault();};
  dialog.onclose=()=>{++generation;invite.value='';$('project-credential').value='';};
  $('project-credential').onchange=()=>prepare(generation);
  form.onsubmit=async event=>{
    event.preventDefault();
    if(busy||!form.reportValidity())return;
    busy=true;submit.disabled=true;$('project-cancel').disabled=true;
    feedback.textContent={create:cordateText("正在创建项目并启动本机节点…"),join:cordateText("正在核验邀请码并同步项目…"),reopen:cordateText("正在打开本机节点…")}[mode];
    try{
      await authorize();
      const path=mode==='reopen'?encodeURIComponent(reopenKey)+'/open':mode;
      const data=mode==='create'?{participation:form.elements.participation.value,request_id:requestId,configuration:select.value==='@auto'?suggested():select.value,problem:problem.value.trim()}:
        mode==='join'?{token:invite.value.trim()}:{};
      if(mode==='create'&&outputLanguage.value)data.output_language=outputLanguage.value;
      if(mode!=='reopen'&&$('storage-parent').value)data.parent=$('storage-parent').value;
      const submitProject=()=>api('/api/workbench/projects/'+path,data);
      const entry=data.participation==='single_node'?await submitProject():
        await networkCards.run(mode==='reopen'?{key:reopenKey}:{},$('project-action-title').textContent,submitProject);
      if(!entry){feedback.textContent=cordateText("已取消。");return;}
      if(token)sessionStorage.setItem('cordate-token',token);
      if(mode==='create')entry.open_path='/open?setup=1';
      invite.value='';dialog.close();window.openResearchProject(entry);
    }catch(error){
      const messages={invalid_join_token:cordateText("邀请码无效，请粘贴发布节点生成的完整邀请码。"),join_token_full:cordateText("这个邀请码的节点名额已满。"),peer_unreachable:cordateText("暂时无法连接发布节点，请确认它在线后重试。")};
      feedback.textContent=requireCredential(error)?cordateText("需要验证本机管理身份。"):messages[error.code]||error.message;
    }finally{busy=false;submit.disabled=false;$('project-cancel').disabled=false;}
  };
})();
