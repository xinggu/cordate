"""A credential-free integration demonstration driven by deterministic Python.

This is a host test driver, not a fifth executor or a claim of AI research.
It exercises ordinary candidate lists, read/write permissions, tools and admission.
"""

from __future__ import annotations
import json
from pathlib import Path
import time
from .app import Node
from .errors import ResearchError
from .scaffold import initialize_project
from .util import new_id

DEMO_CAPABILITIES = {
    "model": "demo-model",
    "models": ["demo-model"],
    "model_admission": {
        "model": "demo-model",
        "source": "host:demo-controller",
        "selection": "registered_host",
    },
    "native_goal": False,
    "resume_session": True,
    "context_isolation": True, "separate_system_prompt": True,
    "tools": True,
    "usage_tokens": True,
    "usage_time": True,
    "hard_token_limit": True,
    "hard_time_limit": True,
    "auto_start": True,
    "instant_message": False,
}


def committed_ref(receipt: dict) -> dict:
    if receipt.get("status") != "committed":
        raise ResearchError(
            "demo_commit_failed", "Demo operation did not commit", receipt
        )
    result = receipt["result"]
    return {"material": result["material"], "id": result["record_ids"][0]}


class ControlledDemoExecution:
    def __init__(self, node, spec):
        self.node, self.spec = node, spec
        self.sequence = 0
        self.start_time = time.monotonic()
        self.call_counter = 0

    @property
    def id(self):
        return self.spec["execution_id"]

    async def call(self, tool, arguments):
        self.call_counter += 1
        result = await self.node.invoke_execution_tool(
            self.id, tool, arguments, f"{self.id}:demo:{self.call_counter}"
        )
        if result["status"] != "completed":
            raise ResearchError(
                "demo_tool_failed", "Demo tool did not complete", result
            )
        return result["result"]

    async def finish(self, output=None):
        self.sequence += 1
        return await self.node.runtime.report_execution(
            self.id,
            {
                "kind": "finished",
                "report_seq": self.sequence,
                "usage": {
                    "tokens": 0,
                    "execution_seconds": time.monotonic() - self.start_time,
                },
                "ended_confirmed": True,
                "reason": "completed",
                "output": output,
                "session_id": "demo-session-" + self.id,
            },
            owner="demo-controller",
        )


async def begin(node, instance_id):
    spec = await node.runtime.prepare_execution(
        instance_id, owner="demo-controller", capabilities=DEMO_CAPABILITIES
    )
    claim = await node.runtime.report_execution(
        spec["execution_id"],
        {"kind": "starting", "report_seq": 0},
        owner="demo-controller",
    )
    if claim.get("launch_allowed") is not True:
        raise ResearchError(
            "demo_launch_claim", "This demonstration execution cannot be launched twice"
        )
    run = ControlledDemoExecution(node, spec)
    run.sequence = 1
    await node.runtime.report_execution(
        run.id,
        {
            "kind": "started",
            "report_seq": 1,
            "handle": "python-demo:" + run.id,
            "session_id": "demo-session-" + run.id,
        },
        owner="demo-controller",
    )
    return run


async def run_demo(workspace: str | Path) -> dict:
    workspace = Path(workspace).resolve()
    initialize_project(workspace, template="demo")
    async with Node(workspace, auto_drive=False) as node:

        async def append(material, entry):
            return committed_ref(
                await node.state.call(
                    "state.append",
                    {"material": material, "entry": entry},
                    node.operator(),
                )
            )

        research = await append(
            "tasks",
            {
                "record_type": "item",
                "domain": {
                    "task_kind": "research",
                    "goal": "复现样本数10000、随机种子42的蒙特卡洛圆周率估计，记录采样误差含义。",
                },
            },
        )
        completion = await append(
            "tasks",
            {
                "record_type": "item",
                "domain": {
                    "task_kind": "project_completion",
                    "goal": "数值结果已复现，事实提案经独立审核角色采纳，研究任务标为完成。",
                },
            },
        )
        methodology = await append(
            "discussion",
            {
                "record_type": "message",
                "thread_ref": research,
                "domain": {
                    "contribution": "数值方案：在[-1,1]^2中均匀采样，以4倍单位圆内比例估计π。标准误不是严格误差界，也不是数学证明。",
                    "evidence_refs": [],
                },
            },
        )

        researcher = next(
            i for i in node.runtime.list_instances() if i["role_id"] == "researcher"
        )
        select = await begin(node, researcher["instance_id"])
        await select.call("state.query", {"material": "tasks", "limit": 10})
        await select.finish(
            {
                "target_ref": research,
                "material_refs": [research, completion, methodology],
                "selected_input": "按已选任务和数值方案执行确定性演示。",
            }
        )
        think = await begin(node, researcher["instance_id"])
        numerical = await think.call(
            "custom.estimate_pi", {"samples": 10000, "seed": 42}
        )
        if numerical["inside"] != 7848 or numerical["estimate"] != 3.1392:
            raise ResearchError(
                "demo_numerical_mismatch",
                "Deterministic reference calculation changed",
                numerical,
            )
        contribution = await think.call(
            "state.append",
            {
                "material": "discussion",
                "entry": {
                    "record_type": "message",
                    "thread_ref": research,
                    "domain": {
                        "contribution": "确定性数值演示结果："
                        + json.dumps(numerical, ensure_ascii=False),
                        "evidence_refs": [methodology],
                    },
                },
            },
        )
        committed_ref(contribution)

        async def review(proposal_ref):
            await node.runtime.reconcile()
            instance = next(
                (
                    i
                    for i in node.runtime.list_instances()
                    if i["role_id"] == "reviewer"
                    and i.get("task_ref") == proposal_ref
                    and i["status"] != "closed"
                ),
                None,
            )
            if instance is None:
                raise ResearchError(
                    "demo_trigger_failed",
                    "Proposal did not activate its one-shot reviewer",
                )
            execution = await begin(node, instance["instance_id"])
            record = (await execution.call("state.get", proposal_ref))["record"]
            candidate = record["domain"]
            target = candidate["target_material"]
            action = candidate["action"]
            if action == "append":
                entry = candidate["candidate"]
                entry["domain"]["proposal_ref"] = proposal_ref
                arguments = {"material": target, "entry": entry}
            elif action == "set_status":
                arguments = {
                    **candidate["target_ref"],
                    "status": candidate["requested_status"],
                    "reason": candidate["summary"],
                    "evidence_refs": candidate["evidence_refs"],
                }
            else:
                raise ResearchError("demo_request", "Unexpected demo candidate action")
            effect = await execution.call("state." + action, arguments)
            result_ref = committed_ref(effect)
            acceptance = await execution.call(
                "state.set_status",
                {**proposal_ref, "status":"accepted", "reason":"已核对固定输入和对应的正式写入结果。",
                 "evidence_refs":[result_ref]},
            )
            committed_ref(acceptance)
            await execution.finish({"reviewed": proposal_ref, "result_ref": result_ref})
            return result_ref

        fact_proposal = committed_ref(
            await think.call(
                "state.append",
                {
                    "material": "proposals",
                    "entry": {
                        "record_type": "item",
                        "domain": {
                            "target_material": "facts",
                            "action": "append",
                            "candidate": {
                                "record_type": "node",
                                "domain": {
                                    "statement": f"本次固定环境中，samples=10000、seed=42的蒙特卡洛运行得到inside=7848、estimate={numerical['estimate']}；该观测不是数学证明。",
                                    "support_refs": [methodology],
                                },
                            },
                            "summary": "登记可复现的数值观测",
                            "evidence_refs": [methodology],
                        },
                    },
                },
            )
        )
        fact = await review(fact_proposal)
        task_proposal = committed_ref(
            await think.call(
                "state.append",
                {
                    "material": "proposals",
                    "entry": {
                        "record_type": "item",
                        "domain": {
                            "target_material": "tasks",
                            "action": "set_status",
                            "target_ref": research,
                            "requested_status": "done",
                            "summary": "数值复现任务已满足标准",
                            "evidence_refs": [methodology],
                        },
                    },
                },
            )
        )
        await review(task_proposal)
        project_proposal = committed_ref(
            await think.call(
                "state.append",
                {
                    "material": "proposals",
                    "entry": {
                        "record_type": "item",
                        "domain": {
                            "target_material": "tasks",
                            "action": "set_status",
                            "target_ref": completion,
                            "requested_status": "done",
                            "summary": "请求审核全项目完成",
                            "evidence_refs": [research, methodology],
                        },
                    },
                },
            )
        )
        await think.finish({"numerical_result": numerical, "fact_ref": fact})
        committed_ref(await node.state.call("state.set_status", {"material":"goal","id":"project_goal",
                            "status":"全项目验收","expected_status":"研究与核验"}, node.operator()))
        await review(project_proposal)
        await node.runtime.reconcile()
        status = await node.runtime.status()
        if not status["project_completed"]:
            raise ResearchError(
                "demo_completion_failed", "Shared project completion was not observed"
            )
        closing = (await node.state.call(
            "get", {"material":"goal","id":"project_goal"}, node.operator()
        ))["record"]["status_note"]["evidence_refs"]
        if closing != [completion, project_proposal]:
            raise ResearchError("demo_completion_failed", "项目目标缺少任务或提案的结案凭据")
        report = {
            "demonstration": "deterministic_python_host",
            "uses_language_model": False,
            "project_completed": True,
            "numerical_result": numerical,
            "fact_ref": fact,
            "research_task": research,
            "completion_task": completion,
            "final_proposal": project_proposal,
            "final_proposal_note": "全项目任务与对应提案均已结案，目标记录保留两份凭据。",
            "goal_evidence": closing,
            "instances": node.runtime.list_instances(),
            "budget": status["budget"],
        }
        folder = workspace / "artifacts" / "reports"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "demo-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return report
