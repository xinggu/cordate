// Stream only SDK text deltas. Keep protocol frames below the Python pipe's
// line limit even when the final provider snapshot arrives in one large block.
const FRAME_CHARS = 16 * 1024;
const FLUSH_MS = 120;

function sendPieces(type, text, send) {
  for (let start = 0; start < text.length;) {
    let end = Math.min(start + FRAME_CHARS, text.length);
    if (end < text.length && text.codePointAt(end - 1) > 0xffff) end--;
    send({type, text:text.slice(start,end)});
    start = end;
  }
}

export function publicOutput(send) {
  let buffered = '', emitted = '', timer;
  function flush(final) {
    clearTimeout(timer);
    timer = undefined;
    // A JSON delta may end between the UTF-16 halves of a character.
    let end = buffered.length;
    const last = buffered.charCodeAt(end - 1);
    if (!final && last >= 0xd800 && last <= 0xdbff) end--;
    const text = buffered.slice(0,end).toWellFormed();
    buffered = buffered.slice(end);
    sendPieces('text_delta', text, send);
    emitted += text;
  }
  return {
    delta(text) {
      if (!text) return;
      buffered += text;
      if (buffered.length >= FRAME_CHARS) flush(false);
      else timer ??= setTimeout(() => flush(false), FLUSH_MS);
    },
    finish(text, metadata) {
      flush(true);
      text = text.toWellFormed();
      if (!text && (metadata.reason === 'failed' || metadata.reason === 'stopped')) text = emitted;
      if (text && text === emitted) {
        send({type:'message', streamed:true, ...metadata});
      } else if (text.length > FRAME_CHARS) {
        sendPieces('message_part', text, send);
        send({type:'message', chunked:true, ...metadata});
      } else {
        send({type:'message', text, ...metadata});
      }
      emitted = '';
    },
    dispose() {
      clearTimeout(timer);
    },
  };
}
