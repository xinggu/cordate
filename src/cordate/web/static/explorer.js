'use strict';

const kindLabels={project_goal:cordateText("项目目标状态"),graph:cordateText("图谱"),list:cordateText("列表"),message_board:cordateText("留言板"),document:cordateText("文档"),folder:cordateText("文件夹"),other:cordateText("其他")};
const typeLabel=s=>kindLabels[s.kind]||s.kind;
const byKind=kind=>schemas.filter(s=>s.kind===kind);
const graphSchemas=()=>byKind('graph');
const listSchemas=()=>byKind('list');
const boardSchemas=()=>byKind('message_board');
const statusSchemas=()=>schemas.filter(s=>s.status_values?.length);
let graphMaterial='', reviewMaterial='', listMaterial='', boardMaterial='';
function listPreviewKeys(spec){
  return domainEntries(spec?.domain_fields,spec).slice(0,2).map(([key])=>key);
}
function summaryFields(material){
  const keys=listPreviewKeys(schemas.find(s=>s.material===material));
  return ['id','author','created_at','record_type','record_state','status',...keys.map(k=>'domain.'+k)];
}
const dataCache = new Map();
const pageSize=40;
let schemas=[], overviewUpdated=0, requestNumber=0, readerRequest=0;
let schemasReady=false, schemaRequest=null;
let listType='', listState=null, archiveState=null;
const svgNS='http://www.w3.org/2000/svg';
function svg(tag,attributes={}) {
  const e=document.createElementNS(svgNS,tag);
  for(const [name,value] of Object.entries(attributes))e.setAttribute(name,value);
  return e;
}
function icon(name) {
  const graphic=svg('svg',{class:'icon','aria-hidden':true});
  graphic.append(svg('use',{href:'#i-'+name}));return graphic;
}
function matName(key,display){
  const label=display||schemas.find(s=>s.material===key)?.name||key;
  return CordateI18n.templateMaterialName?.(lastStatus?.agent_profile,key,label) ?? label;
}
function prettyStatus(key){return key||cordateText("记录");}
function tag(label,color='neutral') {return el('span','tag '+color,label);}
function stateTag(key){return tag(prettyStatus(key),'neutral');}
function statusOf(r){return r.record_state==='void'?'void':r.status||'';}
function domainEntries(domain, schema){
  const fields=domain||{};
  const order=Array.isArray(schema)?schema:(schema?.field_order||Object.keys(schema?.domain_fields||{}));
  return [...new Set([...order,...Object.keys(fields)])].filter(k=>Object.hasOwn(fields,k)).map(k=>[k,fields[k]]);
}
function materialFieldCaption(key,description){
  const caption=(description||'').split(/[。；，]/u)[0].trim();
  return caption&&caption.length<=26?caption:key;
}

function materialReferenceEditor(def,value){
  const box=el('div','board-ref-field'), mat=el('select'), id=el('input');
  mat.setAttribute('aria-label',cordateText("引用材料"));id.setAttribute('aria-label',cordateText("记录编号"));id.placeholder=cordateText("记录编号");
  const rules=def.reference_where?.any_of||[def.reference_where||{}];
  for(const s of schemas.filter(s=>rules.some(rule=>!rule.material||s.material===rule.material))){
    const option=el('option','',matName(s.material));option.value=s.material;mat.append(option);
  }
  if(value){mat.value=value.material;id.value=value.id;}
  id.required=!!def.required;box.append(mat,id);
  return {element:box,value:()=>{if(!id.value.trim())return undefined;
    if(!mat.value)throw Error(cordateText("请选择可读的引用材料。"));return {material:mat.value,id:id.value.trim()};}};
}
function materialFieldNumber(text,def){
  const raw=text.trim();
  const match=/^([+-]?)(\d*)(?:\.(\d*))?(?:[eE]([+-]?\d+))?$/.exec(raw);
  if(!match||!(match[2]||match[3]))throw Error(cordateText("请输入有效数值"));
  const fraction=match[3]||'';
  const digits=(match[2]+fraction).replace(/^0+/,'');
  const shift=Number(match[4]||0)-fraction.length;
  let value=0;
  if(digits){
    const whole=shift>=0||(digits.length+shift>0&&!/[1-9]/.test(digits.slice(shift)));
    if(whole){
      if(digits.length+shift>1024*1024)throw Error(cordateText("整数展开后超过材料操作大小限制"));
      const magnitude=shift>=0?digits+'0'.repeat(shift):digits.slice(0,shift);
      const exact=BigInt((match[1]==='-'?'-':'')+magnitude);
      value=Number.isSafeInteger(Number(exact))?Number(exact):exact;
    }else{
      if(def.type==='integer')throw Error(cordateText("请填写整数"));
      value=Number(raw);
      if(!Number.isFinite(value))throw Error(cordateText("请填写有限的数值"));
    }
  }
  if(def.minimum!=null&&value<def.minimum)throw Error(cordateText("数值低于材料字段下限"));
  if(def.maximum!=null&&value>def.maximum)throw Error(cordateText("数值超过材料字段上限"));
  return value;
}
function materialFieldEditor(def,initial,roleNames){
  if(def.enum || def.type==='boolean'){
    const select=el('select'), values=def.enum ?? [true,false];select.append(el('option','',cordateText("请选择")));
    for(const [i,v] of values.entries()){
      const caption=typeof v==='string'?(roleNames&&Object.hasOwn(roleNames,v)?roleNames[v]:v):materialJSON.stringify(v);
      const opt=el('option','',caption);opt.value=String(i);select.append(opt);if(initial===v)select.value=opt.value;
    }
    select.required=!!def.required;return {element:select,value:()=>select.value===''?undefined:values[Number(select.value)]};
  }
  if(def.type==='record_ref')return materialReferenceEditor(def,initial);
  if(def.type==='array'){
    const box=el('div','board-array'),items=el('div'),add=el('button','quiet',cordateText("添加一项")),fields=new Map();
    add.type='button';box.append(items,add);
    const insert=value=>{
      const row=el('div','board-array-row'),del=el('button','quiet',cordateText("移除"));
      del.type='button';
      const field=materialFieldEditor({type:def.items,required:true,reference_where:def.reference_where},value);
      fields.set(row,field);del.onclick=()=>{row.remove();fields.delete(row);add.disabled=false;};
      row.append(field.element,del);items.append(row);add.disabled=fields.size>=def.maxItems;
    };
    for(const value of initial||[])insert(value);
    add.onclick=()=>insert();add.disabled=fields.size>=def.maxItems;
    return {element:box,value:()=>{const vals=[...fields.values()].map(f=>f.value());
      return vals.length||def.required?vals:undefined;}};
  }
  const numeric=['integer','number'].includes(def.type);
  const input=el(numeric?'input':'textarea');input.required=!!def.required;
  if(numeric){
    input.type='text';input.inputMode='decimal';
  }else{
    input.rows=def.type==='object'?3:2;
    if(def.minLength!=null)input.minLength=def.minLength;
    if(def.maxLength!=null)input.maxLength=def.maxLength;
    if(def.type==='object')input.placeholder=cordateText("JSON 对象");
  }
  if(initial!==undefined)input.value=def.type==='object'?materialJSON.stringify(initial,2):String(initial);
  return {element:input,value:()=>{
    if(input.value==='')return undefined;
    if(numeric)return materialFieldNumber(input.value,def);
    if(def.type==='object'){
      const object=materialJSON.parse(input.value);
      if(!object||Array.isArray(object)||typeof object!=='object')throw Error(cordateText("请输入 JSON 对象。"));
      return object;
    }
    return input.value;
  }};
}
function titleOf(r,material){
  const schema=schemas.find(s=>s.material===material);
  if(schema?.kind==='project_goal')return matName(material,schema.name||cordateText("项目目标"));
  const entry=domainEntries(r.domain,schema).find(([,v])=>typeof v==='string'&&v.trim());
  return r.label||entry?.[1]||r.id;
}
function dateText(time,full=false){
  if(time==null||time==='')return '—';
  const d=new Date(time);
  if(!Number.isFinite(+d))return '—';
  return CordateI18n.date(d,{...(full?{year:'numeric'}:{}),month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});
}
function who(record){const a=record.author||{};
  let name=a.id||a.kind;
  if(a.kind==='user'&&a.id==='operator')name=cordateText("操作员");
  else if(a.role_id)name=roleDisplayName(a.role_id,lastStatus?.roles?.[a.role_id],lastStatus?.agent_profile);
  return [name,projectMembers.authorName(record)||lastStatus?.node_names?.[a.node_id]||(a.node_id?cordateText("节点"):'')].filter(Boolean).join(' · ');}
async function stateAPI(action,data){
  const result=await materialAPI((localView?'/api/view/state/':'/api/state/')+action,data);
  if(action==='query')await projectMembers.readAuthors(result.items||[]);
  if(action==='get')await projectMembers.readAuthors([result.record||result]);
  return result;
}
function resetSchemas(){
  for(const page of ['graph','memory','board','documents'])$(page+'-export').hidden=true;
  $('memory-add').hidden=true;
  $('overview-list-add').hidden=true;
  schemas=[];schemasReady=false;schemaRequest=null;dataCache.clear();++requestNumber;++readerRequest;
  if(readerHistory.length && $('reader').open)$('reader').close();
}
function describe(){
  if(schemasReady)return Promise.resolve(schemas);
  if(schemaRequest)return schemaRequest;
  const response=lastStatus?.state?.materials_readable===false?Promise.resolve({materials:[]}):stateAPI('describe',{});
  const request=response.then(result=>{
    if(schemaRequest!==request)return schemas;
    if(!Array.isArray(result?.materials))throw Error(cordateText("未收到完整的材料目录。"));
    schemas=result.materials.filter(s=>(s.scope||'shared')==='shared' && s.show_in_web!==false);
    const first=(choices,old)=>choices.some(s=>s.material===old)?old:choices[0]?.material||'';
    graphMaterial=first(graphSchemas(),graphMaterial);
    reviewMaterial=first(statusSchemas(),reviewMaterial);
    listMaterial=first(listSchemas(),listMaterial);
    boardMaterial=first(boardSchemas(),boardMaterial);
    $('research-nav-label').hidden=!schemas.length;
    for(const [page,available] of Object.entries({graph:graphMaterial,memory:listMaterial,board:boardMaterial,documents:byKind('document').length})){
      document.querySelector('.nav[data-page="'+page+'"]').hidden=!available;
    }
    schemasReady=true;
    return schemas;
  },error=>{
    if(schemaRequest===request)throw error;
    return schemas;
  }).finally(()=>{if(schemaRequest===request)schemaRequest=null;});
  schemaRequest=request;
  return request;
}
function readPage(material,cursor=null,limit=pageSize,projection=null){
  const query={material,limit,sort:[{field:'created_at',direction:'desc'}]};
  if(cursor)query.cursor=cursor;
  if(projection)query.fields=projection;
  return stateAPI('query',query);
}
function rowsFor(m){return dataCache.get(m)?.items||[];}
function sizeText(m){const d=dataCache.get(m);return d?number(d.count):'—';}
function countBy(rows,keyOf){const counts=new Map();for(const row of rows){const k=keyOf(row);if(k)counts.set(k,(counts.get(k)||0)+1);}return counts;}
function trend(rows,tone){
  const times=rows.map(r=>Date.parse(r.created_at)).filter(Number.isFinite);
  const plot=svg('svg',{class:'trend '+tone,viewBox:'0 0 92 30','aria-hidden':true});
  if(!times.length)return plot;
  const low=Math.min(...times), span=Math.max(1,Math.max(...times)-low);
  const bins=Array(15).fill(0);for(const t of times)bins[Math.min(14,Math.floor((t-low)/span*15))]++;
  const max=Math.max(1,...bins);
  bins.forEach((n,i)=>{if(n)plot.append(svg('rect',{x:1+i*6,y:28-23*n/max,width:4,height:23*n/max,rx:1}));});
  return plot;
}
function renderOverviewCollabBar(instOverview,taskOverview){
  const bar=$('overview-collab-bar'),pills=$('overview-collab-pills');
  if(!bar||!pills)return;
  if(!instOverview&&!taskOverview){bar.hidden=true;return;}
  pills.replaceChildren();
  const addPill=(text,cls='')=>{pills.append(el('span','collab-kpi-pill'+(cls?' '+cls:''),text));};
  if(instOverview){
    const total=instOverview.total_instances||0, running=instOverview.running_instances||0;
    addPill(cordateText('活跃实例 {total}（运行中 {running}）',{total:number(total),running:number(running)}),running>0?'is-active':'');
  }
  const byStatus=taskOverview?.summary?.by_status||{};
  const openTasks=(byStatus.active||0)+(byStatus.pending||0)+(byStatus.waiting||0)+(byStatus.needs_attention||0);
  if(taskOverview){
    addPill(cordateText('进行中与待办任务 {count}',{count:number(openTasks)}));
  }
  const attentionCount=(instOverview?.blocked_instances||0)+(byStatus.needs_attention||0)+(byStatus.waiting||0);
  if(attentionCount>0){
    addPill(cordateText('{count} 项待关注',{count:number(attentionCount)}),'is-danger');
  }
  bar.hidden=!pills.childElementCount;
}
function metric(material,label,symbol,tone,description,target){
  const b=el('button','metric '+tone);b.type='button';
  const head=el('span','metric-label');head.append(icon(symbol),document.createTextNode(label));
  const line=el('span','metric-value');line.append(el('strong','',sizeText(material)),trend(rowsFor(material),tone));
  b.append(head,line,el('small','',description));
  b.onclick=()=>target?navigate(target):act(()=>openMaterial(material));
  return b;
}
function addEmpty(container,msg){container.append(el('p','empty',msg));}
let shownTopic=null,topicObserver=null;
function showTopic(problem){
  const text=$('topic-text'),copy=$('topic-copy'),more=$('topic-expand');
  text.hidden=!problem||problem===(lastStatus?.project_name||lastStatus?.project_id);
  const measure=()=>{more.hidden=text.hidden||(!text.classList.contains('expanded')&&copy.offsetHeight<=text.clientHeight+1);};
  if(shownTopic!==problem){
    shownTopic=problem;copy.replaceChildren();renderText(copy,problem);
    text.classList.remove('expanded');more.textContent=cordateText("展开题面");more.setAttribute('aria-expanded','false');
  }
  if(!topicObserver){
    topicObserver=new ResizeObserver(measure);topicObserver.observe(copy);
    more.onclick=()=>{
      const expanded=text.classList.toggle('expanded');
      more.setAttribute('aria-expanded',String(expanded));more.textContent=expanded?cordateText("收起题面"):cordateText("展开题面");measure();
    };
  }
  measure();
}
async function showOverview(){
  const req=++requestNumber;
  await describe();
  const [summary,preview,instOverview,taskOverview]=await Promise.all([
    api('/api/workbench/overview'),
    graphMaterial?api('/api/workbench/graph?'+new URLSearchParams({material:graphMaterial})):null,
    api('/api/workbench/instance-overview').catch(()=>null),
    api('/api/workbench/tasks?limit=1').catch(()=>null),
  ]);
  if(req!==requestNumber||currentPage!=='overview')return;
  renderOverviewCollabBar(instOverview,taskOverview);
  dataCache.clear();
  for(const {material} of schemas)if(summary.materials[material])dataCache.set(material,summary.materials[material]);
  showTopic(summary.problem?.trim()||'');
  overviewUpdated=Date.now();
  const ordered=[...new Set([graphMaterial,listMaterial,boardMaterial,reviewMaterial,...schemas.map(s=>s.material)].filter(Boolean))];
  const populated=ordered.filter(m=>dataCache.get(m)?.count>0);
  $('metrics').hidden=!populated.length;
  $('material-summary-empty').hidden=Boolean(populated.length);
  $('material-summary-empty').textContent=ordered.length?ordered.length+cordateText(" 份可读材料，暂无记录。"):cordateText("暂无可读材料。");
  const writableLists=listSchemas().filter(canAddListRecord), firstList=$('overview-list-add');
  firstList.hidden=Boolean(populated.length)||writableLists.length!==1;
  if(!firstList.hidden){
    const material=writableLists[0];
    firstList.textContent=cordateText('向「{material}」提交记录',{material:matName(material.material,material.name)});
    firstList.onclick=()=>{openMaterial(material.material);openListRecord();};
  }
  $('metrics').replaceChildren(...populated.slice(0,4).map((m,i)=>{
    const spec=schemas.find(s=>s.material===m);
    const card=metric(m,matName(m),spec.kind==='graph'?'graph':spec.kind==='message_board'?'book':'list',
      ['violet','amber','teal','sky'][i],typeLabel(spec)+cordateText(" · 可读记录"),null);

    return card;
  }));
  $('map-preview').closest('article').hidden=!preview?.items?.length;
  $('verdict-summary').closest('article').hidden=!statusSchemas().some(s=>dataCache.get(s.material)?.count>0);
  if(preview)atlas.preview(preview.items,graphMaterial);
  if(reviewMaterial)renderVerdicts();
  const recent=[...dataCache].flatMap(([m,v])=>v.items.map(r=>({m,r}))).sort((a,b)=>b.r.created_at.localeCompare(a.r.created_at));
  const latest=recent.slice(0,5);await projectMembers.readAuthors(latest.map(item=>item.r));
  if(req!==requestNumber||currentPage!=='overview')return;
  const box=$('recent-records');box.replaceChildren(...latest.map(({m,r})=>recordRow(m,r,true)));
  if(!recent.length)addEmpty(box,cordateText("还没有共享研究记录。"));
  $('activity-date').textContent=recent.length?cordateText("更新于 ")+dateText(recent[0].r.created_at):'';
}
const verdictOrder=()=>schemas.find(s=>s.material===reviewMaterial)?.status_values||[];
const chartColors=['var(--accent)','var(--leaf)','var(--sand)','var(--ink)','var(--moss)','var(--teal)'];
function renderVerdicts(){
  const box=$('verdict-summary');box.replaceChildren();
  const picker=$('status-material');
  picker.replaceChildren(...statusSchemas().map(s=>{
    const option=el('option','',matName(s.material));option.value=s.material;return option;
  }));
  picker.value=reviewMaterial;
  picker.onchange=()=>{reviewMaterial=picker.value;renderVerdicts();};
  $('open-status-material').onclick=()=>openMaterial(reviewMaterial);
  const summary=dataCache.get(reviewMaterial),counts=new Map(Object.entries(summary?.statuses||{})),total=summary?.count||0;
  if(!total){addEmpty(box,cordateText("这份材料暂无记录。"));return;}
  const chart=svg('svg',{viewBox:'0 0 132 132',class:'ring','aria-label':cordateText("当前材料进度分布"),role:'img'});
  chart.append(svg('circle',{cx:66,cy:66,r:54,fill:'none',stroke:'var(--soft)','stroke-width':11}));
  let offset=0;const list=el('div','verdict-legend');
  const states=[...new Set([...verdictOrder(),...counts.keys()])];
  for(const [index,state] of states.entries()){
    const n=counts.get(state)||0;
    if(!n)continue;
    const part=n*100/total,stroke=chartColors[index%chartColors.length];
    chart.append(svg('circle',{cx:66,cy:66,r:54,fill:'none',stroke,'stroke-width':11,pathLength:100,
      'stroke-dasharray':Math.max(.3,part-(counts.size>1?1.2:0))+' 100','stroke-dashoffset':-offset,transform:'rotate(-90 66 66)'}));offset+=part;
    const row=el('div','legend-line'); const swatch=el('span','swatch');swatch.style.backgroundColor=stroke;
    row.append(swatch,el('span','',state||cordateText("未设置进度")),el('b','',n));
    list.append(row);
  }
  const ringWrap=el('div','ring-wrap'),center=el('div','ring-center');
  center.append(el('strong','',sizeText(reviewMaterial)),el('span','',cordateText("条记录")));ringWrap.append(chart,center);
  box.append(ringWrap,list);
}
function recordRow(material,r,compact=false){
  const b=el('button','record-row'+(compact?' compact-row':''));b.type='button';
  const kind=schemas.find(s=>s.material===material)?.kind;
  const glyph=el('span','record-symbol');glyph.append(icon(kind==='graph'?'graph':kind==='message_board'?'book':'list'));
  const body=el('span','row-body'),title=el('strong','row-title',titleOf(r,material)),meta=el('span','row-meta');
  meta.append(el('span','',matName(material)),el('span','',who(r)));
  body.append(title,meta);b.append(glyph,body);
  if(statusOf(r))b.append(stateTag(statusOf(r)));
  b.append(el('time','row-time',dateText(r.created_at)),icon('chevron'));
  b.onclick=()=>act(()=>openRecord(material,r.id));return b;
}

function listPreviewText(value){
  if(Array.isArray(value))return value.length?value.map(listPreviewText).join('、'):cordateText("无");
  if(value && typeof value==='object'){
    if(typeof value.material==='string' && typeof value.id==='string')return matName(value.material)+' · '+value.id;
    return materialJSON.stringify(value);
  }
  return String(value);
}

function listRecordRow(material,record,entries){
  const row=el('button','record-row list-record');row.type='button';
  for(const [key,text] of entries){
    const field=el('span','list-record-field');
    field.append(el('span','list-field-name',key),el('span','list-field-value',text));
    row.append(field);
  }
  if(!entries.length)row.append(el('span','muted',record.id));
  if(statusOf(record))row.append(stateTag(statusOf(record)));
  row.onclick=()=>act(()=>openRecord(material,record.id));
  return row;
}
function linkRef(ref,caption){
  if(!schemas.some(s=>s.material===ref.material))return el('span','muted',cordateText("引用材料未在网页展示"));
  const b=el('button','ref-link',caption||(matName(ref.material)+' · '+String(ref.id).replace(/^record_/,'').slice(0,8)));
  b.onclick=()=>act(()=>openRecord(ref.material,ref.id));return b;
}
function* formulaParts(text){
  const openings=/\\[\[(]|\$/g;
  const lastClosers={'$$':text.lastIndexOf('$$'),'\\]':text.lastIndexOf('\\]'),'\\)':text.lastIndexOf('\\)')};
  let match, plainStart=0;
  while((match=openings.exec(text))){
    const start=match.index;
    let delimiter=match[0], close;
    if(delimiter==='$'){
      if(text[start+1]==='$'&&lastClosers['$$']>=start+3){
        delimiter='$$';
        close=text.indexOf('$$',start+3);
      }else{
        close=text.indexOf('$',start+1);
        if(close<=start+1||text.slice(start+1,close).includes('\n'))continue;
      }
    }else{
      const closer=delimiter==='\\['?'\\]':'\\)';
      // Reject unavailable closers before searching. An unfinished formula
      // must not rescan the rest of a long reply for every opening marker.
      if(lastClosers[closer]<start+3)continue;
      close=text.indexOf(closer,start+3);
    }
    if(start>plainStart)yield {text:text.slice(plainStart,start)};
    plainStart=close+delimiter.length;
    yield {text:text.slice(start,plainStart),delimiter};
    openings.lastIndex=plainStart;
  }
  if(plainStart<text.length)yield {text:text.slice(plainStart)};
}

function formulaNode(text,delimiter){
  const display=delimiter==='$$'||delimiter==='\\[';
  const cut=delimiter.length;
  const block=el('span',display?'math-display':'math-inline',text);
  const draw=()=>{try{window.katex.render(text.slice(cut,-cut),block,{output:'mathml',displayMode:display,throwOnError:true,trust:false});}catch{block.textContent=text;}};
  if(window.katex)draw();else loadLibrary('katex').then(draw,()=>{});
  return block;
}

function renderText(container,value,appendPlain){
  for(const {text:part,delimiter} of formulaParts(String(value))){
    if(delimiter){
      container.append(formulaNode(part,delimiter));
      continue;
    }
    if(appendPlain)appendPlain(container,part);
    else container.append(document.createTextNode(part));
  }
}
function renderValue(container,value,refCaption){
  if(value==null)return;
  if(Array.isArray(value)){
    if(!value.length){container.append(el('span','muted',cordateText("无")));return;}
    const list=el('ul','field-list');for(const item of value){const li=el('li');renderValue(li,item,refCaption);list.append(li);}container.append(list);return;
  }
  if(typeof value==='object'){
    if(typeof value.material==='string' && typeof value.id==='string'){container.append(linkRef(value,refCaption?.(value)));return;}
    for(const [key,val] of Object.entries(value)){
      const term=el('div','sub-field');term.append(el('strong','',key));
      const content=el('div');renderValue(content,val,refCaption);term.append(content);container.append(term);
    }
  } else renderText(container,String(value));
}
const readerHistory=[];
async function openRecord(material,id,back=false){
  const req=++readerRequest;
  await describe();
  if(req!==readerRequest)return;
  if(!schemas.some(s=>s.material===material))throw Error(cordateText("这份材料未在网页中展示。"));
  const d=await stateAPI('get',{material,id});
  if(req!==readerRequest)return;
  const r=d.record||d,dialog=$('reader'),body=$('reader-body');
  if(!dialog.open)readerHistory.length=0;
  if(!back)readerHistory.push({material,id});
  $('reader-type').textContent=matName(material);
  body.replaceChildren();
  if(readerHistory.length>1){
    const b=el('button','text-btn back-btn',cordateText("‹ 返回上一条"));b.onclick=()=>{readerHistory.pop();const prev=readerHistory.at(-1);act(()=>openRecord(prev.material,prev.id,true));};body.append(b);
  }
  const h=el('h2','reader-title',r.topic_title||cordateText('{material}详情',{material:matName(material)}));h.id='reader-title';
  const meta=el('div','reader-meta');if(statusOf(r))meta.append(stateTag(statusOf(r)));
  meta.append(el('span','',who(r)));
  for(const [label,value] of [[cordateText("创建"),r.created_at],[cordateText("修改"),r.updated_at!==r.created_at && r.updated_at]]){
    if(!value)continue;
    const time=el('time','',label+' '+dateText(value,true));time.dateTime=value;time.title=value;meta.append(time);
  }
  body.append(h,meta);
  if(!localView)showRecordHandoffs(material,id,meta,req);
  if(r.board_event){
    const event=r.board_event, labels={rename:cordateText('重命名'),edit:cordateText("更正"),withdraw:cordateText("撤回"),hide:cordateText("隐藏"),close:cordateText("关闭"),reopen:cordateText("重开"),archive:cordateText("归档")};
    body.append(el('p','reader-meta',[labels[event.action],who({author:event.author}),dateText(event.time,true),event.reason].filter(Boolean).join(' · ')));
  }
  for(const [label,ref] of [[cordateText("主题"),r.thread_ref],[cordateText("回复对象"),r.reply_to]]){
    if(ref){const line=el('div','reader-meta',label);line.append(linkRef(ref));body.append(line);}
  }
  const schema=schemas.find(s=>s.material===material);
  function fieldSection([key,val]){
    const section=el('section','reader-section');const heading=el('h3','',key);heading.title=schema?.domain_fields?.[key]?.description||'';section.append(heading);
    const content=el('div','reader-copy');
    if(typeof val==='string'&&/^https?:\/\//i.test(val)){
      const a=el('a','url',val);a.href=val;a.target='_blank';a.rel='noopener noreferrer';content.append(a);
    }else renderValue(content,val);
    section.append(content);return section;
  }
  const entries=domainEntries(r.domain,schema).filter(([,v])=>v!=null&&v!=='');
  const primary=schema?.kind==='list'?new Set(listPreviewKeys(schema)):null;
  const extra=[];
  for(const entry of entries){
    if(primary && !primary.has(entry[0]))extra.push(entry);
    else body.append(fieldSection(entry));
  }
  if(extra.length){
    const more=el('details','reader-more-fields');more.append(el('summary','',cordateText("其他字段（")+extra.length+'）'));
    more.ontoggle=()=>{if(more.open){more.append(...extra.map(fieldSection));more.ontoggle=null;}};
    body.append(more);
  }
  if(r.content_ref&&!localView){const b=el('button','secondary',cordateText("下载文件"));b.onclick=()=>act(()=>downloadFile('/api/content/'+encodeURIComponent(material)+'/'+encodeURIComponent(id),schema?.kind==='folder'?String(r.domain?.path||id).split('/').pop():id));body.append(b);}
  const raw=el('details','raw');raw.append(el('summary','',cordateText("原始记录 JSON")),el('pre','',materialJSON.stringify(r,2)));body.append(raw);
  if(!dialog.open)dialog.showModal();
  body.scrollTop=0;dialog.scrollTop=0;
}
async function showRecordHandoffs(material,id,anchor,request){
  try{
    const params=new URLSearchParams({material,id});
    const data=await materialAPI('/api/workbench/record-handoffs?'+params);
    if(request!==readerRequest||!data.items?.length||!anchor.isConnected)return;
    const section=el('section','reader-section');
    section.append(el('h3','',cordateText("已确认的任务交接")));
    for(const value of data.items){
      const roles=Object.entries(value.roles);
      const seats=roles.reduce((total,[,count])=>total+count,0);
      const row=el('div','reader-copy');
      row.append(el('strong','',roles.map(([role,count])=>role+(count>1?' × '+count:'')).join('、')));
      row.append(el('p','reader-meta',cordateText("已派工 · ")+value.closed+' / '+seats+cordateText(" 份已结束")));
      if(value.independent){
        const receipts=Object.entries(value.outcomes);
        const labels={accepted:cordateText("通过"),revise:cordateText("退修"),needs_revision:cordateText("需修改"),rejected:cordateText("未通过"),done:cordateText("完成")};
        const rendered=receipts.map(([status,count])=>(Object.hasOwn(labels,status)?labels[status]:prettyStatus(status))+' '+count+cordateText(" 份"));
        row.append(el('p','reader-meta',rendered.length?rendered.join(' · '):cordateText("正在等待正式结论")));
      }
      section.append(row);
    }
    anchor.after(section);
  }catch{/* Reading the material remains available during a status refresh. */}
}
$('close-reader').onclick=()=>$('reader').close();
$('reader').addEventListener('close',()=>{readerRequest++;readerHistory.length=0;});
$('reader').onclick=e=>{if(e.target===$('reader')){const r=$('reader').getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)$('reader').close();}};
const mobileNav=window.matchMedia('(max-width:700px)');
function closeMenu(restoreFocus=true){
  const open=document.body.classList.contains('menu-open');
  document.body.classList.remove('menu-open');
  $('menu-toggle').setAttribute('aria-expanded','false');
  $('nav-backdrop').classList.add('hidden');
  $('main-content').inert=false;
  if(open && restoreFocus && mobileNav.matches)$('menu-toggle').focus();
}
$('menu-toggle').onclick=()=>{
  document.body.classList.add('menu-open');
  $('menu-toggle').setAttribute('aria-expanded','true');
  $('nav-backdrop').classList.remove('hidden');
  $('main-content').inert=true;
  ($('sidebar').querySelector('.nav[aria-current="page"]')||$('menu-close')).focus();
};
$('menu-close').onclick=$('nav-backdrop').onclick=()=>closeMenu();
mobileNav.addEventListener('change',()=>closeMenu(false));
document.addEventListener('keydown',event=>{
  if(!document.body.classList.contains('menu-open'))return;
  if(event.key==='Escape'){event.preventDefault();closeMenu();}
  if(event.key!=='Tab')return;
  const controls=[...$('sidebar').querySelectorAll('a,button')].filter(node=>node.getClientRects().length);
  const first=controls[0],last=controls.at(-1);
  if(event.shiftKey && document.activeElement===first){event.preventDefault();last.focus();}
  else if(!event.shiftKey && document.activeElement===last){event.preventDefault();first.focus();}
});
let graphReturn=null, graphPage=null, graphHistory=[], graphQuery='', graphFocus='', graphAfter='', graphCursor=null, graphTimer;
function resetGraphWindow(){
  graphPage=null;graphReturn=null;graphHistory=[];graphFocus='';graphAfter='';graphCursor=null;
}
async function showGraph(){
  const req=++requestNumber;
  graphPage=null;
  $('graph-next').disabled=true;
  await describe();
  if(req!==requestNumber||currentPage!=='graph'||!graphMaterial)return;
  renderMaterialTabs('graph',graphSchemas(),graphMaterial);
  const panel=$('graph-content');
  panel.hidden=panel.dataset.material!==graphMaterial;
  const args={material:graphMaterial,after:graphAfter,q:graphQuery,focus:graphFocus};
  const data=await api('/api/workbench/graph?'+new URLSearchParams(args),graphCursor??undefined);
  if(req!==requestNumber||currentPage!=='graph')return;
  panel.dataset.material=graphMaterial;panel.hidden=false;
  graphPage=data;
  atlas.show(data.items,graphMaterial,{focus:graphFocus,query:graphQuery,matches:data.matches,total:data.total_nodes,sampled:data.sampled});
  $('graph-prev').disabled=!graphHistory.length;
  $('graph-next').disabled=!data.next && !data.neighbor_cursor;
  $('graph-prev').hidden=$('graph-next').hidden=!graphHistory.length&&!data.next&&!data.neighbor_cursor;
  $('graph-back').hidden=!graphFocus;
}
function openNeighborhood(id){
  if(!graphFocus)graphReturn={after:graphAfter,history:graphHistory.slice()};
  graphFocus=id;graphAfter='';graphCursor=null;graphHistory=[];act(showGraph);
}
$('atlas-search').oninput=()=>{
  ++requestNumber;clearTimeout(graphTimer);graphQuery=$('atlas-search').value.trim();resetGraphWindow();
  graphTimer=setTimeout(()=>{if(currentPage==='graph')act(showGraph);},200);
};
$('graph-prev').onclick=()=>{if(graphHistory.length){[graphAfter,graphCursor]=graphHistory.pop();act(showGraph);}};
$('graph-next').onclick=()=>{
  if(!graphPage)return;
  graphHistory.push([graphAfter,graphCursor]);graphAfter=graphPage.next||'';graphCursor=graphPage.neighbor_cursor;act(showGraph);
};
$('graph-back').onclick=()=>{const back=graphReturn;resetGraphWindow();if(back){graphAfter=back.after;graphHistory=back.history;}act(showGraph);};
function chip(text,active,run){
  const b=el('button','chip'+(active?' selected':''),text);b.type='button';b.setAttribute('aria-pressed',String(active));b.onclick=run;return b;
}
function renderResults(page,container,material,rows,total,cursor){
  const term=$(page+'-search').value.trim().toLocaleLowerCase();
  const keys=listPreviewKeys(schemas.find(s=>s.material===material));
  const matches=[];
  for(const row of rows){
    const entries=keys.filter(key=>row.domain?.[key]!=null && row.domain[key]!=='')
      .map(key=>[key,listPreviewText(row.domain[key])]);
    if(term && ![...entries.flat(),who(row),row.id,statusOf(row),prettyStatus(statusOf(row))]
      .some(v=>String(v||'').toLocaleLowerCase().includes(term)))continue;
    matches.push(listRecordRow(material,row,entries));
  }
  const qualifier=cursor?cordateText("，可加载更多"):'';
  $(page+'-count').textContent=(term||rows.length!==total ? cordateText("匹配 ")+matches.length+cordateText(" / 已加载 ")+total : cordateText("已加载 ")+total+cordateText(" 条"))+qualifier;
  container.replaceChildren(...matches);
  if(!matches.length)addEmpty(container,term?cordateText("未找到匹配的已加载记录。"):rows.length===total?cordateText("这份材料还没有可见记录。"):cordateText("当前筛选下没有记录。"));
}
function renderCollection(){
  const page=currentPage;if(!listState || listState.page!==page)return;
  const {rows,material,cursor}=listState;
  const group=r=>r.record_type||cordateText("记录"),counts=countBy(rows,group),picked=listType;
  const set=key=>{listType=key;renderCollection();$('memory-filters').querySelector('[aria-pressed="true"]')?.focus({preventScroll:true});};
  const buttons=[chip(cordateText("全部 ")+rows.length+(cursor?'+':''),!picked,()=>set(''))];
  for(const [key,n] of counts)buttons.push(chip(key+' '+n,picked===key,()=>set(key)));
  $('memory-filters').hidden=counts.size<=1&&!picked;
  $('memory-filters').replaceChildren(...buttons);
  renderResults(page,$('memory-list'),material,rows.filter(r=>!picked||group(r)===picked),rows.length,cursor);
  $('more-memory').classList.toggle('hidden',!cursor);
}
const listRecordDialog=$('list-record-dialog'), listRecordForm=$('list-record-form');
const listRecordDrafts=new Map();
let activeListRecord=null, listRecordSending=false;
function canAddListRecord(spec){
  return !localView && !!spec?.allowed_actions?.includes('append') &&
    (!spec.record_types || spec.record_types.includes('item'));
}
function openListRecord(){
  const spec=listSchemas().find(item=>item.material===listMaterial);
  if(!canAddListRecord(spec)||listRecordDialog.open)return;
  const key=JSON.stringify([lastStatus.project_id,lastStatus.spaces?.view,spec.material]);
  let draft=listRecordDrafts.get(key);
  if(!draft || (!draft.attempt && draft.version!==lastStatus.version)){
    const fields=el('div'),readers=new Map(),optional=el('details','list-record-extra');
    optional.append(el('summary','',cordateText("补充资料（可选）")));
    const definitions=spec.submission_domain_fields?.write??spec.domain_fields;
    const entries=domainEntries(definitions,spec);
    const firstRequiredText=entries.find(([,def])=>def.required&&def.type==='string'&&!def.enum)?.[0];
    for(const [name,definition] of entries){
      const caption=materialFieldCaption(name,definition.description);
      const field=materialFieldEditor(definition),group=el('fieldset','board-field');
      group.append(el('legend','',caption+(definition.required?cordateText("（必填）"):cordateText("（可选）"))));
      if(definition.description&&definition.description!==caption)group.append(el('small','muted',definition.description));
      if(field.element.matches('input,textarea,select'))field.element.setAttribute('aria-label',caption);
      if(name===firstRequiredText&&field.element.matches('textarea'))field.element.classList.add('list-record-body');
      const labels=definition.requires?.map(required=>materialFieldCaption(required,definitions[required]?.description))||[];
      if(labels.length)group.append(el('small','muted',cordateText("填写时同时提供")+labels.join('、')+'。'));
      group.append(field.element);
      (definition.required ? fields : optional).append(group);
      readers.set(name,field.value);
    }
    if(optional.childElementCount>1)fields.append(optional);
    draft={key,material:spec.material,version:lastStatus.version,fields,readers,attempt:null,feedback:''};
    listRecordDrafts.set(key,draft);
  }
  activeListRecord=draft;
  $('list-record-title').textContent=cordateText('提交到{material}',{material:matName(spec.material,spec.name)});
  $('list-record-fields').replaceChildren(draft.fields);
  syncListRecordForm();
  listRecordDialog.showModal();
  if(draft.attempt)$('list-record-submit').focus();
  else (draft.fields.querySelector('textarea,input,select')||$('list-record-submit')).focus();
}
function syncListRecordForm(){
  const {fields,feedback,attempt}=activeListRecord;
  fields.inert=listRecordSending||!!attempt;
  $('list-record-feedback').textContent=feedback;
  $('list-record-close').disabled=listRecordSending;
  $('list-record-submit').disabled=listRecordSending;
  $('list-record-submit').textContent=attempt?cordateText("核对提交结果"):cordateText("提交记录");
}
$('memory-add').onclick=openListRecord;
$('list-record-close').onclick=()=>listRecordDialog.close();
listRecordDialog.addEventListener('cancel',event=>{if(listRecordSending)event.preventDefault();});
listRecordForm.onsubmit=async event=>{
  event.preventDefault();
  const draft=activeListRecord;
  if(!draft || listRecordSending || localView)return;
  if(!draft.attempt){
    if(draft.version!==lastStatus.version){
      draft.feedback=cordateText("材料定义已更新。请关闭表单后重新打开。");
      syncListRecordForm();
      return;
    }
    const domain=Object.create(null);
    for(const [name,read] of draft.readers){
      try{
        const value=read();
        if(value!==undefined)domain[name]=value;
      }catch(error){
        draft.feedback=name+' · '+error.message;
        syncListRecordForm();
        return;
      }
    }
    const random=Array.from(crypto.getRandomValues(new Uint8Array(16)),value=>value.toString(16).padStart(2,'0')).join('');
    draft.attempt={id:'list_record_'+random,payload:{material:draft.material,entry:{domain}}};
  }
  listRecordSending=true;
  draft.feedback=cordateText("正在确认提交…");
  syncListRecordForm();
  let committed=false;
  try{
    const receipt=await materialAPI('/api/state/append',draft.attempt.payload,'POST',{'X-Operation-ID':draft.attempt.id});
    if(receipt.status==='committed')committed=true;
    else if(receipt.status==='rejected'){
      draft.attempt=null;
      draft.feedback=receipt.error?.message||cordateText("提交未通过材料校验。");
    }else draft.feedback=cordateText("记录已提交，正在等待确认。稍后可核对结果。");
  }catch(error){
    if(error.status>=400&&error.status<500&&error.code!=='incomplete_response'){
      draft.attempt=null;
      draft.feedback=error.message;
    }else draft.feedback=cordateText("暂未确认本次提交。请核对结果，系统会沿用同一次提交编号。");
  }finally{
    listRecordSending=false;
    syncListRecordForm();
  }
  if(!committed)return;
  listRecordDrafts.delete(draft.key);
  dataCache.delete(draft.material);overviewUpdated=0;
  listRecordDialog.close();
  if(currentPage==='memory'&&listMaterial===draft.material){
    listType='';$('memory-search').value='';
    await act(()=>showCollection());
  }
  notice(cordateText("记录已提交。"));
};
async function showCollection(append=false){
  const req=++requestNumber,page=currentPage;
  await describe();if(req!==requestNumber||page!==currentPage)return;
  const m=listMaterial;
  const choices=listSchemas();
  renderMaterialTabs('memory',choices,m);
  $('memory-add').hidden=!canAddListRecord(choices.find(spec=>spec.material===m));
  if(!m)return;
  if(listState?.material!==m){
    listState=null;
    $('memory-list').replaceChildren(el('p','empty',cordateText("正在读取记录…")));
    $('memory-count').textContent='';
    $('memory-filters').hidden=true;
    $('more-memory').classList.add('hidden');
  }
  const prev=append?listState:null;
  if(append&&!prev?.cursor)return;
  const result=await readPage(m,prev?.cursor,pageSize,summaryFields(m));
  if(req!==requestNumber||page!==currentPage)return;
  listState={page,material:m,rows:prev?[...prev.rows,...result.items]:result.items,cursor:result.next_cursor};
  renderCollection();
}
pageButton('more-memory',()=>showCollection(true));

function materialTab(spec, panelId, duplicateName){
  const button=el('button');
  button.type='button';button.value=spec.material;
  const name=matName(spec.material,spec.name);
  button.textContent=duplicateName && name!==spec.material?name+' · '+spec.material:name;
  button.title=name===spec.material?name:name+' · '+spec.material;
  button.id=panelId+'-tab-'+spec.material;
  button.setAttribute('role','tab');button.setAttribute('aria-controls',panelId);
  button.onclick=()=>{
    if(button.getAttribute('aria-selected')!=='true')openMaterial(spec.material);
  };
  return button;
}

function showMaterialExport(page, spec){
  const button=$(page+'-export');
  button.hidden=localView||!spec?.allowed_actions?.includes('export');
  if(button.hidden)return;
  button.title=cordateText('导出「{material}」的全部可导出记录',{material:matName(spec.material,spec.name)});
  pageButton(button.id,async()=>{
    const result=await stateAPI('export',{material:spec.material,format:'json'});
    await downloadFile('/api/exports/'+encodeURIComponent(result.content_ref.sha256),spec.material+'.json');
    notice(cordateText("已导出 ")+number(result.record_count)+cordateText(" 条记录。"));
  });
}

function renderMaterialTabs(page, choices, selected){
  showMaterialExport(page,choices.find(s=>s.material===selected));
  const tabs=$(page+'-materials'),panel=$(page+'-content');
  // Keep focused tabs in the DOM when loading records, searching or paging.
  if(tabs.catalog!==schemas){
    const names=countBy(choices,spec=>matName(spec.material,spec.name));
    tabs.replaceChildren(...choices.map(spec=>materialTab(spec,panel.id,names.get(matName(spec.material,spec.name))>1)));
    tabs.catalog=schemas;
    tabs.onkeydown=event=>{
      const current=event.target.closest('[role="tab"]');
      if(!current)return;
      let next;
      switch(event.key){
        case 'Home': next=tabs.firstElementChild;break;
        case 'End': next=tabs.lastElementChild;break;
        case 'ArrowRight': next=current.nextElementSibling||tabs.firstElementChild;break;
        case 'ArrowLeft': next=current.previousElementSibling||tabs.lastElementChild;break;
        default:return;
      }
      event.preventDefault();next.focus();next.click();
    };
  }
  for(const button of tabs.children){
    const active=button.value===selected;
    button.tabIndex=active?0:-1;
    button.setAttribute('aria-selected',String(active));
    if(active && panel.getAttribute('aria-labelledby')!==button.id){
      panel.setAttribute('aria-labelledby',button.id);
      if(tabs.scrollWidth>tabs.clientWidth)button.scrollIntoView({block:'nearest',inline:'nearest'});
    }
  }
}

function openMaterial(material){
  const spec=schemas.find(s=>s.material===material);
  if(!spec)return;
  if(spec.kind==='graph'){
    if(material!==graphMaterial){
      clearTimeout(graphTimer);resetGraphWindow();graphQuery='';$('atlas-search').value='';
    }
    graphMaterial=material;navigate('graph');
  }
  else if(spec.kind==='list'){listMaterial=material;listType='';$('memory-search').value='';navigate('memory');}
  else if(spec.kind==='project_goal'){navigate('overview');$('goal-phase').scrollIntoView({block:'center'});}
  else if(material==='shared_files'&&spec.kind==='folder'){navigate('overview');$('shared-panel').open=true;$('shared-files').open=true;}
  else if(spec.kind==='folder'||spec.kind==='other'){window.localFolders.selectFileMaterial(material);navigate('files');}
  else if(spec.kind==='message_board'){boardMaterial=material;navigate('board');}
  else {loadedMaterial=material;navigate('documents');}
}
async function loadDocuments(append=false){
  const req=++requestNumber;
  await describe();if(req!==requestNumber||currentPage!=='documents')return;
  const docs=byKind('document');
  const spec=docs.find(s=>s.material===loadedMaterial)||docs[0];
  showMaterialExport('documents',spec);
  if(!spec)return;
  const m=spec.material;
  loadedMaterial=m;selectOptions('doc-select',docs,s=>s.material,s=>matName(s.material));$('doc-select').value=m;
  const prev=append&&archiveState?.material===m?archiveState:null;
  const result=await readPage(m,prev?.cursor);
  if(req!==requestNumber||currentPage!=='documents')return;
  const rows=[...(prev?.rows||[]),...result.items];archiveState={material:m,rows,cursor:result.next_cursor};
  const box=$('doc-rows');box.replaceChildren(...rows.map(r=>recordRow(m,r)));
  if(!rows.length)addEmpty(box,cordateText("暂无文档记录。"));
  $('doc-more').hidden=!result.next_cursor;
}
$('doc-select').onchange=()=>{loadedMaterial=$('doc-select').value;act(loadDocuments);};
pageButton('doc-more',()=>loadDocuments(true));
$('memory-search').oninput=renderCollection;
