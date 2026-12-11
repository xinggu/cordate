# Implementation coordination contract

The executable source, configuration loader, current examples and docs/ are the source of truth. Read AGENTS.md first. This internal note coordinates implementation; it is not a second design package.

## Boundaries

- Python >=3.11. Core does not import provider SDKs. Optional executors and template distributions remain separate packages.
- Research data uses native state materials; workflows use characters, task triggers and flow. Ordinary state management does not justify a project-specific controller.
- Read, write and propose are separate material capabilities. Opt-in proposals use state.propose and preserve the author and record ID through review. Existing ordinary candidate lists retain their configured behavior.
- Model selection and capability checks precede shared admission and backend launch. Trusted controller metadata is not independent proof against a malicious node administrator.
- Confirm actual worker exit before advancing. Business failure does not permanently disable a configured loop. Existing unknown operations retain their IDs.

## Shared types

Principal is constructed by trusted ingress, never model arguments. It binds project, node, role, instance/execution or non-agent subject, permission layers and optional material selection. ResearchError(code, message, details) is the common error format.

## Configuration

load_project(path) returns ProjectConfig with root/raw/project/characters/states/flows/tools, versions and resolve(group_id, step, instance_permissions). These are normalized runtime views. source_document(relative) returns the validated authored YAML or tool frontmatter; init, join and publication must use it rather than serialize derived fields and defaults back to source. The public schema is documented in docs/configuration.md; there is only one syntax and removed options are rejected.

Material, character and flow identities come from unique filenames; flow step IDs remain explicit. Role prompt paths default to prompts/<role>.md. Shared scope, single rounds, new sessions and unlimited loops are defaults. Private material templates are derived from role read/write grants. Local deployment.defaults contains model, executor and optional reasoning_effort; selection precedence is step > group > role > defaults, with an unambiguous sole executor fallback. Never infer a model. Permissions still intersect, finite limits still take the tightest value, and local choices cannot broaden common constraints.

Presence of project.network selects network participation. Stable project/node/initial-node identities remain authored. Default master selection preserves an explicit null. SQLite, iroh transport/ALPN, genesis-anchored arbitration, signed offline appends, execution lease fencing and authenticated resynchronization are implementation contracts rather than public toggles. State storage location alone is configurable through deployment.state_directory. Use immutable effective snapshots and existing publication validation.

Top-level triggers map IDs to material, optional equality where, and roles:{role_id:count}. They belong to common configuration. Groups use exactly one of count (local persistent instances) or max_concurrent (local trigger capacity); characters have no activation/retry compatibility form. task_completion applies to the bound record, with optional material and writer_roles. Its optional boolean after_round defers automatic task-completion interruption until the current worker confirms exit; explicit stops, project completion and limits retain their existing semantics. records:bound_record is the sole bound-record scope; the old name is rejected.

## State and tools

StateService(config, store, committer) exposes call(tool, args, principal, operation_id), bind(principal), ready, blocked_reason and control_snapshot(). The base tools are describe/get/query/append/set_status/replace/invalidate/export. Configured proposal workflows additionally expose state.propose. Their signatures and scopes are documented in docs/state-api.md and docs/permissions.md.

Writes return committed/rejected/unknown receipts. Local and network committers rerun the same deterministic validation. Operation IDs deduplicate the original request; new scientific intentions are not automatically deduplicated by content or business reference. There is no separate approval effect ledger.

submit_control_change is trusted core API, never an agent tool. Admission, claims, slots, budget and other shared control records use the same confirmation channel. Coordinate control schema changes with Runtime and direct-admission tests.

A shared record entering a trigger predicate produces a compact occurrence in the same deterministic state transaction. Trigger delivery is not an in-memory observer guarantee. Global role/ordinal slots bind the occurrence and cannot be reclaimed after confirmed completion. Record data remains in ordinary materials; trigger metadata must not become a second scientific database.

ToolRegistry resolves strict descriptors and trusted bindings. ToolContext provides restricted state access and checkpoints; child-process state operations use parent authorization. Calls retain IDs and original effect evidence; unknown handlers are not replayed.

## Runtime and execution

Runtime prepares ExecutionSpec after source preflight and shared admission. The driver obtains the single starting permit before invoking the backend. Host controllers use the same sequence. Spec binds execution, instance, role, node, model, tools, session, limits, configuration and task; admission follows docs/execution-admission.md.

Trigger input is one bound source record projected through effective read authorization, never an administrator query of the whole source material. Initial input and state tools enforce the same source-record boundary. Source eligibility starts work; completion/loop/project/manual policy stops work. Do not cancel sibling slots merely because another worker changed the initial matching status. See docs/triggers.md.

Reports use starting/started/usage/finished, stable ownership and sequence, cumulative usage and confirmed termination evidence. Core stores session IDs and binding conditions; the backend owns history. State control and lifecycle changes must remain consistent under recovery.

## Delivery

Verify real SQLite, authorization, execution order, references, confirmed-exit continuation and distribution boundaries. Controlled model output verifies framework behavior, not scientific truth. Preserve upstream provenance and licenses. Sync examples to templates before packaging. Exclude environments, databases, credentials and build caches.

## v0.21 补充契约

- reference_where 仅适用于 record_ref/record_ref 数组，是实际写入时的通用直接引用条件；status 可用精确字符串或非空、无重复的已声明状态列表，其它条件仍精确匹配；不得解释为自动级联或科学证明。
- 没有该条件的历史引用继续允许作废目标；隐藏字段不能通过条件写入被探测。
- 科研模板中的 done 产物要求由 status_requirements 驱动，不按案例名称写硬编码。
- glossary、文献修订和复查队列都是原生状态；Pharos 有限多项式工具是配置内纯计算，不自行写状态。
