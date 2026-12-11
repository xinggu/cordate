'use strict';
(()=>{
  const dialog=$('record-query'),form=$('record-query-form'),f=form.elements;
  const message=$('record-query-message'),rows=$('record-query-rows'),more=$('record-query-more');
  let schema=null, cursor=null, generation=0, lastQuery=null;
  const actionNames={append:'创建',update:'更新业务字段',replace:'替换',set_status:'设置状态',invalidate:'作废',propose:'提案',board:'处理留言'};
  function choices(){
    const history=f.view.value==='history',pending=f.view.value==='pending';
    f.time.replaceChildren(...(history?[['time','操作时间']]:pending?[['created_at','提交时间']]:
      [['created_at','创建时间'],['updated_at','更新时间']]).map(([v,t])=>new Option(t,v)));
    $('query-role-label').textContent=history?'处理角色':pending?'待办角色':'创建角色';
  }
  function fieldInput(){
    const label=$('query-value-label'),spec=schema.domain_fields[f.field.value];
    label.hidden=!spec;
    if(!spec){if(f.value)f.value.disabled=true;return;}
    const input=document.createElement(spec.enum||spec.type==='boolean'?'select':'input');
    input.name='value';input.required=true;
    if(input.tagName==='SELECT')for(const val of spec.enum||[true,false])input.add(new Option(String(val),String(val)));
    else if(['integer','number'].includes(spec.type)){input.type='number';input.step=spec.type==='integer'?'1':'any';}
    label.replaceChildren(document.createTextNode('等于'),input);
  }
  function textValue(value){
    if(value&&typeof value==='object'&&'material'in value&&'id'in value)return value.material+' / '+value.id;
    return value&&typeof value==='object'?JSON.stringify(value,(_,v)=>typeof v==='bigint'?String(v):v):String(value);
  }
  function display(item,view){
    const card=el('article'),who=view==='history'?item.actor:view==='pending'?null:item.author;
    const title=view==='history'?(actionNames[item.action]||item.action):view==='pending'?(item.instance?'处理中':'待承接'):(item.status||'记录');
    const stamp=item.time||item[lastQuery?.sortField]||item.created_at;
    card.append(el('strong','',[title,who?.role_id||who?.id||item.role,item.instance,stamp?new Date(stamp).toLocaleString('zh-CN'):null].filter(Boolean).join(' · ')));
    for(const [k,v] of Object.entries(item.domain||{}))card.append(el('p','',k+'：'+textValue(v)));
    if(view==='history'&&item.status)card.append(el('p','',item.status));
    if(item.reason)card.append(el('p','',item.reason));
    if(item.id)card.append(el('small','muted','记录 '+item.id));
    rows.append(card);
  }
  async function read(next=false){
    const generationAtStart=++generation;
    if(!next){
      cursor=null;rows.replaceChildren();
      const view=f.view.value,filter={},role=f.role.value.trim(),sortField=f.time.value;
      if(role)filter[view==='history'?'actor.role_id':view==='pending'?'role':sortField==='updated_at'?'updated_by.role_id':'author.role_id']=role;
      if(f.days.value)filter[sortField]={within_days:Number(f.days.value)};
      if(f.field.value){
        const kind=schema.domain_fields[f.field.value].type,val=f.value.value;
        filter['domain.'+f.field.value]=kind==='boolean'?val==='true':['number','integer'].includes(kind)?materialJSON.parse(val):val;
      }
      lastQuery={sortField,args:{material:schema.material,view,filter,limit:25,order_by:(view==='pending'?'':'-')+sortField}};
    }
    const args={...lastQuery.args,...(next?{cursor}:{})};
    more.hidden=true;message.textContent='正在查询…';
    try{
      const result=await stateAPI('query',args);
      if(generationAtStart!==generation||!dialog.open)return;
      for(const item of result.items)display(item,args.view);
      cursor=result.next_cursor;more.hidden=!cursor;
      message.textContent=rows.children.length?'已显示 '+rows.children.length+' 项。':'没有符合条件的可见结果。';
    }catch(err){if(generationAtStart===generation){message.textContent=err.message;more.hidden=!cursor;}}
  }
  for(const b of document.querySelectorAll('[data-query-page]'))b.onclick=()=>{
    const id={memory:listMaterial,graph:graphMaterial,board:boardMaterial}[b.dataset.queryPage];
    schema=schemas.find(s=>s.material===id);if(!schema)return;
    form.reset();choices();f.field.replaceChildren(new Option('不限',''));
    for(const [k,v] of Object.entries(schema.domain_fields||{}))if(['boolean','number','integer','string'].includes(v.type))f.field.add(new Option(k,k));
    fieldInput();$('query-role-names').replaceChildren(...Object.keys(lastStatus?.roles||{}).map(k=>new Option(k,k)));
    $('record-query-title').textContent=schema.material+' · 查询';dialog.showModal();read();
  };
  f.view.onchange=choices;f.time.onchange=()=>{if(f.view.value==='records')$('query-role-label').textContent=f.time.value==='updated_at'?'最近更新角色':'创建角色';};f.field.onchange=fieldInput;
  form.oninput=()=>{generation++;cursor=null;more.hidden=true;message.textContent='条件已更改，点击查询。';};
  form.onsubmit=e=>{e.preventDefault();read();};more.onclick=()=>read(true);
  $('record-query-close').onclick=()=>dialog.close();dialog.onclose=()=>{generation++;cursor=null;};
})();
