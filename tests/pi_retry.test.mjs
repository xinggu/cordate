import assert from 'node:assert/strict';
import test from 'node:test';
import {enableReasoningRetry} from '../executors/src/cordate_executors/pi_retry.mjs';

const admitted = {provider:'fixture', api:'openai-responses', id:'math'};
const base = {model:'math', store:false, stream:true, include:['reasoning.encrypted_content'],
  input:[{role:'user',content:'problem'}], tools:[]};
const signed = (id, extra={}) => ({type:'thinking', thinking:'scratch',
  thinkingSignature:JSON.stringify({type:'reasoning', id, status:'completed',
    encrypted_content:'sealed-'+id, summary:[{type:'summary_text',text:'public summary'}], ...extra})});

function fixture(model=admitted, authorize=async () => {}, reportAuxiliaryUsage=() => {}) {
  let notify;
  const session = {sessionId:'test-session', agent:{streamFunction:(_model,_context,options) => ({...options,
    result:async () => ({usage:{totalTokens:12}})})},
    subscribe(listener) { notify = listener; }};
  enableReasoningRetry(session, model, authorize, reportAuxiliaryUsage);
  let n = 0;
  async function send({route=admitted, endpoint='https://fixture.invalid/v1/responses', payload=base,
      auth='Bearer fixture', customHeaders={}, actualModel=route.id,
      blocks=[signed('rs_'+n)], reason='error', retry=true, beforeHeaders=false, redirected=false, deliverDone=true, sessionId=session.sessionId}={}) {
    const id = 'response-'+n++;
    let wire;
    const hooks = await session.agent.streamFunction(route, {}, {sessionId,fetch:async (_url,init) => {wire=init; return {redirected};}});
    const body = JSON.stringify(payload);
    await hooks.fetch(endpoint,{method:'POST', headers:{authorization:auth,'content-type':'application/json',
      'content-length':String(Buffer.byteLength(body)),...customHeaders},body});
    if (!beforeHeaders) {
      await hooks.onProviderStreamEvent?.({type:'response.created',response:{id,model:actualModel}},route);
      for(const block of blocks) {
        let item;
        try { item=JSON.parse(block.thinkingSignature); } catch { continue; }
        const type=deliverDone?'response.output_item.done':'response.output_item.added';
        await hooks.onProviderStreamEvent?.({type,item},route);
      }
    }
    if (sessionId !== session.sessionId) return {body:JSON.parse(wire.body),headers:new Headers(wire.headers),redirect:wire.redirect};
    notify({type:'message_end',message:{role:'assistant', provider:route.provider, api:route.api,
      model:route.id, responseId:beforeHeaders ? undefined : id, stopReason:reason,content:blocks}});
    if (retry) notify({type:'auto_retry_start'});
    return {body:JSON.parse(wire.body),headers:new Headers(wire.headers),redirect:wire.redirect};
  }
  return {send, session, notify:(event) => notify(event)};
}

test('only complete opaque items are replayed; inputs, tools and existing IDs survive',async () => {
  const f=fixture();
  const payload={...base,input:[...base.input,{type:'reasoning',id:'rs_present',summary:[],encrypted_content:'sealed'}]};
  await f.send({payload,blocks:[signed('rs_present'),signed('rs_valid',{extra:'discard me'}),
    signed('rs_partial',{status:'in_progress'}),signed('rs_empty',{encrypted_content:''}),
    signed('rs_bad',{summary:[{type:'text',text:'wrong kind'}]}), signed('rs_no_id',{id:''}),
    {type:'thinking',thinking:'unsigned'}, {type:'thinking',thinkingSignature:'bad json'},
    {type:'toolCall',id:'draft'},{type:'text',text:'uncommitted draft'}]});
  const replay=await f.send({payload,blocks:[],reason:'stop',retry:false});
  const extra = {type:'reasoning',id:'rs_valid',encrypted_content:'sealed-rs_valid',
    summary:[{type:'summary_text',text:'public summary'}],status:'completed'};
  assert.deepEqual(replay.body,{...payload,input:[...payload.input,extra]});
  assert.equal(replay.headers.get('content-length'),null);
  assert.equal(replay.redirect,'error');
  assert.deepEqual((await f.send({payload})).body,payload);
});

test('a subsequent pre-header failure can retry prior items, and cancelled retry forgets them',async () => {
  const f=fixture();
  await f.send({blocks:[signed('rs_saved')]});
  const failed=await f.send({beforeHeaders:true,blocks:[signed('rs_unattributed')]});
  const retry=await f.send({blocks:[]});
  assert.deepEqual(failed.body,retry.body);
  assert.equal(retry.body.input.at(-1).id,'rs_saved');
  f.notify({type:'auto_retry_end',success:false});
  assert.deepEqual((await f.send()).body,base);
});

test('changed route, credentials, model or request content cannot carry a prior item',async () => {
  for(const options of [{endpoint:'https://other.invalid/v1/responses'}, {auth:'Bearer second'},
    {customHeaders:{'OpenAI-Project':'another'}}, {route:{...admitted,provider:'other'}},
    {route:{...admitted,id:'other'}}, {route:{...admitted,api:'other'}},
    {payload:{...base,instructions:'new instructions'}}, {payload:{...base,tools:[{type:'function'}]}},
    {payload:{...base,input:[{role:'user',content:'new problem'}]}}]) {
    const f=fixture();
    await f.send();
    assert.deepEqual((await f.send(options)).body,options.payload ?? base);
  }
  const f=fixture();
  await f.send({actualModel:'other-backend'});
  assert.deepEqual((await f.send()).body,base);
});

test('stateful, foreign-model or externally signed payloads pass through untouched',async () => {
  for(const options of [{payload:{...base,previous_response_id:'previous'}}, {payload:{...base,store:true}},
    {payload:{...base,conversation:'other'}}, {payload:{...base,model:'alias'}},
    {payload:{...base,include:[]}}, {customHeaders:{'content-digest':'fixture'}}]) {
    const f=fixture();
    await f.send(options);
    const retry=await f.send(options);
    assert.deepEqual(retry.body,options.payload ?? base);
    assert.ok(retry.headers.has('content-length'));
  }
});


test('an auxiliary request cannot obtain or consume the foreground retry; a new turn starts clean',async () => {
  const f=fixture();
  await f.send({blocks:[signed('rs_foreground')]});
  assert.deepEqual((await f.send({sessionId:'summarize'})).body,base);
  const replay=await f.send({blocks:[signed('rs_last')],retry:false});
  assert.equal(replay.body.input.at(-1).id,'rs_foreground');
  assert.deepEqual((await f.send()).body,base);
});

test('a draft seen only in output_item.added and a redirected response cannot supply replay items',async () => {
  for(const options of [{deliverDone:false},{redirected:true}]) {
    const f=fixture();
    await f.send(options);
    assert.deepEqual((await f.send()).body,base);
  }
});

test('every subsequent generation checks permission regardless of model API, retry event, or session ID',async () => {
  for (const api of ['openai-responses','openai-codex-responses','openai-completions','anthropic-messages']) {
    for (const retry of [false,true]) {
      const model = {...admitted,api};
      let checks = 0;
      const f = fixture(model, async () => { checks++; throw Error('stop'); });
      await f.send({route:model, retry, reason:retry ? 'error' : 'toolUse'});
      assert.equal(checks,0);
      await assert.rejects(f.send({route:model, sessionId:'auxiliary'}),/stop/);
      await assert.rejects(f.send({route:model}),/stop/);
      assert.equal(checks,2);
    }
  }
});

test('early compaction uses the first grant and reports its private request separately',async () => {
  const metered = [];
  let checks = 0;
  const f = fixture(admitted, async () => { checks++; }, usage => metered.push(usage));
  await f.send({sessionId:'auxiliary'});
  assert.equal(checks,0);
  assert.deepEqual(metered,[{totalTokens:12}]);
  await f.send();
  assert.equal(checks,1);
  assert.equal(metered.length,1);
  await f.send({sessionId:'auxiliary'});
  assert.equal(checks,2);
  assert.deepEqual(metered,[{totalTokens:12},{totalTokens:12}]);
});

test('a repeated HTTP POST within one generation needs a fresh grant',async () => {
  const model = {...admitted,api:'openai-completions'};
  let permitted = true, checks = 0;
  const f = fixture(model, async () => { checks++; if (!permitted) throw Error('stop'); });
  const url = 'https://fixture.invalid/v1/chat/completions';
  const calls = [];
  const hooks = await f.session.agent.streamFunction(model,{}, {sessionId:f.session.sessionId,
    fetch:async (input,init) => { calls.push(init?.method ?? input.method); return {}; }});
  await hooks.fetch(url,{method:'POST'});
  await hooks.fetch(url,{method:'GET'});
  assert.equal(checks,0);
  const request = new Request(url,{method:'POST'});
  await hooks.fetch(request);
  permitted = false;
  await assert.rejects(hooks.fetch(request),/stop/);
  assert.deepEqual(calls,['POST','GET','POST']);
  assert.equal(checks,2);
});

test('item attribution follows the last HTTP request and response ID in a generation',async () => {
  const url = 'https://fixture.invalid/v1/responses';
  const init = {method:'POST',headers:{authorization:'Bearer fixture','content-type':'application/json',
    'content-length':String(Buffer.byteLength(JSON.stringify(base)))},body:JSON.stringify(base)};
  for (const newPost of [false,true]) {
    const f = fixture();
    const hooks = await f.session.agent.streamFunction(admitted,{}, {sessionId:f.session.sessionId,fetch:async () => ({})});
    await hooks.fetch(url,init);
    const created = id => hooks.onProviderStreamEvent({type:'response.created',response:{id,model:admitted.id}},admitted);
    const done = id => hooks.onProviderStreamEvent({type:'response.output_item.done',
      item:JSON.parse(signed(id).thinkingSignature)},admitted);
    await created('first');
    await done('rs_first');
    if (newPost) await hooks.fetch(url,init);
    // A second HTTP stream can even use the same response ID in a fixture.
    const last = newPost ? 'first' : 'second';
    await created(last);
    await done('rs_last');
    f.notify({type:'message_end',message:{role:'assistant',provider:admitted.provider,api:admitted.api,
      model:admitted.id,responseId:last,stopReason:'error'}});
    f.notify({type:'auto_retry_start'});
    const replay = await f.send({retry:false,reason:'stop'});
    assert.deepEqual(replay.body.input.map(x => x.id).filter(Boolean), ['rs_last']);
  }
});
