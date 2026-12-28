from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4
from zipfile import ZipFile

import httpx
import uvicorn

from cordate.app import Node
from cordate.scaffold import initialize_project
from cordate.web.server import create_app


API = "/api/external/v1"
PROOF = "theorem demo : True := by\n  trivial\n".encode()
NOTES = "# 证明说明\n引用：原题。\n".encode()


def one_page_pdf():
    pdf = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate((
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] >>",
    ), 1):
        offsets.append(len(pdf))
        pdf.extend(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(b"xref\n0 4\n0000000000 65535 f \n")
    for offset in offsets:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(f"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(pdf)


PDF = one_page_pdf()
FILES = {"Proof.lean": ("text/plain", PROOF), "notes.md": ("text/markdown", NOTES),
         "appendix.pdf": ("application/pdf", PDF)}


class UrllibClient:
    def __init__(self, base_url):
        self.base_url = base_url
        self.opener = build_opener(ProxyHandler({}))

    async def request(self, method, path, *, headers=None, body=None, content=None):
        headers = dict(headers or {})
        if body is not None:
            content = json.dumps(body, ensure_ascii=False).encode()
            headers["Content-Type"] = "application/json"
        request = Request(self.base_url + path, data=content, headers=headers, method=method)

        def send():
            try:
                response = self.opener.open(request, timeout=5)
            except HTTPError as error:
                response = error
            with response:
                return httpx.Response(response.code, headers=response.headers.items(), content=response.read())

        return await asyncio.to_thread(send)


class ExternalTaskHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work_dir = Path(temp.name)
        project = self.work_dir / "project"
        initialize_project(project, template="demo")

        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        self.port = listener.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.node = await Node(project, auto_drive=False, mcp_endpoint=self.base_url + "/mcp").start()
        self.addAsyncCleanup(self.node.close)
        self.operator = {"Authorization": "Bearer " + self.node.auth.token_file.read_text().strip()}

        app = create_app(self.node, manage_lifecycle=False)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        serving = asyncio.create_task(server.serve(sockets=[listener]))

        async def stop_server():
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=5)

        self.addAsyncCleanup(stop_server)
        async with asyncio.timeout(5):
            while not server.started:
                if serving.done():
                    await serving
                    self.fail("Loopback server exited during startup")
                await asyncio.sleep(0.01)

        self.httpx = httpx.AsyncClient(base_url=self.base_url, timeout=5, trust_env=False)
        self.addAsyncCleanup(self.httpx.aclose)
        self.urllib = UrllibClient(self.base_url)

    def response_json(self, response, status):
        self.assertEqual(status, response.status_code, response.text)
        return response.json()

    async def request(self, method, path, *, client=None, auth=None, body=None, content=None,
                      media_type=None, key=None):
        headers = dict(auth or {})
        if method == "POST":
            headers["Idempotency-Key"] = key or uuid4().hex
        if media_type:
            headers["Content-Type"] = media_type
        if isinstance(client, UrllibClient):
            return await client.request(method, API + path, headers=headers, body=body, content=content)
        return await self.httpx.request(method, API + path, headers=headers, json=body, content=content)

    async def credential(self, name, role):
        result = self.response_json(await self.request(
            "POST", "/credentials", auth=self.operator, body={"name": name, "role": role},
        ), 201)
        self.assertTrue(result["actor_id"])
        self.assertEqual(role, result["role"])
        return {"Authorization": "Bearer " + result["token"]}

    async def publish(self, mode, *, visibility="public", inputs=None, files=FILES, output_files=None):
        if output_files is None:
            output_files = [{"path": name, "media_type": media_type, "required": True}
                            for name, (media_type, _) in files.items()]
        spec = {
            "content": {"description": "核查一个 Lean 引理。", "inputs": inputs or []},
            "instructions": "保留引理的陈述并交付复现说明。",
            "output_format": {"files": output_files},
            "meta": {"visibility": visibility, "participation_mode": mode},
        }
        task = self.response_json(await self.request("POST", "/tasks", auth=self.operator, body=spec), 201)
        self.assertEqual(spec["content"]["description"], task["content"]["description"])
        self.assertEqual(inputs or [], task["content"].get("inputs", []))
        self.assertEqual(spec["instructions"], task["instructions"])
        self.assertEqual(spec["output_format"], task["output_format"])
        self.assertEqual(mode, task["meta"]["participation_mode"])
        self.assertEqual("open", task["meta"]["status"])
        return "/tasks/" + task["meta"]["id"], task["meta"]["task_revision"]

    async def upload(self, path, name, media_type, data, *, client=None, auth):
        result = self.response_json(await self.request(
            "POST", path + "/artifacts?" + urlencode({"filename": name}),
            client=client, auth=auth, content=data, media_type=media_type,
        ), 201)
        return {"path": name, "artifact_id": result["artifact_id"]}

    async def upload_files(self, path, files, *, client=None, auth):
        artifacts = []
        for name, (media_type, data) in files.items():
            artifacts.append(await self.upload(path, name, media_type, data, client=client, auth=auth))
        return artifacts

    async def test_external_openapi_can_be_read_without_credentials(self):
        schema = self.response_json(await self.request("GET", "/openapi.json", client=self.urllib), 200)
        self.assertEqual("3.1.0", schema["openapi"])
        publish = schema["paths"]["/tasks"]["post"]
        self.assertTrue(publish["summary"])
        self.assertTrue(publish["x-summary-zh-CN"])
        self.assertEqual({"content", "instructions", "output_format", "meta"},
                         set(schema["components"]["schemas"]["PublishTask"]["required"]))

    async def test_cli_and_stdio_mcp_connect_to_task_api_in_both_languages(self):
        author = await self.credential("client-worker", "contributor")
        notes_only = {"notes.md": FILES["notes.md"]}
        task, revision = await self.publish("parallel", visibility="restricted", files=notes_only)
        task_id = task.removeprefix("/tasks/")
        token_file = self.work_dir / "external-token"
        token_file.write_text(author["Authorization"].removeprefix("Bearer "), encoding="utf-8")
        token_file.chmod(0o600)
        local_notes = self.work_dir / "notes.md"
        local_notes.write_bytes(NOTES)
        cli = ["-m", "cordate", "external", "--url", self.base_url, "--token-file", str(token_file)]

        def client_env(locale):
            return {**os.environ, "CORDATE_LANG": locale, "COLUMNS": "120", "PYTHONUTF8": "1",
                    "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}

        async def run_cli(*args, env):
            process = await asyncio.create_subprocess_exec(
                sys.executable, *cli, *args, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), 10)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            self.assertEqual(0, process.returncode, stderr.decode(errors="replace"))
            return stdout.decode()

        uploaded = json.loads(await run_cli("upload", str(local_notes), "--task", task_id,
                                            "--media-type", "text/markdown", "--key", "cli-upload",
                                            env=client_env("en")))
        downloaded = self.work_dir / "round-trip.md"
        await run_cli("download", uploaded["artifact_id"], str(downloaded), env=client_env("zh-CN"))
        self.assertEqual(NOTES, downloaded.read_bytes())

        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except ImportError:
            self.skipTest("Install Cordate's host extra for stdio MCP verification")

        for locale, help_text, tool_description in (
            ("en", "Project or external API URL", "List visible research tasks."),
            ("zh-CN", "项目 URL 或外部接口 URL", "列出可见科研任务。"),
        ):
            with self.subTest(locale=locale):
                env = client_env(locale)
                self.assertIn(help_text, await run_cli("--help", env=env))
                listed = json.loads(await run_cli("get", "/tasks", env=env))
                self.assertEqual([task_id], [item["meta"]["id"] for item in listed["items"]])
                server = StdioServerParameters(command=sys.executable, args=[*cli, "mcp"], env=env)
                async with asyncio.timeout(15), stdio_client(server) as streams, ClientSession(*streams) as client:
                    await client.initialize()
                    tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                    self.assertEqual(tool_description, tools["list_tasks"].description)
                    found = await client.call_tool("get_task", {"task_id": task_id})
                    self.assertFalse(found.isError, found.content)
                    self.assertEqual(revision, json.loads(found.content[0].text)["meta"]["task_revision"])
                    submitted = await client.call_tool("submit_result", {
                        "task_id": task_id, "task_revision": revision, "key": "stdio-submission",
                        "artifacts": [{"path": "notes.md", "artifact_id": uploaded["artifact_id"]}],
                    })
                    self.assertFalse(submitted.isError, submitted.content)
                    result = json.loads(submitted.content[0].text)
                    self.assertEqual("in_review", result["status"])
                    found = await client.call_tool("list_my_submissions")
                    self.assertFalse(found.isError, found.content)
                    self.assertEqual([result["submission_id"]],
                                     [item["submission_id"] for item in json.loads(found.content[0].text)["items"]])

    async def test_parallel_work_and_review_over_independent_http_clients(self):
        first = await self.credential("first-worker", "contributor")
        second = await self.credential("second-worker", "contributor")
        reviewer = await self.credential("independent-reviewer", "reviewer")
        self.assertNotEqual(first, second)
        self.assertEqual(401, (await self.httpx.get("/api/status", headers=first)).status_code)
        self.assertEqual(403, (await self.request("POST", "/tasks", auth=first, body={})).status_code)

        original = await self.upload("", "input.txt", "text/plain", b"Original statement\r\n", auth=self.operator)
        self.assertEqual(404, (await self.request("GET", "/artifacts/" + original["artifact_id"],
                                                  auth=reviewer)).status_code)
        task, revision = await self.publish("parallel", inputs=[{
            "name": "input.txt", "artifact_id": original["artifact_id"],
        }])
        restricted, _ = await self.publish("exclusive", visibility="restricted")
        public_list = self.response_json(await self.request("GET", "/tasks"), 200)
        self.assertEqual([task.split("/")[-1]], [row["meta"]["id"] for row in public_list["items"]])
        listed = self.response_json(await self.request("GET", "/tasks", client=self.urllib, auth=second), 200)
        self.assertIn(restricted.split("/")[-1], [row["meta"]["id"] for row in listed["items"]])
        self.assertEqual(404, (await self.request("GET", restricted)).status_code)
        supplied = await self.request("GET", "/artifacts/" + original["artifact_id"], client=self.urllib, auth=second)
        self.assertEqual(200, supplied.status_code)
        self.assertEqual(b"Original statement\r\n", supplied.content)

        reports = await asyncio.gather(
            self.request("POST", task + "/participations", auth=first, body={"task_revision": revision}),
            self.request("POST", task + "/participations", client=self.urllib, auth=second,
                         body={"task_revision": revision}),
        )
        first_report, second_report = [self.response_json(report, 201) for report in reports]
        self.assertNotEqual(first_report["participation_id"], second_report["participation_id"])

        first_files, second_files = await asyncio.gather(
            self.upload_files(task, FILES, auth=first),
            self.upload_files(task, FILES, client=self.urllib, auth=second),
        )
        self.assertEqual(404, (await self.request("GET", "/artifacts/" + first_files[0]["artifact_id"],
                                                  auth=reviewer)).status_code)
        first_sub, second_sub = [self.response_json(result, 201) for result in await asyncio.gather(
            self.request("POST", task + "/submissions", auth=first, key="parallel-submit",
                         body={"task_revision": revision, "artifacts": first_files}),
            self.request("POST", task + "/submissions", client=self.urllib, auth=second, key="parallel-submit",
                         body={"task_revision": revision, "artifacts": second_files}),
        )]
        self.assertNotEqual(first_sub["submission_id"], second_sub["submission_id"])
        self.assertEqual(1, first_sub["version"])
        self.assertEqual(1, second_sub["version"])

        for artifact in first_files:
            url = "/artifacts/" + artifact["artifact_id"]
            media_type, data = FILES[artifact["path"]]
            for auth in (first, reviewer):
                downloaded = await self.request("GET", url, client=self.urllib, auth=auth)
                self.assertEqual(200, downloaded.status_code, downloaded.text)
                self.assertEqual(media_type, downloaded.headers["Content-Type"].split(";")[0])
                self.assertEqual(data, downloaded.content)
            for auth in (None, second):
                self.assertEqual(404, (await self.request("GET", url, auth=auth)).status_code)

        url = "/submissions/" + first_sub["submission_id"]
        feedback = {"version": 1, "decision": "request_changes",
                    "comments": [{"path": "notes.md", "location": "line 2", "message": "补充复现命令。"}]}
        forbidden = await self.request("POST", url + "/reviews", auth=first, body=feedback)
        self.assertEqual(403, forbidden.status_code, forbidden.text)
        review = self.response_json(await self.request("POST", url + "/reviews", auth=reviewer, body=feedback), 201)
        waiting = self.response_json(await self.request("GET", "/me/submissions?status=changes_requested", auth=first), 200)
        self.assertEqual([first_sub["submission_id"]], [item["submission_id"] for item in waiting["items"]])
        pending = self.response_json(await self.request("GET", url, auth=first), 200)
        self.assertEqual(feedback["comments"], pending["reviews"][0]["comments"])

        revised_notes = await self.upload(task, "notes.md", "text/markdown", NOTES + b"\nlake env lean Proof.lean\n",
                                          auth=first)
        self.assertEqual(404, (await self.request("GET", "/artifacts/" + revised_notes["artifact_id"],
                                                  auth=reviewer)).status_code)
        revised_files = [revised_notes if artifact["path"] == "notes.md" else artifact for artifact in first_files]
        revised = self.response_json(await self.request("POST", url + "/versions", auth=first, body={
            "base_version": first_sub["version"], "review_id": review["review_id"], "change_summary": "已补上复现命令。",
            "artifacts": revised_files,
        }), 201)
        self.assertEqual(first_sub["submission_id"], revised["submission_id"])
        self.assertEqual(2, revised["version"])
        self.assertEqual(200, (await self.request("GET", "/artifacts/" + revised_notes["artifact_id"],
                                                  auth=reviewer)).status_code)
        stale = await self.request("POST", url + "/reviews", auth=reviewer,
                                   body={"version": 1, "decision": "accept", "comments": []})
        self.assertEqual(409, stale.status_code, stale.text)
        verdict = await self.request("POST", url + "/reviews", auth=reviewer,
                                     body={"version": 2, "decision": "accept", "comments": []})
        self.response_json(verdict, 201)
        detail = self.response_json(await self.request("GET", url, auth=first), 200)
        self.assertEqual("accepted", detail["status"])
        self.assertEqual(2, detail["version"])
        self.assertEqual([1, 2], [version["version"] for version in detail["versions"]])
        self.assertEqual({(1, "request_changes"), (2, "accept")},
                         {(review["version"], review["decision"]) for review in detail["reviews"]})
        original_artifact = next(artifact["artifact_id"] for artifact in first_files if artifact["path"] == "notes.md")
        old_notes = await self.request("GET", "/artifacts/" + original_artifact, auth=first)
        self.assertEqual(200, old_notes.status_code)
        self.assertEqual(NOTES, old_notes.content)
        task_after_acceptance = self.response_json(await self.request("GET", task), 200)
        self.assertEqual("open", task_after_acceptance["meta"]["status"])
        other = self.response_json(await self.request("GET", "/submissions/" + second_sub["submission_id"],
                                                      client=self.urllib, auth=second), 200)
        self.assertEqual(second_sub["status"], other["status"])

    async def test_only_one_concurrent_claim_wins_and_its_acceptance_closes_exclusive_task(self):
        first = await self.credential("claimant-one", "contributor")
        second = await self.credential("claimant-two", "contributor")
        reviewer = await self.credential("exclusive-reviewer", "reviewer")
        clients = [(None, first), (self.urllib, second)]
        proof_only = {"Proof.lean": FILES["Proof.lean"]}
        task, revision = await self.publish("exclusive", files=proof_only)
        claim_url = task + "/participations"
        claim_body = {"task_revision": revision}
        claims = await asyncio.gather(*(self.request("POST", claim_url, client=client, auth=auth, body=claim_body)
                                        for client, auth in clients))
        self.assertEqual([201, 409], sorted(response.status_code for response in claims),
                         [response.text for response in claims])
        winner = next(index for index, response in enumerate(claims) if response.status_code == 201)
        loser = 1 - winner
        claim = claims[winner].json()
        self.assertEqual("claim_taken", claims[loser].json()["error"]["code"])
        client, auth = clients[winner]
        artifacts = await self.upload_files(task, proof_only, client=client, auth=auth)
        self.assertTrue(claim["expires_at"])
        self.response_json(await self.request("POST", f"/participations/{claim['participation_id']}/renew",
                                              client=client, auth=auth, body={}), 200)
        submitted = self.response_json(await self.request("POST", task + "/submissions", client=client, auth=auth,
            body={"task_revision": revision, "participation_id": claim["participation_id"], "artifacts": artifacts}), 201)
        client, auth = clients[loser]
        blocked = await self.request("POST", claim_url, client=client, auth=auth, body=claim_body)
        self.assertEqual(409, blocked.status_code, blocked.text)
        self.response_json(await self.request("POST", "/submissions/" + submitted["submission_id"] + "/reviews",
            auth=reviewer, body={"version": 1, "decision": "accept", "comments": []}), 201)
        view = self.response_json(await self.request("GET", task), 200)
        self.assertEqual("closed", view["meta"]["status"])
        too_late = await self.request("POST", claim_url, client=client, auth=auth, body=claim_body)
        self.assertEqual(409, too_late.status_code, too_late.text)

    async def test_expired_claim_cannot_submit_and_other_contributor_can_claim(self):
        first = await self.credential("first-claimant", "contributor")
        second = await self.credential("next-claimant", "contributor")
        proof_only = {"Proof.lean": FILES["Proof.lean"]}
        task, revision = await self.publish("exclusive", files=proof_only)
        body = {"task_revision": revision}
        claim_url = task + "/participations"
        original = self.response_json(await self.request("POST", claim_url, auth=first, body=body), 201)
        artifacts = await self.upload_files(task, proof_only, auth=first)
        after_expiry = datetime.fromisoformat(original["expires_at"]) + timedelta(seconds=1)
        with patch("cordate.external_tasks._now", return_value=after_expiry):
            replacement = self.response_json(await self.request("POST", claim_url, client=self.urllib,
                                                               auth=second, body=body), 201)
            self.assertNotEqual(original["participation_id"], replacement["participation_id"])
            late = await self.request("POST", task + "/submissions", auth=first,
                                      body={**body, "participation_id": original["participation_id"],
                                            "artifacts": artifacts})
            self.assertEqual("lease_expired", self.response_json(late, 409)["error"]["code"])

    async def test_json_schema_and_mixed_file_formats(self):
        author = await self.credential("artifact-worker", "contributor")
        reviewer = await self.credential("artifact-reviewer", "reviewer")
        formats = [
            {"path": "result.json", "media_type": "application/json", "required": True,
             "schema": {"type": "object", "required": ["count"], "additionalProperties": False,
                        "properties": {"count": {"type": "integer", "minimum": 1}}}},
            {"path": "summary.tex", "media_type": "application/x-tex", "required": True},
            {"path": "data.csv", "media_type": "text/csv", "required": True},
            {"path": "support.zip", "media_type": "application/zip", "required": False},
        ]
        task, revision = await self.publish("parallel", output_files=formats)
        submission_url = task + "/submissions"
        report = self.response_json(await self.request("POST", task + "/participations", auth=author,
                                                       body={"task_revision": revision}), 201)
        archive = io.BytesIO()
        with ZipFile(archive, "w") as zipped:
            zipped.writestr("notes.txt", "Reference notes\n")
        files = {
            "result.json": ("application/json", b'{"count": 2}\r\n'),
            "summary.tex": ("application/x-tex", b"\\documentclass{article}\n\\begin{document}Results\\end{document}\n"),
            "data.csv": ("text/csv", b"case,value\r\n1,2\r\n"),
            "support.zip": ("application/zip", archive.getvalue()),
        }
        artifacts = await self.upload_files(task, files, client=self.urllib, auth=author)
        bad_json = await self.upload(task, "result.json", "application/json", b'{"count": "2"}', auth=author)
        rejected = await self.request("POST", submission_url, auth=author,
                                      body={"task_revision": revision, "artifacts": [bad_json, *artifacts[1:]]})
        error = self.response_json(rejected, 422)["error"]
        self.assertIn("JSON Schema", error["message"])
        empty = self.response_json(await self.request("GET", submission_url, auth=reviewer), 200)
        self.assertEqual([], empty["items"])
        after_report = datetime.fromisoformat(report["expires_at"]) + timedelta(seconds=1)
        with patch("cordate.external_tasks._now", return_value=after_report):
            submitted = self.response_json(await self.request("POST", submission_url, auth=author,
                body={"task_revision": revision, "participation_id": report["participation_id"],
                      "artifacts": artifacts}), 201)
        self.assertEqual("in_review", submitted["status"])
        for artifact in artifacts:
            with self.subTest(path=artifact["path"]):
                media_type, original = files[artifact["path"]]
                response = await self.request("GET", "/artifacts/" + artifact["artifact_id"], auth=reviewer)
                self.assertEqual(200, response.status_code)
                self.assertEqual(media_type, response.headers["Content-Type"].split(";")[0])
                self.assertEqual(original, response.content)

    async def test_manual_close_preserves_pending_revision_and_blocks_fresh_work(self):
        author = await self.credential("pending-revision-worker", "contributor")
        newcomer = await self.credential("new-worker", "contributor")
        reviewer = await self.credential("close-reviewer", "reviewer")
        proof_only = {"Proof.lean": FILES["Proof.lean"]}
        task, revision = await self.publish("exclusive", files=proof_only)
        claim = self.response_json(await self.request("POST", task + "/participations", auth=author,
                                                     body={"task_revision": revision}), 201)
        artifacts = await self.upload_files(task, proof_only, auth=author)
        submission = self.response_json(await self.request("POST", task + "/submissions", auth=author, body={
            "task_revision": revision, "participation_id": claim["participation_id"], "artifacts": artifacts,
        }), 201)
        url = "/submissions/" + submission["submission_id"]
        review = self.response_json(await self.request("POST", url + "/reviews", auth=reviewer, body={
            "version": 1, "decision": "request_changes", "comments": [{"message": "Explain the proof tactic."}],
        }), 201)
        manual_reason = "Close the application window while completing existing work."
        closed = self.response_json(await self.request("POST", task + "/close", auth=self.operator,
                                                      body={"reason": manual_reason}), 200)
        self.assertEqual("closed", closed["meta"]["status"])
        fresh_work = await self.request("POST", task + "/participations", client=self.urllib, auth=newcomer,
                                        body={"task_revision": revision})
        self.assertEqual("task_closed", self.response_json(fresh_work, 409)["error"]["code"])
        fresh_upload = await self.request("POST", task + "/artifacts?filename=Proof.lean", auth=newcomer,
                                          content=PROOF, media_type="text/plain")
        self.assertEqual("task_closed", self.response_json(fresh_upload, 409)["error"]["code"])

        amended = await self.upload(task, "Proof.lean", "text/plain", PROOF + b"-- Trivial proves True.\n", auth=author)
        revised = self.response_json(await self.request("POST", url + "/versions", auth=author, body={
            "base_version": 1, "review_id": review["review_id"], "change_summary": "Explain trivial.",
            "artifacts": [amended],
        }), 201)
        self.assertEqual(2, revised["version"])
        accepted = self.response_json(await self.request("POST", url + "/reviews", auth=reviewer,
                                                        body={"version": 2, "decision": "accept"}), 201)
        self.assertEqual("accepted", accepted["status"])
        task_after_acceptance = self.response_json(await self.request("GET", task), 200)["meta"]
        self.assertEqual("closed", task_after_acceptance["status"])
        self.assertEqual(manual_reason, task_after_acceptance["close_reason"])
        self.assertEqual(submission["submission_id"], task_after_acceptance["accepted_submission_id"])

    async def test_retry_after_discarded_http_response_creates_one_submission(self):
        author = await self.credential("retrying-worker", "contributor")
        reviewer = await self.credential("retry-reviewer", "reviewer")
        proof_only = {"Proof.lean": FILES["Proof.lean"]}
        task, revision = await self.publish("parallel", files=proof_only)
        artifacts = await self.upload_files(task, proof_only, auth=author)
        path = task + "/submissions"
        payload = {"task_revision": revision, "artifacts": artifacts}
        key = "lost-response"
        body = json.dumps(payload).encode()
        _, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            writer.write((f"POST {API}{path} HTTP/1.1\r\n"
                          f"Host: 127.0.0.1:{self.port}\r\n"
                          f"Authorization: {author['Authorization']}\r\n"
                          f"Idempotency-Key: {key}\r\n"
                          "Content-Type: application/json\r\n"
                          f"Content-Length: {len(body)}\r\n\r\n").encode() + body)
            await writer.drain()
            async with asyncio.timeout(5):
                while True:
                    observed = self.response_json(await self.request("GET", path, auth=reviewer), 200)["items"]
                    if observed:
                        break
                    await asyncio.sleep(0.02)
        finally:
            # The submitting client loses the response. The reviewer did observe the commit.
            writer.close()
            await writer.wait_closed()

        retried = self.response_json(await self.request("POST", path, client=self.urllib, auth=author,
                                                       body=payload, key=key), 201)
        self.assertEqual([retried["submission_id"]], [entry["submission_id"] for entry in observed])
        conflict = await self.request("POST", path, auth=author, body={**payload, "artifacts": []}, key=key)
        self.assertEqual("idempotency_conflict", self.response_json(conflict, 409)["error"]["code"])
        final_list = self.response_json(await self.request("GET", path, auth=reviewer), 200)["items"]
        self.assertEqual([retried["submission_id"]], [entry["submission_id"] for entry in final_list])
