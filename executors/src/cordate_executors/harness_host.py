"""One native Harness runtime for concurrent, independently bound SDK sessions."""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
import secrets
import tempfile

import httpx
import yaml

from cordate.errors import ResearchError
from cordate.util import await_owned


class HarnessHost:
    def __init__(self, factory, kwargs, rows, goal):
        self.private = tempfile.TemporaryDirectory(prefix="cordate-dsh-")
        directory = Path(self.private.name)
        self.secret = secrets.token_hex(32)
        self.address = directory / "port"
        rows.append(
            {
                "insert": [
                    {
                        "id": "cordate-sessions",
                        "name": str(Path(__file__).with_name("harness_sessions.mjs")),
                        "config": {"address": str(self.address), "secret": self.secret, "goal": goal},
                    }
                ]
            }
        )
        patch = directory / "host.yml"
        patch.write_text(yaml.safe_dump(rows, sort_keys=False))
        self.harness = factory(**dict(kwargs, patches=(str(patch),)))
        self.live = set()
        self.users = 0
        self.client = httpx.AsyncClient(trust_env=False)

    async def start(self):
        await await_owned(asyncio.create_task(asyncio.to_thread(self.harness.start)))
        async with asyncio.timeout(10):
            while not self.address.is_file():
                await asyncio.sleep(0.025)
        address = json.loads(self.address.read_text())
        self.pid = address["pid"]
        self.url = "http://127.0.0.1:" + str(int(address["port"]))

    async def control(self, action, sid, value=None):
        response = await self.client.post(
            self.url,
            headers={"Authorization": "Bearer " + self.secret},
            json={"action": action, "id": sid, "value": value},
        )
        if not response.is_success:
            raise ResearchError("harness_session", "Harness session control was rejected")

    async def close(self):
        # The pinned Python SDK reaps its child and joins both reader threads;
        # its Popen stdout/stderr objects still require an explicit close.
        process = getattr(self.harness.client, "_proc", None)
        try:
            await asyncio.to_thread(self.harness.close)
        finally:
            if process and process.poll() is not None:
                for pipe in (process.stdout, process.stderr):
                    if pipe:
                        pipe.close()
            await self.client.aclose()
            self.private.cleanup()


@asynccontextmanager
async def execution_tools(context, descriptors):
    if not descriptors:
        yield {}, []
        return
    if not context.mcp_token or not context.mcp_endpoint:
        raise ResearchError("mcp_unavailable", "DeepSeek tools require the execution-scoped MCP bridge")
    headers = {
        "Authorization": "Bearer " + context.mcp_token,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    async with httpx.AsyncClient(trust_env=False) as client:

        async def call(method, params, identifier=None):
            body = {"jsonrpc": "2.0", "method": method, "params": params}
            if identifier is not None:
                body["id"] = identifier
            response = await client.post(context.mcp_endpoint, headers=headers, json=body)
            response.raise_for_status()
            return response

        init = await call(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "cordate-harness", "version": "1"},
            },
            1,
        )
        headers["Mcp-Session-Id"] = init.headers["Mcp-Session-Id"]
        headers["Mcp-Protocol-Version"] = init.json()["result"]["protocolVersion"]
        try:
            await call("notifications/initialized", {})
            listed = await call("tools/list", {}, 2)
            tools = listed.json()["result"]["tools"]
            expected = {
                (tool.get("id") or tool["name"]).replace(".", "__", 1): tool["input_schema"]
                for tool in descriptors
            }
            actual = {tool["name"]: tool["inputSchema"] for tool in tools}
            if expected != actual or len(actual) != len(tools):
                raise ResearchError("harness_tools", "MCP tools differ from the admitted execution")
            yield headers, tools
        finally:
            try:
                await client.delete(context.mcp_endpoint, headers=headers)
            except httpx.HTTPError:
                pass
