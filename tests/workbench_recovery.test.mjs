import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

function load(name,globals){
  const context=vm.createContext(globals);
  for(const file of ['i18n.js','i18n-errors.js']){
    const localization=new URL('../src/cordate/web/static/'+file,import.meta.url);
    vm.runInContext(readFileSync(localization,'utf8'),context);
  }
  const path=new URL('../src/cordate/web/static/'+name+'.js',import.meta.url);
  vm.runInContext(readFileSync(path,'utf8'),context);
  return context;
}

function client(reply){
  const requests=[];
  const app=load('client',{sessionStorage:{getItem:()=>null},location:{pathname:'/project/'},
    fetch:(path,options)=>{
      assert.equal(options.cache,'no-store');
      requests.push([path,options.method]);return Promise.resolve(reply());
    }});
  return {app,requests};
}

test('library renews the local browser session after restart and repeats the rejected request once',async()=>{
  const calls=[];
  const app=load('client',{location:{hostname:'127.0.0.1',pathname:'/library/'},
    sessionStorage:{getItem:()=>'',removeItem:()=>{}},
    fetch:async(path,options)=>{
      calls.push(path);
      if(path==='/api/workbench/session')return Response.json({session:'new-session'});
      if(options.headers['X-Workbench-Session']==='new-session')return Response.json({profiles:[]});
      return Response.json({error:{message:'请使用本机工作台凭证连接'}},{status:401});
    }});
  vm.runInContext("browserSession='old-session'",app);
  await Promise.all([app.api('/api/agent-profiles'),app.api('/api/agent-profiles')]);
  assert.equal(1,calls.filter(p=>p==='/api/workbench/session').length);
  assert.equal(4,calls.filter(p=>p==='/api/agent-profiles').length);
});

test('library keeps ordinary authentication when local renewal is unavailable',async()=>{
  for(const [host,expected] of [['localhost',2],['remote.example',1]]){
    let calls=0;
    const app=load('client',{location:{hostname:host,pathname:'/library/'},
      sessionStorage:{getItem:()=>null},fetch:async()=>{calls++;return Response.json({error:{message:'需要凭证'}},{status:401});}});
    vm.runInContext("browserSession='old-session'",app);
    await assert.rejects(app.api('/api/agent-profiles'),/需要凭证/);
    assert.equal(calls,expected);
  }
});

test('roles display their actual reference name in every scheme',()=>{
  const app=load('client',{location:{hostname:'localhost',pathname:'/library/'},sessionStorage:{getItem:()=>null}});
  assert.equal(app.roleDisplayName('worker','数学研究员'),'worker');
  assert.equal(app.roleDisplayName('独立核验员'),'独立核验员');
  assert.equal(app.validSchemeName('observations'),true);
  assert.equal(app.validSchemeName('观测记录'),false);
  assert.equal(app.validSchemeName('../observations'),false);
  assert.equal(app.validFieldName('观测温度'),true);
  assert.equal(app.validFieldName('观测.温度'),false);
});

test('only exact built-in role labels gain an English display name',()=>{
  const templates=new URL('../src/cordate/web/static/i18n-templates.js',import.meta.url);
  function body(language){
    const app=load('client',{navigator:{languages:[language]},sessionStorage:{getItem:()=>null}});
    vm.runInContext(readFileSync(templates,'utf8'),app);
    return app;
  }
  const profile={template:'pharos',role_labels:{worker:'数学研究员'}};
  const english=body('en');
  assert.equal(english.roleDisplayName('worker','worker',profile),'Mathematics Researcher · worker');
  assert.equal(body('zh-CN').roleDisplayName('worker','worker',profile),'worker');
  assert.equal(english.roleDisplayName('worker','数学研究员'),'worker');
  assert.equal(english.roleDisplayName('worker','worker',{...profile,template:'user:local'}),'worker');
  assert.equal(english.roleDisplayName('worker','worker',{...profile,role_labels:{worker:'自定义研究员'}}),'worker');
});

test('an interrupted save reads back only when allowed and never repeats the write',async()=>{
  let matches=false,reads=0;
  const {app,requests}=client(()=>new Response('{"status":',{status:200}));
  const read=async()=>{reads++;return matches;};
  await assert.rejects(app.saveConfiguration('/api/config',{},read),/未能确认/);
  matches=true;
  assert.equal((await app.saveConfiguration('/api/config',{},read)).status,'matches_current');
  await assert.rejects(app.saveConfiguration('/api/config/publish',{}),/未能确认/);
  assert.equal(reads,2);
  assert.deepEqual(requests,[['/api/config','POST'],['/api/config','POST'],['/api/config/publish','POST']]);
  await assert.rejects(app.api('/api/config'),{code:'incomplete_response',status:200});
});

test('signed rejection, accepted publication and missing receipt have distinct outcomes',async()=>{
  let receipt;
  const {app}=client(()=>Response.json(receipt));
  const save=()=>app.saveConfiguration('/api/config/publish',{});
  receipt={status:'rejected',operation_id:'original',error:{code:'candidate_rejected',
    details:[{code:'config_busy',message:'Wait for ongoing work'}]}};
  await assert.rejects(save(),{code:'config_busy',operationId:'original'});
  for(const status of ['pending','committed']){
    receipt={status,operation_id:'original'};
    assert.equal((await save()).status,status);
  }
  for(const partial of [null,{}, {status:'committed'},{status:'pending'},{status:'unchanged'}]){
    receipt=partial;
    await assert.rejects(save(),/未能确认/);
  }
  receipt={status:'unknown',operation_id:'original'};
  await assert.rejects(save(),{operationId:'original'});
});

test('a structured storage failure keeps its server diagnosis',async()=>{
  const {app}=client(()=>Response.json({error:{code:'insufficient_storage',message:'磁盘空间不足'}},{status:507}));
  await assert.rejects(app.saveConfiguration('/api/config',{},()=>assert.fail('unexpected readback')),
    {code:'insufficient_storage',status:507,message:'磁盘空间不足'});
});

function preferencesDialog(){
  const nodes=new Map(), requests=[], listeners={};
  const location={hash:''};
  const tabs=['projects','agents','maintenance'].map(name=>({
    hash:'#'+name,setAttribute(key,value){this[key]=value;},removeAttribute(key){delete this[key];}
  }));
  const $=id=>{
    if(!nodes.has(id))nodes.set(id,{value:'',open:false,replaceChildren(){},append(){},
      setAttribute(key,value){this[key]=value;},removeAttribute(key){delete this[key];},
      showModal(){this.open=true;},close(){this.open=false;}});
    return nodes.get(id);
  };
  const form=$('preferences-form');
  form.elements=Object.fromEntries(['display_name','description','owner_name','owner_email'].map(key=>[key,{value:''}]));
  const document={documentElement:{dataset:{}},getElementById:$,createElement:()=>({append(){}}),
    querySelectorAll:selector=>{assert.equal(selector,'.home-tabs a');return tabs;}};
  load('home',{$,document,window:{addEventListener(key,handler){listeners[key]=handler;}},
    location,token:'',browserSession:'session',fetch:()=>Promise.resolve(Response.json({items:[]})),
    api:(path,body)=>new Promise((resolve,reject)=>requests.push({path,body,resolve,reject}))});
  return {$,form,requests,tabs,visit:hash=>{location.hash=hash;listeners.hashchange();},
    open:()=> $('workbench-settings').onclick(),close:()=> $('preferences-close').onclick(),
    save:()=>form.onsubmit({preventDefault(){}})};
}

test('workbench navigation selects one panel and defaults to projects',()=>{
  const view=preferencesDialog();
  for(const [hash,active,guide=false] of [['','projects'],['#agents','agents'],['#agents/guide','agents',true],
    ['#agents/guide/materials','agents',true],['#maintenance','maintenance'],['#unknown','projects']]){
    view.visit(hash);
    assert.equal(view.$('agent-guide').hidden,!guide);
    assert.equal(view.$('agent-tools').hidden,guide);
    assert.equal(view.$('agent-guide-link')['aria-current'],guide?'page':undefined);
    for(const tab of view.tabs){
      const name=tab.hash.slice(1);
      assert.equal(view.$('panel-'+name).hidden,name!==active);
      assert.equal(tab['aria-current'],name===active?'page':undefined);
    }
  }
});

test('reopening preferences ignores the previous dialog response',async()=>{
  const view=preferencesDialog();
  const previous=view.open();
  view.close();
  const current=view.open();
  view.requests[1].resolve({revision:2,paths:['/new'],profile:{display_name:'Current'}});
  await current;
  view.form.elements.display_name.value='Research draft';
  view.requests[0].resolve({revision:1,paths:['/old'],profile:{display_name:'Old'}});
  await previous;
  assert.equal(view.$('discovery-paths').value,'/new');
  assert.equal(view.form.elements.display_name.value,'Research draft');
  const saving=view.save();
  assert.equal(view.requests[2].body.revision,2);
  view.requests[2].resolve({revision:3,paths:['/new'],profile:{display_name:'Research draft'}});
  await saving;
  assert.equal(view.$('preferences-dialog').open,false);
});

test('preferences keep a draft on a partial receipt and a reopened dialog waits for an in-flight save',async()=>{
  const view=preferencesDialog();
  const opening=view.open();
  view.requests[0].resolve({revision:1,paths:[],profile:{}});
  await opening;
  view.$('discovery-paths').value='/first';
  const incomplete=view.save();
  view.requests[1].resolve({});
  await incomplete;
  assert.equal(view.$('preferences-dialog').open,true);
  assert.equal(view.$('discovery-paths').value,'/first');
  assert.equal(view.$('preferences-save').disabled,false);

  const saving=view.save();
  void view.save();
  assert.equal(view.requests.length,3);
  view.close();
  const reopening=view.open();
  assert.equal(view.requests.length,3);
  view.requests[2].resolve({revision:2,paths:['/first'],profile:{}});
  await saving;
  view.requests[3].resolve({revision:2,paths:['/first'],profile:{}});
  await reopening;
  assert.equal(view.$('preferences-dialog').open,true);
  assert.equal(view.$('discovery-paths').value,'/first');
});

function explorer(){
  const element={addEventListener(){}},requests=[];
  const app=load('explorer',{$:()=>element,document:{addEventListener(){},querySelector:()=>element},
    window:{addEventListener(){},matchMedia:()=>element},pageButton(){},localView:false,lastStatus:{state:{materials_readable:true}},
    materialAPI:()=>new Promise((resolve,reject)=>requests.push({resolve,reject}))});
  return {app,requests};
}

test('list previews request only the first two readable fields in the authored order',async()=>{
  const {app,requests}=explorer();
  const loading=app.describe();
  requests[0].resolve({materials:[{material:'results',kind:'list',
    domain_fields:{comment:{type:'string'},score:{type:'integer'},verdict:{type:'string',enum:['yes','no']}},
    field_order:['verdict','score','comment']}]});
  await loading;
  assert.deepEqual(Array.from(app.summaryFields('results')).filter(k=>k.startsWith('domain.')),
    ['domain.verdict','domain.score']);
  assert.equal(app.listPreviewText(9007199254740993n),'9007199254740993');
  assert.equal(app.listPreviewText(false),'false');
  assert.equal(app.listPreviewText([]),'无');
});

test('concurrent readers share an empty catalog and a late older reply cannot restore removed materials',async()=>{
  const {app,requests}=explorer();
  const old=app.describe();
  assert.equal(app.describe(),old);
  app.resetSchemas();
  const current=app.describe();
  requests[1].resolve({materials:[]});
  await current;
  requests[0].resolve({materials:[{material:'old',kind:'list'}]});
  await old;
  assert.equal((await app.describe()).length,0);
  assert.equal(requests.length,2);
});

test('web catalogs omit hidden materials and refuse to open them by reference',async()=>{
  const {app,requests}=explorer();
  const ready=app.describe();
  requests[0].resolve({materials:[
    {material:'old',kind:'list'}, {material:'new',kind:'graph',show_in_web:true},
    {material:'hidden',kind:'list',show_in_web:false}, {material:'personal',kind:'list',scope:'instance_private'}
  ]});
  assert.deepEqual(Array.from(await ready,s=>s.material),['old','new']);
  await assert.rejects(app.openRecord('hidden','id'),/未在网页中展示/);
  assert.equal(requests.length,1);
});

test('catalog failures can retry, and temporarily unreadable materials need no request',async()=>{
  const {app,requests}=explorer();
  const first=app.describe();
  requests[0].reject(Error('offline'));
  await assert.rejects(first,/offline/);
  const second=app.describe();
  requests[1].resolve({});
  await assert.rejects(second,/材料目录/);
  const third=app.describe();
  requests[2].resolve({materials:[{material:'notes',kind:'list'}]});
  assert.equal((await third)[0].material,'notes');
  app.lastStatus.state.materials_readable=false;
  app.resetSchemas();
  assert.equal((await app.describe()).length,0);
  assert.equal(requests.length,3);
});

test('formula rendering preserves incomplete delimiters and keeps valid inline and display math',()=>{
  const placeholder={addEventListener(){}},rendered=[];
  const document={addEventListener(){},querySelector:()=>placeholder,createTextNode:text=>({text})};
  const window={addEventListener(){},matchMedia:()=>placeholder,katex:{
    render(text,node,options){rendered.push({text,display:options.displayMode});},
  }};
  const app=load('explorer',{$:()=>placeholder,document,window,el:(tag,style,text)=>({text,style}),pageButton(){}});
  const chunks=[];
  const target={append(node){chunks.push(node.text);}};
  const incomplete='\\[尚未闭合的公式 '.repeat(12000);
  app.renderText(target,incomplete);
  assert.deepEqual(chunks,[incomplete]);
  assert.deepEqual(rendered,[]);

  chunks.length=0;
  const mixed='\\[未闭合； $x+1$； \\(y\\)； $$a\nb$$； $2\n不闭合$';
  app.renderText(target,mixed);
  assert.equal(chunks.join(''),mixed);
  assert.deepEqual(rendered,[{text:'x+1',display:false},{text:'y',display:false},{text:'a\nb',display:true}]);
});

test('archived output applies a replacement tail to the fragment cursor sent with the request',()=>{
  const nodes=new Map();
  const element=()=>({dataset:{},children:[],append(...children){this.children.push(...children);},
    querySelector(){return this.children.at(-1);},addEventListener(){},replaceChildren(){this.children=[];}});
  const $=id=>{if(!nodes.has(id))nodes.set(id,element());return nodes.get(id);};
  const app=load('conversation',{$,el:element,openLogin(){},icon:element});
  app.renderReply=(target,content)=>{target.textContent=content;};
  const message=(id,revision)=>({id,revision,role:'assistant',execution:'run',time:'2026-11-20T12:00:00Z'});
  const initial=app.showMessage({...message(1,1),from:0,blocks:['中🙂','旧']},new Map());
  assert.equal(initial.querySelector().textContent,'中🙂旧');
  const sent=vm.runInContext('new Map(historyBlocks)',app);
  for(let i=2;i<=33;i++)app.showMessage({...message(i,1),from:0,blocks:['other']},new Map());
  assert.equal(vm.runInContext('historyBlocks.has(1)',app),false);
  app.showMessage({...message(1,2),from:1,blocks:['旧续','终']},sent);
  assert.equal(initial.querySelector().textContent,'中🙂旧续终');
  app.showMessage({...message(1,3),from:0,blocks:['更正']},sent);
  assert.equal(initial.querySelector().textContent,'更正');
  app.resetConversation();
  assert.equal(vm.runInContext('historyBlocks.size',app),0);
});

function renderedReplies(){
  const node=(tag='',className='',text='')=>({tag,className,children:[],dataset:{},
    get textContent(){return text+this.children.map(child=>child.textContent).join('');},
    append(...children){for(const child of children)this.insertBefore(child,null);},
    insertBefore(child,next){
      if(child.tag==='fragment'){for(const part of child.children)this.insertBefore(part,next);return;}
      child.parent=this;
      this.children.splice(next?this.children.indexOf(next):this.children.length,0,child);
    },
    remove(){this.parent.children.splice(this.parent.children.indexOf(this),1);},
    replaceChildren(...children){this.children=[];this.append(...children);},addEventListener(){}});
  const elements=new Map();
  const $=id=>{if(!elements.has(id))elements.set(id,node());return elements.get(id);};
  const document={
    createTextNode:text=>node('text','',text),createDocumentFragment:()=>node('fragment'),
    addEventListener(){},querySelector:()=>node(),
  };
  const formulas=[];
  const window={addEventListener(){},matchMedia:()=>node(),katex:{render(text){formulas.push(text);}}};
  const app=load('explorer',{$,document,window,el:node,openLogin(){},pageButton(){}});
  const script=new URL('../src/cordate/web/static/conversation.js',import.meta.url);
  vm.runInContext(readFileSync(script,'utf8'),app);
  return {app,node,formulas};
}

test('oversized reply text is laid out in bounded blocks without changing text or inline markup',()=>{
  const {app,node}=renderedReplies();
  const original='中🙂'.repeat(25000);
  const wrap=node('div');
  app.renderReply(wrap,'**依据** '+original+' $x^2$');
  const paragraph=wrap.children[0];
  const pieces=paragraph.children.flatMap(child=>child.children).filter(child=>child.className==='chat-layout-block');
  assert.ok(pieces.length>10);
  assert.ok(pieces.every(piece=>piece.textContent.length<=4096));
  assert.equal(pieces.map(piece=>piece.textContent).join(''),' '+original+' ');
  assert.equal(paragraph.textContent,'依据 '+original+' $x^2$');
  assert.deepEqual(paragraph.children.filter(child=>child.tag==='strong'||child.className==='math-inline')
    .map(child=>child.textContent),['依据','$x^2$']);

  const combined='e\u0301👩‍🔬'.repeat(5000);
  app.renderReply(wrap,'```text\n'+combined+'\n```');
  const code=wrap.children[0].children[0];
  assert.equal(code.textContent,combined);
  const segmenter=new Intl.Segmenter(undefined,{granularity:'grapheme'});
  const boundaries=new Set(Array.from(segmenter.segment(combined),part=>part.index));
  let offset=0;
  for(const piece of code.children){
    assert.ok(boundaries.has(offset));
    offset+=piece.textContent.length;
  }
  assert.equal(offset,combined.length);
});

test('reply updates retain unchanged formulas within paragraphs, across blocks and inside lists',()=>{
  const {app,node,formulas}=renderedReplies();
  const body=node('div');
  app.renderReply(body,'先有 $x$。\n\n- 证据 $y$\n- 推导 $z$ 未完');
  const [paragraph,list]=body.children;
  const [first,second]=list.children;
  const stableFormula=second.children[1];
  app.renderReply(body,'先有 $x$。\n\n- 证据 $y$\n- 推导 $z$ 完成 $w$');
  assert.equal(body.children[0],paragraph);
  assert.equal(body.children[1],list);
  assert.equal(list.children[0],first);
  assert.equal(list.children[1],second);
  assert.equal(second.children[1],stableFormula);
  assert.deepEqual(formulas,['x','y','z','w']);
  assert.equal(body.textContent,'先有 $x$。证据 $y$推导 $z$ 完成 $w$');

  app.renderReply(body,'先有 $x$。\n\n插入一段。\n\n- 证据 $y$\n- 推导 $z$ 完成 $w$');
  assert.equal(body.children[2],list);
  assert.deepEqual(formulas,['x','y','z','w']);
  app.renderReply(body,'先有 $x$。\n\n```text\n$y$\n```');
  assert.equal(body.children[0],paragraph);
  assert.equal(body.children[1].tag,'pre');
  assert.equal(body.children[1].textContent,'$y$');
  assert.equal(body.children.length,2);
  assert.deepEqual(formulas,['x','y','z','w']);
});

test('a continuation can close a formula and add a paragraph without replacing earlier MathML',()=>{
  const {app,node,formulas}=renderedReplies();
  const body=node('div');
  app.renderReply(body,'证 $x$，下一式 \\(y');
  const paragraph=body.children[0], x=paragraph.children[1];
  app.renderReply(body,'证 $x$，下一式 \\(y+1\\)。\n\n结束。');
  assert.equal(body.children[0],paragraph);
  assert.equal(paragraph.children[1],x);
  assert.deepEqual(formulas,['x','y+1']);
  assert.equal(body.textContent,'证 $x$，下一式 \\(y+1\\)。结束。');
});

test('evicting reply layout metadata preserves correctness on the next correction',()=>{
  const {app,node}=renderedReplies();
  const body=node('div');
  app.renderReply(body,'原始 $x$。');
  for(let i=0;i<32;i++)app.renderReply(node('div'),'other '+i);
  assert.equal(vm.runInContext('replyLayouts.size',app),32);
  app.renderReply(body,'更正 $y$。');
  assert.equal(body.textContent,'更正 $y$。');
  app.resetConversation();
  assert.equal(vm.runInContext('replyLayouts.size',app),0);
});

test('one-off pages retain original item order and reflow only modified text groups',()=>{
  function node(tag='',className='',value=''){
    return {tag,className,children:[],dataset:{},get childNodes(){return this.children;},
      get lastChild(){return this.children.at(-1);},
      get textContent(){return value+this.children.map(child=>child.textContent).join('');},
      set textContent(text){value=text;this.children=[];},
      append(...nodes){for(const child of nodes){
        if(child.tag==='fragment')this.append(...child.children);
        else this.insertBefore(child,null);
      }},
      insertBefore(child,next){child.parent=this;
        if(next)this.children.splice(this.children.indexOf(next),0,child);else this.children.push(child);
      },
      remove(){this.parent.children.splice(this.parent.children.indexOf(this),1);},
      replaceChildren(){this.children=[];},addEventListener(){}};
  }
  const elements=new Map();
  const $=id=>{if(!elements.has(id))elements.set(id,node());return elements.get(id);};
  const document={createTextNode:text=>node('text','',text),createDocumentFragment:()=>node('fragment')};
  const app=load('conversation',{$,document,el:node,openLogin(){}});
  const first=['甲','乙','丙','e'];
  const send=(items,options={})=>app.renderLiveOutput('run',null,{execution:'run',cursor:'next',items,...options});
  send([{id:'first',position:0,from:0,blocks:first},{id:'third',position:2,from:0,blocks:['末条']}],{reset:true,more:true});
  assert.equal($('live-text').textContent,'甲乙丙e末条');
  const tail=['\u0301后','己','庚','辛','壬'];
  send([{id:'first',position:0,from:4,blocks:tail},{id:'second',position:1,from:0,blocks:['中间']}],{more:true});
  const [primary,second,third]=$('live-text').children;
  assert.equal(second.textContent,'中间');
  assert.equal(third.textContent,'末条');
  assert.equal(primary.textContent,[...first,...tail].join(''));
  assert.equal(primary.children[0].textContent,'甲乙丙');
  assert.ok(primary.children[1].textContent.startsWith('e\u0301'));
  const fixedPrefix=primary.children[0];
  send([{id:'first',position:0,from:8,blocks:['最终🙂']}]);
  assert.equal(primary.children[0],fixedPrefix);
  assert.equal(primary.textContent,[...first,...tail.slice(0,-1),'最终🙂'].join(''));
  send([{id:'final',position:0,from:0,blocks:['更正']}],{reset:true,final:true});
  assert.equal($('live-text').textContent,'更正');
  assert.equal($('live-text').children.length,1);
});

test('a scheduled live continuation and a normal poll share the same in-flight page',async()=>{
  const element={addEventListener(){}},pending=[];
  const app=load('conversation',{$:()=>element,openLogin(){},api:path=>new Promise(resolve=>pending.push({path,resolve}))});
  const first=app.readConversationPage('/a?live_cursor=one');
  assert.equal(first,app.readConversationPage('/a?live_cursor=one'));
  assert.equal(pending.length,1);
  const next=app.readConversationPage('/a?live_cursor=two');
  assert.equal(pending.length,2);
  pending[0].resolve('previous');
  assert.equal(await first,'previous');
  assert.equal(next,app.readConversationPage('/a?live_cursor=two'));
  pending[1].resolve('current');
  assert.equal(await next,'current');
  const refreshed=app.readConversationPage('/a?live_cursor=two');
  assert.notEqual(refreshed,next);
  assert.equal(pending.length,3);
  pending[2].resolve('polled');
  assert.equal(await refreshed,'polled');
});
