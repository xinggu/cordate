import {writeFile, rename} from 'node:fs/promises';

// These are separate Harness contributions: deployment instructions are
// literal system text, and required context is admitted as a user message.
export const inject = ['systemPrompt', 'sessions'];
export function apply(ctx, config) {
  if (config.instructions) {
    ctx.systemPrompt.section({name:'cordate-role', order:100, interpolate:false, text:config.instructions});
  }
  if (config.task) {
    ctx.systemPrompt.context({name:'cordate-task', order:100, required:true, interpolate:false, text:config.task});
  }
  if (config.checkpoint) {
    ctx.on('session/event', async (session, event) => {
      if (event.type !== 'turn/end') return;
      const receipt = {session:session.id, seq:event.seq, saved:false};
      try {
        await ctx.sessions.flush(session);
        receipt.saved = true;
      } catch {
        // Python reports the failed native checkpoint at the execution boundary.
      }
      const pending = config.checkpoint + '.' + event.seq;
      await writeFile(pending, JSON.stringify(receipt), {mode:0o600});
      await rename(pending, config.checkpoint);
    });
  }
}
