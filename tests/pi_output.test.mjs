import assert from 'node:assert/strict';
import {setTimeout as delay} from 'node:timers/promises';
import test from 'node:test';
import {publicOutput} from '../executors/src/cordate_executors/pi_output.mjs';

function capture() {
  const events = [];
  return {events, output:publicOutput(event => events.push(event))};
}

test('batches public text and confirms a matching final answer once', () => {
  const {events, output} = capture();
  for (const part of ['一', '个', '解']) output.delta(part);
  assert.equal(events.length, 0);
  output.finish('一个解', {reason:'completed'});
  assert.deepEqual(events, [
    {type:'text_delta', text:'一个解'},
    {type:'message', streamed:true, reason:'completed'},
  ]);
});

test('holds an incomplete character between live flushes and across frame boundaries', async () => {
  const {events, output} = capture();
  output.delta('甲\uD83D');
  await delay(200);
  assert.deepEqual(events, [{type:'text_delta', text:'甲'}]);
  const tail = '乙'.repeat(16383) + '🙂丙';
  output.delta('\uDE42' + tail);
  output.finish('甲🙂' + tail, {reason:'completed'});
  const parts = events.filter(event => event.type === 'text_delta');
  assert(parts.every(event => event.text.isWellFormed() && event.text.length <= 16384));
  assert.equal(parts.map(event => event.text).join(''), '甲🙂' + tail);
  const second = capture();
  const boundary = 'Z'.repeat(16383) + '🙂';
  second.output.finish(boundary, {reason:'completed'});
  assert.deepEqual(second.events.map(e => e.text).filter(Boolean), ['Z'.repeat(16383), '🙂']);
  assert.equal(second.events.at(-1).chunked, true);
});

test('corrections, successful empty answers and failed drafts remain distinct', () => {
  const {events, output} = capture();
  for (const [reason, final] of [['completed','fixed'], ['completed',''], ['failed',''], ['stopped','']]) {
    output.delta('draft');
    output.finish(final, {reason});
  }
  assert.deepEqual(events.filter(e => e.type === 'message'), [
    {type:'message', text:'fixed', reason:'completed'},
    {type:'message', text:'', reason:'completed'},
    {type:'message', streamed:true, reason:'failed'},
    {type:'message', streamed:true, reason:'stopped'},
  ]);
});

test('disposing a session clears its pending public flush', async () => {
  const {events, output} = capture();
  output.delta('draft');
  output.dispose();
  await delay(200);
  assert.equal(events.length, 0);
});
