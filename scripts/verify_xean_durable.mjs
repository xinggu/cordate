// Run against Xean commit 26669ebb after bun install --frozen-lockfile in that checkout.
// Usage: bun scripts/verify_xean_durable.mjs /path/to/xean
// Each case opens the same SQLite database in two workers and observes real Responses HTTP on loopback.
import assert from 'node:assert/strict';
import { Database } from 'bun:sqlite';
import { mkdtempSync, readFileSync, writeFileSync, existsSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { pathToFileURL, fileURLToPath } from 'node:url';

const [checkout, stage, directory, baseUrl] = process.argv.slice(2);
if (!checkout) throw new Error('Supply a frozen Xean 4.5.0 checkout');
assert.equal(JSON.parse(readFileSync(resolve(checkout,'package.json'),'utf8')).version,'4.5.0');
const cipher = 'local-fixture-opaque-reasoning';
const draft = 'uncommitted public fixture draft';
const lemmaQuestion = 'What is the sum of the first n positive odd integers?';
const lemmaAnswer = 'The sum is n squared.';
const question = 'Apply the previous result to n = 12.';
const load = async name => import(import.meta.resolve(name,pathToFileURL(resolve(checkout,'package.json')).href));
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

async function child() {
  const { BACKGROUND_CONTEXT: context } = await load('@earendil-works/chord/context');
  const { createModels } = await load('@earendil-works/pi-ai');
  const { fauxProvider } = await load('@earendil-works/pi-ai/providers/faux');
  const { streamSimple } = await load('@earendil-works/pi-ai/api/openai-responses');
  const { createRegistry, Harness } = await load('@earendil-works/pi-durable');
  const { SqliteStorage } = await load('@earendil-works/pi-durable/storage/sqlite');
  const { NodeSqliteDatabase } = await load('@earendil-works/pi-durable/storage/sqlite/node');
  const { roleGenerationPolicy } = await import(pathToFileURL(resolve(checkout, 'src/role-runtime.ts')).href);
  assert.equal(roleGenerationPolicy.retryContent,'completed-reasoning');
  const store = new NodeSqliteDatabase(new Database(join(directory,'run.sqlite'),{create:true,strict:true}));
  await store.exec('PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA busy_timeout=0');
  const storage = await SqliteStorage.open(store);
  const catalog = fauxProvider({api:'openai-responses',provider:'fixture',models:[{id:'math',reasoning:true}]});
  const models = createModels();
  models.setProvider(catalog.provider);
  const url = new URL(baseUrl);
  assert.equal(url.hostname, '127.0.0.1');
  models.streamSimple = (model, transcript, options) => streamSimple(
    {...model,baseUrl,reasoning:true}, transcript, {...options,apiKey:'loopback-test',maxRetries:0,
      fetch: (input, init) => {
        assert.equal(new URL(typeof input === 'string' || input instanceof URL ? input : input.url).origin, url.origin);
        return fetch(input,{...init,redirect:'error'});
      }});
  let followUpStarted = false;
  const harness = await Harness.open(storage,{
    models,registry:createRegistry(),
    settings:{generation:roleGenerationPolicy, retry:{enabled:true,maxRetries:8,baseDelayMs:2000},
      compaction:{enabled:false},restartLimit:Infinity,progress:{persistWithinMs:0}, contextRetentionMs:0,documentRetentionMs:0},
    onReport: error => console.error(error),
    onWake: stage==='first' ? ({active,at}) => {
      if (followUpStarted && !active && at !== undefined) writeFileSync(join(directory,'sleeping'),'yes');
    } : undefined,
  },context);
  const conversation = await harness.root(context,{agent:{model:{provider:'fixture',modelId:'math'}}});
  const idfile = join(directory,'submission');
  let submission;
  if (stage === 'first') {
    const lemma = await conversation.submit({type:'input',content:lemmaQuestion},context);
    assert.equal((await lemma.wait(context)).status,'done');
    followUpStarted = true;
    submission = await conversation.submit({type:'input',content:question},context);
    writeFileSync(idfile, JSON.stringify(submission.id));
  } else {
    submission = await harness.submission(JSON.parse(readFileSync(idfile,'utf8')),context);
    harness.resume();
  }
  assert.ok(submission);
  const result = await submission.wait(context);
  const entries = (await conversation.entries({order:'ascending'},128,undefined,context)).items;
  const messages = entries.flatMap(e=>e.model??[]).filter(m=>m.role==='assistant');
  console.log(JSON.stringify({status:result.status, messages:messages.map(m=>({
    stop:m.stopReason,complete:m.content.some(b=>b.thinkingSignature?.includes(cipher)),
    sawDraft:m.content.some(b=>b.text===draft)
  }))}));
  await harness.close(context);
}

function interruptedProgressPersisted(file) {
  if (!existsSync(file)) return false;
  const db = new Database(file,{readonly:true});
  try {
    const missing = new Set([cipher, draft]);
    for (const {name} of db.query("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").all()) {
      const rows = db.query('SELECT * FROM "'+name.replaceAll('"','""')+'"').values();
      for (const needle of missing) {
        if (rows.some(row=>row.some(value=>typeof value==='string' ? value.includes(needle) :
            ArrayBuffer.isView(value) && Buffer.from(value).includes(needle)))) missing.delete(needle);
      }
      if (!missing.size) return true;
    }
    return false;
  } finally { db.close(); }
}

async function exercise(mode) {
  const dir = mkdtempSync(join(tmpdir(),'xean-restart-fixture-'));
  const requests = [];
  const server = Bun.serve({hostname:'127.0.0.1',port:0,idleTimeout:0,async fetch(request) {
    assert.equal(request.method,'POST');
    assert.equal(new URL(request.url).pathname,'/v1/responses');
    const body = await request.json();
    requests.push(body.input);
    const initialTurn = requests.length === 1;
    const id = 'resp_' + requests.length;
    const response={id,model:'math',status:'in_progress',output:[]};
    const stream = new ReadableStream({start(controller) {
      const event=(type,data)=>controller.enqueue(new TextEncoder().encode('data: '+JSON.stringify({type,...data})+'\n\n'));
      event('response.created',{response});
      if (requests.length === 2) {
        const item={type:'reasoning',id:'rs_sample',status:'completed',summary:[],encrypted_content:cipher};
        event('response.output_item.added',{output_index:0,item:{type:'reasoning',id:item.id,status:'in_progress',summary:[]}});
        event('response.output_item.done',{output_index:0,item});
        event('response.output_item.added',{output_index:1,item:{type:'message',role:'assistant',id:'msg_draft',content:[]}});
        event('response.output_text.delta',{output_index:1,content_index:0,delta:draft});
        if(mode==='committed-error') controller.close(); // EOF while still expecting a terminal response.
      } else {
        const item={type:'message',role:'assistant',id:initialTurn?'msg_lemma':'msg_done',
          content:[{type:'output_text',text:initialTurn?lemmaAnswer:'144.'}]};
        event('response.output_item.added',{output_index:0,item:{...item,content:[]}});
        event('response.output_item.done',{output_index:0,item});
        event('response.completed',{response:{...response,status:'completed',output:[item],usage:{input_tokens:2,output_tokens:1,total_tokens:3}}});
        controller.close();
      }
    }});
    return new Response(stream,{headers:{'Content-Type':'text/event-stream'}});
  }});
  let proc;
  function launch(phase) {
    return Bun.spawn([process.execPath,fileURLToPath(import.meta.url),resolve(checkout),phase,dir,server.url.origin+'/v1'],{
      stdout:'pipe',stderr:'pipe',env:{PATH:process.env.PATH,HOME:dir,NO_PROXY:'127.0.0.1'}});
  }
  try {
    proc=launch('first');
    const firstErrors=new Response(proc.stderr).text();
    const until=Date.now()+15000;
    while(!(existsSync(join(dir,'submission')) && interruptedProgressPersisted(join(dir,'run.sqlite')) &&
        (mode==='live-stream' || existsSync(join(dir,'sleeping'))))) {
      if(proc.exitCode!=null) throw Error('First process exited early: '+await firstErrors);
      if(Date.now()>until) throw Error('Durable checkpoint was not observed for '+mode);
      await delay(20);
    }
    assert.equal(requests.length,2);
    proc.kill('SIGKILL');
    await proc.exited;
    proc=launch('second');
    const timer=setTimeout(()=>proc.kill('SIGKILL'),15000);
    const [code,out,err]=await Promise.all([proc.exited,new Response(proc.stdout).text(),new Response(proc.stderr).text()]);
    clearTimeout(timer);
    assert.equal(code,0,err);
    const result=JSON.parse(out.trim());
    assert.equal(result.status,'done');
    assert.equal(requests.length,3);
    const resumed = requests[2];
    const replayed=resumed.filter(i=>i.type==='reasoning');
    const ids=replayed.map(i=>i.id);
    assert.ok(replayed.every(item=>item.encrypted_content===cipher));
    assert.deepEqual(ids,mode==='live-stream'?[]:['rs_sample']);
    const history = resumed.filter(item => item.role === 'user' || item.role === 'assistant');
    assert.deepEqual(history.map(item => [item.role, typeof item.content === 'string' ? item.content :
      item.content.map(part => part.text).join('')]), [
      ['user',lemmaQuestion], ['assistant',lemmaAnswer], ['user',question]
    ]);
    assert.deepEqual(resumed.filter(item=>item.type!=='reasoning'),requests[1]);
    assert.ok(!JSON.stringify(resumed).includes(draft));
    assert.equal(result.messages.length,3);
    assert.equal(result.messages[1].stop,mode==='live-stream'?'aborted':'error');
    assert.ok(result.messages[1].complete);
    assert.ok(result.messages[1].sawDraft);
    console.log(JSON.stringify({mode,processes:2,killed:'SIGKILL',persistedBeforeKill:true,
      requests:requests.length,nextRequestSealedIds:ids,questionRetained:true,
      priorExchangeRetained:true,draftReplayed:false,...result}));
  } finally {
    if(proc && proc.exitCode==null) { proc.kill('SIGKILL'); await proc.exited; }
    await server.stop(true);
    rmSync(dir,{recursive:true,force:true});
  }
}
if(stage) await child();
else { await exercise('committed-error'); await exercise('live-stream'); }
