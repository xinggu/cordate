'use strict';
const projectSpaces=(()=>{
  let context;
  const picker=$('space-picker'), dialog=$('space-adopt-dialog');
  const label=(data,key)=>data.profiles[key]?.name||key;
  function view(key){
    const navigateTo=()=>location.assign((key===context.primary?'/project/':'/s/'+encodeURIComponent(key)+'/')+(location.hash||'#overview'));
    if(key===context.primary||localView)return navigateTo();
    return act(()=>networkCards.run({target:'current',space:key},cordateText("打开方案"),navigateTo));
  }
  picker.onchange=()=>view(picker.value);
  function render(data){
    context=data;
    const tab=document.querySelector('.nav[data-page="inputs"]');
    tab.hidden=!data;$('space-picker-wrap').hidden=!data;
    $('adopt-space').hidden=!data;
    $('space-mode').hidden=!data;
    $('switch-execution').hidden=!data || data.execution.space!==data.view || data.execution.mode!=='input';
    researchProgress.setup(data);
    if(!data){$('execution-space-label').textContent='';return;}
    $('space-mode').textContent=data.execution.mode==='idle'?cordateText("本节点已就绪，尚未开始研究。"):data.pending?cordateText("当前轮次结束后将切换到 ")+label(data,data.pending.space):
      data.execution.space===data.view?(data.execution.mode==='input'?cordateText("此智能体配置正在承接选定材料的任务"):cordateText("本节点按此配置执行")):cordateText("本节点当前按 ")+label(data,data.execution.space)+cordateText(" 配置执行");
    const signature=JSON.stringify([data.profiles,data.view]);
    if(picker.dataset.signature!==signature){
      picker.replaceChildren(...Object.keys(data.profiles).map(k=>new Option(label(data,k),k)));
      picker.value=data.view;picker.dataset.signature=signature;
      const others=$('other-project-schemes');others.replaceChildren();
      for(const key of Object.keys(data.profiles)){
        if(key===data.view)continue;
        const open=el('button','settings-button',cordateText("查看 ")+label(data,key));
        open.type='button';open.onclick=()=>view(key);others.append(open);
      }
      others.hidden=!others.childElementCount;
    }
    $('execution-space-label').textContent=data.pending?cordateText("即将切换至 ")+label(data,data.pending.space):
      data.execution.space!==data.view?(data.execution.mode==='idle'?cordateText("待启动方案 · "):cordateText("执行方案 · "))+label(data,data.execution.space):'';

  }
  $('adopt-space').onclick=()=>act(async()=>{
    const cat=await api('/api/agent-profiles'),select=$('adopt-template');
    select.replaceChildren(...[...cat.templates,...cat.profiles].map(s=>new Option(configurationLabel(s),s.id)));
    select.onchange=()=>showSchemeRuntime($('adopt-runtime'),select.value);
    select.onchange();dialog.showModal();
  });
  $('cancel-adopt').onclick=()=>dialog.close();
  $('space-adopt-form').onsubmit=e=>{e.preventDefault();act(async()=>{
    const b=e.target.querySelector('.primary');b.disabled=true;
    try{const r=await api('/api/spaces/adopt',{template:$('adopt-template').value});
      dialog.close();view(r.key);
    }finally{b.disabled=false;}
  });};
  return {render};
})();
