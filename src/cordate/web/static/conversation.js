'use strict';

let conversationTargetExecution = null;
let conversationGeneration = 0;
let activeInstance = null;
let activeConversation = null;
let historyVersion = null;
let olderCursor = null;
let revision = 0;
let historyRequest = 0, sessionCursors=[null], sessionNext=null, selectSessionPage=false, olderQueued=false;
let conversationRead=null;
let oldestVisible = Infinity;
let fetchingOlder = false;
let fetchingLatest = false;
let initialPageLoaded = false;
const conversationLog = $('conversation-log');
const conversationSelect = $('conversation-select');
const renderedMessages = new Map();
const historyBlocks = new Map();
const replyLayouts = new Map();
const MAX_HISTORY_BLOCK_CURSORS = 32;
const liveRows = new Map();
let liveExecution=null, liveCursor=null;
let workMode = 'chat';
let chatTargets = [];
let targetSignature = null;
let draftTarget = null;
const chatDrafts = new Map();
const targetSelect = $('message-target');
const chatInput = $('message-content');
const instanceStates = {waiting_feedback:cordateText("等待反馈"),waiting_discussion:cordateText("等待讨论答复"),feedback_incomplete:cordateText("反馈处理待重试"),waiting_phase:cordateText("等待目标阶段"),closed:cordateText("已结束"),idle:cordateText("空闲"),running:cordateText('运行中'),prepared:cordateText("已准备"),starting:cordateText("启动中"),stopping:cordateText("停止中"),unknown:cordateText("待确认"),blocked:cordateText("启动受阻"),admitting:cordateText("等待准入"),settling:cordateText("结算中")};
const roleLabel = item => roleDisplayName(item.role_id,lastStatus?.roles?.[item.role_id],lastStatus?.agent_profile) || cordateText('实例');
const stateLabel = item => instanceStates[item.status] || item.status || cordateText("待确认");
function instanceStateDetail(item){
  if(item?.blocked_reason||item?.reason)return item.blocked_reason||item.reason;
  if(item?.status!=='waiting_discussion')return '';
  const recipient=item.discussion_wait?.recipient_role;
  return recipient?cordateText('等待{role}答复，收到后继续原任务',{role:roleDisplayName(recipient,lastStatus?.roles?.[recipient],lastStatus?.agent_profile)}):cordateText("收到对这条追问的答复后继续原任务");
}
const chatIsOpen = () => workMode==='chat';

function applyWorkMode() {
  const chat = chatIsOpen();
  document.body.classList.toggle('chat-screen',currentPage==='work'&&chat);
  $('chat-view').hidden = !chat;
  $('work-operations').hidden = chat;
  $('chat-login').hidden=!localView;
  if(localView){
    clearLiveOutput();
    $('chat-empty-text').textContent=cordateText("连接项目管理，查看本机实例对话");
    $('chat-empty').hidden=false;
    $('session-picker').hidden=true;
    $('history-controls').hidden=true;
    $('one-off-output').hidden=true;
  }
  $('open-chat').setAttribute('aria-pressed',String(chat));
  $('open-operations').setAttribute('aria-pressed',String(!chat));
  void projectMembers.refresh();
}

$('open-chat').onclick = ()=>{history.replaceState(null,'','#work');workMode='chat';applyWorkMode();act(loadWork);};
$('open-operations').onclick = ()=>{history.replaceState(null,'','#work/operations');workMode='operations';applyWorkMode();act(loadWork);};
$('chat-login').onclick=openLogin;
async function openInstanceChat(item){
  requestedInstance=item.instance_id;
  $('rail-search').value='';
  $('instance-scope').value=item.status==='closed'?'closed':'current';
  history.replaceState(null,'','#work');workMode='chat';applyWorkMode();
  await loadWork();
  if(!chatInput.disabled)chatInput.focus();
}
function renderInstanceRail() {
  const list = $('rail-items');
  const filter = $('rail-search').value.trim();
  const visible = chatTargets;
  const expanded=new Set([...list.querySelectorAll('details[open]')].map(d=>d.dataset.role));
  list.replaceChildren();
  for(const [role,members] of byRole(visible)){
    const fold=el('details','rail-group');fold.dataset.role=role;
    const label=el('summary');label.append(el('strong','',roleLabel(members[0])),el('small','',String(members.length)));
    const body=el('div','rail-group-items');fold.append(label,body);
    fold.open=Boolean(filter)||expanded.has(role);
    if(members.some(i=>i.instance_id===targetSelect.value))fold.classList.add('has-selection');
    fold.ontoggle=()=>{if(!fold.open||body.children.length)return;
    for(const item of members){
    const button = el('button','rail-entry');
    button.type = 'button';
    button.dataset.instance = item.instance_id;
    button.setAttribute('aria-pressed',String(targetSelect.value===item.instance_id));
    const mark = el('span','rail-avatar');
    const visual = globalThis.collaborationOverview?.roleVisual?.(item.role_id, roleLabel(item));
    if (visual?.icon && typeof icon === 'function') mark.append(icon(visual.icon));
    else mark.textContent = roleLabel(item).slice(0,1);
    const body = el('span','rail-copy');
    body.append(el('strong','',instanceLabel(item)),el('small','',stateLabel(item)));
    const dot = el('span','instance-dot '+(item.status==='closed'?'closed':item.status==='running'?'live':'waiting'));
    const config=item.runtime_config;
    if(config?.model && config.model!=='YOUR_MODEL_ID')body.append(el('small','rail-model',[config.model,config.reasoning_effort].filter(Boolean).join(' · ')));
    dot.title = stateLabel(item);
    button.title = instanceLabel(item)+' · '+stateLabel(item);
    button.setAttribute('aria-label',button.title);
    button.append(mark,body,dot);
    button.onclick = ()=>selectChatTarget(item.instance_id);
    fold.lastElementChild.append(button);
    }};list.append(fold);
  }
  if (!visible.length) list.append(el('p','rail-label',filter?cordateText("没有匹配的实例"):cordateText("暂无实例")));
}

function updateInstancePicker(items, preferred) {
  const sorted=items;
  const signature = JSON.stringify(sorted.map(i=>[i.instance_id,i.status,i.blocked_reason,i.cycles,i.role_id,i.group_id,instanceLabel(i),i.runtime_config]));
  if(signature===targetSignature && (!preferred||preferred===targetSelect.value)) return;
  targetSignature=signature;
  chatTargets=sorted;
  const previous = preferred || targetSelect.value || sessionStorage.getItem('research-chat-target');
  const groups=[...byRole(sorted)];
  selectOptions('chat-role',groups,entry=>entry[0],entry=>roleLabel(entry[1][0])+' ('+entry[1].length+')');
  const chosen=sorted.find(i=>i.instance_id===previous)||sorted[0];
  if(chosen)fillChatTargets(chosen);
  else targetSelect.replaceChildren();
  $('rail-count').textContent=String(items.length);
  renderInstanceRail();
  updateChatIdentity();
}

function fillChatTargets(item){
  $('chat-role').value=item.role_id;
  const group=chatTargets.filter(i=>i.role_id===item.role_id);
  selectOptions('message-target',group,i=>i.instance_id,i=>instanceLabel(i)+' · '+stateLabel(i));
  targetSelect.value=item.instance_id;
}
function selectChatTarget(id){
  const item=chatTargets.find(i=>i.instance_id===id);
  if(item){fillChatTargets(item);targetSelect.dispatchEvent(new Event('change'));}
}
$('chat-role').onchange=()=>{
  const item=chatTargets.find(i=>i.role_id===$('chat-role').value);
  if(item)selectChatTarget(item.instance_id);
};
function updateChatIdentity() {
  const item=chatTargets.find(i=>i.instance_id===targetSelect.value);
  $('chat-name').textContent=item?instanceLabel(item):cordateText("实例对话");
  $('chat-state').textContent=item?stateLabel(item):'';
  $('chat-state').dataset.state=item?.status||'';
  $('chat-identity-detail').textContent=[item?.group_id,instanceStateDetail(item)].filter(Boolean).join(' · ');
  const runtime=$('chat-runtime'),key=JSON.stringify([item?.instance_id,item?.group_id,item?.runtime_config,localView]);
  if(runtime.dataset.key!==key){
    const expanded=runtime.querySelector('details')?.open;
    runtime.replaceChildren();runtime.hidden=!item;runtime.dataset.key=key;
    if(item){
      const config=instanceRuntimeDetails(item);
      config.open=Boolean(expanded);runtime.append(config);
    }
  }
  const closed=item?.status==='closed';
  chatInput.disabled=!item||closed;
  chatInput.placeholder=!item?cordateText("请选择实例"):closed?cordateText("此实例已结束，可继续查看消息"):cordateText("给")+instanceLabel(item)+cordateText("发消息…");
  $('message-form').hidden=Boolean(closed);
  $('chat-send-note').textContent=closed?cordateText("此实例已结束 · 会话记录可继续查看"):cordateText("发送的指令会保存在项目的用户消息中");
  $('message-mode').disabled=chatInput.disabled;
  updateComposer();
}

function updateComposer() {
  $('defer-label').hidden=$('message-mode').value!=='immediate';
  $('send-chat').disabled=chatInput.disabled || !chatInput.value.trim() || sendingMessage;
  chatInput.style.height='auto';
  chatInput.style.height=Math.min(148,Math.max(38,chatInput.scrollHeight))+'px';
}

let sendingMessage=false;
const messageAttempts=new Map();
$('message-mode').onchange=updateComposer;
chatInput.oninput=updateComposer;
chatInput.addEventListener('keydown',e=>{
  if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing&&e.keyCode!==229){
    e.preventDefault();
    if(!$('send-chat').disabled) $('message-form').requestSubmit();
  }
});

$('message-form').addEventListener('submit',event=>{
  event.preventDefault();
  if(sendingMessage||chatInput.disabled||!chatInput.value.trim())return;
  const iid=targetSelect.value, content=chatInput.value, mode=$('message-mode').value;
  const allowDefer=mode==='immediate' && $('allow-defer').checked;
  const signature=JSON.stringify([content,mode,allowDefer]);
  let attempt=messageAttempts.get(iid);
  if(attempt?.signature!==signature){
    const bytes=crypto.getRandomValues(new Uint8Array(16));
    attempt={signature,id:'message_'+Array.from(bytes,v=>v.toString(16).padStart(2,'0')).join(''),
      execution:mode==='immediate'?conversationTargetExecution:null};
    messageAttempts.set(iid,attempt);
  }
  sendingMessage=true;updateComposer();
  act(async()=>{
    try{
      const result=await api('/api/messages',{instance_id:iid,content,mode,
        expected_execution:attempt.execution,allow_defer:allowDefer},'POST',{'X-Operation-ID':attempt.id});
      if(result.receipt.status==='rejected'){
        messageAttempts.delete(iid);
        throw Error(result.receipt.error?.message||cordateText("消息未被接受"));
      }
      if(result.receipt.status==='committed'){
        messageAttempts.delete(iid);
        if(iid===targetSelect.value && content===chatInput.value)chatInput.value='';
        if(chatDrafts.get(iid)===content)chatDrafts.delete(iid);
      }
      const deliveryLabels={queued:cordateText("已进入本轮投递队列"),delivered:cordateText("已送达本轮"),saved:cordateText("已保存，将在下一轮交付"),
        waiting_for_target:cordateText("已保存，等待原轮次恢复"),not_delivered:cordateText("已保存，未投递到原轮次"),delivery_unknown:cordateText("送达状态待确认")};
      if(result.receipt.status==='committed')notice(deliveryLabels[result.delivery]||result.delivery);
      else if(result.delivery==='waiting_for_commit')notice(cordateText("消息尚待确认，确认后会尝试送入原轮次"));
      else notice(cordateText("消息尚待确认，可再次核对"));
      await refresh();
    }catch(error){
      if(error.code==='execution_changed'||error.code==='instant_message_unsupported')messageAttempts.delete(iid);
      throw error;
    }finally{sendingMessage=false;updateComposer();}
  });
});

const CHAT_LAYOUT_THRESHOLD = 16384;
const CHAT_LAYOUT_CHARS = 3072;
const LIVE_LAYOUT_GROUP = 4;
let chatGraphemes;

function chatBoundaries(text){
  if(typeof Intl.Segmenter==='function')chatGraphemes??=new Intl.Segmenter(undefined,{granularity:'grapheme'});
  return chatGraphemes?.segment(text);
}

function appendChatText(node,text,forceBlocks=false) {
  if(!forceBlocks&&text.length<=CHAT_LAYOUT_THRESHOLD){
    node.append(document.createTextNode(text));
    return;
  }
  // A single large inline text run can stall line breaking for the whole
  // workbench. Independent blocks keep offscreen layout out of the first paint.
  const boundaries=chatBoundaries(text);
  let start=0;
  while(start<text.length){
    let end=Math.min(start+CHAT_LAYOUT_CHARS,text.length);
    if(end<text.length){
      const nearby=end-128;
      const newline=text.slice(nearby,end).lastIndexOf('\n');
      if(newline>=0)end=nearby+newline+1;
      const boundary=boundaries?.containing(end)?.index;
      if(boundary>start)end=boundary;
      else if((text.charCodeAt(end)&0xfc00)===0xdc00)end--;
    }
    node.append(el('span','chat-layout-block',text.slice(start,end)));
    start=end;
  }
}

function* replyInlineItems(text) {
  for (const part of text.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`)/g)) {
    if(part.startsWith('**')&&part.endsWith('**')) {
      yield {kind:'strong',text:part.slice(2,-2)};
    } else if(part.startsWith('`')&&part.endsWith('`')&&part.length>1){
      yield {kind:'code',text:part.slice(1,-1)};
    }else{
      for(const {text,delimiter} of formulaParts(part))yield {kind:delimiter||'text',text};
    }
  }
}

function* replyBlockItems(text){
  for(const [i,block] of text.split(/^```[^\n]*\n?/gm).entries()){
    if(!block)continue;
    if(i%2){
      yield {kind:'pre',text:block.trimEnd()};
      continue;
    }
    for(const paragraph of block.trim().split(/\n\s*\n/)){
      if(!paragraph)continue;
      if(/^#{1,6} /.test(paragraph)){
        const [title,...rest]=paragraph.split('\n');
        yield {kind:'h3',text:title.replace(/^#{1,6} /,'')};
        if(rest.length)yield {kind:'p',text:rest.join('\n')};
      }else if(paragraph.split('\n').every(line=>/^\s*[-*] /.test(line))){
        yield {kind:'ul',text:paragraph};
      }else yield {kind:'p',text:paragraph};
    }
  }
}

const replyContainers=new Set(['p','h3','ul','li']);

function renderReplyItem(item,previous){
  const {kind,text}=item;
  if(kind==='text'&&text.length<=CHAT_LAYOUT_THRESHOLD)return {...item,node:document.createTextNode(text)};
  if(kind==='$'||kind==='$$'||kind==='\\('||kind==='\\[')return {...item,node:formulaNode(text,kind)};
  const node=previous?.node||el(kind==='text'?'span':kind);
  if(replyContainers.has(kind)){
    const children=kind==='ul'
      ?text.split('\n').map(line=>({kind:'li',text:line.replace(/^\s*[-*] /,'')}))
      :Array.from(replyInlineItems(text));
    patchReplyChildren(node,previous?.children||[],children);
    return {...item,node,children};
  }
  if(kind==='pre'){
    const code=el('code');appendChatText(code,text);node.append(code);
  }else if(kind==='strong')renderText(node,text,appendChatText);
  else appendChatText(node,text);
  return {...item,node};
}

function patchReplyChildren(parent,previous,next){
  // Parse anew to catch newly closed fences and formulas. Reuse nodes where
  // the parsed kind and source match, including markup around an edited tail.
  const same=(a,b)=>a.kind===b.kind&&a.text===b.text;
  let first=0, oldEnd=previous.length, end=next.length;
  while(first<oldEnd&&first<end&&same(previous[first],next[first])){
    next[first]=previous[first];first++;
  }
  while(oldEnd>first&&end>first&&same(previous[oldEnd-1],next[end-1])){
    next[--end]=previous[--oldEnd];
  }
  if(first===oldEnd&&first===end)return;
  if(first<oldEnd&&first<end&&previous[first].kind===next[first].kind&&replyContainers.has(next[first].kind)){
    next[first]=renderReplyItem(next[first],previous[first]);
    first++;
    if(first===oldEnd&&first===end)return;
  }
  const following=previous[oldEnd]?.node||null;
  for(let i=first;i<oldEnd;i++)previous[i].node.remove();
  const fragment=document.createDocumentFragment();
  for(let i=first;i<end;i++){
    next[i]=renderReplyItem(next[i]);
    fragment.append(next[i].node);
  }
  parent.insertBefore(fragment,following);
}

function renderReply(body, text) {
  const previous=replyLayouts.get(body);
  const next=Array.from(replyBlockItems(text));
  if(!previous)body.replaceChildren();
  patchReplyChildren(body,previous||[],next);
  replyLayouts.delete(body);
  replyLayouts.set(body,next);
  if(replyLayouts.size>MAX_HISTORY_BLOCK_CURSORS)replyLayouts.delete(replyLayouts.keys().next().value);
}

function clearLiveOutput() {
  liveRows.clear();
  liveExecution=null;
  liveCursor=null;
  $('live-text').replaceChildren();
}

function liveLayoutBoundary(blocks,index){
  const previous=blocks[index-1];
  if(index===blocks.length)return previous.length;
  return chatBoundaries(previous+blocks[index])?.containing(previous.length)?.index??previous.length;
}

function updateLiveRow(row,change){
  const {element,blocks}=row;
  blocks.length=change.from;
  for(const block of change.blocks)blocks.push(block);
  // Revisit the previous group when its last grapheme may cross into the edit.
  const first=Math.floor(Math.max(0,change.from-1)/LIVE_LAYOUT_GROUP);
  while(element.childNodes.length>first)element.lastChild.remove();
  const fragment=document.createDocumentFragment();
  for(let start=first*LIVE_LAYOUT_GROUP;start<blocks.length;start+=LIVE_LAYOUT_GROUP){
    const stop=Math.min(start+LIVE_LAYOUT_GROUP,blocks.length);
    const prefix=start?blocks[start-1].slice(liveLayoutBoundary(blocks,start)):'';
    const texts=blocks.slice(start,stop);
    texts[texts.length-1]=texts.at(-1).slice(0,liveLayoutBoundary(blocks,stop));
    const group=el('span');
    appendChatText(group,prefix+texts.join(''),blocks.length>LIVE_LAYOUT_GROUP);
    fragment.append(group);
  }
  element.append(fragment);
}

function renderLiveOutput(execution, activeSession, view) {
  const section = $('one-off-output');
  section.hidden = Boolean(activeSession) || (!execution && !view);
  if (section.hidden || !view || view.reset || liveExecution!==view.execution) clearLiveOutput();
  if (section.hidden) return;
  $('live-heading').textContent=view?.final?cordateText("最近一次性轮次的最终输出"):execution?cordateText("本轮输出"):cordateText("最近一次性轮次的公开输出");
  for(const change of view?.items||[]){
    let row=liveRows.get(change.id);
    if(!row){
      const element=el('span'),text=$('live-text');
      row={element,blocks:[]};
      liveRows.set(change.id,row);
      if(change.position===undefined)text.append(element);
      else{
        element.dataset.position=change.position;
        const next=Array.from(text.children).find(child=>Number(child.dataset.position)>change.position);
        text.insertBefore(element,next||null);
      }
    }
    updateLiveRow(row,change);
  }
  liveExecution=view?.execution||null;
  liveCursor=view?.cursor||null;
  const note=$('live-status');
  note.textContent=!view?cordateText("节点当前没有留存本轮公开输出。"):view.more?cordateText("正在载入其余公开输出…"):
    view.partial?cordateText("仅显示节点仍保留的公开输出，较早片段可能缺失。"):
    ![...liveRows.values()].some(row=>row.blocks.length)?(execution?cordateText("等待公开输出"):cordateText("本轮没有公开正文")):'';
  note.hidden=!note.textContent;
}

function resetConversation() {
  conversationGeneration++;
  olderCursor = null;
  revision = 0;
  oldestVisible = Infinity;
  fetchingOlder = false;
  fetchingLatest = false;
  olderQueued = false;
  initialPageLoaded = false;
  renderedMessages.clear();
  historyBlocks.clear();
  replyLayouts.clear();
  conversationLog.replaceChildren();
  $('older-messages').hidden = true;
  $('latest-message').hidden = true;
}

function historyPath() {
  return '/api/instances/'+encodeURIComponent(activeInstance)+'/conversations';
}

function readConversationPage(path){
  if(conversationRead?.path===path)return conversationRead.promise;
  const promise=api(path).finally(()=>{if(conversationRead?.promise===promise)conversationRead=null;});
  conversationRead={path,promise};
  return promise;
}

function showMessage(message, known) {
  let row = renderedMessages.get(message.id);
  if (!row) {
    row = el('article','conversation-message '+(message.role==='user'?'from-user':'from-agent'));
    row.dataset.id = message.id;
    row.dataset.execution = message.execution;
    const header = el('header');
    if (message.role!=='user') {
      const avatar=el('span','reply-mark');
      avatar.append(icon('layers'));header.append(avatar);
    }
    header.append(el('strong','',message.role==='user'?cordateText("你"):$('chat-name').textContent));
    const time = el('time','',new Date(message.time).toLocaleTimeString(CordateI18n.locale(),{hour:'2-digit',minute:'2-digit',hour12:false}));
    time.dateTime = message.time;time.title = new Date(message.time).toLocaleString(CordateI18n.locale());
    header.append(time);
    row.append(header,el('div','chat-text'));
    renderedMessages.set(message.id,row);
  }
  if (row.dataset.revision!==undefined && Number(row.dataset.revision)>=message.revision) return row;
  row.dataset.revision = message.revision;
  const body=row.querySelector('.chat-text');
  let content=message.content;
  historyBlocks.delete(message.id);
  if(Array.isArray(message.blocks)){
    const prefix=message.from ? known.get(message.id).blocks.slice(0,message.from) : [];
    const blocks=prefix.concat(message.blocks);
    historyBlocks.set(message.id,{revision:message.revision,blocks});
    if(historyBlocks.size>MAX_HISTORY_BLOCK_CURSORS)historyBlocks.delete(historyBlocks.keys().next().value);
    content=blocks.join('');
  }
  if(message.role==='user'){
    if(content.length<=CHAT_LAYOUT_THRESHOLD)body.textContent=content;
    else{body.replaceChildren();appendChatText(body,content);}
  }else renderReply(body,content);
  return row;
}

async function loadHistory(older=false) {
  if (!activeConversation || (older && (fetchingOlder || !olderCursor))) return;
  if(older&&fetchingLatest){olderQueued=true;return;}
  if(!older&&(fetchingLatest||fetchingOlder))return;
  const generation = conversationGeneration;
  if (older) fetchingOlder = true;
  else fetchingLatest = true;
  const path = historyPath()+'/'+encodeURIComponent(activeConversation);
  try {
    const incremental=!older&&initialPageLoaded;
    // Keep the exact prefixes sent with this request until all its changes are applied.
    const known=incremental?new Map(historyBlocks):new Map();
    const cursors=Array.from(known,([id,item])=>[id,item.revision,item.blocks.length]);
    const params=new URLSearchParams();
    if(!older)params.set('fragments',JSON.stringify(cursors));
    if(older)params.set('before',olderCursor);
    if(incremental)params.set('since',revision);
    const page = await api(path+'?'+params);
    if (generation !== conversationGeneration) return;
    const follow = conversationLog.scrollHeight-conversationLog.scrollTop-conversationLog.clientHeight < 24;
    const oldHeight = conversationLog.scrollHeight;
    const readingTop = conversationLog.getBoundingClientRect().top;
    const anchor = older ? Array.from(conversationLog.children).find(row=>row.getBoundingClientRect().bottom>readingTop) : null;
    const anchorTop = anchor?.getBoundingClientRect().top;
    const fragment = document.createDocumentFragment();
    for (const message of page.items.sort((a,b)=>(a.position??a.id)-(b.position??b.id))) {
      const position=message.position??message.id;
      if (incremental && olderCursor != null && position<oldestVisible) continue;
      oldestVisible = Math.min(oldestVisible,position);
      const row = showMessage(message,known);
      row.dataset.position=position;
      if (row.isConnected) continue;
      const next = !older && conversationLog.lastChild &&
        Number(conversationLog.lastChild.dataset.position)>position
        ? Array.from(conversationLog.children).find(node=>Number(node.dataset.position)>position) : null;
      if (next) conversationLog.insertBefore(row,next);
      else fragment.append(row);
    }
    if (older) conversationLog.prepend(fragment);
    else conversationLog.append(fragment);
    for(const message of page.items){
      const row=renderedMessages.get(message.id);
      for(const current of [row,row?.nextElementSibling]){
        if(!current)continue;
        const previous=current.previousElementSibling;
        current.classList.toggle('continuation',current.classList.contains('from-agent') &&
          previous?.classList.contains('from-agent') && current.dataset.execution===previous.dataset.execution);
      }
    }
    if (older || !initialPageLoaded) olderCursor = page.before;
    if (!older && !page.items.length && !renderedMessages.size) {
      $('chat-empty').hidden=false;
      $('chat-empty-text').textContent=cordateText("等待第一条公开消息");
    } else if (renderedMessages.size) $('chat-empty').hidden=true;
    if (!older) revision = page.revision;
    if (older) conversationLog.scrollTop += anchor
      ? anchor.getBoundingClientRect().top-anchorTop : conversationLog.scrollHeight-oldHeight;
    else if (!initialPageLoaded || follow) conversationLog.scrollTop = conversationLog.scrollHeight;
    initialPageLoaded = true;
    updateLatestButton();
    if (!older && page.more) queueMicrotask(()=>{if (generation===conversationGeneration) act(()=>loadHistory());});
    $('older-messages').hidden = !olderCursor;
    $('conversation-status').textContent = !renderedMessages.size ? cordateText("暂无公开消息") :
      olderCursor ? cordateText("上滚查看更早消息") : cordateText("已到会话开头");
  } finally {
    if (generation === conversationGeneration) {
      if (older) fetchingOlder = false;
      else{
        fetchingLatest=false;
        if(olderQueued){olderQueued=false;queueMicrotask(()=>{if(generation===conversationGeneration)act(()=>loadHistory(true));});}
      }
    }
  }
}

async function refreshConversation() {
  if(localView)return;
  const iid = $('message-target').value;
  const changed = iid !== activeInstance;
  if (changed) {
    if(draftTarget)chatDrafts.set(draftTarget,chatInput.value);
    draftTarget=iid;
    chatInput.value=chatDrafts.get(iid)||'';
    activeInstance = iid;
    clearLiveOutput();
    sessionCursors=[null];sessionNext=null;selectSessionPage=false;
    updateChatIdentity();
    activeConversation = null;
    conversationTargetExecution = null;
    resetConversation();
    conversationSelect.replaceChildren();
    $('history-controls').hidden = true;
    $('session-picker').hidden = true;
    $('chat-empty').hidden=false;
    $('chat-empty-text').textContent=iid?cordateText("正在读取会话…"):cordateText("选择一个实例");
    $('one-off-output').hidden = true;
    $('message-mode').value = 'next_round';
    $('message-mode').querySelector('[value="immediate"]').disabled = true;
  }
  if (!iid) return;
  updateChatIdentity();
  const generation = conversationGeneration;
  const request = ++historyRequest;
  let result;
  try {
    const params=new URLSearchParams({limit:30,live:1,live_paged:1,...sessionCursors.at(-1)});
    if(liveCursor)params.set('live_cursor',liveCursor);
    if(activeConversation&&!selectSessionPage)params.set('selected',activeConversation);
    result = await readConversationPage(historyPath()+'?'+params);
  } catch (error) {
    if (generation !== conversationGeneration) return;
    if (error.status !== 404) throw error;
    $('history-controls').hidden = false;
    conversationSelect.replaceChildren();
    $('chat-empty').hidden=false;
    $('chat-empty-text').textContent=cordateText("重载节点服务后可查看会话记录。");
    return;
  }
  if (generation !== conversationGeneration || request !== historyRequest || localView) return;
  const reopened = Boolean(result.history_version && historyVersion && result.history_version !== historyVersion);
  historyVersion = result.history_version || null;
  if(reopened)resetConversation();
  conversationTargetExecution = result.execution;
  renderLiveOutput(result.execution,result.active_conversation,result.live_output);
  $('message-mode').querySelector('[value="immediate"]').disabled = !result.immediate;
  if (!result.immediate) $('message-mode').value = 'next_round';
  if(!result.items.length&&sessionCursors.length>1){sessionCursors=[null];selectSessionPage=true;return refreshConversation();}
  sessionNext=result.next;
  $('sessions-newer').hidden=sessionCursors.length===1;
  $('sessions-older').hidden=!sessionNext;
  const sessions=result.items.slice();
  if(!selectSessionPage&&result.selected&&!sessions.some(s=>s.id===result.selected.id))sessions.push(result.selected);
  const sessionKey=JSON.stringify(sessions);
  if(conversationSelect.dataset.key!==sessionKey || changed || selectSessionPage || reopened){
    selectOptions('conversation-select', sessions, s=>s.id, s=>dateText(s.started)+cordateText(" 会话"));
    if(selectSessionPage&&sessions.length)conversationSelect.value=sessions[0].id;
    else if(changed&&sessions.some(s=>s.id===result.active_conversation))conversationSelect.value=result.active_conversation;
    else if(result.selected && result.selected.id!==activeConversation)conversationSelect.value=result.selected.id;
    conversationSelect.dataset.key=sessionKey;
  }
  selectSessionPage=false;
  $('session-picker').hidden=!sessions.length;
  $('chat-empty').hidden=Boolean(result.items.length || result.execution || result.live_output);
  $('chat-empty-text').textContent=cordateText("此实例暂无对话记录");
  updateComposer();
  $('history-controls').hidden = !result.items.length;
  if (activeConversation !== conversationSelect.value) {
    activeConversation = conversationSelect.value;
    resetConversation();
  }
  await loadHistory();
  if(result.live_output?.more){
    requestAnimationFrame(()=>{
      if(request===historyRequest&&iid===targetSelect.value&&currentPage==='work'&&chatIsOpen()&&
         liveCursor===result.live_output.cursor&&!localView)void act(refreshConversation);
    });
  }
}

function seekSessions(older){
  if(older&&sessionNext)sessionCursors.push(sessionNext);
  else if(!older&&sessionCursors.length>1)sessionCursors.pop();
  else return;
  sessionNext=null;selectSessionPage=true;
  $('sessions-older').hidden=true;$('sessions-newer').hidden=true;
  act(refreshConversation);
}
$('sessions-newer').onclick=()=>seekSessions(false);
$('sessions-older').onclick=()=>seekSessions(true);

function updateLatestButton(){
  const distance=conversationLog.scrollHeight-conversationLog.scrollTop-conversationLog.clientHeight;
  $('latest-message').hidden=!initialPageLoaded || distance<100;
}
$('latest-message').onclick=()=>{
  conversationLog.scrollTop=conversationLog.scrollHeight;
  conversationLog.focus({preventScroll:true});updateLatestButton();
};
conversationLog.addEventListener('scroll',()=>{
  updateLatestButton();
  if (conversationLog.scrollTop<48 && initialPageLoaded) act(()=>loadHistory(true));
});
$('older-messages').onclick = ()=>act(()=>loadHistory(true));
conversationSelect.onchange = ()=>{
  activeConversation = conversationSelect.value;
  resetConversation();
  act(()=>loadHistory());
};
targetSelect.addEventListener('change',()=>{
  sessionStorage.setItem('research-chat-target',targetSelect.value);
  renderInstanceRail();updateChatIdentity();if(!localView)act(refreshConversation);
});
