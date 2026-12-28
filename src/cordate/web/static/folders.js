'use strict';
window.localFolders=(()=>{
  const label=()=>/Mac/i.test(navigator.platform||'')?cordateText("在 Finder 中打开"):cordateText("打开本地文件夹");
  async function request(route,data){
    if(!token&&!browserSession)await connectLocalBrowser();
    try{return await api('/api/workbench/folders/'+route,data);}
    catch(e){if(e.status===404)throw Error(cordateText("当前节点仍运行旧版服务。可以从本机工作台首页打开项目文件夹。"));throw e;}
  }
  function button(data,feedback){
    const b=el('button','quiet',label());b.type='button';
    b.onclick=async()=>{try{await request('open',data);}catch(e){feedback.textContent=e.message;}};
    return b;
  }
  document.addEventListener('DOMContentLoaded',()=>{
    for(const b of document.querySelectorAll('[data-pick]'))b.onclick=async()=>{
      b.disabled=true;
      try{const r=await request('pick',{});if(r.path)$(b.dataset.pick).value=r.path;}
      catch(e){$('preferences-feedback').textContent=e.message;}
      finally{b.disabled=false;}
    };
  });
  function configureCurrent(folder){
    const b=$('overview-folder');b.hidden=!folder;if(!folder)return;
    b.textContent=folder.local?label():cordateText("复制项目路径");b.title=folder.path;
    b.onclick=()=>act(async()=>{if(folder.local)await request('open',{target:'current'});
      else if(navigator.clipboard){await navigator.clipboard.writeText(folder.path);notice(cordateText("已复制项目所在节点的路径"));}else{window.prompt(cordateText("项目所在节点的路径"),folder.path);}});
  }
  let savedMirror, working=false, fileCursor=null, listGeneration=0, conflictView;
  async function listShared(more=false){
    const gen=++listGeneration;
    const args={material:'shared_files',limit:30,sort:[{field:'domain.path',direction:'asc'}]};
    if(more&&fileCursor)args.cursor=fileCursor;
    const page=await stateAPI('query',args);
    if(gen!==listGeneration)return;
    const list=$('shared-list');
    if(!more)list.replaceChildren();
    for(const r of page.items){
      const row=el('li'),label=r.domain.path;
      if(r.record_type==='file'){
        const link=el('button','text-btn',label);link.onclick=()=>act(()=>openRecord('shared_files',r.id));
        row.append(link);
      }else row.textContent=label+'/';
      list.append(row);
    }
    if(!list.children.length)list.append(el('li','muted',cordateText("共享文件夹为空")));
    fileCursor=page.next_cursor;$('shared-more').hidden=!fileCursor;
  }
  function configureShared(state,local){
    const panel=$('shared-panel');
    panel.hidden=!state;
    if(!state)return;
    $('shared-files').hidden=!state.enabled;
    $('shared-files').ontoggle=()=>{if($('shared-files').open)act(()=>listShared());};
    $('shared-more').onclick=()=>act(()=>listShared(true));
    $('shared-enable').hidden=state.enabled;
    $('shared-open').hidden=!state.enabled||!local||state.readonly;
    $('shared-sync').hidden=!state.enabled||state.readonly;
    $('shared-mapping').hidden=!state.enabled||!local||state.readonly;
    $('shared-path').textContent=state.enabled?(state.folder||''):cordateText("启用后，此方案的获权成员可以交换项目文件。");
    if(savedMirror!==state.mirror){$('shared-mirror').value=state.mirror||'';savedMirror=state.mirror;}
    $('shared-state').textContent=state.readonly?'':state.error|| (state.busy?cordateText("正在同步 ")+state.progress:
      state.last_sync?cordateText("上次同步 ")+dateText(state.last_sync,true):cordateText("尚未同步"));
    const conflicts=state.conflicts||[], title=$('shared-conflict-title');
    title.hidden=!conflicts.length;
    title.textContent=conflicts.length+cordateText(" 项文件冲突待处理");
    if(conflicts.length&&$('shared-feedback').textContent===cordateText('已完成'))$('shared-feedback').textContent='';
    const signature=JSON.stringify([local,conflicts]);
    if(conflictView!==signature){
      conflictView=signature;
      $('shared-conflicts').replaceChildren(...conflicts.map(c=>{
        const row=el('li','shared-conflict');
        const locallyDeleted=c.change==='删除';
        row.append(el('strong','',c.path),el('span','muted',locallyDeleted?cordateText("本机已删除此文件"):cordateText("本机文件与共享版本不同")));
        if(c.local){
          const details=el('details');
          details.append(el('summary','',cordateText("本机副本位置")),el('code','',c.local));row.append(details);
        }
        if(local){
          const choices=el('div','inline');
          for(const [choice,label] of [['shared',cordateText("采用共享版本")],['local',locallyDeleted?cordateText("采用本机删除"):cordateText("采用本机版本")]]){
            const button=el('button','quiet',label);button.type='button';
            button.onclick=()=>action('resolve',{id:c.id,choice});choices.append(button);
          }
          row.append(choices);
        }
        return row;
      }));
    }
    async function action(name,data={}){
      if(working)return;
      working=true;
      const feedback=$('shared-feedback');feedback.textContent=cordateText("正在处理…");
      try{
        const result=await api('/api/shared-folder/'+name,data);feedback.textContent=result?.message||(name==='open'||result?.conflicts?.length?'':cordateText('已完成'));
        await refresh();
        if($('shared-files').open)await listShared();
      }catch(e){feedback.textContent=e.message;}finally{working=false;}
    }
    for(const name of ['enable','open','sync'])$('shared-'+name).onclick=()=>action(name);
    $('shared-mapping').onsubmit=e=>{e.preventDefault();action('mirror',{path:$('shared-mirror').value.trim()});};
    $('shared-pick').onclick=()=>act(async()=>{const r=await request('pick',{});if(r.path)$('shared-mirror').value=r.path;});
  }
  let fileMaterials=[], fileMaterial='', filePageCursor=null, fileRequest=0, fileBusy=false;
  function configureFiles(items){
    fileMaterials=items;
    document.querySelector('.nav[data-page="files"]').hidden=!items.length;
  }
  function selectFileMaterial(material){fileMaterial=material||'';}
  const filesURL=id=>'/api/file-materials/'+encodeURIComponent(id);
  async function browseFiles(append=false){
    const generation=++fileRequest;
    const material=fileMaterials.find(row=>row.material===fileMaterial)||fileMaterials[0];
    const rows=$('file-material-rows'), more=$('file-material-more');
    const conflicts=$('file-material-conflicts');
    if(!material){rows.replaceChildren(el('li','empty',cordateText("没有可查看的文件材料。")));more.hidden=true;return;}
    fileMaterial=material.material;
    const parent=fileMaterials.find(row=>row.material===material.folder);
    const picker=$('file-material-select'), endpoint=filesURL(fileMaterial);
    selectOptions('file-material-select',fileMaterials,row=>row.material,row=>{
      const folder=fileMaterials.find(item=>item.material===row.folder);
      return (folder?matName(folder.material,folder.name)+' / ':'')+matName(row.material,row.name);
    });
    picker.value=fileMaterial;
    const feedback=$('file-material-feedback'), subdir=$('file-material-path'), mkdir=$('file-material-mkdir');
    picker.onchange=()=>act(async()=>{
      fileMaterial=picker.value;subdir.value='';feedback.textContent='';mkdir.classList.add('hidden');
      await browseFiles();
    });
    $('file-material-location').textContent=[material.scope==='node_private'?cordateText("本机"):cordateText("共享"),parent&&matName(parent.material,parent.name),matName(material.material,material.name)].filter(Boolean).join(' / ');
    $('file-material-open').hidden=!material.local;
    $('file-material-open').textContent=label();
    $('file-material-sync').hidden=!material.download;
    $('file-material-actions').classList.toggle('hidden',!material.write);
    if(!material.write)mkdir.classList.add('hidden');
    const path=name=>[subdir.value.trim().replace(/\/$/,''),name].filter(Boolean).join('/');
    async function perform(work){
      if(fileBusy)return;
      fileBusy=true;feedback.textContent=cordateText("正在处理…");
      try{
        const message=await work();
        if(material.material===fileMaterial&&currentPage==='files'){
          await browseFiles();feedback.textContent=message||'';
        }
      }catch(e){if(material.material===fileMaterial)feedback.textContent=e.message;}
      finally{fileBusy=false;}
    }
    const input=$('file-material-input');
    $('file-material-upload').onclick=()=>{if(!fileBusy)input.click();};
    input.onchange=()=>{
      const files=[...input.files];input.value='';
      if(!files.length)return;
      const uploads=files.map(file=>[file,path(file.name)]);
      void perform(async()=>{
        const outcomes=[];
        for(const [file,destination] of uploads){
          try{
            const response=await scopedFetch(endpoint+'/upload?'+new URLSearchParams({path:destination}),
              {method:'POST',headers:{...operatorHeaders(),'Content-Type':'application/octet-stream'},body:file});
            const result=await response.json();
            if(!response.ok)throw Error(response.status===413?cordateText("网页上传单个文件最多 256 MiB。"):result.error?.message||cordateText("上传失败。"));
            outcomes.push(file.name+(result.pending?cordateText(" 等待确认"):result.sync_error?cordateText(" 已保存，目录同步未完成"):cordateText(" 已保存")));
          }catch(e){outcomes.push(file.name+' · '+e.message);}
        }
        return outcomes.join('；');
      });
    };
    $('file-material-new-directory').onclick=()=>{mkdir.classList.remove('hidden');$('file-material-directory-name').focus();};
    $('file-material-mkdir-cancel').onclick=()=>mkdir.classList.add('hidden');
    mkdir.onsubmit=event=>{
      event.preventDefault();
      const name=$('file-material-directory-name'), value=name.value.trim();
      if(!value||value.includes('/')){feedback.textContent=cordateText("请输入一级文件夹名称。");return;}
      const destination=path(value);
      void perform(async()=>{
        const result=await api(endpoint+'/mkdir',{path:destination});
        mkdir.classList.add('hidden');name.value='';
        return result.pending?cordateText("文件夹等待确认。"):result.sync_error?cordateText("已保存，目录同步未完成。"):cordateText('已创建「{name}」。',{name:value});
      });
    };
    $('file-material-open').onclick=()=>perform(async()=>{await api(endpoint+'/open',{});});
    $('file-material-sync').onclick=()=>perform(async()=>{
      const result=await api(endpoint+'/sync',{});
      return result.conflicts?cordateText("同步完成，有 ")+result.conflicts+cordateText(" 个文件冲突需处理。"):cordateText("目录已同步。");
    });
    if(!append){filePageCursor=null;rows.replaceChildren();more.hidden=true;}
    const page=await api(endpoint+(filePageCursor?'?'+new URLSearchParams({cursor:filePageCursor}):''));
    if(generation!==fileRequest||currentPage!=='files')return;
    conflicts.replaceChildren(...(page.conflicts||[]).map(conflict=>{
      const row=el('li','file-material-row');
      row.append(el('strong','file-material-name',conflict.path+' · '+cordateText(conflict.change)));
      const choices=material.write?[['shared',cordateText("采用已确认版本")],['local',cordateText("采用本机版本")]]:[['shared',cordateText("采用已确认版本")]];
      for(const [choice,text] of choices){
        const use=el('button','quiet',text);use.type='button';
        use.onclick=()=>perform(async()=>{await api(endpoint+'/resolve',{id:conflict.id,choice});return cordateText("冲突已处理。");});
        row.append(use);
      }
      return row;
    }));
    conflicts.hidden=!conflicts.children.length;
    for(const record of page.items){
      const name=record.domain?.path;
      if(!name)continue;
      const row=el('li','file-material-row'), folder=record.record_type==='item';
      row.append(el('span','file-material-type',folder?cordateText("文件夹"):cordateText("文件")),el('span','file-material-name',name));
      if(folder&&material.write){
        const use=el('button','quiet',cordateText("存到这里"));use.type='button';
        use.onclick=()=>{subdir.value=name;feedback.textContent=cordateText('已选目标目录「{name}」。',{name});};
        row.append(use);
      }else if(!folder&&material.download&&record.content_ref){
        const download=el('button','quiet',cordateText("下载"));download.type='button';
        download.onclick=()=>act(()=>downloadFile(endpoint+'/download/'+encodeURIComponent(record.id),name.split('/').at(-1)));
        row.append(download);
      }
      rows.append(row);
    }
    if(!rows.children.length)rows.append(el('li','empty',cordateText("还没有文件。")));
    filePageCursor=page.next_cursor;more.hidden=!filePageCursor;
    more.onclick=()=>act(async()=>{more.disabled=true;try{await browseFiles(true);}finally{more.disabled=false;}});
  }
  return {button,configureCurrent,configureShared,configureFiles,browseFiles,selectFileMaterial};
})();
