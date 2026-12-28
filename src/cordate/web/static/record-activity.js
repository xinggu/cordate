'use strict';
(()=>{
  const dialog=$('record-query'),form=$('record-query-form'),f=form.elements;
  const message=$('record-query-message'),rows=$('record-query-rows'),more=$('record-query-more');
  let schema=null, cursor=null, generation=0, lastQuery=null;
  const actionNames={append:cordateText("创建"),update:cordateText("更新业务字段"),replace:cordateText("替换"),set_status:cordateText("设置状态"),invalidate:cordateText("作废"),propose:cordateText("提案"),board:cordateText("处理留言")};
  function choices(){
    const history=f.view.value==='history',pending=f.view.value==='pending';
    f.time.replaceChildren(...(history?[['time',cordateText("操作时间")]]:pending?[['created_at',cordateText("提交时间")]]:
      [['created_at',cordateText("创建时间")],['updated_at',cordateText("更新时间")]]).map(([v,t])=>new Option(t,v)));
    $('query-role-label').textContent=history?cordateText("处理角色"):pending?cordateText("待办角色"):cordateText("创建角色");
  }
  function fieldInput(){
    const label=$('query-value-label'),spec=schema.domain_fields[f.field.value];
    label.hidden=!spec;
    if(!spec){if(f.value)f.value.disabled=true;return;}
    const input=document.createElement(spec.enum||spec.type==='boolean'?'select':'input');
    input.name='value';input.required=true;
    if(input.tagName==='SELECT')for(const val of spec.enum||[true,false])input.add(new Option(String(val),String(val)));
    else if(['integer','number'].includes(spec.type)){input.type='number';input.step=spec.type==='integer'?'1':'any';}
    label.replaceChildren(document.createTextNode(cordateText("等于")),input);
  }
  function textValue(value){
    if(value&&typeof value==='object'&&'material'in value&&'id'in value)return value.material+' / '+value.id;
    return value&&typeof value==='object'?JSON.stringify(value,(_,v)=>typeof v==='bigint'?String(v):v):String(value);
  }
  function display(item,view){
    const card=el('article'),who=view==='history'?item.actor:view==='pending'?null:item.author;
    const title=view==='history'?(actionNames[item.action]||item.action):view==='pending'?(item.instance?cordateText("处理中"):cordateText("待承接")):(item.status||cordateText("记录"));
    const stamp=item.time||item[lastQuery?.sortField]||item.created_at;
    const when=stamp?new Date(stamp).toLocaleString(CordateI18n.locale()):null;
    card.append(el('strong','',[title,who?.role_id||who?.id||item.role,item.instance,when].filter(Boolean).join(' · ')));
    for(const [k,v] of Object.entries(item.domain||{}))card.append(el('p','',cordateText('{field}：{value}',{field:k,value:textValue(v)})));
    if(view==='history'&&item.status)card.append(el('p','',item.status));
    if(item.reason)card.append(el('p','',item.reason));
    if(item.id)card.append(el('small','muted',cordateText('记录 {id}',{id:item.id})));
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
    more.hidden=true;message.textContent=cordateText("正在查询…");
    try{
      const result=await stateAPI('query',args);
      if(generationAtStart!==generation||!dialog.open)return;
      for(const item of result.items)display(item,args.view);
      cursor=result.next_cursor;more.hidden=!cursor;
      message.textContent=rows.children.length?cordateText('已显示 {count} 项。',{count:number(rows.children.length)}):cordateText("没有符合条件的可见结果。");
    }catch(err){if(generationAtStart===generation){message.textContent=err.message;more.hidden=!cursor;}}
  }
  for(const b of document.querySelectorAll('[data-query-page]'))b.onclick=()=>{
    const id={memory:listMaterial,graph:graphMaterial,board:boardMaterial}[b.dataset.queryPage];
    schema=schemas.find(s=>s.material===id);if(!schema)return;
    form.reset();choices();f.field.replaceChildren(new Option(cordateText("不限"),''));
    for(const [k,v] of Object.entries(schema.domain_fields||{}))if(['boolean','number','integer','string'].includes(v.type))f.field.add(new Option(k,k));
    fieldInput();$('query-role-names').replaceChildren(...Object.entries(lastStatus?.roles||{}).map(([id,name])=>new Option(roleDisplayName(id,name,lastStatus?.agent_profile),id)));
    $('record-query-title').textContent=cordateText('{material} · 查询',{material:matName(schema.material,schema.name)});dialog.showModal();read();
  };
  f.view.onchange=choices;f.time.onchange=()=>{if(f.view.value==='records')$('query-role-label').textContent=f.time.value==='updated_at'?cordateText("最近更新角色"):cordateText("创建角色");};f.field.onchange=fieldInput;
  form.oninput=()=>{generation++;cursor=null;more.hidden=true;message.textContent=cordateText("条件已更改，点击查询。");};
  form.onsubmit=e=>{e.preventDefault();read();};more.onclick=()=>read(true);
  $('record-query-close').onclick=()=>dialog.close();dialog.onclose=()=>{generation++;cursor=null;};
})();
