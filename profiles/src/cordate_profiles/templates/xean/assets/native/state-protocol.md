# Native Xean state protocol

Use state.describe for exact schemas. All scientific material uses the framework state service; there are no project-specific persistence or submission tools.

- notes: graph nodes hold mathematical text, summary, kind and support_refs. support_refs is the complete dependency source; graph edges are optional indexes and are not generated automatically. Dependency edges point from dependent note to premise. Incoming dependence can be found by state.query where={"domain.support_refs":{"contains":{"material":"notes","id":"actual-id"}}}; use .id/.material fields or eq to filter a single record_ref, rather than treating it as a query-operator object. Core IDs replace upstream n1/n2 counters.
- facts: graph of adopted target entries. Only coordinator writes. Each adopted entry stores domain.proposal_ref pointing to its ordinary candidate record. The coordinator checks distinct authorship and the scientific evidence. Explorer can append a pending invalidation candidate with action=invalidate and target_ref; coordinator reviews it and applies the actual action using reason/evidence_refs before recording the candidate outcome.
- proposals: ordinary immutable list. Its ID identifies a verification attempt; domain.target_material/action/target_ref/candidate carry the requested scientific change. All outcomes require reason and real evidence_refs. The coordinator checks whether those references actually support the candidate; the core only validates permissions, schema, references and status constraints.
- review_tasks: coordinator-published source, correctness, requirements, statement or reconstruction work. Task roles read and finish only their own bound record.
- checks: append-only authored scientific reports. The coordinator checks trusted author.role_id, candidate_ref, task_ref and note_ref, not a self-declared kind alone.
- proof_tasks: statement-only blind packet. The proof role sees only its bound targets and premises; it cannot read candidate provenance, original notes, reports or other packets.
- proofs: independently generated proof. Its existence does not imply correctness; reconstruction judges it.
- filings: faithful index summaries for notes that lack one. Filing does not imply verification.
- review_feedback: append-only feedback grouped by proposal attempt. The coordinator writes record_type=message with entry.thread_ref and domain.proposal_ref set to that same proposals record. Keep each feedback record’s own ID for status_note.evidence_refs; other ordinary list records use record_type=item, graph records node/edge.
- campaign: only coordinator writes an accepted result after required reviews, adopted fact and current dependencies agree.

Bodies are immutable. A correction is a new note/proposal or a permitted native replace/invalidate operation, never a private rewritten notebook. Graph querying, references, author identity, pagination, permissions and operation receipts belong to the framework.

All role sessions start fresh. A committed scientific write is evidence of that write; a worker lifecycle event alone is never a scientific verdict. Failed workers can continue on a pending task after confirmed exit. The same call/operation must be resolved if its commit receipt is unknown.

Scientific decisions are prompt-level role judgments: verifier obligations, same-attempt four-check acceptance, dependency validity and corrective re-proving. The framework enforces identities, material/record/field permissions, ordinary record references, required reasons/evidence and execution lifecycle; it does not claim that those judgments are a deterministic acceptance program.

This multi-stage verification protocol grants read/write only; the framework also supports native propose permission for direct admission workflows. Candidate creation uses state.append; outcome uses state.set_status(reason,evidence_refs). Runtime and peers check configured model/source admission before scientific execution. Self-review prevention, exact content adoption, one scientific outcome per candidate and matching feedback are coordinator rules; no specialized approval state machine or compatibility API runs. Same-operation retries remain deduplicated by the generic state service.


## Upstream search sequencing and exact input

search_runs fixes the original problem, completion criteria, default 10 exploration turns and verify_on_solution policy. coordinator alone publishes one exploration_tasks at a time, drains the prior selected checks, and then issues the next turn. Backend failure retries the same task; it does not consume a scientific turn. At the cap, drain the last checks before recording turn-limit in search_runs status_note and finishing. A real accepted campaign remains separate evidence of a solution; exhaustion never creates an accepted result. The coordinator may nominate a note for checking without an explorer-created proposal.

Review tasks contain the exact frozen problem, note_text/note_summary and support_text; reconstruction also gets exact statement_text/proof_text. Other notes, candidate and proof bodies are hidden by field permissions. References remain readable metadata for provenance and core validation. The blind proof packet adds the original frozen problem but never original proofs or reports.

notes.detailed_summary preserves the upstream detailedSummary. notes.external_verification={source,report} is reserved to trusted submitted inputs; explorer field limits prevent self-certification. An attestation is usable only over valid support and is not a substitute for independent reconstruction of a selected target.
