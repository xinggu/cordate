import {createHash} from 'node:crypto';

const responsesApis = new Set(['openai-responses', 'openai-codex-responses']);

function completedItem(item) {
  if (item?.type !== 'reasoning' || typeof item.id !== 'string' || !item.id ||
      typeof item.encrypted_content !== 'string' || !item.encrypted_content ||
      (item.status != null && item.status !== 'completed') || !Array.isArray(item.summary) ||
      !item.summary.every(part => part?.type === 'summary_text' && typeof part.text === 'string')) return;
  return {type:'reasoning', id:item.id, encrypted_content:item.encrypted_content,
    summary:item.summary.map(({type,text}) => ({type,text})),
    ...(item.status === 'completed' ? {status:'completed'} : {})};
}

function retryBody(body, items, modelId) {
  let payload;
  try { payload = JSON.parse(body); } catch { return; }
  if (payload?.model !== modelId || payload.store !== false || payload.stream !== true ||
      payload.previous_response_id != null || payload.conversation != null || !Array.isArray(payload.input) ||
      !Array.isArray(payload.include) || !payload.include.includes('reasoning.encrypted_content')) return;
  const existing = new Set(payload.input.map(item => item?.id));
  const additional = Array.from(items.values()).filter(item => !existing.has(item.id));
  if (additional.length) return JSON.stringify({...payload, input:[...payload.input,...additional]});
}

// Keep state only for this worker's automatic retries. Pi owns the retry decision,
// backoff, metering, tool execution and its unmodified session history.
export function enableReasoningRetry(session, admitted, authorizeNextRequest, reportAuxiliaryUsage) {
  const canReplay = responsesApis.has(admitted.api) && admitted.reasoning !== false;
  const priorStream = session.agent.streamFunction;
  const retained = new Map();
  let requestKey, current, retryScheduled = false, started = false;

  session.agent.streamFunction = async function(model, context, options = {}) {
    // The runner already granted the first model call when it started this worker.
    if (started) await authorizeNextRequest();
    started = true;
    const foreground = options.sessionId === session.sessionId;
    const retry = foreground && retryScheduled;
    const capture = foreground && canReplay && model.api === admitted.api && model.provider === admitted.provider && model.id === admitted.id;
    const attempt = {completed:new Map()};
    if (foreground) {
      retryScheduled = false;
      current = attempt;
      if (!retry) requestKey = undefined;
      if (!retry || !capture) retained.clear();
    }
    let posted = false;
    const originalFetch = options.fetch ?? globalThis.fetch;
    const streamOptions = {...options,
      async fetch(input, init) {
        const method = init?.method ?? input?.method;
        if (method?.toUpperCase() !== 'POST') return originalFetch(input,init);
        if (posted) await authorizeNextRequest();
        posted = true;
        // HTTP only: leave WebSocket continuation, encoded bodies and signed HTTP
        // requests to the SDK. The original fetch keeps Pi's own dispatcher.
        if (!capture || current !== attempt) return originalFetch(input,init);
        attempt.key = undefined;
        attempt.responseId = undefined;
        attempt.completed.clear();
        attempt.matched = false;
        const address = input instanceof URL ? input.href : input;
        if (typeof address !== 'string' || typeof init?.body !== 'string' ||
            !URL.canParse(address) || !new URL(address).pathname.endsWith('/responses')) {
          retained.clear();
          return originalFetch(input,init);
        }
        const headers = new Headers(init.headers);
        if (!headers.get('authorization')?.startsWith('Bearer ') || headers.has('content-encoding') ||
            headers.has('content-digest') || headers.has('content-md5') || headers.has('digest') || headers.has('signature') || headers.has('signature-input')) {
          retained.clear();
          return originalFetch(input,init);
        }
        // Compare the original wire request, including resolved credentials, endpoint,
        // tools, instructions, and full input. Only its digest stays in memory.
        const key = createHash('sha256').update(JSON.stringify([address, [...headers]]))
          .update('\0').update(init.body).digest('hex');
        if (key !== requestKey) retained.clear();
        requestKey = key;
        attempt.key = key;
        attempt.matched = true;
        if (retry && retained.size) {
          const body = retryBody(init.body, retained, admitted.id);
          if (body) {
            headers.delete('content-length');
            init = {...init,headers,body,redirect:'error'};
          }
        }
        const response = await originalFetch(input,init);
        if (response?.redirected) attempt.matched = false;
        return response;
      },
      onProviderStreamEvent(event, route) {
        if (attempt.matched && current === attempt) {
          if (route?.api !== admitted.api || route.provider !== admitted.provider || route.id !== admitted.id ||
              (event.response?.model && event.response.model !== admitted.id)) {
            attempt.matched = false;
          } else if (event.type === 'response.created') {
            if (attempt.responseId !== event.response?.id) attempt.completed.clear();
            attempt.responseId = event.response?.id;
          } else if (attempt.responseId && event.type === 'response.output_item.done') {
            const item = completedItem(event.item);
            if (item && !attempt.completed.has(item.id)) attempt.completed.set(item.id,item);
          }
        }
        return options.onProviderStreamEvent?.(event,route);
      },
    };
    if (foreground) return priorStream.call(this, model, context, streamOptions);
    // Pi's private compaction uses a different routing session ID and never
    // emits a foreground message_end. Observe each result without consuming its events.
    try {
      const stream = await priorStream.call(this, model, context, streamOptions);
      void stream.result().then(message => reportAuxiliaryUsage(message?.usage), () => reportAuxiliaryUsage());
      return stream;
    } catch (error) {
      reportAuxiliaryUsage();
      throw error;
    }
  };

  session.subscribe(event => {
    if (event.type === 'auto_retry_start') {
      retryScheduled = true;
      return;
    }
    if (event.type === 'auto_retry_end' && !event.success) {
      retryScheduled = false;
      requestKey = undefined;
      retained.clear();
      return;
    }
    if (event.type !== 'message_end' || event.message.role !== 'assistant') return;
    const m = event.message;
    if (!current) return;
    const attempt = current;
    current = undefined;
    if (!attempt.matched || !attempt.key || m.stopReason !== 'error' ||
        m.api !== admitted.api || m.provider !== admitted.provider || m.model !== admitted.id ||
        (m.responseModel != null && m.responseModel !== admitted.id)) {
      retained.clear();
      requestKey = undefined;
      return;
    }
    // A pre-header failure may retry earlier retained items, but contributes none.
    if (!attempt.responseId || m.responseId !== attempt.responseId) return;
    for (const item of attempt.completed.values()) {
      if (!retained.has(item.id)) retained.set(item.id,item);
    }
  });
}
