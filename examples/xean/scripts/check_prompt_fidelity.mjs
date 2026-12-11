/** Verify rendered system instructions against the vendored, pinned upstream TS.
 * Uses Node's type stripper and an isolated VM. Schema stubs do not validate
 * payloads; this check compares upstream prompt construction only.
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { stripTypeScriptTypes } from 'node:module';
import { Script } from 'node:vm';
import { isDeepStrictEqual } from 'node:util';

const root=resolve(dirname(fileURLToPath(import.meta.url)), '..');
const original=readFileSync(resolve(root, 'assets/upstream/src/policy/prompts.ts'),'utf8');
const compiled=stripTypeScriptTypes(original)
  .replace(/^import[\s\S]*?from\s+["'][^"']+["'];\s*/gm,'')
  .replace(/\bexport\s+/g,'');
const schema={parse:value=>value};
const context={
  isDeepStrictEqual,
  submissionTools:{explorer:'submit_notes',coordinator:'submit_coordination',verifier:'submit_verdict',statement:'submit_statement',proof:'submit_proof'},
  explorerResultFor:()=>schema, coordinatorResultFor:()=>schema,
  verdictsFor:()=>schema, statementsFor:()=>schema,
  reconstructionResultFor:()=>schema, sourceVerdictsFor:()=>schema,
  proofSchema:schema,
  noteIdAfter:(count,position)=>`n${count+position+1}`,
  pick:(notes,id)=>notes.find(note=>note.id===id),
  supportClosure:()=>[],
};
const run=`
const task={problem:'p',completionCriteria:'c'};
const note={id:'n1',text:'x',summary:'s',support:[],verdicts:[],verified:false,dead:false};
const input={task,notes:[note],support:[],verify:[]};
const statement={statements:[{note:'n1',statement:'x'}]};
result={
 explorer:explorerCall({...input,explorerGuidance:''}).system,
 coordinator:coordinatorCall(input).system,
 coordinator_verify_on_solution:coordinatorCall({...input,verifyOnSolution:true}).system,
 verifier:verifierCall('source',input,['n1']).system,
 statement:statementCall(input).system,
 proof:proofCall(input,statement).system,
 reconstruction:reconstructionCall(input,statement,'p').system
};`;
new Script(compiled+'\n'+run).runInNewContext(context,{timeout:1000});
for(const [name,expected] of Object.entries(context.result)){
 const actual=readFileSync(resolve(root, 'prompts',name+'.md'),'utf8');
 if(actual!==expected) throw new Error(`Upstream prompt mismatch: ${name}`);
}
console.log(JSON.stringify({verified_system_prompts:Object.keys(context.result),commit:'26669ebb071f8fc13e8a51f66a474d7ce9af387a',equal:true},null,2));
