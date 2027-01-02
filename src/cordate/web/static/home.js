'use strict';
(()=>{
  const onNode=document.documentElement.dataset.node==='true';
  const local=url=>url.protocol==='http:'&&['localhost','127.0.0.1','[::1]'].includes(url.hostname);
  // Record the originating workbench on the destination origin before /open selects the active configuration.
  if(onNode&&local(location)&&location.hash.startsWith('#open?')){
    const from=new URLSearchParams(location.hash.slice(6)).get('from');
    try{
      const origin=new URL(from);
      if(local(origin)&&origin.origin===from)sessionStorage.setItem('cordate-workbench-home',origin.origin);
    }catch{}
    const setup=new URLSearchParams(location.hash.slice(6)).get('setup')==='1';
    location.replace(setup?'/open?setup=1':'/open');
    return;
  }
  // Fragments are not part of an HTTP request. Preserve existing project bookmarks.
  const projectRoute=/^#(?:overview|collaboration|tasks|config|work|inputs|review|graph|memory|board|states|documents|permissions)(?:\/|$)/;
  function openBookmark(){
    if(/^#create-agent(?:\/library)?$/.test(location.hash)){location.replace(location.hash.endsWith('/library')?'/library/':'/library/#create');return true;}
    if(onNode && projectRoute.test(location.hash)){location.replace('/project/'+location.hash);return true;}
    return false;
  }
  if(openBookmark())return;
  if(onNode&&local(location))sessionStorage.setItem('cordate-workbench-home',location.origin);
  const get=id=>document.getElementById(id),list=get('home-projects'),status=get('home-status');
  const tabs=[...document.querySelectorAll('.home-tabs a')];
  function showSection(){
    const guide=location.hash==='#agents/guide'||location.hash.startsWith('#agents/guide/');
    const selected=tabs.find(tab=>tab.hash===(guide?'#agents':location.hash))||tabs[0];
    for(const tab of tabs){
      const active=tab===selected;
      get('panel-'+tab.hash.slice(1)).hidden=!active;
      if(active)tab.setAttribute('aria-current','page');else tab.removeAttribute('aria-current');
    }
    for(const [name,active] of [['tools',!guide],['guide',guide]]){
      get('agent-'+name).hidden=!active;
      const link=get('agent-'+name+'-link');
      if(active)link.setAttribute('aria-current','page');else link.removeAttribute('aria-current');
    }
  }
  window.addEventListener('hashchange',()=>{if(!openBookmark())showSection();});
  showSection();
  function element(tag,text){const e=document.createElement(tag);if(text)e.textContent=text;return e;}
  function entryURL(url){
    if(url.pathname==='/open'&&url.origin!==location.origin&&local(url)&&local(location)){
      const params=new URLSearchParams({from:location.origin});
      if(url.searchParams.get('setup')==='1')params.set('setup','1');
      url.search='';
      url.pathname='/';url.hash='open?'+params;
    }
    return new URL(CordateI18n.withLang(url), location.href);
  }
  window.openResearchProject=entry=>location.assign(entryURL(new URL(entry.open_path,entry.url)).href);
  function nodeLink(url,title){
    const a=element('a',title);a.href=url;a.className='home-node';a.referrerPolicy='origin';return a;
  }
  async function load(){
    const refresh=get('home-refresh');refresh.disabled=true;
    try{
      const response=await fetch('/api/workbench/projects');
      if(!response.ok)throw Error(response.status===401?cordateText("需要通过节点进入课题。"):cordateText("无法读取本机课题列表。"));
      const groups=new Map();
      for(const item of (await response.json()).items){
        if(!groups.has(item.project_id))groups.set(item.project_id,[]);
        groups.get(item.project_id).push(item);
      }
      list.replaceChildren();
      for(const [id,nodes] of groups){
        nodes.sort((a,b)=>Number(Boolean(b.publisher))-Number(Boolean(a.publisher)));
        const card=element('article');card.className='home-project';
        const heading=element('h2');
        const summary=element('div');summary.className='project-summary';summary.append(heading);
        const links=element('div');links.className='home-nodes';
        for(const n of nodes){
          const nodeRow=element('div');nodeRow.className='home-node-row';links.append(nodeRow);
          const state=element('span',n.local_key?cordateText("未运行"):cordateText("节点在线"));state.className=n.local_key?'node-state':'node-state online';nodeRow.append(state);
          if(n.folder_path){
            const path=element('small',n.folder_path);path.className='node-path';
            (nodes.length===1?summary:nodeRow).append(path);
          }
          if(n.folder_key)nodeRow.append(window.localFolders.button({target:'project',key:n.folder_key},status));
          if(n.local_key){
            const b=element('button',cordateText("打开 ")+(n.node_name||cordateText("本地节点")));b.type='button';b.className='quiet';
            b.onclick=()=>window.reopenResearchProject(n.local_key);
            nodeRow.prepend(b);continue;
          }
          const dest=new URL(n.open_path==='/open'?'/open':'/#overview',n.url);
          if(['http:','https:'].includes(dest.protocol))nodeRow.prepend(nodeLink(entryURL(dest),(n.node_name||cordateText("节点"))+' →'));
        }
        if(!links.firstElementChild)continue;
        const live=links.querySelector('a');
        if(live){
          const link=nodeLink(live.href,nodes[0].name||id);
          link.className='home-project-title';heading.append(link);
        }else if(nodes[0].local_key){
          const open=element('button',nodes[0].name||id);open.type='button';open.className='home-project-title';
          open.onclick=()=>window.reopenResearchProject(nodes[0].local_key);heading.append(open);
        }else heading.textContent=nodes[0].name||id;
        const primary=nodes[0], badges=element('div');badges.className='project-meta-badges';
        if(primary.scheme_name){
          const schemeText=globalThis.CordateI18n?.templateName?.({id:primary.scheme_name,name:primary.scheme_name})??primary.scheme_name;
          const b=element('span',schemeText);b.className='home-meta-pill';badges.append(b);
        }
        if(primary.has_workflow){
          const b=element('span',cordateText("工作流"));b.className='home-meta-pill is-accent';badges.append(b);
        }
        if(typeof primary.networked==='boolean'){
          const b=element('span',primary.networked?cordateText("联网协作"):cordateText("本地项目"));b.className='home-meta-pill';badges.append(b);
        }
        if(badges.childElementCount)summary.append(badges);
        card.append(summary,links);list.append(card);
      }
      status.textContent=cordateText("本机项目 · ")+groups.size;
      if(!groups.size){
        const empty=element('div');empty.className='projects-empty';
        empty.append(element('strong',cordateText("还没有研究项目")),element('p',cordateText("创建一个项目，或使用邀请码加入已有项目。")));
        if(onNode)empty.append(nodeLink('/open',cordateText("进入此节点的课题 →")));
        list.append(empty);
      }
    }catch(e){status.textContent=e.message;list.replaceChildren();if(onNode)list.append(nodeLink('/open',cordateText("进入此节点的课题 →")));}
    finally{refresh.disabled=false;}
  }
  get('home-refresh').onclick=load;
  load();
})();

(() => {
  const dialog = $('preferences-dialog'), form = $('preferences-form');
  const fields = ['display_name','description','owner_name','owner_email','owner_phone','owner_wechat'].filter(k=>form.elements[k]);
  const saveButton=$('preferences-save'), feedback=$('preferences-feedback'), auth=$('preferences-auth');
  const pathsInput=$('discovery-paths'), inputs=[pathsInput,...fields.map(key=>form.elements[key])];
  let revision=null, opening=0, saving=null;
  const current=request=>dialog.open && request===opening;
  function editing(enabled){
    saveButton.disabled=!enabled;
    $('directory-editor').disabled=!enabled;
    $('research-directories').disabled=!enabled;
    for(const input of inputs)input.disabled=!enabled;
  }
  function complete(data){
    return Number.isSafeInteger(data?.revision) && data.revision>=0 && Array.isArray(data.paths)
      && data.paths.every(path=>typeof path==='string') && data.profile && typeof data.profile==='object'
      && !Array.isArray(data.profile) && fields.every(key=>data.profile[key]===undefined || typeof data.profile[key]==='string');
  }
  async function openPreferences(){
    const request=++opening;
    if(!dialog.open)dialog.showModal();
    revision=null;
    editing(false);
    auth.hidden=true;
    feedback.textContent=cordateText("正在读取设置…");
    try {
      if(saving)await saving.catch(()=>{});
      if(!current(request))return false;
      if (!token && !browserSession) await connectLocalBrowser();
      if(!current(request))return false;
      const data = await api('/api/workbench/settings');
      if(!current(request))return false;
      if(!complete(data))throw Error(cordateText("未收到完整的工作台设置。"));
      revision = data.revision;
      pathsInput.value = data.paths.join('\n');
      window.discoveryDirectories?.load(data.directories||[]);window.projectDirectories?.load(data);
      for (const key of fields) form.elements[key].value = data.profile[key] || '';
      feedback.textContent='';
      editing(true);
      return true;
    } catch (e) {
      if(!current(request))return false;
      auth.hidden=e.status!==401;
      feedback.textContent=e.details?.credential_path ? cordateText("凭证文件位于 ")+e.details.credential_path : e.message;
      return false;
    }
  }
  $('workbench-settings').onclick = openPreferences;
  $('preferences-connect').onclick = async () => {
    const credential=$('preferences-token').value.trim();
    token=credential;
    $('preferences-token').value='';
    if(await openPreferences() && credential && token===credential)sessionStorage.setItem('cordate-token',credential);
  };
  if(location.hash==='#settings')openPreferences();
  $('preferences-close').onclick = () => dialog.close();
  form.onsubmit = async event => {
    event.preventDefault();
    if(saving || revision===null || !dialog.open)return;
    const request=opening, previous=revision;
    if(window.discoveryDirectories&&!window.discoveryDirectories.addPending())return;
    const paths=pathsInput.value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean);
    const profile=Object.fromEntries(fields.map(k=>[k,form.elements[k].value.trim()]).filter(([,v])=>v));
    editing(false);
    feedback.textContent=cordateText("正在保存设置…");
    try {
      saving=api('/api/workbench/settings',{revision:previous,paths,profile,...window.projectDirectories?.values()});
      const data=await saving;
      if(!complete(data) || data.revision!==previous+1)throw Error(cordateText("未能确认保存结果，已保留草稿。"));
      if(current(request))dialog.close();
    } catch (e) {
      if(current(request))feedback.textContent=e.message;
    } finally {
      saving=null;
      if(current(request))editing(true);
    }
  };
})();
