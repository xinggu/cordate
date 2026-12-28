'use strict';

function groupBoardPosts(material, records){
  const byId=new Map(records.map(r=>[r.id,r])), roots=new Map(), grouped=new Map();
  for(const post of records){
    let current=post, root, visited=new Set();
    while(current){
      if(roots.has(current.id)){root=roots.get(current.id);break;}
      if(visited.has(current.id)){root={material,id:[...visited].sort()[0]};break;}
      visited.add(current.id);
      root=current.thread_ref||current.reply_to||{material,id:current.id};
      if(current.thread_ref||!current.reply_to||root.material!==material)break;
      current=byId.get(root.id);
    }
    for(const id of visited)roots.set(id,root);
    const id=JSON.stringify([root.material,root.id]);
    if(!grouped.has(id))grouped.set(id,{ref:root,posts:[],root:root.material===material?byId.get(root.id):null});
    const group=grouped.get(id);if(post.board_anchor)group.root=post;
    group.posts.push(post);
  }
  return grouped;
}

const boards=(()=>{
  const tabs=$('board-materials'), feed=$('board-feed'), form=$('board-form');
  let generation=0, active='', replying=null, topic=null, pageSize=30, groups=new Map();
  const bodies=new Map(), references=new Map();
  const operationId=()=>'board_'+Array.from(crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('');
  const key=ref=>JSON.stringify([ref.material,ref.id]);
  const draftKey=()=>JSON.stringify([active,topic&&key(topic)]);
  function openTopic(ref){
    if(sending)return;stash();topic=ref;pageSize=30;act(()=>load());
  }
  function topicTitle(group){
    const root=(group.root&&bodies.get(group.root.id))||references.get(key(group.ref));
    if(root?.board_removed)return root.board_removed==='hidden'?cordateText("已隐藏的主题"):cordateText("已撤回的主题");
    if(root?.board_anchor&&!root.topic_title)return matName(group.ref.material)+' · '+group.ref.id;
    return root?String(root.topic_title||root.domain?.title||titleOf(root,group.ref.material)||root.id).slice(0,240)
      :matName(group.ref.material)+' · '+group.ref.id;
  }
  function topicRow(group){
    const row=el('article','panel board-topic-row'), button=el('button','text-btn',topicTitle(group));
    button.type='button';button.onclick=()=>openTopic(group.ref);
    const state=group.root?.topic_status;
    if(state&&state!=='open')row.append(el('span','tag neutral',state==='closed'?cordateText("已关闭"):cordateText("已归档")));
    const root=bodies.get(group.root?.id);
    if(schema()?.topic_workflow&&root?.status){
      const badge=el('button','tag board-verdict',root.status);badge.type='button';
      badge.setAttribute('aria-label',cordateText('查看「{topic}」的状态与依据',{topic:topicTitle(group)}));
      badge.onclick=()=>openTopic(group.ref);row.append(badge);
    }
    const replies=group.posts.filter(r=>r!==group.root&&!r.board_removed).length;
    row.append(button,el('span','muted',cordateText('{count} 回帖',{count:number(replies)})),
      el('time','muted',cordateText('最近活动 {date}',{date:dateText(group.posts[0].created_at,true)})));
    if(schema()?.topic_workflow){
      const latest=group.posts.find(post=>post!==group.root&&!post.board_removed);
      const body=bodies.get(latest?.id)?.domain?.body;
      if(body)row.append(el('span','board-recent',body.replace(/\s+/g,' ').slice(0,120)));
    }
    return row;
  }
  let getters=new Map(), sending=false, previousAttempt=null, draftVersion='';
  const drafts=new Map();
  const schema=()=>boardSchemas().find(s=>s.material===active);
  function rights(spec){
    if(localView||!spec)return {};
    return spec.board_permissions||{start_topic:spec.allowed_actions.includes('append'),reply_scope:spec.allowed_actions.includes('append')?'all':null};
  }
  function writable(spec){
    const grant=rights(spec), root=topic&&groups.get(key(topic))?.root;
    if(spec?.record_types&&!spec.record_types.includes('message'))return false;
    if(!topic)return !!grant.start_topic;
    if(root?.board_removed||(root?.topic_status||'open')!=='open')return false;
    return grant.reply_scope==='all'||(grant.reply_scope==='assigned'&&grant.assigned_topic&&key(topic)===key(grant.assigned_topic));
  }
  const labels={edit:'更正帖子',withdraw:'撤回帖子',hide:'隐藏帖子',close:'关闭主题',reopen:'重新开放',archive:'归档主题',rename:'重命名',task:'派发任务',history:'版本记录'};
  function actionButton(op,record,task){
    const b=el('button','quiet',cordateText(labels[op]));b.type='button';
    b.onclick=()=>act(()=>openAction(op,record,task));return b;
  }

  function postCaption(ref){
    const post=ref.material===active?bodies.get(ref.id):references.get(key(ref));
    if(!post)return undefined;
    if(post.board_removed)return post.board_removed==='hidden'?cordateText("已隐藏的帖子"):cordateText("已撤回的帖子");
    const excerpt=String(titleOf(post,ref.material)||'').replace(/\s+/g,' ').trim();
    if(!excerpt||excerpt===post.id)return undefined;
    return (ref.material===active&&post.author?who(post)+' · ':'')+excerpt.slice(0,48)+(excerpt.length>48?'…':'');
  }

  function messageCard(record,mayWrite){
    const card=el('article','board-message panel'),header=el('header','board-byline');
    header.append(el('strong','',who(record)),el('time','',dateText(record.created_at,true)));
    card.append(header);
    if(record.board_removed)card.append(el('p','muted',record.board_removed==='hidden'?cordateText("此帖已隐藏"):cordateText("此帖已撤回")));
    const parent=record.reply_to;
    if(parent){
      const post=parent.material===active?bodies.get(parent.id):references.get(key(parent));
      const excerpt=post&&String(titleOf(post,parent.material)||'').replace(/\s+/g,' ').trim();
      const line=el('div','board-reference',cordateText("回复"));
      line.append(linkRef(parent,excerpt&&excerpt!==post.id?excerpt.slice(0,64)+(excerpt.length>64?'…':''):undefined));
      card.append(line);
    }
    for(const [key,value] of domainEntries(record.domain,schema())){
      if(typeof value==='string'&&['title','body','content','contribution'].includes(key)){
        const prose=el(key==='title'?'h3':'div',key==='title'?'board-title':'board-prose');
        renderText(prose,value);card.append(prose);continue;
      }
      const block=el('div','board-value');
      const description=schema()?.domain_fields[key]?.description||'';
      const label=el('small','muted',materialFieldCaption(key,description));
      label.title=description;
      const body=el('div','reader-copy');renderValue(body,value,postCaption);block.append(label,body);card.append(block);
    }
    const actions=el('div','inline'),open=el('button','text-btn',cordateText("查看记录"));
    open.onclick=()=>act(()=>openRecord(active,record.id));actions.append(open);
    const grant=rights(schema()), author=record.author||{};
    const own=author.kind==='user'&&author.id==='operator'&&author.node_id===lastStatus?.node_id;
    if(!record.board_removed&&!record.board_anchor&&own&&grant.edit_own){
      if((groups.get(key(topic))?.root?.topic_status||'open')==='open')actions.append(actionButton('edit',record));
      actions.append(actionButton('withdraw',record));
    }
    if(grant.manage_topics&&!record.board_removed&&!record.board_anchor)actions.append(actionButton('hide',record));
    if(record.board_version>1&&(grant.manage_topics||own&&grant.edit_own&&record.board_removed!=='hidden')){
      actions.append(actionButton('history',record));
    }
    if(mayWrite&&!record.board_removed){
      const reply=el('button','quiet',cordateText("回复"));
      reply.onclick=()=>startDraft(record);actions.append(reply);
    }
    card.append(actions);return card;
  }

  function showEmpty(text){
    $('board-empty').hidden=!text;$('board-empty').textContent=text;
  }
  function stash(){
    if(!form.hidden && active){
      drafts.set(draftKey(),{fields:$('board-fields'),getters,replying,version:draftVersion,attempt:previousAttempt});
      const replacement=el('div');replacement.id='board-fields';$('board-fields').replaceWith(replacement);
    }
    form.hidden=true;replying=null;getters=new Map();previousAttempt=null;
  }
  async function load(older=false){
    const request=++generation;
    await describe();
    if(request!==generation||currentPage!=='board')return;
    const choices=boardSchemas(),spec=choices.find(s=>s.material===boardMaterial)||choices[0];
    renderMaterialTabs('board',choices,spec?.material);
    if(!spec){
      stash();active='';groups.clear();topic=null;feed.replaceChildren();$('board-tools').hidden=true;$('board-more').hidden=true;
      showEmpty(cordateText("当前项目没有可读的共享留言板。"));return;
    }
    const changed=active!==spec.material;
    if(changed || !writable(spec) || draftVersion!==lastStatus.version)stash();
    active=boardMaterial=spec.material;
    $('board-tools').hidden=false;$('board-compose').hidden=!writable(spec);
    if(changed){topic=null;groups=new Map();bodies.clear();references.clear();pageSize=30;feed.replaceChildren();showEmpty(cordateText("正在读取主题…"));}
    if(older)pageSize+=30;
    else {
      let cursor=null;
      const records=[];
      do {
        const query={material:active,limit:200,fields:['id','created_at','thread_ref','reply_to','board_anchor','board_removed','topic_status','board_version'],sort:[{field:'created_at',direction:'desc'}]};
        if(cursor)query.cursor=cursor;
        const result=await stateAPI('query',query);
        if(request!==generation||currentPage!=='board')return;
        records.push(...result.items);cursor=result.next_cursor;
      } while(cursor);
      groups=groupBoardPosts(active,records);bodies.clear();references.clear();
    }
    const group=topic&&groups.get(key(topic));
    if(topic&&!group){stash();topic=null;}
    $('board-back').hidden=!topic;
    $('board-compose').textContent=topic?cordateText("回帖"):cordateText("发起主题");
    const filter=$('board-filter');
    const archived=[...groups.values()].some(g=>g.root?.topic_status==='archived');
    if(!archived)filter.value='current';
    filter.hidden=!!topic||!archived;
    $('board-compose').hidden=!writable(spec);
    if(!writable(spec)&&!form.hidden)stash();
    const items=topic
      ? [...(group.root?[group.root]:[]),...group.posts.filter(r=>r!==group.root).reverse()]
      : [...groups.values()].filter(g=>(g.root?.topic_status==='archived')===(filter.value==='archived'));
    const visible=items.slice(0,pageSize);
    const summaries=topic?visible:visible.flatMap(group=>[
      group.root, spec.topic_workflow&&group.posts.find(post=>post!==group.root&&!post.board_removed)
    ]).filter(Boolean);
    const ids=summaries.map(r=>r.id).filter(id=>!bodies.has(id));
    for(let i=0;i<ids.length;i+=100){
      const page=await stateAPI('query',{material:active,filter:{id:{in:ids.slice(i,i+100)}},limit:100});
      if(request!==generation||currentPage!=='board')return;
      for(const record of page.items)bodies.set(record.id,record);
    }
    const missing=new Map();
    for(const g of topic?[group]:visible){
      if(g.root||references.has(key(g.ref))||!schemas.some(s=>s.material===g.ref.material))continue;
      if(!missing.has(g.ref.material))missing.set(g.ref.material,[]);
      missing.get(g.ref.material).push(g.ref.id);
    }
    for(const [material,targets] of missing){
      for(let i=0;i<targets.length;i+=100){
        const page=await stateAPI('query',{material,filter:{id:{in:targets.slice(i,i+100)}},include_void:true,limit:100});
        if(request!==generation||currentPage!=='board')return;
        for(const r of page.items)references.set(key({material,id:r.id}),r);
      }
    }
    $('board-topic').replaceChildren();
    if(topic){
      $('board-topic').append(el('strong','',topicTitle(group)));
      if(!group.root)$('board-topic').append(linkRef(topic));
      const root=bodies.get(group.root?.id);
      if(spec.topic_workflow&&root?.status){
        const heading=$('board-topic');
        heading.append(el('span','tag',root.status));
        if(root.status_note?.reason)heading.append(el('span','muted',root.status_note.reason));
        for(const ref of root.status_note?.evidence_refs||[])heading.append(linkRef(ref,ref.material===active?cordateText("查看依据回复"):cordateText("查看核验依据")));
      }
    }
    const tools=$('board-topic-actions');tools.replaceChildren();
    if(topic){
      const record=bodies.get(group.root?.id)||bodies.get(group.posts[0].id);
      const status=group.root?.topic_status||'open';
      if(status!=='open')$('board-topic').append(el('span','tag neutral',status==='closed'?cordateText("已关闭"):cordateText("已归档")));
      if(record&&rights(spec).manage_topics){
        const menu=el('details','board-manage');menu.append(el('summary','quiet',cordateText("管理主题")));
        const options=el('div','board-choices');
        for(const op of ['rename',status==='open'?'close':'reopen',...(status==='archived'?[]:['archive'])]){
          if(!record.board_removed||op==='archive')options.append(actionButton(op,record));
        }
        menu.append(options);tools.append(menu);
      }
      if(record&&status==='open'&&!group.root?.board_removed&&!localView){
        for(const task of schemas.filter(s=>s.kind==='list'&&s.allowed_actions.includes('append')&&s.domain_fields.topic?.type==='record_ref'&&s.domain_fields.topic.reference_where?.material===active)){
          tools.append(actionButton('task',record,task));
        }
      }
    }
    feed.replaceChildren(...(topic
      ? visible.map(r=>bodies.get(r.id)).filter(Boolean).map(r=>messageCard(r,writable(spec)))
      : visible.map(topicRow)));
    $('board-more').hidden=items.length<=pageSize;
    showEmpty(items.length?'':cordateText("还没有主题。"));
  }

  async function openAction(op,record,task){
    const dialog=$('board-action-dialog'), editor=$('board-action-form'), fields=$('board-action-fields');
    const feedback=$('board-action-feedback'), submit=$('board-action-submit'), board=active;
    const version=record.board_version||1, originalTopic={...topic}, readers=new Map();
    fields.replaceChildren();fields.inert=false;feedback.textContent='';submit.hidden=op==='history';submit.disabled=false;
    const cancel=$('board-action-cancel');cancel.disabled=false;
    dialog.oncancel=e=>{if(cancel.disabled)e.preventDefault();};editor.onsubmit=e=>e.preventDefault();
    $('board-action-title').textContent=cordateText(labels[op]);$('board-action-cancel').onclick=()=>dialog.close();
    const addField=(label,control)=>{const group=el('label','',label);group.append(control);fields.append(group);};
    let title,reason;
    if(op==='history'){
      const picker=el('input');picker.type='number';picker.min=1;picker.max=version;picker.value=version;addField(cordateText("版本"),picker);
      const info=el('p','muted'),content=el('div','reader-copy');fields.append(info,content);
      const show=async()=>{
        const number=Number(picker.value);
        if(!Number.isInteger(number)||number<1||number>version)return;
        const r=(await stateAPI('get',{material:board,id:record.id,board_version:number})).record;
        if(!dialog.open||number!==Number(picker.value))return;
        const event=r.board_event;
        info.textContent=event?[cordateText(labels[event.action]),who({author:event.author}),dateText(event.time,true),event.reason].filter(Boolean).join(' · '):cordateText("原始帖子");
        content.replaceChildren();if(r.topic_title)content.append(el('strong','',r.topic_title));renderValue(content,r.domain);
      };
      picker.onchange=()=>act(show);dialog.showModal();await show();return;
    }
    if(op==='edit'||op==='task'){
      const spec=task||schema();
      if(task)fields.append(el('p','',task.name+' · '+topicTitle(groups.get(key(topic)))));
      for(const [name,def] of domainEntries(spec.domain_fields,spec)){
        if(task&&name==='topic')continue;
        const field=materialFieldEditor(def,task?undefined:record.domain?.[name],task&&name==='stage'?lastStatus?.roles:null);
        addField(def.description||name,field.element);readers.set(name,field.value);
      }
    }else if(op==='rename'){
      title=el('input');title.maxLength=240;title.required=true;title.value=topicTitle(groups.get(key(topic)));addField(cordateText("主题标题"),title);
    }
    if(!task){reason=el('textarea');reason.required=op!=='edit';reason.maxLength=2000;addField(cordateText("处理理由"),reason);}
    dialog.showModal();
    let attempt=null, lastPayload='';
    editor.onsubmit=async event=>{
      event.preventDefault();if(submit.disabled||!editor.reportValidity())return;
      try{
        const domain=Object.create(null);
        for(const [name,read] of readers){
          const value=read(),before=task?undefined:record.domain?.[name];
          if(value===undefined&&before===undefined)continue;
          if(task||value===undefined||before===undefined||materialJSON.stringify(value)!==materialJSON.stringify(before)){
            domain[name]=value===undefined?null:value;
          }
        }
        if(op==='edit'&&!Object.keys(domain).length){feedback.textContent=cordateText("内容没有变化");return;}
        const payload=task?{material:task.material,entry:{domain:{...domain,topic:originalTopic.material===board?originalTopic:{material:board,id:record.id}}}}
          :{material:board,id:record.id,operation:op,expected_version:version,...(op==='edit'?{domain}:{}),...(title?{title:title.value}:{}),...(reason.value.trim()?{reason:reason.value.trim()}:{})};
        const fingerprint=materialJSON.stringify(payload);
        if(lastPayload!==fingerprint){lastPayload=fingerprint;attempt=operationId();}
        submit.disabled=true;cancel.disabled=true;fields.inert=true;
        const receipt=await materialAPI('/api/state/'+(task?'append':'board'),payload,'POST',{'X-Operation-ID':attempt});
        if(receipt.status!=='committed'){if(receipt.status==='rejected')lastPayload='';throw Error(receipt.error?.message||cordateText("正在等待提交确认"));}
        dialog.close();dataCache.delete(payload.material);overviewUpdated=0;await load();notice(task?cordateText("任务已关联到当前主题"):cordateText("已保存处理记录"));
      }catch(error){feedback.textContent=error.message;}finally{submit.disabled=false;cancel.disabled=false;fields.inert=false;}
    };
  }

  function startDraft(record=null){
    const spec=schema();if(sending||!writable(spec))return;
    const saved=drafts.get(draftKey());
    if(form.hidden && saved?.version===lastStatus.version){
      $('board-fields').replaceWith(saved.fields);getters=saved.getters;previousAttempt=saved.attempt;replying=saved.replying;
    }else if(form.hidden){
      const box=$('board-fields');box.replaceChildren();getters=new Map();previousAttempt=null;replying=null;
      if(!topic&&!record&&!spec.domain_fields.title){
        const label=el('label','',cordateText("主题标题")),input=el('input');input.required=true;input.maxLength=240;
        input.name='topic_title';label.append(input);box.append(label);
      }
      for(const [key,def] of domainEntries(spec.domain_fields,spec)){
        const field=materialFieldEditor(def),group=el('fieldset','board-field');
        const caption=materialFieldCaption(key,def.description);
        group.append(el('legend','',caption+(def.required?' *':'')));
        if(def.description&&def.description!==caption)group.append(el('small','muted',def.description));
        group.append(field.element);
        const input=field.element.matches('select,input,textarea')?field.element:null;
        if(input)input.setAttribute('aria-label',caption);
        box.append(group);getters.set(key,field.value);
      }
    }
    if(record)replying=record;
    $('board-form-title').textContent=replying?cordateText('回复 {person}',{person:who(replying)}):topic?cordateText("回帖"):cordateText("发起主题");
    $('board-reply-reset').hidden=!replying;
    form.hidden=false;draftVersion=lastStatus.version;$('board-feedback').textContent='';
    form.scrollIntoView({block:'nearest'});form.querySelector('textarea,input,select')?.focus({preventScroll:true});
  }
  $('board-filter').onchange=()=>{pageSize=30;act(()=>load());};
  $('board-back').onclick=()=>openTopic(null);
  $('board-compose').onclick=()=>startDraft();
  $('board-cancel').onclick=stash;
  $('board-reply-reset').onclick=()=>{replying=null;startDraft();};
  pageButton('board-more',()=>load(true));
  form.onsubmit=async event=>{
    event.preventDefault();
    if(sending||!writable(schema())||!form.reportValidity())return;
    const target=active,submittedDraft=draftKey(),feedback=$('board-feedback');
    try{
      const domain=Object.create(null);
      for(const [key,get] of getters){try{
        const v=get();if(v!==undefined)domain[key]=v;
      }catch(e){throw Error(key+' · '+e.message);}}
      const entry={record_type:'message',domain};
      const title=form.elements.namedItem('topic_title');
      if(!topic&&!replying&&title)entry.topic_title=title.value.trim();
      if(replying){
        entry.reply_to={material:target,id:replying.id};
        entry.thread_ref=topic||replying.thread_ref||entry.reply_to;
      }else if(topic)entry.thread_ref=topic;
      const payload={material:target,entry}, fingerprint=materialJSON.stringify(payload);
      if(previousAttempt?.fingerprint!==fingerprint)previousAttempt={fingerprint,id:operationId()};
      sending=true;form.inert=true;tabs.inert=true;
      feedback.textContent=cordateText("正在提交…");
      const receipt=await materialAPI('/api/state/append',payload,'POST',{'X-Operation-ID':previousAttempt.id});
      if(receipt.status==='rejected'){previousAttempt=null;throw Error(receipt.error?.message||cordateText("留言被拒绝"));}
      if(receipt.status!=='committed'){feedback.textContent=cordateText('提交状态为 {status}，可再次核对。',{status:receipt.status});return;}
      drafts.delete(submittedDraft);form.hidden=true;previousAttempt=null;replying=null;
      dataCache.delete(target);overviewUpdated=0;
      if(currentPage==='board'&&target===active)await load();
      notice(cordateText("留言已发布。"));
    }catch(error){feedback.textContent=error.message;}finally{sending=false;form.inert=false;tabs.inert=false;}
  };
  return {load};
})();
