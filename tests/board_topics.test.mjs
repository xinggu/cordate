import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

test('newest activity orders topics and legacy replies follow their parent across pages',()=>{
  const node={};
  const context=vm.createContext({$:()=>node,pageButton:()=>{}});
  vm.runInContext(readFileSync(new URL('../src/cordate/web/static/boards.js',import.meta.url),'utf8'),context);
  const ref=(id,material='board')=>({material,id});
  const rows=[
    {id:'nested',reply_to:ref('reply')},
    {id:'external',thread_ref:ref('root','tasks')},
    {id:'untouched'},
    {id:'reply',reply_to:ref('root')},
    {id:'root'}
  ];
  const groups=[...context.groupBoardPosts('board',rows).values()];
  assert.equal(groups.length,3);
  assert.deepEqual(groups.map(g=>g.ref.material+'/'+g.ref.id),['board/root','tasks/root','board/untouched']);
  assert.equal(groups[0].root,rows[4]);
  assert.deepEqual(Array.from(groups[0].posts,r=>r.id),['nested','reply','root']);
  assert.equal(groups[1].root,null);
});
