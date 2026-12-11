// The SDK routes model turns by session ID. Bind trusted instructions and credentials
// to that same ID before creating the agent, and retire them after the run settles.
import {createServer} from 'node:http';
import {createHash} from 'node:crypto';
import {writeFile, rename} from 'node:fs/promises';

export const inject = ['systemPrompt','sessions','agents','tools'];
export function apply(ctx, config) {
  const bindings = new Map();
  const binding = agent => {
    const value = bindings.get(agent?.session?.id);
    if (!value) throw new Error('Missing Cordate execution binding');
    return value;
  };
  ctx.systemPrompt.section({name:'cordate-role',order:100,interpolate:false,
    text:({agent}) => agent ? binding(agent).instructions : ''});
  if (config.goal) ctx.systemPrompt.context({name:'cordate-task',order:100,required:true,interpolate:false,
    text:({agent}) => agent ? binding(agent).task : ''});

  function bindTools(agent, value) {
    for (const tool of value.tools) {
      const raw = 'mcp__research__'+tool.name;
      let name = raw.replace(/[^A-Za-z0-9_-]/g,'_');
      if (name!==raw || name.length>64) name=name.slice(0,51)+'_'+createHash('sha256').update('research\0'+tool.name).digest('hex').slice(0,12);
      const dispose = agent.ctx.tools.register({name,description:tool.description,parameters:tool.inputSchema,
        output:{schema:{type:'object',properties:{content:{type:'array',items:{}},structuredContent:{}},required:['content']},
          render:(_args,result)=>result.content},
        async execute(args, exec) {
          if (binding(exec.agent)!==value || exec.agent!==agent) throw new Error('Execution binding changed');
          const res = await fetch(value.endpoint,{method:'POST',headers:value.headers,redirect:'error',signal:exec.signal,
            body:JSON.stringify({jsonrpc:'2.0',id:String(exec.callId),method:'tools/call',params:{name:tool.name,arguments:args}})});
          if (!res.ok) throw new Error('Research tool connection failed');
          const reply=await res.json();
          if (!reply.result || reply.result.isError) throw new Error(JSON.stringify(reply.result?.content || 'Research tool rejected'));
          return reply.result;
        }});
      value.disposers.push(dispose);
    }
  }
  ctx.on('agent/created',({agent})=>{
    const value=bindings.get(agent.session.id);
    if (value) bindTools(agent,value);
  });
  ctx.on('session/event', async (session,event)=>{
    const target=bindings.get(session.id)?.checkpoint;
    if (!target || event.type!=='turn/end') return;
    const receipt={session:session.id,seq:event.seq,saved:false};
    try { await ctx.sessions.flush(session); receipt.saved=true; } catch {}
    const pending=target+'.'+event.seq;
    await writeFile(pending,JSON.stringify(receipt),{mode:0o600});
    await rename(pending,target);
  });

  const server=createServer(async (req,res)=>{
    try {
      if (req.method!=='POST' || req.headers.authorization!=='Bearer '+config.secret) {res.writeHead(403).end();return;}
      const chunks=[]; for await (const chunk of req) chunks.push(chunk);
      const {action,id,value}=JSON.parse(Buffer.concat(chunks).toString());
      const agent=ctx.agents.get(id);
      if (action==='bind') {
        if (bindings.has(id)) throw new Error('Session in use');
        value.disposers=[];
        bindings.set(id,value);
        try {
          if (agent) bindTools(agent,value);
        } catch (error) {
          for (const dispose of value.disposers) dispose();
          bindings.delete(id);
          throw error;
        }
      } else if (action==='release') {
        for (const dispose of bindings.get(id)?.disposers || []) dispose();
        bindings.delete(id);
      } else if (action==='cancel') {
        if (bindings.has(id) && agent) agent.cancel({kind:'user'});
      } else throw new Error('Invalid control operation');
      res.end('{}');
    } catch {res.writeHead(409).end();}
  });
  server.listen(0,'127.0.0.1',async ()=>{
    const pending=config.address+'.tmp';
    await writeFile(pending,JSON.stringify({port:server.address().port,pid:process.pid}),{mode:0o600});
    await rename(pending,config.address);
  });
  ctx.effect(()=>()=>server.close());
}
