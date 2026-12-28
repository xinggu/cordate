'use strict';
window.networkCards=(()=>{
  const labels={display_name:cordateText("节点名称"),owner_name:cordateText("联系人"),owner_email:cordateText("联系邮箱"),owner_phone:cordateText("联系电话"),owner_wechat:cordateText("微信号")};
  const contacts=['owner_email','owner_phone','owner_wechat'];
  function formFor(details,target,verb){
    return new Promise((resolve,reject)=>{
      const dialog=el('dialog','node-profile-dialog'),form=el('form');dialog.append(form);
      form.append(el('h2','',cordateText("联网前补齐节点名片")),el('p','muted',cordateText("这张名片将展示给同项目的协作成员。")));
      const changes={}, controls={};let busy=false;
      function input(key){
        const label=el('label','',labels[key]||key),value=el('input');
        value.type=key==='owner_email'?'email':key==='owner_phone'?'tel':'text';value.required=true;
        value.value=details.profile?.[key]||'';value.name=key;label.append(value);form.append(label);controls[key]=value;
        return value;
      }
      const invalid=Object.keys(details.invalid||{});
      for(const key of new Set([...invalid,...details.missing.filter(k=>k!=='contact')]))input(key);
      let channel,contact;
      if(details.missing.includes('contact')&&!invalid.some(k=>contacts.includes(k))){
        const label=el('label','',cordateText("联系方式")),row=el('div','contact-row');channel=el('select');
        for(const key of contacts)channel.add(new Option(labels[key],key));
        contact=el('input');contact.required=true;
        const paint=()=>{contact.type=channel.value==='owner_email'?'email':channel.value==='owner_phone'?'tel':'text';
          contact.setAttribute('aria-label',labels[channel.value]);contact.placeholder=labels[channel.value];};
        channel.onchange=paint;paint();row.append(channel,contact);label.append(row);form.append(label);
      }
      const error=el('p','muted'),actions=el('div','inline');error.setAttribute('role','status');
      const fill=el('button','quiet',cordateText("采用本机默认资料"));fill.type='button';
      const defaults=details.defaults||{};
      fill.hidden=details.scope!=='project'||!(Object.keys(controls).some(k=>defaults[k])||contact&&contacts.some(k=>defaults[k]));
      fill.onclick=()=>{
        for(const [k,c] of Object.entries(controls))if(defaults[k])c.value=defaults[k];
        const key=contacts.find(k=>defaults[k]);if(contact&&key){channel.value=key;channel.onchange();contact.value=defaults[key];}
      };
      const cancel=el('button','quiet',cordateText("取消")),submit=el('button','primary',cordateText("保存并")+verb);cancel.type='button';submit.type='submit';
      function finish(ok){dialog.close();dialog.remove();resolve(ok);}
      cancel.onclick=()=>finish(false);
      dialog.oncancel=e=>{e.preventDefault();if(!busy)finish(false);};
      form.onsubmit=async e=>{
        e.preventDefault();if(busy||!form.reportValidity())return;
        for(const [k,c] of Object.entries(controls))changes[k]=c.value.trim();
        if(contact)changes[channel.value]=contact.value.trim();
        busy=true;submit.disabled=cancel.disabled=true;
        try{await api('/api/workbench/network-card',{...target,node_profile:changes});finish(true);}
        catch(e){error.textContent=e.message;}
        finally{busy=false;submit.disabled=cancel.disabled=false;}
      };
      actions.append(cancel,submit);form.append(fill,error,actions);document.body.append(dialog);dialog.showModal();
    });
  }
  async function run(target, verb, operation){
    for(;;){
      try{await api('/api/workbench/network-card',target);return await operation();}
      catch(e){
        if(e.status===404&&target.target==='current'&&!target.space&&typeof lastStatus!=='undefined'&&lastStatus?.network===null)return operation();
        if(e.status===404)throw Error(cordateText("此节点仍运行旧版服务，请在当前工作结束后重新打开节点以使用联网名片检查。"));
        if(e.code!=='node_profile_required')throw e;
        if(!await formFor(e.details,target,verb))return null;
      }
    }
  }
  return {run};
})();
