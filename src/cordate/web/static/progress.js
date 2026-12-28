'use strict';
const researchProgress=(()=>{
  const source=$('progress-source'),feedback=$('progress-feedback');
  let context, current, signature='', busy=false, listRequest=0, reading=0;
  const kinds={project_goal:cordateText("项目目标状态"),graph:cordateText("图"),list:cordateText("列表"),message_board:cordateText("留言板"),document:cordateText("文档")};
  function pill(group,value,text,checked=false){
    const label=el('label','input-pill'),radio=el('input','visually-hidden');
    radio.type='radio';radio.name=group;radio.value=value;radio.checked=checked;
    label.append(radio,el('span','',text));return label;
  }
  const selected=group=>group.querySelector('input:checked')?.value;
  function button(label,click){
    const b=el('button','text-btn',label);b.type='button';b.onclick=()=>act(click);return b;
  }
  function caption(p){return p.name+' · '+dateText(p.captured_at,true)+' · '+p.material_count+cordateText(" 份材料 · ")+p.records+cordateText(" 条已确认记录");}
  function setup(data){
    context=data;if(!data)return;
    current=data.profiles[data.view].progress_summary;
    const profiles=Object.entries(data.profiles).filter(([id])=>id!==data.view);
    const key=JSON.stringify([data.view,current?.id,profiles.map(([id,p])=>[id,p.name])]);
    if(signature!==key){
      signature=key;source.replaceChildren(el('legend','',cordateText("选择带入研究的材料")));
      if(current)source.append(pill('startup-source','keep',cordateText("沿用已保存的版本"),true));
      source.append(pill('startup-source','none',cordateText("仅使用原始课题"),!current));
      for(const [id,p] of profiles)source.append(pill('startup-source','from:'+id,p.name+cordateText(" 的研究进展")));
    }
    $('bound-progress').textContent=current?cordateText("原始课题 ＋ ")+caption(current):cordateText("原始课题");
    $('open-bound-progress').hidden=!current;
    const value=selected(source);
    source.disabled=busy||runBusy;
    $('save-progress').disabled=busy||runBusy||!(value?.startsWith('from:')||(value==='none'&&current));
  }
  source.onchange=()=>{feedback.textContent='';setup(context);};
  function selection(){
    const data={expected:current?.id||null},value=selected(source);
    if(value?.startsWith('from:'))data.source=value.slice(5);
    else if(value==='none')data.source=null;
    return data;
  }
  async function save(){
    if(busy||runBusy)return;
    busy=true;setup(context);paintRunControl();
    feedback.textContent=cordateText("正在准备初始输入…");
    try{
      await api('/api/spaces/initial-progress',selection());
      await refresh();
      feedback.textContent=cordateText("已保存，下一次新准备的课题研究轮次使用此输入。");
    }catch(e){
      feedback.textContent=e.message;throw e;
    }finally{busy=false;setup(context);paintRunControl();}
  }
  $('save-progress').onclick=()=>act(save);
  $('open-bound-progress').onclick=()=>act(()=>inspect(current.id));
  $('refresh-progress').onclick=()=>act(()=>list());
  async function list(before=''){
    const sequence=++listRequest;
    const result=await api('/api/spaces/progress?'+new URLSearchParams({before}));
    if(sequence!==listRequest||currentPage!=='inputs')return;
    const host=$('progress-list');
    if(!before)host.replaceChildren();
    host.querySelector('[data-more]')?.remove();
    for(const item of result.items){
      const row=el('div','input-record');row.append(el('strong','',caption(item)),button(cordateText("查看状态材料清单"),()=>inspect(item.id)));host.append(row);
    }
    if(!host.children.length)host.append(el('p','muted',cordateText("在运行设置的「启动输入」中选择来源方案，即可生成第一份研究进展。")));
    if(result.before){const more=button(cordateText("更多版本"),()=>list(result.before));more.dataset.more='';host.append(more);}
  }
  async function inspect(version){
    const token=++reading,dialog=$('reader'),body=$('reader-body');
    const read=(action,args={})=>materialAPI('/api/spaces/progress/'+encodeURIComponent(version)+'?'+new URLSearchParams({action,...args}));
    const inventory=await read('inventory');
    if(token!==reading)return;
    $('reader-type').textContent=cordateText("课题材料 · 科研状态清单");body.replaceChildren(el('h2','',caption(inventory)));
    const choices=el('fieldset','input-pills');choices.append(el('legend','',cordateText("选择进展材料")));
    const extra=el('div'),detail=el('div'),listBox=el('div'),recordBox=el('div');
    body.append(choices,extra,detail,listBox,recordBox);
    let choice=0, pages=0;
    async function addMaterials(page){
      const currentConfig=page.source===lastStatus?.spaces?.view&&page.config_version===lastStatus?.version;
      for(const m of page.materials){
        const label=currentConfig?matName(m.material,m.name):m.name||m.material;
        choices.append(pill('progress-material',m.material,label+' · '+(kinds[m.kind]||m.kind)+' · '+m.records+cordateText(" 条"),!selected(choices)));
      }
      extra.replaceChildren();
      if(!selected(choices))extra.append(el('p','muted',cordateText("此版本没有可在网页中展示的材料。")));
      if(page.next_offset!==null)extra.append(button(cordateText("加载更多材料"),async()=>addMaterials(await read('inventory',{offset:page.next_offset}))));
    }
    async function show(){
      const material=selected(choices),gen=++choice;
      detail.replaceChildren();listBox.replaceChildren();recordBox.replaceChildren();
      if(!material)return;
      const schema=await read('schema',{material});if(gen!==choice)return;
      const guide=el('pre','progress-text',schema.text);detail.append(guide);
      function moreText(parent,result,fetchNext){
        if(result.next_offset==null)return;
        const more=button(cordateText("继续阅读"),async()=>{const r=await fetchNext(result.next_offset);more.remove();parent.append(el('pre','progress-text',r.text));moreText(parent,r,fetchNext);});
        parent.append(more);
      }
      moreText(detail,schema,offset=>read('schema',{material,offset}));
      const form=el('form','inline'),search=el('input');search.type='search';search.placeholder=cordateText("查找记录");search.maxLength=300;search.setAttribute('aria-label',cordateText("查找进展记录"));
      const go=el('button','quiet',cordateText("查询"));form.append(search,go);detail.append(form);
      async function records(q,after=''){
        const seq=++pages;
        const page=await read('query',{material,q,after});
        if(gen!==choice||seq!==pages)return;
        if(!after){listBox.replaceChildren();recordBox.replaceChildren();}
        listBox.querySelector('[data-more]')?.remove();
        if(!page.items.length&&!after)listBox.append(el('p','muted',cordateText("没有匹配的记录。")));
        for(const it of page.items){
          const row=button([it.status,it.label].filter(Boolean).join(' · '),async()=>{
            const r=await read('get',{material,id:it.id});if(gen!==choice)return;
            recordBox.replaceChildren(el('h3','',it.id));
            if(r.record){
              for(const [key,value] of domainEntries(r.record.domain,r.field_order)){
                recordBox.append(el('h4','',key),el('pre','progress-text',typeof value==='string'?value:materialJSON.stringify(value,2)));
              }
              const meta=el('details','raw');meta.append(el('summary','',cordateText("记录元数据")),el('pre','progress-text',materialJSON.stringify(Object.fromEntries(Object.entries(r.record).filter(([key])=>key!=='domain')),2)));recordBox.append(meta);
            }else recordBox.append(el('pre','progress-text',r.text));
            moreText(recordBox,r,offset=>read('get',{material,id:it.id,offset}));recordBox.scrollIntoView({block:'nearest'});
          });row.title=it.id;listBox.append(row);
        }
        if(page.after){const more=button(cordateText("更多记录"),()=>records(q,page.after));more.dataset.more='';listBox.append(more);}
      }
      form.onsubmit=e=>{e.preventDefault();act(()=>records(search.value));};await records('');
    }
    await addMaterials(inventory);choices.onchange=()=>act(show);
    if(!dialog.open)dialog.showModal();await show();
  }
  return {setup,list,selection,get busy(){return busy;}};
})();
