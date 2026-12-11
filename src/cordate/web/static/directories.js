'use strict';
window.discoveryDirectories=(()=>{
  const value=$('discovery-paths'), input=$('directory-path'), note=$('directory-result');
  let scanned=[], generation=0;
  const paths=()=>value.value.split('\n').filter(Boolean);
  function render(){
    const list=$('directory-list');list.replaceChildren();
    for(const path of paths()){
      const info=scanned.find(r=>r.path===path), row=el('div','directory-row'), detail=el('details');
      const heading=el('summary','',path);
      heading.append(el('small','',info?(info.status==='available'?info.count+' 个方案':'目录暂不可用'):'待保存'));
      detail.append(heading);
      if(info?.message)detail.append(el('p','',info.message));
      for(const profile of info?.profiles||[])detail.append(el('p','',profile.name+' · '+profile.path));
      for(const issue of info?.issues||[])detail.append(el('p','error',issue.path+' · '+issue.message));
      const remove=el('button','quiet','移除');remove.type='button';remove.onclick=()=>{
        value.value=paths().filter(p=>p!==path).join('\n');render();
      };
      row.append(detail);if(info)row.append(window.localFolders.button({target:"schemes",path},note));row.append(remove);list.append(row);
    }
  }
  function addPending(){
    const path=input.value.trim();if(!path)return true;
    value.value=[...new Set([...paths(),path])].join('\n');input.value='';render();return true;
  }
  $('directory-add').onclick=addPending;
  input.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();addPending();}};
  $('directory-scan').onclick=async()=>{
    const request=++generation;
    try{
      const data=await api('/api/workbench/directories',{action:'scan'});if(request!==generation)return;
      scanned=data.directories;render();note.textContent=data.first_scan?'首次扫描，共发现 '+data.profiles.length+' 个方案。':'新增 '+data.added.length+' 个，已变更 '+data.changed.length+' 个，当前不可见 '+data.no_longer_visible.length+' 个。';
    }catch(e){if(request===generation)note.textContent=e.message;}
  };
  return {addPending,load(rows){generation++;scanned=rows;input.value='';note.textContent='';render();}};
})();

window.projectDirectories=(()=>{
  let paths=[], report={}, preferred='', serial=0;
  const select=$('research-default'), field=$('research-path'), note=$('research-directory-result');
  function render(){
    const list=$('project-directory-list');list.replaceChildren();
    select.replaceChildren(new Option('系统项目目录'+(report.locations?' · '+report.locations.system:''),''));
    for(const path of paths){
      const info=report.directories?.find(r=>r.path===path);
      const row=el('div','directory-row'), detail=el('details'), heading=el('summary','',path);
      heading.append(el('small','',info?(info.status==='available'?info.count+' 个课题':'目录离线'):'待保存'));
      detail.append(heading);
      for(const p of info?.projects||[])detail.append(el('p','',p.name+' · '+p.path));
      for(const e of info?.issues||[])detail.append(el('p','error',e.path+' · '+e.message));
      const remove=el('button','quiet','移除');remove.type='button';
      remove.onclick=()=>{paths=paths.filter(p=>p!==path);if(preferred===path)preferred='';render();};
      row.append(detail);if(info)row.append(window.localFolders.button({target:"projects",path},note));row.append(remove);list.append(row);
      if(!info?.projects.some(p=>p.path===path))select.add(new Option(path,path));
    }
    select.value=preferred;
  }
  function add(){
    const p=field.value.trim();if(p&&!paths.includes(p))paths.push(p);
    field.value='';render();
  }
  $('research-add').onclick=add;
  field.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();add();}};
  select.onchange=()=>{preferred=select.value;};
  $('research-scan').onclick=async()=>{
    const n=++serial;
    try{const data=await api('/api/workbench/project-directories');if(n!==serial)return;
      report=data;render();note.textContent='已发现 '+data.projects.length+' 个已登记目录中的课题。';
    }catch(e){if(n===serial)note.textContent=e.message;}
  };
  return {load(settings){serial++;paths=[...(settings.project_paths||[])];preferred=settings.project_home||'';
    report=settings.project_directories||{};field.value='';note.textContent='';render();},
    values(){if(field.value.trim())add();return {project_paths:paths,project_home:preferred};}};
})();
