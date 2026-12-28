'use strict';
(async()=>{
  const note=document.getElementById('maintenance-note'),list=document.getElementById('maintenance-list');
  const element=(tag,text)=>{const node=document.createElement(tag);node.textContent=text;return node;};
  const t=cordateText, english=CordateI18n.locale()==='en';
  const description=(object,key)=>english&&object[key+'_en']?object[key+'_en']:object[key];
  const date=value=>CordateI18n.date(value,{dateStyle:'medium',timeZone:'UTC'});
  try{
    const response=await fetch('/api/workbench/maintenance');if(!response.ok)throw Error(t('暂时无法读取维护清单。'));
    const data=await response.json();note.textContent=description(data,'instructions');
    for(const item of data.item){
      const card=element('details','');card.className='panel price-model';
      const head=element('summary',description(item,'name'));head.append(element('small',description(item,'when')));card.append(head);
      if(item.last_checked){
        const last=new Date(item.last_checked+'T00:00:00Z'),due=new Date(last);due.setUTCDate(due.getUTCDate()+item.interval_days);
        card.append(element('p',t('最近核查 {last} · 下次例行检查 {next}',{last:date(last),next:date(due)})));
        if(item.evidence)card.append(element('p',description(item,'evidence')));
      }else card.append(element('p',t('尚未登记完整核查日期。')));
      for(const [label,key] of [['检查内容','check'],['维护位置','where'],['验证方法','verify']]){
        const p=element('p','');p.append(element('strong',t(label)+' '),document.createTextNode(description(item,key)));card.append(p);
      }
      for(const source of item.sources){
        const link=element('a',description(source,'name'));if(new URL(source.url).protocol==='https:'){link.href=source.url;card.append(link,document.createTextNode('　'));}
      }
      list.append(card);
    }
  }catch(error){note.textContent=error.message;}
})();
