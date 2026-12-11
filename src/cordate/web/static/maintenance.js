'use strict';
(async()=>{
  const note=document.getElementById('maintenance-note'),list=document.getElementById('maintenance-list');
  const element=(tag,text)=>{const node=document.createElement(tag);node.textContent=text;return node;};
  try{
    const response=await fetch('/api/workbench/maintenance');if(!response.ok)throw Error('暂时无法读取维护清单。');
    const data=await response.json();note.textContent=data.instructions;
    for(const item of data.item){
      const card=element('details','');card.className='panel price-model';
      const head=element('summary',item.name);head.append(element('small',item.when));card.append(head);
      if(item.last_checked){
        const due=new Date(item.last_checked+'T00:00:00Z');due.setUTCDate(due.getUTCDate()+item.interval_days);
        card.append(element('p','最近核查 '+item.last_checked+' · 下次例行检查 '+due.toISOString().slice(0,10)));
        if(item.evidence)card.append(element('p',item.evidence));
      }else card.append(element('p','尚未登记完整核查日期。'));
      for(const [label,key] of [['检查内容','check'],['维护位置','where'],['验证方法','verify']]){
        const p=element('p','');p.append(element('strong',label+'　'),document.createTextNode(item[key]));card.append(p);
      }
      for(const source of item.sources){
        const link=element('a',source.name);if(new URL(source.url).protocol==='https:'){link.href=source.url;card.append(link,document.createTextNode('　'));}
      }
      list.append(card);
    }
  }catch(error){note.textContent=error.message;}
})();
