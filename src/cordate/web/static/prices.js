'use strict';
(async()=>{
  const status=document.getElementById('price-status'), container=document.getElementById('price-tables');
  function element(tag,text){const node=document.createElement(tag);node.textContent=text;return node;}
  const t=cordateText, locale=CordateI18n.locale();
  const date=value=>CordateI18n.date(new Date(value+'T00:00:00Z'),{dateStyle:'medium',timeZone:'UTC'});
  const providers={openai:'OpenAI',anthropic:'Anthropic',deepseek:'DeepSeek'};
  const plans={standard:'标准',long:'长上下文',peak:'高峰',off_peak:'非高峰'};
  const charges={input:'输入',cache_read:'缓存命中',output:'输出',write_5m:'缓存写入 · 5 分钟',write_1h:'缓存写入 · 1 小时',write_30m:'缓存写入 · 30 分钟',write_12h:'缓存写入 · 12 小时'};
  try{
    const response=await fetch('/api/workbench/prices');if(!response.ok)throw Error(t('暂时无法读取系统价目表。'));
    const catalog=await response.json();
    status.textContent=catalog.as_of?t('价目表日期 {date} · 官方标准文本 API 费率，按供应商原币种和每百万 token 列出。',{date:date(catalog.as_of)}):t('系统尚未收录价目表。');
    if(catalog.last_review){
      const review=element('details');review.className='panel price-model';
      const when=new Date(catalog.last_review.applied_at).toLocaleString(locale,{timeZone:'Asia/Shanghai'});
      review.append(element('summary',t('最近核价 · {time}（北京时间）',{time:when})));
      const names={changed:'已更新',unchanged:'已核对',retired:'已停用',pending:'待核实'};
      for(const change of catalog.last_review.changes){
        const evidence=locale==='en'&&change.evidence_en?change.evidence_en:change.evidence;
        const row=element('p');row.append(element('strong',change.model+' · '+t(names[change.status]||change.status)),document.createTextNode(' '+evidence));
        if(change.official_effective_on)row.append(document.createTextNode(' · '+t('官方生效日 {date}',{date:date(change.official_effective_on)})));
        for(const url of change.sources){const a=element('a',t('官方依据'));a.href=url;row.append(document.createTextNode(' '),a);}
        review.append(row);
      }
      container.append(review);
    }
    const sections=new Map();
    for(const [id,model] of Object.entries(catalog.models)){
      const [provider,name]=id.split('/');
      if(!sections.has(provider)){
        const section=document.createElement('section');section.className='price-group';
        section.append(element('h2',providers[provider]||provider));container.append(section);sections.set(provider,section);
      }
      const detail=document.createElement('details');detail.className='panel price-model';
      detail.append(element('summary',name));sections.get(provider).append(detail);
      if(model.recheck_on){
        detail.append(element('p',t('限时费率。北京时间 {date} 起，费率待重新核验。',{date:date(model.recheck_on)})));
      }
      if(model.timing==='cn_peak'){
        detail.append(element('p',t('北京时间周一至周五 09:00–12:00、14:00–18:00 为高峰，节假日全天按非高峰计费。')));
      }
      for(const currency of ['USD','CNY']){
        if(!model[currency])continue;
        const table=document.createElement('table');table.append(element('caption',currency));
        const cols=Object.keys(charges).filter(key=>Object.values(model[currency]).some(r=>r[key]!=null));
        const head=table.createTHead().insertRow();
        for(const title of ['计价条件',...cols.map(key=>charges[key])])head.append(element('th',t(title)));
        const body=table.createTBody();
        for(const [tier,rates] of Object.entries(model[currency])){
          const row=body.insertRow();row.append(element('th',tier==='long'&&model.long_above?t('输入超过 {count} tokens',{count:CordateI18n.number(model.long_above)}):t(plans[tier]||tier)));
          for(const key of cols)row.append(element('td',rates[key]??'—'));
        }
        const wrap=document.createElement('div');wrap.className='price-scroll';wrap.append(table);detail.append(wrap);
        const source=catalog.sources[provider+'_'+currency]||catalog.sources[model.source];
        if(source&&new URL(source).protocol==='https:'){const a=element('a',t('查看官方定价 · {currency}',{currency}));a.href=source;detail.append(a);}
      }
    }
  }catch(error){status.textContent=error.message;}
})();
