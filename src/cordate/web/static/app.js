'use strict';
// Each project can run on a different loopback port. Return to the workbench
// from which this tab entered, including after switching configurations.
function projectHome(){
  const local=url=>url.protocol==='http:'&&['127.0.0.1','localhost','[::1]'].includes(url.hostname);
  if(!local(location))return '/';
  const saved=sessionStorage.getItem('cordate-workbench-home');
  if(saved){try{const url=new URL(saved);if(local(url))return url.origin+'/';}catch{}}
  return '/';
}
document.querySelector('.brand').href=CordateI18n.withLang(projectHome());
let eventCursor = 0, loadedMaterial = '', lastStatus = null;
let pendingRefresh = null, timer = null, localView = false, initialized = false;
let refreshingOverview=false;
const names = {overview:cordateText("课题总览"),collaboration:cordateText("协作总览"),tasks:cordateText("任务中心"),inputs:cordateText("课题材料"),graph:cordateText("图谱"),memory:cordateText("列表"),board:cordateText("留言板"),documents:cordateText("文档"),files:cordateText("文件材料"),work:cordateText("执行实例"),config:cordateText("运行设置")};
function renderProfileContext(status){
  const profile=status.agent_profile;
  if(!profile)return;
  const origin={publication:cordateText("共同发布配置"),template:cordateText("来源于智能体配置库"),local:cordateText("课题目录中的配置")}[profile.source];
  const upstream=profile.upstream?cordateText("上游资料 {name}",{name:profile.upstream}):'';
  const name=profile.name||status.spaces?.profiles?.[status.spaces.view]?.name;
  const display=name?(globalThis.CordateI18n.templateName?.({id:profile.template,name})??name):[origin,upstream].filter(Boolean).join(' · ');
  $('overview-profile').textContent=display;
  $('active-config-name').textContent=display;
  $('active-config-description').textContent=[name&&origin,name&&upstream,
    cordateText("{count} 个角色",{count:number(profile.roles)}),
    cordateText("{count} 份共享材料",{count:number(profile.materials)}),
    cordateText("{count} 个流程",{count:number(profile.flows)})].filter(Boolean).join(' · ');
}
let currentPage='overview', pageLoad=0;
function updateTitle(){
  document.title=[names[currentPage],lastStatus?.project_name||lastStatus?.project_id,cordateText("Cordate 科研工作台")].filter(Boolean).join(' · ');
}
function pretty(value){return JSON.stringify(value,null,2);}
function selectOptions(id, values, key, label){const s=$(id),old=s.value;s.replaceChildren();for(const item of values){const o=el('option','',label(item));o.value=key(item);s.append(o);}if([...s.options].some(x=>x.value===old))s.value=old;}
function badge(text){const b=el('span','pill',String(text||'—'));if(/unknown|blocked|failed|error/.test(String(text)))b.classList.add('danger');return b;}
function refresh(){
  if(!pendingRefresh)pendingRefresh=refreshStatus().finally(()=>{pendingRefresh=null;});
  return pendingRefresh;
}
async function refreshStatus(){
  try{
    let status;
    if(!token&&!triedLocalSession&&sessionStorage.getItem('cordate-workbench-view')!=='read')await connectLocalBrowser();
    if(token||browserSession){
      try {
        status=await api('/api/workbench/summary?local_only=true');
      } catch(e) {
        if(e.status===401){
          token='';browserSession='';sessionStorage.removeItem('cordate-token');location.reload();return;
        }
        throw e;
      }
      localView=false;
    } else {
      status=await api('/api/workbench/summary?local_only=true');
      localView=true;
    }
    if(typeof status?.version!=='string'||!status.state)throw Error(cordateText("未收到完整的节点状态。"));
    const first=!initialized;
    initialized=true;
    const changed=first || status.version!==lastStatus?.version;
    const materialAccessChanged=status.state?.materials_readable!==lastStatus?.state?.materials_readable;
    const completed=status.runtime?.project_completed||status.project_status==='completed';
    const wasComplete=lastStatus?.runtime?.project_completed||lastStatus?.project_status==='completed';
    lastStatus=status;
    const outputLanguage=$('overview-output-language');
    outputLanguage.hidden=!status.output_language;
    outputLanguage.textContent=status.output_language?cordateText('科研产出语言：{language}',{language:status.output_language==='en'?'English':'中文'}):'';
    const runtimeLine=$('overview-runtime');
    if(runtimeLine){
      const d=status.runtime_defaults;
      runtimeLine.hidden=!d||localView;
      if(changed&&d)runtimeLine.textContent=cordateText("当前运行设置 · {settings}。{hint}",{
        settings:runtimeDefaultsText(d),hint:cordateText(d.hint||'')
      });
    }
    projectMembers.namesVersion(status.member_names_version);
    if(changed){targetSignature='';instanceSignature='';}
    if(changed||materialAccessChanged)resetSchemas();
    document.body.classList.toggle('local-view',localView);
    if(!localView || first)setLoginOpen(false);
    $('workspace').classList.remove('hidden');
    $('manage').classList.toggle('hidden',!localView||currentPage==='config');
    $('logout').classList.toggle('hidden',localView);
    $('logout').textContent=browserSession?cordateText("切换只读"):cordateText("退出管理");
    $('project-name').textContent=status.project_name||status.project_id;
    $('project-name').title=status.project_name||status.project_id;
    renderProfileContext(status);
    projectSpaces.render(status.spaces);
    const profiles=status.member_profiles||{};
    $('node-name').textContent=status.node_names?.[status.node_id]||profiles[status.node_id]?.display_name||cordateText("本机节点");
    $('join-token-controls').classList.toggle('hidden', localView||!status.network?.can_issue_join_tokens);
    if(!localView && status.network?.can_issue_join_tokens) renderJoinPolicy(status);
    if(!changed)void projectMembers.refresh();
    $('connection-dot').classList.add('connected');
    $('connection-label').textContent=cordateText("已连接");
    runConnected=true;paintRunControl();
    $('ready-value').textContent=status.project_status==='paused'?cordateText("已暂停"):status.state?.ready?cordateText("就绪"):cordateText("等待");
    const modelGroup=status.state?.model_policy_group;
    const placementGroup=status.state?.placement_policy_group;
    $('ready-reason').textContent=placementGroup
      ? cordateText("实例组 {group} 仅在科研主节点运行。请在本机「课题运行设置」中将该组的数量或并发上限设为 0。",{group:placementGroup})
      : modelGroup
      ? cordateText("实例组 {group} 的本机模型不符合新配置。请在「课题运行设置」中选择允许的模型。",{group:modelGroup})
      : cordateErrorText(status.state?.dispatch_error,status.state?.blocked_reason||"状态与提交服务可用");
    const budget=status.runtime?.budget||{};
    $('usage-value').textContent=number(budget.used?.tokens??budget.used_tokens??0)+' tokens';
    $('reservation-value').textContent=cordateText("预留 {count} · 详见运行详情",{
      count:number(budget.reserved?.tokens??budget.reserved_tokens??0)
    });
    if(!changed && currentPage==='work')await loadWork();
    if(currentPage==='overview')$('page-title').textContent=status.project_name||status.project_id;
    renderGoalPhase(status);
    window.localFolders.configureCurrent(status.project_folder);
    window.localFolders.configureShared(status.shared_folder,status.project_folder?.local);
    window.localFolders.configureFiles(status.file_materials||[]);
    const projectState=$('project-status'),run=projectRunState(status);
    projectState.textContent=run.state;
    projectState.title=run.action==='stop'?cordateErrorText(status.state.dispatch_error):'';
    projectState.className='project-status '+(status.project_status==='paused'||(run.action==='stop'&&status.state.dispatch_error)?'amber':run.action==='stop'?'green':'neutral');
    updateTitle();
    const page=initialPage(), needsSchemas=pageUsesSchemas(page);
    if(!needsSchemas && !schemasReady && !schemaRequest)void describe().catch(()=>{});
    if(changed || (needsSchemas && (materialAccessChanged || (!schemasReady&&!schemaRequest)))){
      void act(()=>showPage(page));
    }else if(completed&&!wasComplete&&page==='memory'&&currentPage===page){
      void act(()=>showCollection());
    }else if(page==='config' && currentPage===page && !localView){
      projectSettings.retryLoad();
    }else if(page==='overview' && currentPage===page && schemasReady && !refreshingOverview &&
             !$('overview-page').hasAttribute('aria-busy') && Date.now()-overviewUpdated>30000 && !document.hidden){
      refreshingOverview=true;
      void act(showOverview).finally(()=>{refreshingOverview=false;});
    }
    // Material navigation can be populated independently of the settings and work pages.
    if(!needsSchemas && !schemasReady && !schemaRequest)void describe().catch(()=>{});
    if(currentPage==='tasks'&&window.taskCenter)void window.taskCenter.refresh();
    if(currentPage==='collaboration'&&window.collaborationOverview)void window.collaborationOverview.refresh();
    if(status.config_error||status.driver_error)notice(cordateErrorText(status.config_error||status.driver_error),true);
  }catch(e){
    runConnected=false;paintRunControl();
    $('connection-dot').classList.remove('connected');
    $('connection-label').textContent=cordateText("未连接");
    if(!initialized)setLoginOpen(true);
    if(token || initialized || e.message!=='Operator authentication required')notice(e.message,true);
  }
}
function number(v){return typeof v==='number'?CordateI18n.number(v,{maximumFractionDigits:1}):String(v??'—');}
let usageRequest=0;
async function loadModelUsage(){
  const seq=++usageRequest, note=$('model-usage-note'), body=$('model-usage-table').tBodies[0];
  note.textContent=cordateText("正在读取本节点的用量…");body.replaceChildren();
  try {
    const report=await api('/api/workbench/model-usage?deepseek_currency='+$('usage-currency').value);
    if(seq!==usageRequest)return;
    for(const m of report.models){
      const tr=el('tr'), model=el('td');model.append(el('strong','',m.model),el('small','muted',m.source||cordateText("来源未知")));tr.append(model);
      const category=k=>m.volumes[k]==null?'—':(m.missing.includes(k)?'≥ ':'')+number(m.volumes[k]);
      const money=Object.entries(m.currencies).map(([c,v])=>c+' '+(v.min===v.max?v.min:v.min+' – '+v.max)).join(' / ');
      const cost=m.total===0?'—':(money||cordateText("待定价"))+(m.unpriced_tokens&&money?cordateText("（部分待定价）"):'');
      for(const v of [m.rounds,m.partial_requests?(m.requests?'≥ '+number(m.requests):cordateText("未知")):number(m.requests),number(m.total),...['ordinary','cached','written','output'].map(category),cost])tr.append(el('td','',String(v)));
      body.append(tr);
    }
    const pending=report.pending_executions?cordateText("尚未确认终局用量的轮次：{count}。",{
      count:number(report.pending_executions)
    }):'';
    note.textContent=report.executions?[
      cordateText("本课题 · 本节点累计观察到 {count} tokens。",{count:number(report.observed_tokens)}),pending,
      cordateText("“—”表示无可核实分项；费用区间表示回执不足以精确计价。官方 API 折算并非账户账单。")
    ].filter(Boolean).join(CordateI18n.locale()==='en'?' ':''):cordateText("本节点尚无已启动的模型执行。");
  }catch(e){if(seq===usageRequest)note.textContent=cordateText("无法读取用量：")+e.message;}
}
$('model-usage').ontoggle=()=>{if($('model-usage').open)loadModelUsage();};
$('refresh-model-usage').onclick=loadModelUsage;
$('usage-currency').onchange=loadModelUsage;
let instanceRequest=0, instanceNext=null, instanceCursors=[null], instanceQueryKey='', requestedInstance=null;
async function readInstancePages(scope, q=''){
  const items=[];
  let cursor=null;
  do{
    const page=await api('/api/workbench/instances?'+new URLSearchParams({scope,q,...cursor}));
    items.push(...page.items);
    cursor=page.next;
  }while(cursor);
  return items;
}

// A project opened before this workbench update still serves the old directory
// until it restarts. Use unfiltered, paged headers instead of numbering a screenful.
const legacyInstances=new Map(),legacyRoleCounts=new Map();
async function fillInstanceNumbers(items){
  if(items.length && items.every(i=>i.instance_number)){
    legacyInstances.clear();legacyRoleCounts.clear();
    return;
  }
  const missing=items.filter(i=>!i.instance_number&&!legacyInstances.has(i.instance_id));
  if(missing.length){
    const rows=missing.concat(await readInstancePages('standing'));
    const roles=new Set(missing.filter(i=>i.slot==null).map(i=>i.role_id));
    for(const role of roles){
      for(const scope of ['current','closed']){
        for(const row of await readInstancePages(scope,role)){
          if(row.role_id===role && row.slot==null)rows.push(row);
        }
      }
    }
    rows.sort((a,b)=>Number(a.slot==null)-Number(b.slot==null)
      || (a.created_at||'').localeCompare(b.created_at||'') || a.instance_id.localeCompare(b.instance_id));
    for(const row of rows){
      if(legacyInstances.has(row.instance_id))continue;
      const n=(legacyRoleCounts.get(row.role_id)||0)+1;
      legacyRoleCounts.set(row.role_id,n);
      legacyInstances.set(row.instance_id,{role_id:row.role_id,instance_number:n});
    }
  }
  for(const item of items)item.instance_number??=legacyInstances.get(item.instance_id)?.instance_number;
}

function instanceLabel(item){
  const role=roleLabel(item);
  return item.instance_number ? role+'-'+item.instance_number : role;
}

// Older running nodes expose the current scheme, but not a round's immutable settings.
let legacyGroupConfig;
async function fillInstanceConfigs(items){
  if(localView||items.every(item=>Object.hasOwn(item,'runtime_config')))return;
  const version=lastStatus.version;
  if(legacyGroupConfig?.version!==version){
    const read=api('/api/config?section=instructions').then(listing=>{
      if(listing.version!==version)throw Error(cordateText("智能体配置已更新"));
      const {root,roles,flows}=listing.settings,dep=root.deployment,bindings=Object.keys(root.executors||{});
      const catalog=new Map();
      for(const [id,group] of Object.entries(dep.instance_groups)){
        const role=roles[group.character];if(!role)continue;
        const execution={...role.execution,...group.execution};
        const loop={...role.execution?.loop,...group.execution?.loop};
        const outerMode=group.execution?.mode||(group.execution?.flow?'flow':execution.mode);
        const flow=outerMode==='flow'?execution.flow:null;
        const steps=flow?flows[flow]?.steps:[{}];
        catalog.set(id,{role:group.character,steps:(steps||[]).map(step=>{
          const route={...dep.defaults,...role,...group,...step};
          const host=dep.execution_source==='host',executor=route.executor||(bindings.length===1?bindings[0]:null);
          const binding=host?{}:root.executors?.[executor]||{};
          const effort=['pi','deepseek_harness'].includes(binding.kind)?binding.options?.reasoning_effort:
            binding.kind==='custom_api'?binding.options?.reasoning?.effort:null;
          return {source:'group',model:route.model,reasoning_effort:route.reasoning_effort||effort,
            executor:host?'host':executor,executor_kind:host?'host':binding.kind,
            mode:step.mode||(flow?'single_round':execution.mode)||'single_round',
            goal_duration_seconds:flow?step.goal_duration_seconds:execution.goal_duration_seconds,
            flow_id:flow,step_id:step.id,session:(step.session||execution.session)?.action||'new',
            environment:execution.environment||'isolated',
            max_cycles:loop.max_cycles,interval_seconds:loop.interval_seconds,
            daily_at:loop.daily_at,timezone:loop.timezone};
        })});
      }
      return catalog;
    });
    legacyGroupConfig={version,read};
  }
  const request=legacyGroupConfig;
  try{
    const catalog=await request.read;
    for(const item of items){
      const group=catalog.get(item.group_id);
      if(group && group.role===item.role_id)item.runtime_config=group.steps[item.step_index]||group.steps[0];
    }
  }catch{if(legacyGroupConfig===request)legacyGroupConfig=null;}
}

function instanceRuntimeDetails(item){
  const config=item.runtime_config;
  if(!config)return el('p','muted instance-config-empty',localView?cordateText("连接项目管理后可查看运行配置。"):cordateText("暂无可用的运行配置。"));
  const details=el('details','instance-runtime'),head=el('summary');
  const executorNames={host:cordateText("宿主执行"),codex:'Codex',claude:'Claude Code',pi:'Pi',deepseek_harness:'DeepSeek Harness'};
  const kind=executorNames[config.executor_kind]||config.executor_kind;
  const executor=kind && config.executor!==config.executor_kind && config.executor ? kind+' · '+config.executor : kind||config.executor||cordateText("待配置");
  const source={round:cordateText("本轮配置"),last_round:cordateText("最近一轮配置"),group:cordateText("当前组配置")}[config.source];
  const mode=config.mode==='goal'?'Goal':config.mode==='single_round'?(config.flow_id?cordateText("单轮"):cordateText("单轮循环")):config.mode||cordateText("待配置");
  head.append(el('strong','',source),el('span','',executor),el('code','',config.model&&config.model!=='YOUR_MODEL_ID'?config.model:cordateText("待选模型")),
    el('span','',cordateText("思考 ")+(config.reasoning_effort||cordateText("执行端默认"))),el('span','',config.flow_id?'Flow · '+mode:mode),icon('chevron'));
  const list=el('dl');
  function add(label,value){const pair=el('div');pair.append(el('dt','',label),el('dd','',value));list.append(pair);}
  add(cordateText("实例组"),item.group_id);
  if(config.flow_id)add(cordateText("流程 / 步骤"),[config.flow_id,config.step_id].filter(Boolean).join(' / '));
  add(config.source==='group'?cordateText("会话策略"):cordateText("本轮会话"),config.session==='resume'?(config.source==='group'?cordateText("允许续接"):cordateText("续接会话")):config.session==='new'?cordateText("新会话"):cordateText("未记录"));
  if(config.environment!==undefined)add(cordateText("运行环境"),config.environment==='host'?cordateText("完全放开（本机）"):cordateText("受限"));
  if(config.max_cycles!==undefined)add(cordateText("最多轮次"),config.max_cycles??cordateText("无上限"));
  if(config.interval_seconds!==undefined&&config.interval_seconds!==null)
    add(cordateText("循环间隔"),config.interval_seconds?String(config.interval_seconds)+cordateText(" 秒"):cordateText("不等待"));
  if(config.daily_at)
    add(cordateText("每日定时"),[Array.isArray(config.daily_at)?config.daily_at.join(', '):config.daily_at,config.timezone].filter(Boolean).join(' · '));
  if(config.mode==='goal')add(cordateText("目标时长"),config.goal_duration_seconds?config.goal_duration_seconds+cordateText(" 秒"):cordateText("无上限"));
  if(config.time_limit!==undefined)add(cordateText("单轮时限"),config.time_limit==null?cordateText("无上限"):config.time_limit+cordateText(" 秒"));
  if(config.token_limit!==undefined)add(cordateText("单轮 Token 上限"),config.token_limit==null?cordateText("无上限"):String(config.token_limit));
  details.dataset.instance=item.instance_id;details.append(head,list);return details;
}

async function applyDisplayStates(items){
  // Nodes already running a research round can keep serving the older directory
  // until their next restart. Immediate delivery is confirmed only for a running execution.
  const legacy=items.filter(item=>!Object.hasOwn(item,'display_status'));
  if(!localView && legacy.length){
    const prepared=legacy.filter(item=>item.status==='prepared');
    for(let i=0;i<prepared.length;i+=4){
      await Promise.all(prepared.slice(i,i+4).map(async item=>{
        try{
          const session=await api('/api/instances/'+encodeURIComponent(item.instance_id)+'/conversations?limit=1');
          if(session.immediate)item.display_status='running';
        }catch{/* Keep the reported slot state when a legacy read is unavailable. */}
      }));
    }
    if(legacy.some(item=>item.status==='idle') && projectRunState(lastStatus).action==='stop'){
      try{
        const data=await api('/api/workbench/readiness');
        const blocked=new Map(data.issues.filter(v=>v.instance_id).map(v=>[v.instance_id,v.message]));
        for(const item of legacy)if(item.status==='idle' && blocked.has(item.instance_id)){
          item.display_status='blocked';item.blocked_reason=blocked.get(item.instance_id);
        }
      }catch{/* Other instance controls remain available. */}
    }
  }
  for(const item of items)if(item.display_status)item.status=item.display_status;
}
async function loadWork(){
  const operational=!chatIsOpen(), seq=++instanceRequest, scope=operational||localView?'standing':$('instance-scope').value;
  $('instance-scope').hidden=operational||localView;
  const search=$('rail-search').value.trim();
  const key=JSON.stringify([scope,search,operational,localView]);
  if(key!==instanceQueryKey){instanceCursors=[null];instanceNext=null;instanceQueryKey=key;}
  const selected=requestedInstance??(key===lastInstancePage?$('message-target').value:'');
  const params=new URLSearchParams({scope,q:search,...instanceCursors.at(-1)});
  const named=search.match(/^(.+)-([1-9]\d*)$/);
  if(search){
    const term=(named?.[1]??search).toLowerCase(),profile=lastStatus?.agent_profile;
    const roles=Object.entries(lastStatus?.roles||{}).filter(([id,name])=>
      translatedRoleName(id,name,profile)?.toLowerCase()===term || roleDisplayName(id,name,profile).toLowerCase()===term);
    if(roles.length===1)params.set('q',roles[0][0]+(named?'-'+named[2]:''));
  }
  if(search && legacyInstances.size){
    for(const [id,item] of legacyInstances){
      if(instanceLabel(item).toLowerCase()===search.toLowerCase()){params.set('q',id);break;}
    }
  }
  if(!operational&&selected)params.set('selected',selected);
  const [list,events]=await Promise.all([
    api('/api/workbench/instances?'+params),localView||!operational?null:api('/api/events?after='+eventCursor),
  ]);
  if(currentPage!=='work'||seq!==instanceRequest||operational===chatIsOpen())return;
  const choices=list.selected?[...list.items,list.selected]:list.items;
  await Promise.all([fillInstanceNumbers(choices),applyDisplayStates(choices),fillInstanceConfigs(choices)]);
  if(currentPage!=='work'||seq!==instanceRequest||operational===chatIsOpen())return;
  if(!list.items.length&&instanceCursors.length>1){instanceCursors=[null];lastInstancePage='';return loadWork();}
  instanceNext=list.next;
  $('instances-prev').disabled=instanceCursors.length===1;
  $('instances-next').disabled=!instanceNext;
  $('instances-prev').hidden=$('instances-next').hidden=instanceCursors.length===1&&!instanceNext;
  if(events)renderEvents(events);
  if(operational){
    $('instance-count').textContent=list.standing_count;renderInstances(list.items);
  }else{
    updateInstancePicker(choices,requestedInstance);
    if(!localView)await refreshConversation();
  }
  if(seq===instanceRequest){requestedInstance=null;lastInstancePage=key;}
}
let lastInstancePage='', instanceSearchTimer=null;
function changeInstancePage(change){
  ++instanceRequest;lastInstancePage='';requestedInstance=null;
  if(change==='next'&&instanceNext)instanceCursors.push(instanceNext);
  else if(change==='prev'&&instanceCursors.length>1)instanceCursors.pop();
  else instanceCursors=[null];
  $('instances-prev').disabled=true;$('instances-next').disabled=true;
  act(loadWork);
}
$('instances-prev').onclick=()=>changeInstancePage('prev');
$('instances-next').onclick=()=>changeInstancePage('next');
$('instance-scope').onchange=()=>changeInstancePage();
$('rail-search').oninput=()=>{++instanceRequest;clearTimeout(instanceSearchTimer);instanceSearchTimer=setTimeout(()=>changeInstancePage(),160);};
let diagnosticsRequest=0;
async function loadDiagnostics(){
  const seq=++diagnosticsRequest;
  if(!$('network-diagnostics').open||currentPage!=='work'||chatIsOpen())return;
  const view=await api(localView?'/api/view/status?local_only=true':'/api/status');
  if(seq===diagnosticsRequest&&$('network-diagnostics').open)$('status-json').textContent=pretty(view);
}
$('network-diagnostics').ontoggle=()=>act(loadDiagnostics);
$('refresh-diagnostics').onclick=()=>act(loadDiagnostics);
function byRole(items){
  const groups=new Map();
  for(const item of items){
    const role=item.role_id||item.character||item.group_id||null;
    if(!groups.has(role))groups.set(role,[]);
    groups.get(role).push(item);
  }
  return groups;
}
let instanceSignature='';
function renderInstances(items){
  const container=$('instances'), signature=JSON.stringify([localView,lastStatus?.roles,items.map(i=>[i.instance_id,i.instance_number,i.role_id,i.character,i.status,i.state,i.group_id,i.group,i.cycles,i.cycle_count,i.step_id,i.step_index,i.task_ref,i.task_id,i.blocked_reason,i.reason,i.next_run_at,i.runtime_config])]);
  if(signature===instanceSignature)return;
  const expanded=new Set([...container.querySelectorAll('.instance-role[open]')].map(d=>d.dataset.role));
  const openConfigs=new Set([...container.querySelectorAll('.instance-runtime[open]')].map(d=>d.dataset.instance));
  instanceSignature=signature;container.replaceChildren();
  if(!items.length)container.append(el('div','panel empty',cordateText("当前没有常驻实例。")));
  for(const [role,members] of byRole(items)){
    const fold=el('details','panel instance-role');fold.dataset.role=role;
    const summary=el('summary');summary.append(el('strong','',roleLabel(members[0])),el('span','muted',
      cordateText("{count} 个实例 · {running} 个运行中",{
        count:number(members.length),running:number(members.filter(i=>i.status==='running').length)
      })));
    const body=el('div','role-members');fold.append(summary,body);
    fold.ontoggle=()=>{if(!fold.open||body.children.length)return;
    for(const item of members){const card=el('article','instance-card'),heading=el('div','card-heading');heading.append(el('h3','',instanceLabel(item)),badge(stateLabel(item)));card.append(heading);const details=el('div','instance-detail');const nextRun=item.next_run_at?CordateI18n.date(new Date(item.next_run_at*1000),{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'}):'—';for(const [label,value]of [[cordateText("实例组"),item.group_id||item.group],[cordateText("轮次"),item.cycles??item.cycle_count??0],[cordateText("步骤"),item.step_id??item.step_index??'—'],[cordateText("任务"),item.task_preview||item.task_ref?.id||item.task_id||'—'],[cordateText("下次运行"),nextRun]]){const d=el('div');d.append(el('span','',label));if(value&&typeof value==='object'&&value.task_id){const link=el('button','text-btn',value.task_title||value.task_record_id);link.type='button';link.onclick=()=>navigate('tasks/'+encodeURIComponent(value.task_id));d.append(link);}else d.append(document.createTextNode(String(value??'—')));details.append(d);}card.append(details);
    const config=instanceRuntimeDetails(item);config.open=openConfigs.has(item.instance_id);card.append(config);
    const stateDetail=instanceStateDetail(item);
    if(stateDetail)card.append(el('p','muted small',String(stateDetail)));if(localView){body.append(card);continue;}const actions=el('div','instance-actions');
  const chat=el('button','secondary',cordateText("查看对话"));
  chat.onclick=()=>act(()=>openInstanceChat(item));
  actions.append(chat);
  for(const [label,mode]of [[cordateText("立即关闭"),'immediate'],[cordateText("任务结束后关闭"),'after_current_task']]){const b=el('button','quiet',label);b.onclick=()=>act(async()=>{await api('/api/instances/'+encodeURIComponent(item.instance_id)+'/stop',{mode});notice(cordateText("关闭请求已登记，实际停止状态请查看实例详情。"));await refresh();});actions.append(b);}const restart=el('button','quiet',cordateText("重启"));restart.onclick=()=>act(async()=>{await api('/api/instances/'+encodeURIComponent(item.instance_id)+'/restart',{});await refresh();});actions.append(restart);card.append(actions);body.append(card);}};fold.open=expanded.has(role);container.append(fold);}}
function renderEvents(value){eventCursor=value.cursor;if(value.truncated)notice(cordateText("活动列表只显示近期事件。"));if(!value.items.length)return;const box=$('events');if(box.querySelector('p')||value.truncated)box.replaceChildren();for(const item of value.items.slice(-100)){const row=el('div','event');row.append(el('time','',new Date(item.time).toLocaleTimeString(CordateI18n.locale())),el('strong','event-kind',item.kind),el('pre','',pretty(item.data)));box.prepend(row);}while(box.childNodes.length>100)box.lastChild.remove();}
function pageButton(id,load){
  const button=$(id);
  button.onclick=()=>act(async()=>{
    button.disabled=true;button.setAttribute('aria-busy','true');
    try{await load();}
    finally{button.disabled=false;button.removeAttribute('aria-busy');}
  });
}
function pageUsesSchemas(page){return !['config','inputs','work','files','tasks','collaboration'].includes(page);}
async function showPage(page){
  if(!initialized || !Object.hasOwn(names,page))return;
  const generation=++pageLoad;
  const changedPage=page!==currentPage;
  currentPage=page;
  const materialTabs=$(page+'-materials'), heading=document.querySelector('#workspace > .page-heading');
  const state=document.querySelector('.page-state'), stateHeader=materialTabs?.parentElement||heading;
  if(state.parentElement!==stateHeader)stateHeader.append(state);
  heading.classList.toggle('visually-hidden',Boolean(materialTabs));
  document.body.classList.toggle('overview-screen',page==='overview');
  updateTitle();
  document.body.classList.toggle('work-screen',page==='work');
  if(page==='work')workMode=location.hash==='#work/operations'?'operations':'chat';
  applyWorkMode();
  document.querySelectorAll('.nav').forEach(button=>{
    const active=button.dataset.page===page;
    button.classList.toggle('active',active);
    if(active)button.setAttribute('aria-current','page');else button.removeAttribute('aria-current');
  });
  for(const key of Object.keys(names))$(key+'-page').classList.toggle('hidden',key!==page);
  $('page-title').textContent=page==='overview'?(lastStatus?.project_name||lastStatus?.project_id||names[page]):names[page];
  $('breadcrumb').textContent=names[page];
  const needsConfigLogin=page==='config'&&localView;
  const loginContainer=needsConfigLogin?$('settings-login'):$('login-home');
  if($('login').parentNode!==loginContainer){
    loginContainer.append($('login'));
    setLoginOpen(needsConfigLogin);
  }
  if(needsConfigLogin)setLoginOpen(true);
  $('local-reconnect').hidden=!(needsConfigLogin&&sessionStorage.getItem('cordate-workbench-view')==='read'&&['127.0.0.1','localhost','[::1]'].includes(location.hostname));
  $('login-title').textContent=needsConfigLogin?cordateText("连接项目管理以调整运行设置"):cordateText("连接项目管理");
  $('settings-tabs').hidden=false;if(needsConfigLogin)projectSettings.drawTabs();
  $('settings-content').hidden=needsConfigLogin;
  $('manage').classList.toggle('hidden',!localView||needsConfigLogin);
  closeMenu(!changedPage);
  if(changedPage){
    window.scrollTo(0,0);
    (page==='work'&&chatIsOpen() ? ($('chat-name').offsetParent?$('chat-name'):$('message-target')) : $('page-title')).focus({preventScroll:true});
  }
  const panel=$(page+'-page');
  panel.setAttribute('aria-busy','true');
  try{
    if(pageUsesSchemas(page)){
      try{await describe();}catch(error){if(generation===pageLoad)throw error;return;}
      if(generation!==pageLoad)return;
      if(document.querySelector('.nav[data-page="'+page+'"]').hidden){
        if(lastStatus?.state?.materials_readable!==false)history.replaceState(null,'','#overview');
        return await showPage('overview');
      }
    }
    if(page==='work')await loadWork();
    else if(page==='collaboration'&&window.collaborationOverview)await window.collaborationOverview.load();
    else if(page==='tasks'&&window.taskCenter)await window.taskCenter.load();
    else if(page==='inputs')await researchProgress.list();
    else if(page==='config')await projectSettings.openRoute();
    else if(page==='overview')await showOverview();
    else if(page==='graph')await showGraph();
    else if(page==='memory')await showCollection();
    else if(page==='board')await boards.load();
    else if(page==='documents')await loadDocuments();
    else if(page==='files')await window.localFolders.browseFiles();
    if(changedPage && generation===pageLoad && materialTabs && document.activeElement===$('page-title')){
      materialTabs.querySelector('[aria-selected="true"]')?.focus({preventScroll:true});
    }
  }finally{
    if(generation===pageLoad || page!==currentPage)panel.removeAttribute('aria-busy');
  }
}
function initialPage(){
  const page=location.hash.slice(1);
  if(page==='states'||page==='review'){history.replaceState(null,'','#overview');return 'overview';}
  if(page==='work/operations')return 'work';
  if(page==='tasks'||page.startsWith('tasks/'))return 'tasks';
  if(page==='create-agent'||page==='create-agent/library'){location.replace(page==='create-agent'?'/library/#create':'/library/');return 'overview';}
  if(page==='permissions'||(page.startsWith('config/')&&!['groups','schemes','startup','node','tokens','publications'].includes(page.slice(7)))){history.replaceState(null,'','#config/groups');return 'config';}
  if(page.startsWith('config/'))return 'config';
  return Object.hasOwn(names,page)?page:'overview';
}
function navigate(page){
  if(!initialized){location.hash=page;return;}
  if(location.hash==='#'+page)act(()=>showPage(page));else location.hash=page;
}
document.querySelectorAll('[data-page],[data-goto]').forEach(button=>{
  button.onclick=()=>navigate(button.dataset.goto||button.dataset.page);
});
window.addEventListener('hashchange',()=>act(()=>showPage(initialPage())));
function setLoginOpen(open){
  $('login').classList.toggle('hidden',!open);
  $('manage').setAttribute('aria-expanded',String(open));
  if(!open)$('login-feedback').textContent='';
}
async function openLogin(){
  if(sessionStorage.getItem('cordate-workbench-view')==='read'){
    sessionStorage.removeItem('cordate-workbench-view');
    if(await connectLocalBrowser()){await refresh();if(initialized)await showPage(currentPage);return;}
  }
  setLoginOpen(true);
  $('token').focus();
}
$('local-reconnect').onclick=()=>act(openLogin);
$('manage').onclick=()=>{if($('login').classList.contains('hidden'))openLogin();else setLoginOpen(false);};
$('login-form').addEventListener('submit',async event=>{
  event.preventDefault();
  const submit=$('login-submit'), field=$('token');
  if(submit.disabled)return;
  const candidate=field.value.trim();
  submit.disabled=true;submit.textContent=cordateText("连接中…");
  field.removeAttribute('aria-invalid');
  $('login-feedback').textContent='';
  try{
    const response=await scopedFetch('/api/workbench/summary?local_only=true',{headers:{Authorization:'Bearer '+candidate}});
    if(!response.ok){
      if(response.status===401||response.status===403){
        field.setAttribute('aria-invalid','true');field.focus();field.select();
        throw Error(cordateText("凭证无效，请核对后重新连接。"));
      }
      throw Error(cordateText("节点暂时无法连接，请稍后重试。"));
    }
    sessionStorage.removeItem('cordate-workbench-view');
    sessionStorage.setItem('cordate-token',candidate);
    location.reload();
  }catch(error){
    $('login-feedback').textContent=error.message;
  }finally{
    submit.disabled=false;submit.textContent=cordateText("连接项目");
  }
});
document.querySelector('.skip-link').onclick=event=>{
  event.preventDefault();$('main-content').focus();
};
$('logout').onclick=()=>act(async()=>{
  if(browserSession)await api('/api/workbench/session',undefined,'DELETE');
  sessionStorage.setItem('cordate-workbench-view','read');
  sessionStorage.removeItem('cordate-token');token='';browserSession='';location.reload();
});
$('refresh').onclick=()=>act(async()=>{
  const button=$('refresh'), page=currentPage;
  button.disabled=true;button.setAttribute('aria-busy','true');
  try{
    await refresh();
    if(initialized && page===currentPage)await showPage(page);
  }finally{button.disabled=false;button.removeAttribute('aria-busy');}
});
let runBusy=false,runConnected=false;
function projectRunState(status){
  const spaces=status.spaces,mode=spaces?.execution.mode;
  if(status.runtime?.project_completed||status.project_status==='completed')return {state:cordateText("已完成")};
  if(status.state.publication_paused)return {state:cordateText("发布中")};
  if(!status.state.ready)return {state:cordateText("同步中")};
  if(spaces?.pending)return {state:cordateText("切换中")};
  if(status.project_status==='budget_exhausted')return {state:cordateText("额度已用尽")};
  if(status.project_status==='stopped')return {state:cordateText("已停止"),action:'start'};
  if(status.project_status==='paused')return {state:cordateText("已暂停"),action:'start'};
  if(status.standalone_idle||mode==='idle'||(spaces&&spaces.execution.space!==spaces.view))return {state:cordateText("待启动"),action:'start'};
  return {state:status.state.dispatch_error?cordateText("有实例受阻"):cordateText("运行中"),action:'stop'};
}
function paintRunControl(){
  const button=$('run-control'),legacy=$('switch-execution');
  button.hidden=!lastStatus||localView;
  if(!lastStatus)return;
  const {state,action}=projectRunState(lastStatus);
  button.textContent=action==='start'?cordateText("启动运行"):action==='stop'?cordateText("停止运行"):state;
  button.title=action==='stop'&&lastStatus.network?cordateText("向项目成员同步停止运行指令，可再次启动"):
    action==='start'?cordateText("启动当前智能体"):action==='stop'?cordateText("停止当前智能体的研究运行，可再次启动"):state;
  button.classList.toggle('primary',action==='start');button.classList.toggle('quiet',action!=='start');
  button.dataset.action=action||'';
  button.disabled=!action||!runConnected||runBusy||researchProgress.busy;
  legacy.disabled=button.disabled;
}
function controlResult(receipt,success){
  if(receipt.status==='committed')return success;
  if(receipt.status==='pending')return cordateText("运行控制已提交，等待节点确认。");
  throw Error(cordateErrorText(receipt.error,"运行控制未获确认，请刷新查看课题状态。"));
}
async function changeRun(action){
  if(!action||runBusy||researchProgress.busy||localView||!runConnected)return;
  const status=lastStatus;
  runBusy=true;paintRunControl();researchProgress.setup(status.spaces);
  const button=$('run-control');button.setAttribute('aria-busy','true');
  try{
    let message;
    if(action==='stop'){
      message=controlResult(await api('/api/project/control',{action:'stop'}),cordateText("已停止运行。"));
    }else{
      const withInput=location.hash==='#config/startup';
      const input=withInput?researchProgress.selection():{};
      message=await networkCards.run({target:'current'},cordateText("启动运行"),async()=>{
        let activation;
        if(status.spaces)activation=await api('/api/spaces/initial-progress',{...input,activate:true});
        if(!status.spaces||['paused','stopped'].includes(status.project_status)||status.standalone_idle){
          const receipt=await api('/api/project/control',{action:'resume'});
          if(receipt.status!=='committed')return controlResult(receipt);
        }
        return activation?.pending?cordateText("已登记，当前轮次结束后切换运行。"):cordateText("已启动运行。");
      });
    }
    if(message)notice(message);
  }catch(error){
    if(['model_required','executor_required'].includes(error.code))navigate('config/groups');
    throw error;
  }finally{
    if(pendingRefresh)await pendingRefresh;
    await refresh();
    runBusy=false;button.removeAttribute('aria-busy');researchProgress.setup(lastStatus?.spaces);paintRunControl();
  }
}
$('run-control').onclick=()=>act(()=>changeRun($('run-control').dataset.action));
$('switch-execution').onclick=()=>act(()=>changeRun('start'));
let joinPolicySignature='';
let editedToken=null,tokenCursor='',tokenListRequest=0;
function clearJoinResult(){
  $('join-token-value').value='';
  $('join-token-result').classList.add('hidden');
}
let tokenPreview=null,previewRequest=0;
function renderJoinPolicy(status){
  const signature=JSON.stringify([status.project_id,status.version]);
  if(signature===joinPolicySignature)return;
  joinPolicySignature=signature;
  const roles=$('join-token-roles');roles.replaceChildren();
  for(const [id,name] of Object.entries(status.roles||{})){
    const label=el('label'), box=el('input');box.type='checkbox';box.value=id;
    label.append(box,document.createTextNode(' '+roleDisplayName(id,name,status.agent_profile)));roles.append(label);
  }
  selectTokenForEdit(null);
}
async function updateTokenPreview(){
  const request=++previewRequest;
  const boxes=[...$('join-token-roles').querySelectorAll('input')];
  const roles=boxes.filter(box=>box.checked).map(box=>box.value);
  const all=$('join-token-all-roles');
  all.disabled=boxes.length===0;
  all.checked=roles.length>0 && roles.length===boxes.length;
  all.indeterminate=roles.length>0 && roles.length<boxes.length;
  const trusted=$('join-token-mode').value==='trusted';
  const rows=$('join-token-materials'),message=$('token-preview-status'),table=$('token-preview-table');
  const submit=$('create-join-token'),retry=$('retry-token-preview');
  tokenPreview=null;
  submit.disabled=!trusted;
  $('join-token-policy').hidden=trusted;$('join-token-trust').hidden=!trusted;
  retry.hidden=true;rows.replaceChildren();table.hidden=true;
  if(trusted||!roles.length){message.textContent=cordateText("选择角色后可预览材料权限。");return;}
  message.textContent=cordateText("正在读取角色权限…");
  try{
    const result=await api('/api/network/token-policy/preview',{roles});
    if(request!==previewRequest)return;
    if(!result?.version||!result.policy?.materials)throw Error(cordateText("未取得完整的角色权限。"));
    const scopes={node_private:cordateText(" · 节点私有"),instance_private:cordateText(" · 实例私有")};
    const entries=Object.entries(result.policy.materials).sort(([a],[b])=>a.localeCompare(b));
    for(const [id,grants] of entries){
      const material=lastStatus.network.token_materials?.[id];
      const row=el('tr'),title=el('th','',(material?.name||id)+(scopes[material?.scope]||''));
      title.scope='row';row.append(title);
      for(const action of ['read','write','propose']){
        const cell=el('td'),mark=el('span',grants[action]?'grant-yes':'grant-no',grants[action]?'✓':'—');
        mark.setAttribute('aria-hidden','true');cell.append(mark,el('span','visually-hidden',grants[action]?cordateText("已授权"):cordateText("未授权")));row.append(cell);
      }
      rows.append(row);
    }
    table.hidden=!entries.length;
    message.textContent=entries.length?cordateText("所选角色共涉及 {count} 份材料。",{count:number(entries.length)}):
      cordateText("所选角色没有材料读写或提案权限。");
    tokenPreview=result;submit.disabled=false;
  }catch(error){
    if(request!==previewRequest)return;
    message.textContent=error.message;retry.hidden=false;
  }
}
function selectTokenForEdit(item){
  editedToken=item;
  const mode=$('join-token-mode'),limit=$('join-token-limit'),submit=$('create-join-token');
  mode.value='participant';mode.disabled=limit.disabled=Boolean(item);
  limit.value=item?.max_nodes??100;
  $('cancel-token-edit').hidden=!item;
  $('token-form-title').textContent=item?cordateText("编辑 Token {id} 的后续兑换权限",{id:item.token_id.slice(0,12)}):
    cordateText("签发节点 Token");
  submit.textContent=item?cordateText("保存后续兑换权限"):cordateText("签发 Token");
  for(const box of $('join-token-roles').querySelectorAll('input'))box.checked=!!item?.policy.roles.includes(box.value);
  clearJoinResult();void updateTokenPreview();
  if(item)$('token-form-title').scrollIntoView({block:'start'});
}
function issuedTokenRow(item){
  const box=el('details','issued-token'),policy=item.policy, mode=policy?cordateText("角色授权"):cordateText("全权限节点");
  const head=el('summary'),identity=el('span','issued-identity');
  identity.append(el('strong','',mode),el('code','setting-id',item.token_id.slice(0,12)));
  head.append(identity,el('span','issued-limit',cordateText("已用 ")+item.used+' / '+item.max_nodes),icon('chevron'));box.append(head);
  if(policy){
    box.append(el('p','',cordateText("角色：")+policy.roles.map(id=>roleDisplayName(id,lastStatus.roles?.[id],lastStatus.agent_profile)).join('、')));
    const rights=Object.entries(policy.materials).flatMap(([key,bits])=>{
      const grants=[bits.read&&cordateText("读"),bits.write&&cordateText("写"),bits.propose&&cordateText("提交提案")].filter(Boolean);
      return grants.length?[(lastStatus.network.token_materials?.[key]?.name||key)+'（'+grants.join('、')+'）']:[];
    });
    box.append(el('p','',cordateText("材料权限：")+(rights.join('、')||cordateText("未授予材料权限"))));
    const edit=el('button','quiet',cordateText("编辑后续兑换权限"));edit.type='button';edit.onclick=()=>selectTokenForEdit(item);
    box.append(edit);
  }else box.append(el('p','',cordateText("按方案中原有的角色和材料权限运行。")));
  if(item.can_reveal){
    const reveal=el('button','quiet',cordateText("查看邀请码")),code=el('div','issued-code'),field=el('input'),copy=el('button','quiet',cordateText("复制邀请码"));
    reveal.type=copy.type='button';field.readOnly=true;field.setAttribute('aria-label',cordateText("完整邀请码"));
    code.hidden=true;code.append(field,copy);box.append(reveal,code);
    reveal.onclick=()=>act(async()=>{
      reveal.disabled=true;
      try{
        const result=await api('/api/network/tokens/'+encodeURIComponent(item.token_id)+'/code');
        if(!box.isConnected||!box.open||localView||currentPage!=='config'||$('token-settings').hidden)return;
        field.value=result.token;code.hidden=false;reveal.hidden=true;field.focus();field.select();
      }finally{reveal.disabled=false;}
    });
    copy.onclick=()=>act(()=>copyJoinCode(field));
    box.ontoggle=()=>{if(!box.open){field.value='';code.hidden=true;reveal.hidden=false;}};
  }else if(item.can_reveal===false){
    box.append(el('p','muted',cordateText("旧版签发时只保存了摘要。若没有留存完整邀请码，可签发新的 Token。")));
  }
  return box;
}
async function loadIssuedTokens(append=false){
  const seq=++tokenListRequest,list=$('issued-token-list'),more=$('more-tokens');
  if(!append){tokenCursor='';more.hidden=true;}
  more.disabled=true;
  try{
    const page=await api('/api/network/tokens'+(append?'?after='+encodeURIComponent(tokenCursor):''));
    if(seq!==tokenListRequest)return;
    if(!append)list.replaceChildren();
    list.append(...page.items.map(issuedTokenRow));tokenCursor=page.next;
    if(!list.childElementCount)list.append(el('p','muted',cordateText("尚未签发节点 Token。")));
    more.hidden=!tokenCursor;
  }catch(error){
    if(seq!==tokenListRequest)return;
    if(error.status===404)list.textContent=cordateText("节点重新加载新版服务后可管理历史 Token。");
    else throw error;
  }finally{if(seq===tokenListRequest)more.disabled=false;}
}
async function openTokenSettings(){
  const network=lastStatus?.network,canIssue=!localView&&network?.can_issue_join_tokens;
  $('token-eligibility').textContent=!network?cordateText("此课题是本地项目。联网课题可在原发布节点签发 Token。"):
    !network.can_issue_join_tokens?cordateText("请在此课题的原发布节点签发 Token 或管理授权。"):
    localView?cordateText("连接本机项目管理后即可签发 Token 和管理权限。"):cordateText("Token 用来邀请其他节点加入此课题。");
  $('join-token-controls').classList.toggle('hidden',!canIssue);
  if(canIssue)await loadIssuedTokens();
}
$('cancel-token-edit').onclick=()=>selectTokenForEdit(null);
$('refresh-tokens').onclick=()=>act(()=>loadIssuedTokens());
$('more-tokens').onclick=()=>act(()=>loadIssuedTokens(true));
$('retry-token-preview').onclick=updateTokenPreview;
$('join-token-controls').addEventListener('change',event=>{
  clearJoinResult();
  if(event.target===$('join-token-all-roles')){
    for(const box of $('join-token-roles').querySelectorAll('input'))box.checked=event.target.checked;
  }
  if(event.target.closest('#join-token-mode,.token-role-options'))void updateTokenPreview();
});
$('create-join-token').onclick=()=>act(async()=>{
  const limit=$('join-token-limit');
  if(!limit.reportValidity() || !Number.isInteger(limit.valueAsNumber))return;
  const payload={max_nodes:limit.valueAsNumber};
  if($('join-token-mode').value==='trusted')payload.trusted_replica=true;
  else{
    if(!tokenPreview)throw Error(cordateText("请先选择角色并核对材料权限。"));
    payload.policy={roles:tokenPreview.policy.roles};
    payload.expected_config_version=tokenPreview.version;
  }
  const controls=$('join-token-controls');
  if(controls.inert)return;
  controls.inert=true;
  try{
    if(editedToken){
      await api('/api/network/tokens/'+encodeURIComponent(editedToken.token_id)+'/policy',
        {policy:payload.policy,expected_revision:editedToken.revision,expected_config_version:payload.expected_config_version});
      selectTokenForEdit(null);notice(cordateText("已保存，后续兑换将使用这些权限。"));
    }else{
      const result=await api(payload.policy?'/api/network/node-token':'/api/network/join-token',payload);
      $('join-token-value').value=result.token;
      $('join-token-result').classList.remove('hidden');
      notice(cordateText("节点 Token 已签发，可供 {count} 个不同节点使用。",{count:number(result.max_nodes)}));
    }
    await loadIssuedTokens();
  }catch(error){
    if(error.code==='version_conflict'&&payload.policy)await updateTokenPreview();
    throw error;
  }finally{controls.inert=false;}
});
async function copyJoinCode(field){
  field.focus();field.select();
  if(navigator.clipboard){
    try{await navigator.clipboard.writeText(field.value);notice(cordateText("已复制项目邀请码。"));return;}
    catch{/* The selected field also supports a manual copy. */}
  }
  notice(cordateText("已选中项目邀请码，请复制。"));
}
$('copy-join-token').onclick=()=>act(()=>copyJoinCode($('join-token-value')));
async function exportNodeInvitation(){
  const result=await api('/api/network/invite',{});
  saveBlob(new Blob([pretty(result)],{type:'application/json'}),'research-network-invitation.json');
  notice(cordateText("加入信息已导出，请交给准备加入此项目的节点管理员。"));
}
document.addEventListener('DOMContentLoaded',()=>{refresh();timer=setInterval(()=>{if(!document.hidden)refresh();},5000);});
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh();});

$('edit-topic').onclick=()=>act(projectSettings.editTopic);
let diskPath='',diskRequest=0;
function storageSize(bytes){
  const units=['B','KiB','MiB','GiB','TiB','PiB'];
  let value=bytes,i=0;
  while(value>=1024 && i<units.length-1){value/=1024;i++;}
  return number(value)+' '+units[i];
}
async function showDisk(dir){
  const seq=++diskRequest, note=$('disk-total');
  note.textContent=cordateText("正在统计…");
  try{
    const d=await api('/api/workbench/storage?'+new URLSearchParams({path:dir}));
    if(seq!==diskRequest)return;
    diskPath=d.path;$('disk-up').hidden=!dir;$('disk-path').textContent=dir||cordateText("课题根目录");
    note.textContent=d.unreadable?cordateText("有 {count} 项无法读取。",{count:number(d.unreadable)}):'';
    const totals=$('disk-summary');totals.replaceChildren();
    for(const [title,value,detail] of [
      [cordateText("文件数"),number(d.files),cordateText("含隐藏文件")],
      [cordateText("文件大小"),storageSize(d.bytes),number(d.bytes)+cordateText(" 字节")],
      [d.block_sizes?cordateText("磁盘占用"):cordateText("估算占用"),storageSize(d.allocated),number(d.allocated)+cordateText(" 字节")]
    ]){
      const pair=el('div'),amount=el('dd','',value);amount.append(el('small','',detail));
      pair.append(el('dt','',title),amount);totals.append(pair);
    }
    const body=$('disk-entries').tBodies[0];body.replaceChildren();
    for(const item of d.entries){
      const row=el('tr'),name=el('td'),label=el('span','disk-entry-name');
      label.append(icon(item.kind==='directory'?'archive':'file'));
      if(item.kind==='directory'){
        const b=el('button','text-btn',item.name);b.type='button';b.onclick=()=>showDisk([dir,item.name].filter(Boolean).join('/'));label.append(b);
      }else label.append(document.createTextNode(item.name+(item.kind==='link'?cordateText("（链接）"):'')));
      name.append(label);row.append(name,el('td','',number(item.files)));
      for(const bytes of [item.bytes,item.allocated]){
        const cell=el('td','',storageSize(bytes));cell.title=number(bytes)+cordateText(" 字节");row.append(cell);
      }
      body.append(row);
    }
    if(!d.entries.length){const cell=body.insertRow().insertCell();cell.colSpan=4;cell.textContent=cordateText("此目录为空。");}
  }catch(e){if(seq===diskRequest)note.textContent=e.status===404?cordateText("此节点需重载新版工作台才能查询本地占用。"):e.message;}
}
$('disk-inspector').ontoggle=()=>{if($('disk-inspector').open)showDisk(diskPath);};
$('disk-reload').onclick=()=>showDisk(diskPath);
$('disk-up').onclick=()=>showDisk(diskPath.split('/').slice(0,-1).join('/'));
$('disk-database').ontoggle=()=>{if($('disk-database').open)act(async()=>{
  const d=await api('/api/workbench/storage/database'),box=$('disk-tables');box.replaceChildren();
  for(const [title,data] of [[cordateText("科研材料"),d.materials],[cordateText("SQLite 表"),d.tables],[cordateText("本机记录分类"),d.local]]){
    const group=el('section','db-count-group'),counts=el('dl');
    group.append(el('h3','',title));
    for(const [key,n] of Object.entries(data)){
      const pair=el('div');pair.append(el('dt','',key),el('dd','',number(n)));counts.append(pair);
    }
    group.append(counts.childElementCount?counts:el('p','muted',cordateText("暂无记录")));box.append(group);
  }
});};

let editingNodeProfile;
function editLocalNodeProfile(){
  editingNodeProfile=lastStatus.member_profiles[lastStatus.node_id]||{};
  const form=$('node-profile-form');
  for(const input of form.querySelectorAll('input'))input.value=editingNodeProfile[input.name]||'';
  $('node-profile-feedback').textContent='';$('node-profile-dialog').showModal();
}
$('edit-node-profile').onclick=editLocalNodeProfile;
$('cancel-node-profile').onclick=()=>$('node-profile-dialog').close();
$('node-profile-form').onsubmit=async event=>{
  event.preventDefault();const form=event.currentTarget;
  const profile={};
  for(const input of form.querySelectorAll('input'))if(input.value.trim())profile[input.name]=input.value.trim();
  form.inert=true;
  try{
    await api('/api/workbench/node-profile',{expected:editingNodeProfile,profile});
    $('node-profile-dialog').close();await refresh();
    if(currentPage==='config')await projectSettings.openRoute();
  }catch(error){$('node-profile-feedback').textContent=error.message;}
  finally{form.inert=false;}
};

let goalFormVersion='';
function renderGoalPhase(status){
  const goal=status.goal_phase,panel=$('goal-phase'),form=$('goal-phase-form');
  panel.hidden=!goal;
  if(!goal){goalFormVersion='';return;}
  const system=goal.mode==='system';
  $('goal-heading').textContent=system?cordateText("项目目标"):cordateText("项目目标阶段");
  if(system){
    $('goal-phase-name').textContent=projectRunState(status).state;
    $('goal-phase-roles').textContent='';form.hidden=true;
    const version=JSON.stringify(['system',goal.completion_material]);
    if(goalFormVersion!==version){
      goalFormVersion=version;
      const handoff=$('goal-handoff');handoff.replaceChildren();
      if(goal.completion_material){
        const {material,name}=goal.completion_material;
        const row=el('p','goal-system-completion');
        row.append(el('span','muted',cordateText("结项材料")));
        const link=el('button','text-btn',name);link.type='button';
        link.onclick=()=>act(async()=>{await describe();openMaterial(material);});
        row.append(link);handoff.append(row);
      }
    }
    return;
  }
  const phaseName=phase=>CordateI18n.goalPhaseName(status.agent_profile?.template,phase);
  $('goal-phase-name').textContent=goal.status==='complete'?cordateText("已完成"):phaseName(goal.status);
  $('goal-phase-roles').textContent=goal.status==='complete'?cordateText("全部智能体停止"):
    goal.roles.length?cordateText("本阶段可运行：")+goal.roles.map(id=>roleDisplayName(id,status.roles[id],status.agent_profile)).join('、'):cordateText("本阶段没有运行角色");
  const choices=goal.next||[], version=JSON.stringify([goal,status.version]);
  form.hidden=!choices.length;
  if(goalFormVersion===version)return;
  goalFormVersion=version;
  const handoff=$('goal-handoff');handoff.replaceChildren();
  const roleName=id=>id==='operator'?cordateText("项目管理员"):roleDisplayName(id,status.roles[id],status.agent_profile);
  for(const [id,stages] of Object.entries(goal.managers||{})){
    handoff.append(el('p','muted',cordateText("{role}可切换到{stages}",{
      role:roleName(id),stages:stages.map(phaseName).join(CordateI18n.locale()==='en'?', ':'、')
    })));
  }
  if(goal.finishers){
    const label=goal.confirmed_by?cordateText("已确认完成：")+roleName(goal.confirmed_by):cordateText("验收并结项：")+goal.finishers.map(roleName).join('、');
    handoff.append(el('p','',label));
  }
  if(goal.evidence?.length){
    const line=el('div','inline');line.append(el('span','muted',cordateText("已保存的验收记录")));
    for(const ref of goal.evidence){
      const link=el('button','text-btn',ref.name);link.type='button';
      link.onclick=()=>act(()=>openRecord(ref.material,ref.id));line.append(link);
    }
    handoff.append(line);
  }
  const select=$('goal-phase-next');select.replaceChildren(...choices.map(p=>new Option(p==='complete'?cordateText("完成项目"):phaseName(p),p)));
  $('goal-reason').value='';$('goal-evidence').value='';
  const fields=()=>{
    const req=goal.requirements?.[select.value]||{};
    $('goal-reason-label').hidden=!req.reason;$('goal-reason').required=!!req.reason;
    $('goal-evidence-label').hidden=!req.evidence_refs;$('goal-evidence').required=!!req.evidence_refs;
  };
  select.onchange=fields;fields();
  form.onsubmit=e=>{e.preventDefault();act(async()=>{
    const target=select.value, req=goal.requirements?.[target]||{};
    if(target==='complete'&&!window.confirm(cordateText("完成项目并停止全部智能体？完成后不能再切换目标阶段。")))return;
    const args={material:goal.material,id:'project_goal',status:target,expected_status:goal.status,expected_revision:goal.revision};
    if(req.reason)args.reason=$('goal-reason').value.trim();
    if(req.evidence_refs)args.evidence_refs=$('goal-evidence').value.trim().split(/\n+/).map(line=>{
      const parts=line.trim().split('/');
      if(parts.length!==2||parts.some(p=>!p))throw Error(cordateText("请按「材料/记录编号」填写每条依据。"));
      return {material:parts[0],id:parts[1]};
    });
    const receipt=await stateAPI('set_status',args);
    if(receipt.status!=='committed')throw Error(cordateErrorText(receipt.error,"阶段切换等待共同确认"));
    dataCache.clear();await refreshStatus();
    if(currentPage==='overview')await showOverview();
  });};
}
