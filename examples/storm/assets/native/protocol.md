# STORM native research protocol

This configuration expresses the scientific workflow with the framework's files, roles, task triggers and shared state. There is no STORM engine, Python coordinator, citation manager, retrieval database or separate display layer. Use state.describe for the exact schemas and state.get/query for research materials. Sources, questions, interviews, outlines, sections and final reports are ordinary records displayed by the framework's own web interface.

## Data and permissions

- coordinator writes tasks, imported/retrieved sources, retrieval observations, feedback, final articles and campaign state. It cannot write scientific results in place of another role.
- Scientific roles read only their bound work_items record and their own authored results. Coordinator owns the full shared literature library; scientific roles read its provenance metadata only. The task input_text contains the necessary prior scientific content selected by coordinator; provenance input_refs stays in state but is hidden from the worker. They cannot inspect other perspectives' conversations or downstream drafts through state.get/query. They append results and complete only their bound task.
- Read the task's input_text, evidence_text and ordered source_refs first. evidence_text contains precisely the acquired excerpts selected for this call. Do not seek other perspectives' evidence in the shared library or use metadata as if it were an inspected source. Missing evidence produces a limitation or a new coordinator retrieval task, not fabricated support. Coordinator must preserve scientific content faithfully when preparing input_text; record permissions cannot determine whether an arbitrary sentence belongs to the intended conversation.
- task_ref, input_refs, source_refs, section_refs and article references use actual {material,id} values. The framework checks record existence and read authority. It does not prove that a source supports a sentence, or that a reference points to the scientifically intended material. Roles must verify those meanings.
- The public author.role_id is assigned by the framework. A coordinator checks that each scientific result was created by the assigned role and names its actual task. A self-declared string in a result cannot replace that provenance.

## Scientific result procedure

Read the bound task and exact inputs. Query for a committed results record with that task_ref and your trusted role before producing a duplicate. If a usable result already exists, check it and finish the bound task; do not manufacture another result only because a former worker exited.

Append results with task_ref, a complete nonempty output, and source_refs in the order used by the output. Optional items contains actual parsed perspectives, questions, queries or headings; optional stop_interview records a deliberate end of questioning. Then set only the bound work_items status to done and include the result reference in evidence_refs. A failed worker or incomplete scientific answer leaves the task pending. A confirmed exit permits the framework's next round; no case-specific restart controller exists.

Only committed writes are research state. Unknown writes retain the original operation identity and must be resolved by the existing tool/host mechanism; a model must not retry them under a new identity. No task completion, worker exit or successful HTTP response proves a scientific claim.

## Evidence and citations

Each sources record contains an actual acquired excerpt, its real URL or supplied material identifier, and its origin. A search snippet is not the full article. Preserve authorship/date/limitations when known; never invent them. Default corpus entries are synthetic teaching examples and must stay marked as such.

For each draft, source_refs is its ordered citation map: [1] means source_refs[0]. During assembly, resolve every local reference to the real source record, select a final reference_refs ordering, and rewrite display numbers consistently. Numeric labels are only presentation; the native record reference is the research provenance. Do not assign a reference number to an absent or unreadable source, and do not bind a new URL merely because the model mentioned it. When a paragraph has no supporting excerpt, qualify or remove it and record the limitation.

The section writer checks support while writing; the coordinator checks mappings and missing support before finalizing. Lead and polish roles keep the supplied mapping intact and identify unresolved conflicts. These are scientific role instructions, not a deterministic citation-validity program. The shared state protects identities and references, not the truth of prose.

## Limits and failure

A genuine empty search is outcome=empty. An unconfigured service, malformed response or HTTP failure is outcome=error and is not negative literature evidence. Without relevant sources, use the original inability-to-answer response and mark the research no_evidence; do not publish a source-backed article or complete the project. A user can supply more materials or repair the external service; coordinator records a new attempt linked to the same query result and preserves earlier observations.

The task plan is controlled by the configured roles and the current research settings. Do not restore the old resume counter, operation ledger, private Python cache or source display application.

Lead and duplicate-removal stages independently receive the same original assembled body. A new lead is never an input to polisher. The final article combines that lead with the resulting body. The default source values are max_perspectives=3 specialized personas plus the basic writer, max_turns=3, max_search_queries=3, search_top_k=3, retrieve_top_k=3 and remove_duplicate=false.
