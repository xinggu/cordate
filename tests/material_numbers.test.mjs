import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const context = vm.createContext({sessionStorage:{getItem:()=>null}});
vm.runInContext(readFileSync(new URL('../src/cordate/web/static/i18n.js',import.meta.url),'utf8'),context);
vm.runInContext(readFileSync(new URL('../src/cordate/web/static/client.js',import.meta.url),'utf8'),context);
const codec = vm.runInContext('materialJSON',context);

test('material JSON keeps integer tokens, literal strings and quoted object keys distinct', () => {
  const count = '1'+'0'.repeat(399)+'1';
  const text = '{"i123":{"with\\"quote":['+count+',-'+count+',"i'+count+'","s","",true,null]},'+
    '"__proto__":{"nested":9007199254740991},"escaped":"\\u0069\\u0031","float":1.25}';
  const parsed = codec.parse(text);
  assert.equal(typeof parsed.i123['with"quote'][0],'bigint');
  assert.equal(parsed.i123['with"quote'][0],BigInt(count));
  assert.equal(parsed.i123['with"quote'][2],'i'+count);
  assert.equal(parsed['__proto__'].nested,Number.MAX_SAFE_INTEGER);
  assert.equal(parsed.escaped,'i1');
  const encoded = codec.stringify(parsed,2);
  assert(encoded.includes('\n      '+count+','));
  assert.deepEqual(codec.parse(encoded),parsed);
  assert.throws(()=>codec.parse('{'+count+':1}'));
  assert.throws(()=>codec.stringify({n:Infinity}));
});

test('large finite floats round-trip as floats rather than rounded integer tokens', () => {
  const value = codec.parse('{"count":1000000000000000100,"measurement":1.0000000000000001e18}');
  const encoded = codec.stringify(value);
  assert.equal(typeof value.count,'bigint');
  assert.equal(typeof value.measurement,'number');
  assert.match(encoded,/"measurement":1\.0000000000000001e\+18/);
  assert.deepEqual(codec.parse(encoded),value);
});
