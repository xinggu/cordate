# Cordate · A Framework for Long-Running Research Agents

[简体中文](README.md) · **English**

![Cordate green leaf logo](assets/brand/cordate-logo-preview.png)

Cordate (Configurable Orchestration for Research with Distributed Agents and Task-state Environments) is a configuration-driven framework for long-running research agents. It defines research materials, roles, collaborative workflows, and execution permissions in versionable files, backed by a single core that handles scheduling, state management, network sync, and the local web workbench.

Use Cordate to build a single research assistant or to orchestrate long-running, multi-role, multi-node research projects. Agents can run through Cordate's standalone executors or be driven by a trusted host application.

Current version: **v0.21.0**. For logos, icons, and usage guidelines, see [brand assets](assets/brand/README.md).

**Key capabilities**

| Capability | What it provides |
| --- | --- |
| Configuration as workflow | Define materials, roles, permissions, prompts, Flows, and triggers in YAML; web forms and YAML files share the same validation |
| Work items and handoff cards | Optional `workflow` authoring layer: write handoffs as work items, handoff cards, and watchers, with `title` / `description`, custom `input` / `output` task contracts, an operator-authored user `guide`, input-reference `pin`, and `on_result` object `map` handoffs; compiled at load time into native materials, trigger rules, role grants, and completion conditions, while configurations that use only native `triggers` are unchanged |
| Flat task collaboration | Optional top-level `tasks` contracts: one task material carries task types, finite business stages with independent per-stage result schemas and routes (next / return / complete / wait / transfer), separate system lifecycle and business stages, mutable priorities with history, `dedicated` / `assigned` / `claimed` dispatch, and resident instances that resume autonomous loops after a task; no material triggers or task trees are compiled, and tasks reference evidence without mutating domain materials |
| Native research state | Built-in graph, list, and message-board materials accessed via unified `state.*` tools, with field-level permissions, proposal review, cross-references, and revision history |
| Task Center and eligibility dispatch | Project task materials, trigger slots, and execution receipts into a unified task view, with capability tags, allowed roles/models/executors, task-level eligibility filtering, and controlled Coordinator dispatch; instance groups configure passive claimability with `claimable`, tasks cap concurrent live claims with `max_claims`, and resident `count` groups plus opted-in `max_concurrent` groups claim `passive_claim` tasks via `task.available`/`task.claim` |
| Reliable long-running execution | Pre-call model and capability admission, budgets and limits, session resume, Flow feedback waits, confirmed worker exit, and failure recovery |
| Host shared work directories | Node-local `deployment.shared_folders` grants host instance groups real shared engineering directories for software development, builds, tests, and Git; paths, modes, and `CORDATE_SHARED_*` environment variables are injected into the prompt and execution environment while keeping the private instance workspace and using `shared_files` for attachments and deliverables; host grants are a collaboration convention, not a sandbox |
| Multi-node collaboration | Shared-state sync over iroh direct connections or relays, with invite onboarding, signed logs, checkpoint recovery, and offline drafts |
| Pluggable executors | Built-in support for Codex, Pi, Claude Code, and DeepSeek Harness, plus a trusted-host mode for external controllers |
| Reusable templates | Bundled research reference configurations and team templates you can use directly or fork in the configuration library |

## 1. Installation and first run

Cordate requires **Python 3.11 or newer**. The CLI entry point is `cordate`, the Python import name is `cordate`, and the core distribution is `cordate-core`.

From the repository root, run:

```bash
python scripts/bootstrap.py
```

This script creates a local `.venv` and installs the core, web workbench, MCP support, iroh networking, optional executors, and reference-template packages. It does not install external CLIs (such as Codex or Claude Code), download models, or write account credentials; configure and sign in to the executors and models for your real projects separately.

Choose a narrower installation scope when needed:

| Command | What it installs | When to use it |
| --- | --- | --- |
| `python scripts/bootstrap.py` | All components | Standalone local runs, networked collaboration, and templates |
| `python scripts/bootstrap.py --host-only` | Core, web workbench, host bridge, and templates (no standalone executors or iroh) | Execution is driven by a host application |
| `python scripts/bootstrap.py --core-only` | Core only | Using the Python library or running the demo only |

`--core-only` can still run the built-in demo, but omits the web workbench dependencies. Use the default install or `--host-only` to inspect or run projects in the browser. Networked projects also require the optional `network` extra; see [CLI and project creation](docs/cli.md) for install commands.

### Run the built-in demo

The built-in demo requires no API key and makes no language-model calls. It exercises the real core interfaces across two research Flow rounds, a numeric tool call, a proposal, a one-off review role, task completion, and project stop—verifying your installation and framework wiring.

Linux and macOS:

```bash
export CORDATE_LANG=en
.venv/bin/cordate demo --workspace workspace/demo
.venv/bin/cordate run workspace/demo
```

Windows PowerShell:

```powershell
$env:CORDATE_LANG = "en"
.venv\Scripts\cordate.exe demo --workspace workspace\demo
.venv\Scripts\cordate.exe run workspace\demo
```

Open <http://127.0.0.1:8765> to inspect the results. A finished demo shows closed instances, facts, proposals, and completed tasks as expected, and writes the full report to `workspace/demo/artifacts/reports/demo-report.json`. To run the demo again, choose a new empty directory.

`cordate demo` is intended only for demonstrations and self-checks and does not reflect the research capabilities of a real model. To start real research, follow the project creation flow in Section 3.

### Interface and output languages

The workbench lets you switch between Simplified Chinese and English directly in the UI. For the CLI and workbench MCP process, set `CORDATE_LANG` to `zh-CN` or `en`.

The language of research text produced by agents is configured separately: pass `--output-language` when creating a project, or set `output_language` in the project's `project.yaml`. See [research output language](docs/configuration.md#科研产出语言).

For rules on keeping English and Simplified Chinese in sync, see [maintaining English and Chinese](docs/localization.md).

## 2. Core concepts

### 2.1 Configuration: research workflows as files

Each project lives in a single directory containing its research question, adopted agent configurations, and research state—making the entire project easy to version and move as a unit. A typical layout looks like this:

| Path | Purpose |
| --- | --- |
| `project.yaml` | Project identifier, name, research question, and optional output language |
| `agent-profiles/<profile-id>/agents.yaml` | Runtime defaults, shared triggers, total limits, local deployment, instance groups, executors, and models |
| `agent-profiles/<profile-id>/states/*.yaml` | State materials, field descriptions, sharing scope, and state transitions |
| `agent-profiles/<profile-id>/characters/*.yaml` | Role responsibilities, material permissions, tools, execution mode, loop, and completion conditions |
| `agent-profiles/<profile-id>/flows/*.yaml` | Flow steps, prompts, execution modes, session handoff, input selection, and limits |
| `agent-profiles/<profile-id>/prompts/*.md` | Role and step prompts |
| `agent-profiles/<profile-id>/assets/**` | Research rules, methods, and reference material |
| `agent-profiles/<profile-id>/tools/*.md`, `tools/scripts/` | Declarations, input/output schemas, and implementations for custom research tools |
| `research-state/<profile-id>/` | State database, attachments, and session data for that profile |
| `.cordate/` | Local private runtime data, node identity, and operator credentials |

File names for materials, roles, and Flows serve as the stable identifiers used by tools and configuration. Identifiers may contain only English letters, digits, underscores, dots, and hyphens, must start with an English letter or digit, and cannot contain spaces; display names may still be written in Chinese or left blank to fall back to the identifier. The identifier field before the optional display name updates structured references when renamed and saved. Web forms and YAML files share the same validation rules.

Declare only your explicit choices and overrides. Shared defaults for models, executors, and reasoning effort live in `deployment.defaults`, while instance groups override only what differs. Default behaviors—such as sharing scope, fresh sessions, single-turn runs, and continuous loops—can be omitted. Loop intervals and daily schedules can be set in `execution.loop` and overridden per instance group. Execution uses restricted Cordate tools by default; trusted local scenarios may explicitly set `execution.environment: host` and allow it on the local node to enable native shell, file, and network access. The loader fills in defaults internally without ever writing internal fields back into your YAML files. See the [configuration guide](docs/configuration.md) for minimal examples and defaults.

Ordinary research state is always managed through native materials. Add custom tool scripts under `tools/` only for operations native configuration cannot express directly—such as external retrieval, numerical computation, or formal theorem proving. See [research tools and scripts bundled with a configuration](docs/project-tools.md).

### 2.2 Materials, permissions, and proposals

Research records live in **state materials**, each using one of three presentation types: `graph`, `list`, or `message_board`. Their fields, statuses, cross-references, and sharing scopes are defined in `states/*.yaml`. Roles read and write materials exclusively through unified `state.*` tools and never access the underlying database directly.

Material permissions are `read`, `write`, and `propose`, and can be narrowed by record, field, action, and state transition. When a material requires review before entry, callers submit candidates via `state.propose`; a role with review permission then promotes the **same record** atomically via `state.set_status`, preserving the original record, revision history, and replacement links. See [permissions](docs/permissions.md), the [state API](docs/state-api.md), and [proposals inside materials](docs/material-proposals.md).

A material can be project-shared, node-private, or instance-private. Only project-shared materials participate in cross-node sync and project progress handoff. Authorized instances on the same node can share node-private materials, whereas instance-private materials belong to a single instance.

Every project also maintains a system-managed project goal state. **Project overview** displays the current stage, and execution prompts receive the goal state along with any stages the role is permitted to read. To schedule roles across stages, configure stages under **Project Goal** in the configuration library; once final acceptance is recorded, the runner stops all roles.

### 2.3 Roles, triggers, and execution

A role defines research responsibilities, readable and writable materials, available tools, execution mode, and completion conditions. Roles do not declare an activation mode; instead, **instance groups** determine how the local node takes on work:

- `count` maintains a fixed number of resident instances on the node.
- `max_concurrent` accepts triggered work up to the specified local concurrency, suited for on-demand roles.

Trigger rules are centralized under `triggers` in `agents.yaml`, specifying a source material, match condition, target roles, and quantities. Whenever a record transitions from non-matching to matching (including on creation), the state commit records one trigger occurrence and allocates a network-wide quota for each target role. Instances receive only the fields they are permitted to read from the bound record; field selection reuses existing permissions and never injects an entire material into the model. See [tasks and event triggers](docs/triggers.md).

Cordate supports three execution modes: single turn, native Goal, and Flow. A Flow chains steps—each with its own prompt, executor, and session handoff—into a reusable pipeline. For multi-round review, use a **Wait for feedback · Single round** step to pause until feedback arrives, then resume for revision or finalization. Executors with session-resume support can continue the same session across rounds and Flow steps.

Roles use `task.delegate` to register a task and trigger assignees, and `task.reply` to submit a formal result bound to the current task and material version. A handoff can wait for all assignees, specific roles, the first valid result, or a majority agreement on the same result; task discussions can also mention and wake waiting roles. See [configuration and handoffs](docs/configuration.md) and [runtime rules](docs/runtime.md).

Task materials may also declare optional `required_capabilities`, `allowed_roles`, `allowed_models`, `allowed_executors`, `dispatch_mode`, and `max_claims`. Before creating candidates and preparing execution, the runtime rechecks eligibility against operator-declared role/group capability tags so unqualified groups cannot pick up the task. Instance groups configure passive claimability with `claimable` (default: true for resident `count` groups, false for `max_concurrent` groups; explicit booleans override): `passive_claim` tasks are claimed actively by claimable resident `count` instances, and a `max_concurrent` group with explicit `claimable: true` spawns unbound claim work instances by capacity that claim in the first round and execute in the next. `task.available` and `task.claim` are not enabled by `tools: all` and require explicit selection. `max_claims` caps simultaneously live claims across all matching trigger events, roles, and seats for one task—not lifetime claims; each instance still executes only one task at a time, and there is no standalone claim TTL. See [Task Center and eligibility dispatch](docs/task-center.md).

Before every research call, the model, execution source, and backend capabilities must pass admission checks: the executor runs preflight checks, and the runner launches the round only after obtaining jointly confirmed authorization; checks re-run whenever shared policy changes. Budgets, limits, stopping, and recovery are managed by the runner. It never starts an overlapping worker while the previous worker's exit remains unconfirmed; once exit is confirmed, it proceeds to the next round as configured even if business results or usage records still require reconciliation.

### 2.4 The local workbench

Running `cordate run <project-directory>` starts the local web workbench (default: <http://127.0.0.1:8765>). You can also run `cordate workbench` to open the standalone workbench home page. Its main sections are:

- **Project overview**: view the research question, project goal state, material progress, and run controls.
- **Task Center**: read-only aggregation of tasks, trigger slots, executions, and review states across templates, with status, role, dispatch-mode, and availability filters plus capability tags, allowed models/executors, claim limits, eligibility candidates, and `claim_state` claim badges. See [Task Center and eligibility dispatch](docs/task-center.md).
- **Research state**: inspect shared materials as graphs, lists, or message boards, with filtering, history, pagination, graph-neighborhood browsing, and JSON export.
- **Agent Configuration Library**: create, clone, and edit roles, materials, task handoffs, Flows, and prompts, or pull in roles and Flows from templates. Click the page title to rename a new draft or a personal configuration.
- **Runtime settings**: manage instance groups, models and executors, node profile, node tokens, shared-material sync mode, and network publication history.
- **Instance conversation**: inspect run history and public output per instance, and send "next round" or instant messages.
- **Shared folders and file materials**: browse, upload, download, and map local sync directories; synchronization works even while no agents are running.
- **Developer pages**: run `cordate workbench --developer` to inspect and adjust prompts, material catalogs, and permissions by profile, role, and step, and to verify actual request samples for each executor.

On macOS, a supported browser running under the same local system account enters administrator mode automatically when connecting to the local workbench; other clients can sign in with the project's `.cordate/operator.token`. For full workbench details, see [CLI and workbench](docs/cli.md).

## 3. Creating a research project

### From the workbench

Open the workbench home page, select **Create project**, enter the research question, and pick an agent configuration. Before creating the project, you can review its executor, models, reasoning effort, and instance group capacities; afterward, adjust them for the local node under **Runtime settings → Models & instances**.

Use **Build agents** on the home page to maintain your reusable configuration library, or **Join project** to paste an invite code for an existing project. When creating a project through a host plugin such as Codex, Cordate previews the configuration and question and creates the project only after you confirm; see [create a project in conversation](docs/host.md#在对话中创建课题).

### From the command line

Run the `cordate` CLI from the virtual environment:

```bash
.venv/bin/cordate init workspace/my-research \
  --template pharos --model YOUR_MODEL_ID \
  --problem "Investigate a precise mathematical question." \
  --output-language en
.venv/bin/cordate validate workspace/my-research
.venv/bin/cordate doctor workspace/my-research
.venv/bin/cordate run workspace/my-research --open-idle
```

- `init` creates a new project in an empty directory; it only writes configuration and starts no models.
- `--model` must be a model ID available in your environment. Templates may specify a default reviewer model or executor, but do not verify whether your account has access to that model.
- `validate` checks the full configuration; `doctor` checks dependencies and local executors without making paid calls.
- `run --open-idle` launches the workbench and waits for you to review settings and start manually; running `cordate run workspace/my-research` starts research automatically as configured.

Examples for the main reference templates:

```bash
.venv/bin/cordate init workspace/pharos --template pharos --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/pharos-simple --template pharos-simple --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/danus --template danus --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/xean --template xean --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/virtual-lab --template virtual_lab --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/storm --template storm --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/sciagents --template sciagents --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/aletheia --template aletheia --model YOUR_MODEL_ID
```

To start from a general-purpose API scaffold:

```bash
.venv/bin/cordate init workspace/my-research --template api --model YOUR_MODEL_ID
.venv/bin/cordate validate workspace/my-research
.venv/bin/cordate doctor workspace/my-research
.venv/bin/cordate run workspace/my-research --no-auto-drive
```

The `api` template does not prefill research tasks. After starting it with `--no-auto-drive`, use the operator credential to submit one `task_kind: research` task and one `task_kind: project_completion` task to `POST /api/state/append`, then stop the process and run `cordate run` again. Full request bodies and steps are documented in [API template](docs/cli.md#api-模板).

### Choosing an executor

Standalone executors are optional packages and can be omitted entirely in host mode. Codex uses a multi-session App Server adapter, Pi uses its official SDK and Goal extension, DeepSeek uses the official Harness SDK, and Claude Code preserves native CLI sign-in and session history. For Pi setup, OAuth, model-catalog refresh, and retrying encrypted reasoning items after a dropped stream, see [executors](docs/executors.md).

Cost, elapsed execution time, and hard limits depend on what the chosen backend can actually prove. When an executor cannot guarantee a hard limit, the runner blocks clearly or asks you to remove that limit—it never silently treats a per-request output cap as a project budget. See [runtime rules](docs/runtime.md).

## 4. Reference configurations and team templates

Every reference research case is built exclusively with native state materials, roles, permissions, tasks, and prompts, requiring no dedicated runtime extension. The reference templates now use the top-level `tasks:` collaboration model; the general `research` and `api` templates still demonstrate proposals, Flows, and triggers. Original prompts, research methods, and licenses are archived alongside each template, while runnable prompts are adapted to the current `state.*` and task-tool interfaces. For the full mapping of every case, see the [reference configuration guide](docs/reference-profiles.md).

| Template | Focus |
| --- | --- |
| `pharos` | Task-driven mathematical research: fact-review tasks, route planning, bounded helper exploration, round reports, and full checkpoints |
| `pharos-simple` | Pharos derivative adding a conjecture message board, ten research roles, and conjecture task types |
| `danus` | Fact-graph review and long-running research emphasizing independent review and a revision loop |
| `xean` | Blind proofs alternating with exploration and verification: exploration, four review checks, and the three `blind_review` stages (statement, blind proof, reconstruction) are task-driven |
| `virtual_lab` | Team and individual scientist meetings where talks, summaries, and merges are native materials, coordinated through speaking tasks |
| `storm` | Multi-perspective survey: interviews and retrieval, outline drafting, section writing, and evidence verification through eleven research task types |
| `sciagents` | Knowledge-graph-driven scientific hypothesis generation, critique, modeling, and experimental suggestions across six task types covering twelve scientific stages |
| `aletheia` | Mathematical proof generation, independent verification, and revision with an attempt cap, driven by three tasks in a generate–verify–revise loop |
| `paper-simplification` | Section-by-section simplification of a mathematical paper with independent review: one task moves between simplify and review stages, and the reviewer reads only manuscript text |
| `paper-handoffs` | The same flow as task handoffs: the manuscript no longer carries routing fields, a coordinator opens simplify and review tasks, and pinned task inputs reject stale reviews |
| `software_team` | Software development team: requirements, architecture, implementation, integration, and acceptance |
| `film_crew` | Short-film production team: script, storyboard, frames, editing, and acceptance |
| `public_opinion` | Public-opinion analysis team: parallel investigation, evidence follow-up, editing, and report acceptance |
| `api` | General API example for learning state, proposals, review, and Flows |
| `research` | General research template illustrating bounded rounds and limits |

The `software_team`, `film_crew`, and `public_opinion` templates all use the unified `tasks` system with dispatch, rework, and `delivery` acceptance permissions. Required external tools and dependencies are listed in each template's README and in the [reference configuration guide](docs/reference-profiles.md#工作台团队模板).

## 5. Networked collaboration and host integration

### Multi-node collaboration

By default, a project runs on a single local node. For collaboration across people or machines, the shared-configuration publisher issues a node token specifying which roles that node may execute, and automatically previews their combined read, write, and propose permissions across materials. Collaborators join with an invite code, and all full member nodes synchronize the complete shared state; restricted nodes use the same single-turn loop, Flow, and metering pipeline as standalone nodes.

The network layer runs over iroh direct connections or relays and supports both centralized and decentralized shared-material sync modes. Writes are signed by their authors, can be queued offline and submitted upon reconnect, and have their order confirmed by the arbiter node. Checkpoints, attachments, and address pagination all support resumable recovery, and the research primary node can be handed over cleanly. Node administrators are trusted and may inspect the local database directly, whereas agents, the web interface, and the material API remain governed by roles, tokens, and per-material permissions.

For protocol details and commands, see [network protocol](docs/network.md) and the [CLI guide](docs/cli.md).

### Host mode and executors

Alongside standalone executors, Cordate supports **host mode**: trusted external software registers executions through a Python SDK or HTTP lifecycle API, starts and cancels sessions, and reports usage and final outcomes. Host mode requires no executor packages while enforcing the same role, model-admission, tool, permission, session, and limit rules.

An MCP tool endpoint only exposes tools that a model can call—it does not by itself prove model identity or backend lifecycle, nor does it provide resident loops, native Goal, instant messages, or strict isolation. For automatic rounds, a trusted controller layer should register the execution, pin the model route, obtain execution authorization, and then report start, completion, usage, session ID, and related facts. See [host SDK and MCP](docs/host.md) and [runtime rules](docs/runtime.md).

The local macOS **Cordate Research Workbench** plugin adds shortcuts to open the workbench, inspect project status, create or join projects, start and stop runs, browse configurations, update model pricing, and configure executors. See [Mac desktop plugin](docs/host.md#mac-桌面插件).

### External tasks

The **External tasks** page on a project node and its `/api/external/v1` API let you open research tasks to external agents or contributors. Publishers define task content, instructions, output format, and visibility, and issue contributor or reviewer credentials; contributors can report work in parallel or claim an exclusive task, upload deliverables, and submit revised versions in response to review. The Cordate CLI and stdio MCP adapter use the same HTTPS API. See [external task API](docs/external-tasks.md).

## 6. Development, testing, and packaging

The core implementation lives in `src/cordate/`, standalone executors in `executors/src/cordate_executors/`, template distributions in `profiles/`, runnable examples in `examples/`, and tests in `tests/`. Single-node and host core paths do not import executors or iroh, and disabled configuration extensions are never loaded.

Run the test suite:

```bash
.venv/bin/python scripts/run_tests.py
```

The suite covers real SQLite commits, spawned tool processes, HTTP endpoints, interoperability with the official MCP client, and real local iroh endpoints. Vendor model protocols are verified through controlled transports or SDK test doubles so tests never consume paid model credits. For verification logs and unexecuted external checks, see [verification](docs/verification.md).

Rebuild the source archive:

```bash
.venv/bin/python scripts/sync_reference_templates.py --check
.venv/bin/python scripts/package_source.py --output cordate-v0.21.0.zip
```

Packaging follows a strict allowlist: it includes source code, documentation, brand images, configuration examples, and tests, while excluding virtual environments, runtime databases, invites, tokens, and local account files.

For development interfaces, see [development](docs/development.md); for module boundaries, see [architecture](docs/architecture.md). Before adding or adapting a research configuration, read the [profile adaptation guide](docs/profile-adaptation.md) and the root [AGENTS.md](AGENTS.md)—express research workflows with native state, roles, and Flows first, and add tool scripts only when truly needed. External pricing, model capabilities, executor protocols, and upstream versions are tracked through [maintenance](docs/maintenance.md) and `src/cordate/maintenance.toml`.

## 7. Documentation map

Most detailed guides under `docs/` are currently written in Simplified Chinese, while [external-tasks.md](docs/external-tasks.md), [localization.md](docs/localization.md), [task-center.md](docs/task-center.md), and [workflow.md](docs/workflow.md) are bilingual. This English README and [README.md](README.md) are maintained as synchronized entry points.

| Topic | Documents |
| --- | --- |
| Installation, templates, and commands | [CLI and project creation](docs/cli.md) |
| Configuration, roles, handoffs, Flows, and directories | [Configuration guide](docs/configuration.md) |
| Work items, handoff cards, and watchers | [Workflow: work items and handoff cards](docs/workflow.md#english) |
| Flat task contracts, stages, and priorities | [Configuration guide](docs/configuration.md), [Task Center and eligibility dispatch](docs/task-center.md) |
| Material API and queries | [State API](docs/state-api.md) |
| Permissions, proposals, and message boards | [Permissions](docs/permissions.md), [proposals inside materials](docs/material-proposals.md) |
| Triggers, execution, and completion | [Tasks and event triggers](docs/triggers.md), [runtime rules](docs/runtime.md), [execution admission](docs/execution-admission.md) |
| Task Center and eligibility dispatch | [Task Center and eligibility dispatch](docs/task-center.md) |
| Executors and host integration | [Executors](docs/executors.md), [host SDK and MCP](docs/host.md) |
| External tasks and collaboration | [External task API](docs/external-tasks.md), [network protocol](docs/network.md) |
| Tools and scripts | [Research tools and scripts bundled with a configuration](docs/project-tools.md) |
| Architecture and profile adaptation | [Architecture](docs/architecture.md), [adaptation guide](docs/profile-adaptation.md), [reference profiles](docs/reference-profiles.md) |
| Research state and upstream verification | [Native-state profiles](docs/native-state-profiles.md), [upstream fidelity](docs/upstream-profile-fidelity.md), [research-state repairs](docs/research-state-repairs.md), [worker exit and next round](docs/worker-isolation-fix.md) |
| Development, maintenance, and verification | [Development](docs/development.md), [maintenance](docs/maintenance.md), [pricing maintenance](src/cordate/prices/维护说明.md), [localization](docs/localization.md), [verification](docs/verification.md) |

## 8. License

Original Cordate code is licensed under the [MIT + No Capture License 1.1 (MITNC-1.1)](LICENSE), SPDX identifier `LicenseRef-MITNC-1.1`. This is a source-available custom license, not an OSI-certified open source license: it grants MIT-style rights to use, modify, redistribute, and commercially exploit the work to non-Excluded parties, while excluding AI labs that engage in asymmetric research restrictions or asymmetric VIP gating under Section 2. Bundled third-party sources, examples, and assets remain subject to their respective licenses and attribution notices.
