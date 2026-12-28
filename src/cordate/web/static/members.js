'use strict';

const projectMembers=(()=>{
  const panel=document.createElement('div'), controls=el('div','member-controls');
  const search=el('input'), count=el('span','muted'), directory=el('div','member-directory'), rows=el('ul','member-list');
  const prev=el('button','quiet',cordateText("上一页")), next=el('button','quiet',cordateText("下一页"));
  search.type='search';search.placeholder=cordateText("查找节点名称");search.setAttribute('aria-label',search.placeholder);
  search.maxLength=512;count.setAttribute('role','status');
  for(const b of [prev,next]){b.type='button';b.disabled=true;}
  directory.tabIndex=0;directory.setAttribute('role','region');directory.setAttribute('aria-label',cordateText("项目节点列表"));
  directory.append(rows);controls.append(search,count,prev,next);panel.append(controls,directory);
  const labels={online:cordateText("在线"),suspect:cordateText("疑似失联"),offline:cordateText("离线"),syncing:cordateText('同步中'),unknown:cordateText("状态未知")};
  let cursors=[''], page=null, version='', request=0, timer=null, pending=null;
  const authorNames=new WeakMap(), named=new Map();
  let labelVersion;

  function host(){
    if(currentPage==='overview')return $('overview-nodes');
    if(currentPage==='work'&&!chatIsOpen())return $('member-profiles');
    return null;
  }
  function memberRow(item){
    const row=el('li','member-row'), profile=item.profile;
    row.append(el('strong','member-name',item.name));
    if(item.id===lastStatus.node_id)row.append(el('small','member-local',cordateText("本机")));
    const status=el('span','member-presence',labels[item.presence]||labels.unknown);
    status.dataset.presence=item.presence;row.append(status);
    for(const [label,value] of [[cordateText("联系人"),profile.owner_name],[cordateText("邮箱"),profile.owner_email],[cordateText("电话"),profile.owner_phone],[cordateText("微信"),profile.owner_wechat],[cordateText("说明"),profile.description]]){
      if(!value)continue;
      const field=el('span','member-field');field.append(el('span','muted',label),document.createTextNode(value));row.append(field);
    }
    return row;
  }
  async function refresh(){
    const target=host();
    if(!target){panel.remove();return;}
    if(panel.parentNode!==target)target.replaceChildren(panel);
    if(timer!==null||pending!==null)return;
    const seq=++request;
    pending=seq;
    const params=new URLSearchParams({after:cursors.at(-1),q:search.value.trim(),known:version});
    try{
      const data=await api('/api/workbench/members?'+params);
      if(seq!==request||!host())return;
      if(data.unchanged)return;
      if(!data.items.length&&cursors.length>1){
        cursors=[''];resetPage();await refresh();return;
      }
      controls.hidden=!search.value&&!data.next&&cursors.length===1&&data.total<=1;
      $('overview-member-count').textContent=number(data.total)+cordateText(" 个");
      page=data;version=data.version;
      rows.replaceChildren(...data.items.map(memberRow));
      count.textContent=data.total?(data.start+1)+'–'+(data.start+data.items.length)+' / '+number(data.total):cordateText("没有符合条件的节点");
      prev.disabled=cursors.length===1;next.disabled=!data.next;
    }catch(e){
      if(seq===request){count.textContent=cordateText("读取节点失败：")+e.message;version='';prev.disabled=cursors.length===1;next.disabled=!page?.next;}
    }finally{if(pending===seq)pending=null;}
  }
  function resetPage(){
    ++request;pending=null;page=null;version='';
    rows.replaceChildren();prev.disabled=true;next.disabled=true;count.textContent=cordateText("正在读取节点…");
  }
  prev.onclick=()=>{if(cursors.length>1){cursors.pop();resetPage();void refresh();}};
  next.onclick=()=>{if(page?.next){cursors.push(page.next);resetPage();void refresh();}};
  search.oninput=()=>{
    clearTimeout(timer);cursors=[''];resetPage();
    timer=setTimeout(()=>{timer=null;void refresh();},180);
  };
  function namesVersion(version){
    if(labelVersion!==version){named.clear();labelVersion=version;}
  }
  async function readAuthors(rows){
    const version=labelVersion;
    const ids=[...new Set(rows.map(r=>r?.author?.node_id).filter(Boolean))];
    const missing=ids.filter(id=>!named.has(id));
    for(let i=0;i<missing.length;i+=128){
      const batch=missing.slice(i,i+128);
      let data;
      try{data=await api('/api/workbench/member-names',{ids:batch});}
      catch{return;} // A name lookup can be retried without hiding the research record.
      if(labelVersion!==version)return;
      for(const id of batch)named.set(id,Object.hasOwn(data.names,id)?data.names[id]:cordateText("节点"));
    }
    for(const row of rows){
      const name=named.get(row?.author?.node_id);
      if(name)authorNames.set(row,name);
    }
    while(named.size>512)named.delete(named.keys().next().value);
  }
  return {refresh,namesVersion,readAuthors,authorName:r=>named.get(r.author?.node_id)||authorNames.get(r)};
})();
