'use strict';

// Catalog values are suggestions until a user explicitly changes a control.
const executionPicker=(()=>{
  const names={codex:'Codex',claude:'Claude Code',deepseek_harness:'DeepSeek Harness',pi:'Pi',host:cordateText('宿主执行')};
  let machine, scanned=0, priceRequest;
  function prices(refresh){
    if(!priceRequest||refresh)priceRequest=fetch('/api/workbench/prices',{cache:'no-cache'}).then(response=>{
      if(!response.ok)throw Error(cordateText("价目表暂时不可用"));
      return response.json();
    }).catch(error=>{priceRequest=null;throw error;});
    return priceRequest;
  }
  function inventory(refresh=false){
    if(!machine||refresh||Date.now()-scanned>60000){
      scanned=Date.now();machine=api('/api/workbench/executors').then(x=>x.executors).catch(e=>{machine=null;throw e;});
    }
    return machine;
  }
  function option(select,value,label){select.add(new Option(label,value));}
  function label(parent,title,control){
    const wrap=el('label','setting-field');
    wrap.append(el('span','setting-label',title),control);control.setAttribute('aria-label',title);parent.append(wrap);
    return wrap;
  }
  function inventoryText(parent,update){
    const row=el('div','execution-catalog-note'), note=el('span','muted',cordateText("正在探测本机执行端…"));
    const again=el('button','text-btn',cordateText("重新探测"));again.type='button';row.append(note,again);parent.append(row);
    async function scan(force=false){
      again.disabled=true;
      try{
        const data=await inventory(force);
        const installed=Object.entries(data).filter(([kind,rec])=>['codex','claude','deepseek_harness','pi'].includes(kind)&&rec.installed);
        note.textContent=cordateText("本机已检测到：")+(installed.map(([kind,rec])=>names[kind]+(rec.adapter?'':cordateText("（缺少框架适配器）"))).join('、')||cordateText("暂无支持的本地执行端"));
        update?.(data);
      }catch{note.textContent=cordateText("暂时无法探测本机执行端。");}
      finally{again.disabled=false;}
    }
    again.onclick=()=>scan(true);scan();
  }
  async function annotate(select,kindFor,supplied){
    try{
      const data=supplied||await inventory();
      for(const item of select.options){
        const kind=kindFor(item.value);
        if(!data[kind])continue;
        item.dataset.catalogName??=item.textContent;
        const detected=kind==='host'?cordateText("已注册"):data[kind].adapter?cordateText("已检测到"):cordateText("缺少框架适配器");
        item.textContent=item.dataset.catalogName+' · '+(data[kind].installed?detected:kind==='host'?cordateText("无已注册宿主"):kind==='pi'?cordateText("首次使用自动安装并配置 Goal"):cordateText("未检测到"));
      }
    }catch{}
  }
  function models(parent,settings){
    const block=el('div','execution-picker'), grid=el('div','execution-model-grid');
    const model=el('select'), effort=el('select'), customModel=el('input'), customEffort=el('input');
    const title=settings.modelTitle||cordateText("模型"), levelTitle=settings.effortTitle||cordateText("思考程度");
    const modelWrap=label(grid,title,model), effortWrap=label(grid,levelTitle,effort);
    const allowed=settings.allowedModels?.filter(id=>id!=='YOUR_MODEL_ID');
    if(allowed){
      modelWrap.append(el('small','settings-hint',cordateText("策略可选模型：")+(allowed.join('、')||cordateText("暂无已绑定型号"))+
        (settings.allowedModels.includes('YOUR_MODEL_ID')?cordateText("（另有首次绑定名额）"):'')));
    }
    customModel.setAttribute('aria-label',cordateText("手动输入")+title);customModel.placeholder=cordateText("模型标识");modelWrap.append(customModel);
    customEffort.setAttribute('aria-label',cordateText("手动输入")+levelTitle);customEffort.placeholder=cordateText("输入执行端支持的档位");effortWrap.append(customEffort);
    const reference=el('a','catalog-reference',cordateText("档位出处 · 官方模型文档"));reference.hidden=true;reference.target='_blank';reference.rel='noopener noreferrer';effortWrap.append(reference);
    const piHint=el('p','muted'),piMessage=el('span');
    const setup=el('button','text-btn',cordateText("安装 Pi 和 Goal 并读取模型"));setup.type='button';
    piHint.append(piMessage,document.createTextNode(' '),setup);piHint.hidden=true;block.append(piHint);
    setup.onclick=async()=>{
      setup.disabled=true;
      try{await api('/api/workbench/executors/pi/setup',{});await inventory(true);await load(true);}
      catch(e){note.textContent=e.message;}
      finally{setup.disabled=false;}
    };
    const footer=el('div','execution-catalog-note'),note=el('span','muted'),refresh=el('button','text-btn',cordateText("刷新目录"));refresh.type='button';
    footer.append(note,refresh);block.append(grid,footer);parent.append(block);
    const priceNote=el('p','execution-price');block.append(priceNote);
    const custom='@manual';let rows=[], priced=[], referenceLevels={}, asOf='', seq=0,manualModel=false,manualEffort=false;
    const providerLabels={openai:'OpenAI',anthropic:'Anthropic',deepseek:'DeepSeek'};
    function catalogRows(){
      const route=settings.backend()?.kind;
      return priced.map(([key,plan])=>{
        const [provider,name]=key.split('/');
        const match=rows.find(r=>r.id===key||r.id===name);
        return {key,id:match?.id||(route==='pi'?key:name),name,provider,plan,match};
      });
    }
    function showPrice(){
      const row=catalogRows().find(r=>r.id===selectedModel());
      priceNote.hidden=!row;
      if(!row)return;
      const plan=row.plan,currency=plan.USD?'USD':'CNY', bands=plan[currency]||{};
      const label={standard:cordateText("标准"),long:cordateText("长上下文"),peak:cordateText("高峰"),off_peak:cordateText("非高峰")};
      const fees=Object.entries(bands).map(([key,v])=>label[key]+cordateText(" 输入 ")+v.input+cordateText(" / 输出 ")+v.output);
      priceNote.textContent=cordateText("API 参考价 · ")+currency+cordateText(" / 百万 tokens · ")+fees.join('，')+' · '+asOf;
    }
    const selectedModel=()=>settings.model()||settings.inheritModel?.()||'';
    function paintEffort(reset=false){
      const row=rows.find(r=>r.id===selectedModel()), levels=row?.levels, value=settings.effort()||'';
      const price=catalogRows().find(r=>r.id===selectedModel());
      const documented=Array.isArray(levels)?null:referenceLevels[price?.key];
      const source=row?.reference||documented?.reference;
      reference.hidden=!source;
      if(source)reference.href=source;else reference.removeAttribute('href');
      if(reset&&value&&Array.isArray(levels)&&!levels.includes(value))settings.setEffort('');
      const stored=settings.effort()||'';
      effort.replaceChildren();
      if(levels?.length!==0)option(effort,custom,cordateText("手动填写…"));
      option(effort,'',settings.effortHint?.()||(row?.default?cordateText("执行端默认（")+row.default+'）':cordateText("执行端默认")));
      const suggestions=levels||documented?.levels||[];
      for(const v of suggestions)option(effort,v,documented?v+cordateText(" · API 参考"):v);
      const incompatible=stored&&Array.isArray(levels)&&!levels.includes(stored);
      if(stored&&!suggestions.includes(stored))option(effort,stored,stored+(incompatible?cordateText(" · 当前型号不支持"):cordateText(" · 已设置")));
      effort.setCustomValidity(incompatible?cordateText("请选择该模型支持的档位或执行端默认。"):'');
      if(levels?.length===0)manualEffort=false;
      effort.value=manualEffort?custom:stored;customEffort.hidden=!manualEffort;
      if(document.activeElement!==customEffort)customEffort.value=stored;
      effort.disabled=Array.isArray(levels)&&!levels.length&&!stored;
      if(effort.disabled)effort.options[0].textContent=cordateText("此模型不支持设置");
      showPrice();
    }
    function paint(){
      const raw=settings.model()||'', current=raw==='YOUR_MODEL_ID'?'':raw;
      model.replaceChildren();
      if(!allowed)option(model,custom,cordateText("手动填写…"));
      option(model,'',settings.modelHint?.()||cordateText("请选择模型"));
      const inherited=settings.inheritModel?.();
      if(allowed && settings.checkInheritedModel && inherited && !settings.allowedModels.includes(inherited)){
        model.options[0].disabled=true;model.options[0].textContent+=cordateText("（策略不允许）");
      }
      const choices=catalogRows(), groups=new Map();
      for(const row of choices){
        if(allowed&&!allowed.includes(row.id))continue;
        if(!groups.has(row.provider)){
          const group=el('optgroup');group.label=providerLabels[row.provider]||row.provider;model.append(group);groups.set(row.provider,group);
        }
        groups.get(row.provider).append(new Option(row.name+(row.match?cordateText(" · 执行端已列出"):''),row.id));
      }
      const extra=rows.filter(r=>(!allowed||allowed.includes(r.id))&&!choices.some(c=>c.id===r.id));
      if(extra.length){
        const group=el('optgroup');group.label=cordateText("执行端的其他型号");model.append(group);
        for(const row of extra)group.append(new Option(row.id,row.id));
      }
      if(allowed){
        const shown=new Set([...model.options].map(o=>o.value));
        for(const id of allowed)if(!shown.has(id))option(model,id,id);
      }
      if(current&&![...model.options].some(o=>o.value===current)){
        const stale=allowed&&!allowed.includes(current);
        const stored=new Option(current+(stale?cordateText(" · 当前策略不允许"):cordateText(" · 已设置")),current);
        stored.disabled=Boolean(stale);model.add(stored);
      }
      model.value=manualModel?custom:current;
      customModel.hidden=!manualModel;
      if(document.activeElement!==customModel)customModel.value=current;
      paintEffort();
    }
    model.onchange=()=>{
      manualModel=model.value===custom;
      if(!manualModel){settings.setModel(model.value);manualEffort=false;paintEffort(true);}
      customModel.hidden=!manualModel;
      if(manualModel){customModel.value=settings.model()==='YOUR_MODEL_ID'?'':settings.model()||'';customModel.focus();customModel.select();}
    };
    customModel.oninput=()=>{settings.setModel(customModel.value.trim());paintEffort(true);};
    effort.onchange=()=>{
      manualEffort=effort.value===custom;customEffort.hidden=!manualEffort;
      if(manualEffort){customEffort.focus();customEffort.select();}else{settings.setEffort(effort.value);effort.setCustomValidity('');}
    };
    customEffort.oninput=()=>{settings.setEffort(customEffort.value.trim());paintEffort();};
    async function load(force=false){
      const request=++seq, route=settings.backend();rows=[];refresh.disabled=false;paint();
      prices(force).then(data=>{
        if(request!==seq)return;
        priced=Object.entries(data.models);asOf=data.as_of;referenceLevels=data.effort_reference||{};paint();
      }).catch(()=>{if(request===seq){priceNote.hidden=false;priceNote.textContent=cordateText("暂时无法读取 API 价目表");}});
      piHint.hidden=settings.scheme||route?.kind!=='pi';
      setup.hidden=true;
      const piSetupHint=cordateText("首次运行会自动安装 Pi 和 Goal 扩展，需要 Node.js 22.19.0 至 26.x 的正式版本和 npm。");
      piMessage.textContent=piSetupHint;
      if(!settings.scheme&&route?.kind==='pi')inventory().then(data=>{
        if(request!==seq||!block.isConnected)return;
        const pi=data.pi;
        if(!pi)return;
        setup.hidden=!pi.can_setup;
        setup.textContent=pi.installed?cordateText("检查并修复 Pi 安装"):cordateText("安装 Pi 和 Goal 并读取模型");
        piMessage.textContent=!pi.adapter?cordateText("请先在执行节点安装框架的 executors 包。")
          :pi.installed?cordateText("Pi 已安装。模型目录为空时，请核对运行环境和本机 Pi 账号。")
          :pi.can_setup?piSetupHint
          :cordateText("请在执行节点的本机工作台安装 Pi 和 Goal。");
        piHint.hidden=pi.installed&&!pi.can_setup;
      }).catch(()=>{});
      if(!route?.kind){note.textContent=cordateText("选择执行端后可读取模型目录。");return;}
      if(route.unsaved){note.textContent=cordateText("此配置使用自定义服务，模型可手动填写。");return;}
      refresh.disabled=true;note.textContent=cordateText("正在读取")+(names[route.kind]||route.kind)+cordateText("模型目录…");
      try{
        const query=new URLSearchParams();if(route.binding)query.set('binding',route.binding);if(force)query.set('refresh','true');
        const data=await api('/api/workbench/executors/'+encodeURIComponent(route.kind)+'/models?'+query);
        if(request!==seq||!block.isConnected)return;
        rows=data.models;
        note.textContent=[data.source&&rows.length?data.source+' · '+rows.length+cordateText(" 个模型"):'',data.message].filter(Boolean).join('。');
        paint();
      }catch(error){if(request===seq)note.textContent=error.message;}
      finally{if(request===seq)refresh.disabled=false;}
    }
    refresh.onclick=()=>load(true);load();return load;
  }
  return {inventory,inventoryText,annotate,models,names};
})();
