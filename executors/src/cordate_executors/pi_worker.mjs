// Pi owns model calls and private sessions. Python confirms launch and authorizes research tools.
import { createInterface } from 'node:readline';
import { publicOutput } from './pi_output.mjs';
import { enableReasoningRetry } from './pi_retry.mjs';
import { basename, join, resolve } from 'node:path';
import { existsSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

const modules = join(resolve(process.argv[2]), 'node_modules');
const catalogOnly = process.argv[3] === 'models';
const checkOnly = process.argv[3] === 'check-install';
const qualified = model => model.provider + '/' + model.id;
const supportsTemperature = model =>
  ['openai-completions','openai-responses','azure-openai-responses'].includes(model.api);
const send = message => process.stdout.write(JSON.stringify(message) + '\n');
class WorkerError extends Error {}

// Built-in coding tools of the pinned Pi 1.5.2 SDK. Host mode enables these
// alongside Cordate's scoped tools. `powershell` is a known built-in too, so
// validation tolerates it as an extra native tool without enabling it on
// every platform.
const HOST_TOOLS = ['read', 'bash', 'edit', 'write', 'grep', 'find', 'ls'];
const HOST_NATIVE_TOOLS = new Set([...HOST_TOOLS, 'powershell']);

async function loadResources(sdk, cwd, agentDir, settingsManager, goal, instructions) {
  const goalExtension = join(modules, '@kky42/pi-goal/index.ts');
  const loader = new sdk.DefaultResourceLoader({cwd, agentDir, settingsManager,
    noExtensions:true, noSkills:true, noPromptTemplates:true, noContextFiles:true, noThemes:true,
    additionalExtensionPaths:goal ? [goalExtension] : [],
    systemPrompt:instructions || 'Work on the research instructions using the tools provided.'});
  await loader.reload();
  return loader;
}

async function run(sdk, runtime, models, channel, cwd) {
  const next = () => channel.next();
  const send = event => channel.send(event);
  const spec = await next();
  const exact = models.filter(m => qualified(m) === spec.model);
  const matches = exact.length ? exact : models.filter(m => m.id === spec.model);
  if (matches.length !== 1 || spec.source !== 'pi:' + matches[0].provider)
    throw new WorkerError('pi_model_unavailable');
  const host = spec.environment === 'host';
  const model = {...matches[0]}, goal = spec.mode === 'goal';
  if (spec.temperature !== undefined) {
    if (!supportsTemperature(model)) throw new WorkerError('pi_temperature_unsupported');
    model.samplingParams = {...model.samplingParams, temperature:spec.temperature};
  }
  const official = {openai:['https://api.openai.com/v1'], anthropic:['https://api.anthropic.com','https://api.anthropic.com/v1'],
    deepseek:['https://api.deepseek.com','https://api.deepseek.com/v1']};
  const endpoint = model.baseUrl?.replace(/\/$/,'');
  const priceSource = official[model.provider]?.includes(endpoint) ? 'pi-official:' + model.provider : null;
  const agentDir = join(cwd, 'pi-agent');
  const settingsManager = sdk.SettingsManager.inMemory();
  const loader = await loadResources(sdk, cwd, agentDir, settingsManager, goal, spec.system_prompt);

  const sessionDir = join(cwd, 'pi-sessions');
  let manager;
  if (spec.session.action === 'resume') {
    const name = spec.session.id;
    if (typeof name !== 'string' || basename(name) !== name || !name.endsWith('.jsonl') ||
        !existsSync(join(sessionDir,name))) throw new WorkerError('pi_session_missing');
    manager = sdk.SessionManager.open(join(sessionDir,name), sessionDir, cwd);
  } else {
    manager = sdk.SessionManager.create(cwd, sessionDir);
  }
  // Parallel tools and request checkpoints share one request/reply channel.
  let calls = Promise.resolve();
  const requestOwner = message => {
    const result = calls.then(() => { send(message); return next(); });
    calls = result.catch(() => {});
    return result;
  };
  const tools = spec.tools.map(d => ({name:d.wire_name, label:d.name, description:d.description || '',
    parameters:d.input_schema, async execute(call, args) {
      const reply = await requestOwner({type:'tool', name:d.id || d.name, call, args});
      if (reply.call !== call) throw new WorkerError('pi_protocol');
      return {content:[{type:'text',text:JSON.stringify(reply.value)}], details:{}};
    }}));
  const required = [...tools.map(t => t.name), ...(goal ? ['update_goal'] : [])];
  const selected = [...new Set([...required, ...(host ? HOST_TOOLS : [])])];
  const {session, extensionsResult, modelFallbackMessage} = await sdk.createAgentSession({cwd, agentDir,
    modelRuntime:runtime, model, settingsManager, resourceLoader:loader, sessionManager:manager,
    customTools:tools, tools:selected, thinkingLevel:spec.reasoning_effort || undefined});
  channel.session = session;
  const output = publicOutput(send);
  try {
    await session.bindExtensions({mode:'json',commandContextActions:{waitForIdle:() => session.waitForIdle()}});
    const active = session.getActiveToolNames();
    const activeSet = new Set(active), selectedSet = new Set(selected);
    // Isolated runs must expose exactly the selected Cordate/goal tools. Host
    // runs may additionally expose native Pi built-in tools, but every
    // Cordate tool and the expected goal tool must still be active.
    const toolsConfigured = active.length === activeSet.size &&
      selected.every(name => activeSet.has(name)) &&
      active.every(name => selectedSet.has(name) || (host && HOST_NATIVE_TOOLS.has(name)));
    if (extensionsResult.errors.length || modelFallbackMessage || qualified(session.model) !== qualified(model) ||
        (spec.reasoning_effort && session.thinkingLevel !== spec.reasoning_effort) ||
        !toolsConfigured)
      throw new WorkerError('pi_session_configuration');

    enableReasoningRetry(session, model, async () => {
      const reply = await requestOwner({type:'request_ready'});
      if (reply.type !== 'request_allowed') throw new WorkerError('pi_protocol');
    }, usage => send({type:'auxiliary_usage', usage, priceSource}));
    send({type:'ready',session_id:basename(manager.getSessionFile())});
    if ((await next()).type !== 'start') throw new WorkerError('pi_protocol');
    let reason, goalStatus;
    session.subscribe(event => {
      if (event.type === 'tool_execution_end' && event.toolName === 'update_goal' && !event.isError)
        goalStatus = event.result?.details?.goal?.status;
      if (event.type === 'message_update' && event.message.role === 'assistant' &&
          event.assistantMessageEvent.type === 'text_delta') {
        output.delta(event.assistantMessageEvent.delta);
        return;
      }
      if (event.type !== 'message_end' || event.message.role !== 'assistant') return;
      const message = event.message;
      reason = {stop:'completed',length:'limit',aborted:'stopped',error:'failed'}[message.stopReason];
      output.finish(message.content.filter(x => x.type === 'text').map(x => x.text).join(''),
        {usage:message.usage, priceSource, reason});
    });
    if (goal) {
      // The native objective has an 8,000-character limit. Keep the full
      // scoped input in the same session before the goal starts its first turn.
      await session.sendCustomMessage({customType:'research-task',content:spec.prompt,display:true});
      if (channel.stopped) throw new WorkerError('pi_channel_closed');
      await session.prompt('/goal Complete the current research task using its instructions and completion criteria.',
        {expandPromptTemplates:true});
    } else {
      await session.prompt(spec.prompt, {expandPromptTemplates:false});
    }
    await session.waitForIdle();
    let code;
    if (goal && goalStatus !== 'complete' && reason === 'completed') {
      reason = 'failed';
      code = goalStatus === 'blocked' ? 'pi_goal_blocked' : 'pi_goal_incomplete';
    }
    if (!reason || reason === 'failed') code ??= 'pi_execution_failed';
    send({type:'end',reason:reason || 'failed', code});
  } finally {
    output.dispose();
    session.dispose();
  }
}

// ModelRuntime and the SDK module cache are shared. SessionManager, instructions,
// tools, output and cancellation belong to the addressed execution.
async function serve(sdk, modelSnapshot, listModels) {
  const channels = new Map();
  for await (const line of createInterface({input:process.stdin,terminal:false})) {
    const msg = JSON.parse(line);
    if (msg.catalog) {
      try { send({id:msg.id,models:await listModels()}); }
      catch { send({id:msg.id,error:'pi_catalog_unavailable'}); }
      continue;
    }
    let channel = channels.get(msg.id);
    if (msg.open) {
      if (channel) throw new WorkerError('pi_protocol');
      let wake;
      const inbox = [];
      channel = {
        stopped:false,
        send(event) { send({id:msg.id,event}); },
        async next() {
          if (!inbox.length && !this.stopped) await new Promise(resolve => {wake=resolve;});
          if (this.stopped) throw new WorkerError('pi_channel_closed');
          return inbox.shift();
        },
        push(value) { inbox.push(value); wake?.(); },
        stop() { this.stopped=true; wake?.(); this.session?.abort().catch(()=>{}); }
      };
      channels.set(msg.id,channel);
      void (async () => {
        let code=0;
        try {
          const {runtime,models} = await modelSnapshot();
          await run(sdk,runtime,models,channel,msg.cwd);
        }
        catch (error) {
          code=channel.stopped ? -1 : 1;
          if (!channel.stopped) channel.send({type:'error',code:error instanceof WorkerError ? error.message : 'pi_worker_error'});
        } finally {
          channels.delete(msg.id);
          send({id:msg.id,closed:code});
        }
      })();
    } else if (msg.stop) channel?.stop();
    else if (channel) channel.push(msg.data);
  }
  // The controlling driver has gone away. No further tool grants are possible.
  process.exit(0);
}

async function main() {
  const sdk = await import(pathToFileURL(join(modules,'@earendil-works/pi-coding-agent/dist/index.js')));
  // Match Pi CLI's HTTPS proxy, idle timeout and paired undici fetch/dispatcher.
  // Only the machine's transport settings are read; session resources stay isolated.
  const network = await import(pathToFileURL(join(modules,'@earendil-works/pi-coding-agent/dist/core/http-dispatcher.js')));
  if (checkOnly) {
    const ai = await import(pathToFileURL(join(modules,'@earendil-works/pi-ai/dist/index.js')));
    if (typeof sdk.createAgentSession !== 'function' || typeof sdk.ModelRuntime?.create !== 'function' ||
        typeof ai.getSupportedThinkingLevels !== 'function' || typeof network.applyHttpProxySettings !== 'function' ||
        typeof network.configureHttpDispatcher !== 'function') throw new WorkerError('pi_session_configuration');
    const loader = await loadResources(sdk, process.cwd(), sdk.getAgentDir(), sdk.SettingsManager.inMemory(), true);
    const {extensions, errors} = loader.getExtensions();
    if (errors.length || !extensions.some(ext => ext.tools.has('update_goal') && ext.commands.has('goal')))
      throw new WorkerError('pi_session_configuration');
    return;
  }
  const transportSettings = sdk.SettingsManager.create(process.cwd(), sdk.getAgentDir(), {projectTrusted:false});
  network.applyHttpProxySettings(transportSettings.getGlobalSettings().httpProxy);
  network.configureHttpDispatcher(transportSettings.getHttpIdleTimeoutMs());
  let loading;
  const modelSnapshot = () => {
    if (!loading) loading = (async () => {
      const runtime=await sdk.ModelRuntime.create({allowModelNetwork:false});
      return {runtime,models:await runtime.getAvailable()};
    })().finally(()=>{loading=undefined;});
    return loading;
  };
  const listModels = async () => {
    const {models}=await modelSnapshot();
    const {getSupportedThinkingLevels}=await import(pathToFileURL(join(modules,'@earendil-works/pi-ai/dist/index.js')));
    return models.map(m=>({id:qualified(m),levels:getSupportedThinkingLevels(m),supports_temperature:supportsTemperature(m)}));
  };
  if (catalogOnly) send(await listModels());
  else await serve(sdk,modelSnapshot,listModels);
}

try {
  await main();
} catch (error) {
  // Raw SDK diagnostics can include private paths, prompts or provider credentials.
  if (!catalogOnly && !checkOnly) send({type:'error', code:error instanceof WorkerError ? error.message : 'pi_worker_error'});
  process.exitCode = checkOnly ? 78 : 1;
} finally {
  if (!catalogOnly && !checkOnly) {
    process.stdin.destroy();
  }
}
