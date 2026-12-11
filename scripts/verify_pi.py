"""Exercise the pinned Pi SDK, tools, resume and native Goal against a loopback model.

Run with the framework and its executors package installed. Requires Node.js and npm.
The first-party SDK and Goal extension are installed in a temporary user data directory.
"""
import asyncio
import json
import os
import subprocess
from pathlib import Path
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from cordate.errors import ResearchError
from cordate_executors.base import ExecutionContext
from cordate_executors.pi import PiAdapter, catalog


LONG_ANSWER = "A public mathematical derivation. " * 2600


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/responses":
            return self.respond_to_responses_api(request)
        tool_names = {t["function"]["name"] for t in request.get("tools", [])}
        self.server.tools_seen.append(tool_names)
        self.server.calls += 1
        mode = self.server.scenario
        compacting = mode in ("compaction", "compaction_no_meter")
        if mode == "busy" and self.server.calls == 1:
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"temporarily overloaded"}}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def chunk(delta, finish=None, usage=None):
            value = {"id":f"fixture-{self.server.calls}", "model":"test", "object":"chat.completion.chunk",
                     "created":1, "choices":[{"index":0, "delta":delta, "finish_reason":finish}]}
            if usage:
                value["usage"] = usage
            self.wfile.write(("data: " + json.dumps(value) + "\n\n").encode())

        tool = None
        if mode in ("tools", "partial_meter") and self.server.calls == 1:
            tool, arguments = "state__describe", {}
        if mode in ("goal", "blocked") and self.server.calls == 2:
            tool = "update_goal"
            arguments = {"status":"complete" if mode == "goal" else "blocked"}
        if tool:
            chunk({"role":"assistant", "tool_calls":[{"index":0, "id":"test-call", "type":"function",
                   "function":{"name":tool, "arguments":json.dumps(arguments)}}]})
        elif compacting and self.server.calls == 1:
            chunk({"role":"assistant", "content":LONG_ANSWER})
        else:
            chunk({"role":"assistant", "content":"Fixture response."})
        usage = {"prompt_tokens":10,"completion_tokens":2,"total_tokens":12}
        if compacting and self.server.calls == 1:
            usage = {"prompt_tokens":10000,"completion_tokens":23000,"total_tokens":33000}
        if mode == "no_meter" or mode in ("partial_meter", "compaction_no_meter") and self.server.calls == 2:
            usage = None
        chunk({}, "tool_calls" if tool else "stop", usage)
        self.wfile.write(b"data: [DONE]\n\n")


    def respond_to_responses_api(self, request):
        self.server.inputs.append(request["input"])
        attempt = len(self.server.inputs)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def event(kind, **data):
            body = json.dumps({"type":kind, **data})
            self.wfile.write(f"event: {kind}\ndata: {body}\n\n".encode())

        response = {"id":f"resp_{attempt}", "model":"reasoner", "status":"in_progress", "output":[]}
        event("response.created", response=response)
        large_answer = self.server.scenario == "large_public_answer"
        if self.server.scenario == "responses_retry" and attempt <= 2:
            for index, identifier in enumerate((["rs_a"] if attempt == 1 else ["rs_a","rs_b"])):
                item = {"type":"reasoning", "id":identifier, "summary":[], "status":"completed",
                        "encrypted_content":"fixture-"+identifier}
                event("response.output_item.added",output_index=index,item={**item,"status":"in_progress"})
                event("response.output_item.done",output_index=index,item=item)
            pending = {"type":"reasoning","id":"rs_unfinished","status":"in_progress","summary":[]}
            event("response.output_item.added",output_index=3,item=pending)
            event("response.reasoning_summary_text.delta",output_index=3,summary_index=0,delta="unfinished scratch")
            message = {"type":"message", "role":"assistant", "id":"msg_partial", "content":[]}
            event("response.output_item.added",output_index=4,item=message)
            event("response.output_text.delta",output_index=4,content_index=0,delta="partial answer")
            if attempt == 1 and self.server.watch_live:
                self.wfile.flush()
                self.server.seen_before_eof = self.server.public_seen.wait(3)
            tool = {"type":"function_call","id":"fc_draft","call_id":"call_draft","name":"state__describe","arguments":""}
            event("response.output_item.added",output_index=5,item=tool)
            return  # EOF before response.completed; Pi itself decides whether to retry.
        answer = self.server.large_text if large_answer else getattr(self.server, "final_text", "Finished.")
        message = {"type":"message","role":"assistant","id":"msg_done","content":[{"type":"output_text","text":answer}]}
        event("response.output_item.added",output_index=0,item={**message,"content":[]})
        event("response.output_item.done",output_index=0,item=message)
        event("response.completed",response={**response,"status":"completed","output":[message],
              "usage":{"input_tokens":10,"output_tokens":2,"total_tokens":12}})


async def exercise_flow_history(server, root):
    import yaml
    from cordate.app import Node
    from cordate.config.sources import local_directory
    from cordate.scaffold import initialize_project
    from cordate_executors import Driver

    project = initialize_project(root/"flow-project",template="blank",executor="pi",model="sealed/reasoner",
                                 execution_source="configured_executor")
    folder = local_directory(project.root)
    role = project.source_document("characters/researcher.yaml")
    role["execution"] = {"flow":"proof","loop":{"max_cycles":1}}
    (folder/"characters/researcher.yaml").write_text(yaml.safe_dump(role,sort_keys=False))
    steps = [{"id":"draft"},{"id":"review"},{"id":"derive","session":{"action":"resume","step":"draft"}},
             {"id":"check","session":{"action":"resume","step":"review"}}]
    (folder/"flows").mkdir(exist_ok=True)
    (folder/"flows/proof.yaml").write_text(yaml.safe_dump({"steps":steps},sort_keys=False))
    runs = {}
    for half in (steps[:2],steps[2:]):
        # The second half constructs a new node, driver, adapters and SDK workers over the same project.
        async with Node(project.root,auto_drive=False) as node:
            iid = node.runtime.list_instances()[0]["instance_id"]
            driver = Driver(node.config,node.runtime,node.tools,work_root=node.private/"executors")
            try:
                for step in half:
                    key = step["id"]
                    server.watch_live = False
                    server.inputs = []
                    server.scenario = "responses_retry" if key == "draft" else "normal"
                    server.final_text = key+" terminal."
                    await asyncio.wait_for(driver.run_instance(iid),60)
                    eid = node.store.db.execute("SELECT key FROM local WHERE namespace='executions' ORDER BY rowid DESC LIMIT 1").fetchone()[0]
                    run = node.runtime.get_execution(eid)
                    assert run["status"] == "finished" and run["finish_report"]["reason"] == "completed", run["status"]
                    assert run["spec"]["step_id"] == key and len(server.inputs) == (3 if key=="draft" else 1)
                    runs[key] = run
                    if parent := step.get("session",{}).get("step"):
                        assert run["spec"]["session"] == {"action":"resume","id":runs[parent]["session_id"]}
                        assert run["session_parent_execution"] == runs[parent]["execution_id"]
                        assert node.runtime.history.conversation_for(eid) == runs[parent]["execution_id"]
                        payload = json.dumps(server.inputs[0])
                        assert parent+" terminal." in payload
            finally:
                await driver.close()
            if "check" in runs:
                for parent,following in (("draft","derive"),("review","check")):
                    page = node.runtime.history.page(iid,runs[parent]["execution_id"],None,30)
                    texts = [m["content"] for m in page["items"] if m["role"]=="assistant"]
                    expected = (["partial answer","partial answer"] if parent=="draft" else [])
                    assert texts == expected + [parent+" terminal.",following+" terminal."], texts
    print("Pi flow across node restart: two interrupted drafts, both final answers and their separate nonadjacent continuations recovered")


async def exercise_compaction(server, root, adapter):
    model = "fixture/compact"
    caps = await adapter.preflight(model)
    outputs, receipts = [], []

    async def emit(event):
        if event["type"] == "output" and not event.get("delta"):
            outputs.append(event["text"])

    async def invoke(*args):
        raise AssertionError("Compaction called a research tool")

    async def record(request, usage, **options):
        receipts.append((request, usage["total"]))

    for stop, missing_meter in ((True, False), (False, False), (False, True)):
        server.scenario = "compaction_no_meter" if missing_meter else "compaction"
        server.calls, server.tools_seen = 0, []
        outputs.clear()
        receipts.clear()

        async def checkpoint():
            if stop and server.calls:
                raise ResearchError("stop_requested", "Fixture stopped before context compaction")

        context = ExecutionContext(None, emit, invoke, checkpoint, str(root), report_model_usage=record)
        spec = {"execution_id":f"compact-{stop}-{missing_meter}", "mode":"single_round", "model":model,
                "model_admission":caps["model_admission"], "prompt":"Derive the requested bound.",
                "session":{"action":"new"}}
        result = await asyncio.wait_for(adapter.run(spec, context), 45)
        assert result["reason"] == ("stopped" if stop else "completed"), (result["reason"], server.calls)
        assert server.calls == (1 if stop else 2), server.calls
        assert outputs == [LONG_ANSWER] and result["output"] == LONG_ANSWER
        expected = [33000] if stop or missing_meter else [33000, 12]
        assert [total for _, total in receipts] == expected, receipts
        assert len({request for request, _ in receipts}) == len(receipts)
        if stop or missing_meter:
            assert result["usage"] is None
        else:
            assert result["usage"]["tokens"] == sum(expected)
        print(f"Pi automatic compaction, stop={stop}, missing_meter={missing_meter}: "
              f"{server.calls} HTTP POST(s), {result['reason']}")


async def exercise(server, root):
    adapter = PiAdapter({"kind":"pi"})
    model = "fixture/test"
    with patch("cordate_executors.pi.catalog",wraps=catalog) as scanned:
        reports = await asyncio.gather(*(adapter.preflight(model) for _ in range(8)))
        assert scanned.await_count == 1
        assert all(r == reports[0] for r in reports)
    caps = reports[0]
    print("8 concurrent admissions: one real Pi model catalog probe")
    assert caps["native_goal"] and caps["model_admission"]["source"] == "pi:fixture"
    assert caps["reasoning_efforts"] == ["off"]
    relay = await adapter.preflight("relay/fixture/test")
    assert relay["model_admission"]["source"] == "pi:relay"
    events, invocations, totals = [], [], []

    async def invoke(name, args, call):
        invocations.append((name, args))
        return {"status":"completed"}

    async def emit(event):
        events.append(event)

    async def record(request, usage, **options):
        totals.append(usage["total"])

    async def checkpoint():
        pass

    context = ExecutionContext(None, emit, invoke, checkpoint, str(root), report_model_usage=record)
    session = None
    for name in ("tools", "resume", "goal", "blocked", "no_meter", "partial_meter"):
        goal = name in ("goal","blocked")
        server.scenario, server.calls, server.tools_seen = name, 0, []
        spec = {"execution_id":name, "mode":"goal" if goal else "single_round", "model":model,
                "model_admission":caps["model_admission"], "prompt":"Record the result.",
                "session":{"action":"resume","id":session} if name == "resume" else {"action":"new"},
                "tools":[{"id":"state.describe","name":"state.describe","description":"Describe the material",
                          "input_schema":{"type":"object","properties":{}}}]}
        before = len(totals)
        result = await asyncio.wait_for(adapter.run(spec, context), 45)
        assert result["ended_confirmed"] and result["reason"] == ("failed" if name=="blocked" else "completed"), result
        if name in ("no_meter","partial_meter"):
            assert result["usage"] is None
            assert totals[before:] == ([12] if name == "partial_meter" else [])
        else:
            assert result["usage"]["tokens"] == server.calls * 12, result
        if name == "blocked":
            assert result["error"]["code"] == "pi_goal_blocked"
        allowed = {"state__describe","update_goal"} if goal else {"state__describe"}
        assert all(names == allowed for names in server.tools_seen)
        if name == "resume":
            assert result["session_id"] == session
        if goal:
            assert server.calls >= 3, "Goal must continue after an ordinary first answer"
        session = result["session_id"]
        print(f"{name}: {server.calls} local model requests, {result['reason']}")
    assert invocations == [("state.describe", {})] * 2
    server.calls = 0
    missing = {**spec, "session":{"action":"resume","id":"missing.jsonl"}}
    result = await adapter.run(missing,context)
    assert result["reason"] == "not_started" and result["error"]["code"] == "pi_session_missing"
    assert result["usage"]["tokens"] == 0 and server.calls == 0

    observed = asyncio.Event()
    async def observe_start(event):
        if event["type"] == "started":
            observed.set()
            await asyncio.sleep(.1)
    async def stop_at_launch():
        if observed.is_set():
            raise ResearchError("stop_requested", "Fixture stopped before dispatch")
    context.emit, context.checkpoint = observe_start, stop_at_launch
    result = await adapter.run(spec,context)
    assert observed.is_set() and server.calls == 0
    assert result["reason"] == "stopped" and result["usage"]["tokens"] == 0
    print("missing session and stop before launch: zero provider requests")
    context.emit, context.checkpoint = emit, checkpoint
    for scenario, stop in (("busy", False), ("busy", True), ("tools", True)):
        server.scenario, server.calls, server.tools_seen = scenario, 0, []
        tool_count, receipt_count = len(invocations), len(totals)
        async def check_next_request():
            if stop and (len(invocations) > tool_count if scenario == "tools" else server.calls > 0):
                raise ResearchError("stop_requested", "Fixture stopped before next model request")
        context.checkpoint = check_next_request
        result = await asyncio.wait_for(adapter.run({**spec, "execution_id":f"{scenario}-{stop}"},context),45)
        assert result["ended_confirmed"] and result["usage"] is None, result
        assert result["reason"] == ("stopped" if stop else "completed")
        assert server.calls == (1 if stop else 2)
        expected_tools = [("state.describe", {})] if scenario == "tools" else []
        assert invocations[tool_count:] == expected_tools
        assert totals[receipt_count:] == ([] if stop and scenario == "busy" else [12])
        if stop:
            assert result["error"]["code"] == "stop_requested"
        print(f"Chat Completions {scenario}, stop={stop}: {server.calls} HTTP POST(s), {result['reason']}")

    context.checkpoint = checkpoint
    server.scenario, server.inputs = "responses_retry", []
    retry_model = "sealed/reasoner"
    retry_caps = await adapter.preflight(retry_model)
    retry_spec = {**spec, "execution_id":"responses-retry", "mode":"single_round", "model":retry_model,
                  "model_admission":retry_caps["model_admission"], "session":{"action":"new"}}
    server.public_seen = threading.Event()
    server.watch_live = True
    server.seen_before_eof = False
    events.clear()
    async def receive_public(event):
        await emit(event)
        if event.get("type") == "output" and event.get("text") == "partial answer":
            server.public_seen.set()
    context.emit = receive_public
    before, prior_tools = len(totals), len(invocations)
    result = await asyncio.wait_for(adapter.run(retry_spec, context),45)
    assert result["reason"] == "completed" and result["output"] == "Finished.", result
    completed_session = result["session_id"]
    assert server.seen_before_eof, "public output was held until the provider stream closed"
    server.watch_live = False
    assert result["usage"] is None and totals[before:] == [12]
    public = [event for event in events if event["type"] == "output"]
    snapshots = [(event["item"], event["text"]) for event in public if not event.get("delta")]
    assert snapshots == [("1","partial answer"), ("2","partial answer"), ("3","Finished.")], snapshots
    assert all(event["text"] in ("partial answer","Finished.") for event in public)
    assert len(server.inputs) == 3
    expected = [[], ["rs_a"], ["rs_a", "rs_b"]]
    for items, ids in zip(server.inputs,expected):
        carried = [item for item in items if item.get("type") == "reasoning"]
        assert [item["id"] for item in carried] == ids, ([item["id"] for item in carried],ids)
        assert all(item["encrypted_content"] == "fixture-"+item["id"] for item in carried)
        assert [item for item in items if item.get("type") != "reasoning"] == server.inputs[0]
    assert len(invocations) == prior_tools
    print("two Responses stream interruptions: next POSTs contain one then two distinct completed reasoning items")

    server.inputs = []
    async def stop_before_retry():
        if server.inputs:
            raise ResearchError("stop_requested", "Fixture stopped between model attempts")
    context.checkpoint = stop_before_retry
    follow_up = {**retry_spec, "execution_id":"stop-between-attempts", "prompt":"Derive the next bound.",
                 "session":{"action":"resume","id":completed_session}}
    result = await asyncio.wait_for(adapter.run(follow_up,context),45)
    assert result["reason"] == "stopped" and result["ended_confirmed"] and result["usage"] is None, result
    assert result["output"] == "partial answer"
    assert len(server.inputs) == 1
    print("stop during Responses backoff: no second provider request")

    server.scenario, server.inputs = "resume_after_stop", []
    context.emit, context.checkpoint = emit, checkpoint
    resume = {**retry_spec, "execution_id":"resume-after-stop", "prompt":"Continue the saved session.",
              "session":{"action":"resume", "id":result["session_id"]}}
    result = await asyncio.wait_for(adapter.run(resume,context),45)
    assert result["reason"] == "completed" and result["session_id"] == resume["session"]["id"]
    resumed_input, = server.inputs
    history = [(item.get("role"), json.dumps(item.get("content"))) for item in resumed_input]
    for role, text in (("user",retry_spec["prompt"]), ("assistant","Finished."),
                       ("user",follow_up["prompt"]), ("user",resume["prompt"])):
        assert any(author == role and text in content for author, content in history), (role,text)
    assert all(item.get("id") != "rs_a" for item in resumed_input)
    print("new worker recovered the earlier question and final answer, the interrupted question and the continuation, with no rs_a replay")

    server.scenario, server.inputs = "large_public_answer", []
    server.large_text = "A" * (8 * 1024 * 1024) + "证明🙂"
    events.clear()
    result = await asyncio.wait_for(adapter.run({**retry_spec,"execution_id":"large-answer"},context),45)
    assert result["reason"] == "completed" and result["usage"]["tokens"] == 12
    assert result["output"] == server.large_text and len(server.inputs) == 1
    assert [e["text"] for e in events if e["type"] == "output"] == [server.large_text]
    print("public answer over 8 MiB: complete text and provider usage delivered")
    await exercise_compaction(server, root, adapter)
    await adapter.close()
    assert totals and all(n == 12 for n in totals)
    await exercise_flow_history(server,root)


def main():
    tests = Path(__file__).resolve().parents[1] / "tests"
    subprocess.run(["node","--test",str(tests/"pi_retry.test.mjs"),str(tests/"pi_output.test.mjs")],check=True)
    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1",0), Provider) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        root = Path(tmp)
        auth = root/"pi"
        auth.mkdir()
        model = {"id":"test","input":["text"],"reasoning":False,"contextWindow":64000,"maxTokens":512}
        provider = {"api":"openai-completions", "apiKey":"local-test",
                    "baseUrl":f"http://127.0.0.1:{server.server_port}/v1",
                    "models":[model,{**model,"id":"compact","contextWindow":40000,"maxTokens":24000}]}
        # A relay can offer a bare ID equal to another provider's fully qualified ID.
        relay = {**provider, "models":[{**model,"id":"fixture/test"}]}
        sealed = {**provider, "api":"openai-responses", "models":[{**model,"id":"reasoner","reasoning":True}]}
        (auth/"models.json").write_text(json.dumps({"providers":{"fixture":provider,"relay":relay,"sealed":sealed}}))
        env = {"PATH":os.environ["PATH"],"npm_config_cache":str(root/"npm-cache"),"XDG_DATA_HOME":tmp,"PI_CODING_AGENT_DIR":str(auth),"PI_OFFLINE":"1"}
        if os.name == "nt":
            env.update({k:os.environ[k] for k in ("SystemRoot","TEMP","TMP","APPDATA") if k in os.environ})
        try:
            with patch.dict(os.environ,env,clear=True):
                asyncio.run(exercise(server,root))
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
