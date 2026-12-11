"""Run project-specified build/test argv inside a disposable local OCI container."""

import asyncio
import os
from pathlib import Path
import re
import shutil
import tempfile
from uuid import uuid4

from cordate.errors import ResearchError
from cordate.shared_folder import relative_path, io, open_regular, safe_child
from cordate.tools.shared_files import source, save
from .git_work import checkout


async def build(arguments, context):
    runtime = shutil.which("docker") or shutil.which("podman")
    image = os.environ.get("CORDATE_BUILD_IMAGE")
    if not runtime or not image or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:@-]*", image):
        raise ResearchError(
            "build_unconfigured",
            "请安装 Docker 或 Podman 并用 CORDATE_BUILD_IMAGE 指定本机已准备的构建镜像",
        )
    name = "cordate-build-" + uuid4().hex
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        refs = []
        if bundle := arguments.get("bundle"):
            refs.append(await checkout(context, root, bundle))
            shutil.rmtree(root / ".git")
        if not refs and not arguments.get("files"):
            raise ResearchError("build_inputs", "请指定待测试的 Git 包或文件")
        for file in arguments.get("files", []):
            path = relative_path(file)
            blob, record = await source(context, path)
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            await io(shutil.copyfile, blob, target)
            refs.append({"material": "shared_files", "id": record["id"]})
        await context.checkpoint()
        cmd = [
            runtime,
            "run",
            "--rm",
            "--pull=never",
            "--name",
            name,
            "--network=none",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=128",
            "--memory=1g",
            "--cpus=2",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,size=512m",
            "-v",
            str(root) + ":/work",
            "-w",
            "/work",
            "--entrypoint",
            arguments["argv"][0],
            image,
            *arguments["argv"][1:],
        ]
        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        log = bytearray()
        try:
            async with asyncio.timeout(180):
                while chunk := await process.stdout.read(16384):
                    log.extend(chunk)
                    del log[:-32768]
                code = await process.wait()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
                cleanup = await asyncio.create_subprocess_exec(
                    runtime,
                    "rm",
                    "-f",
                    name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await cleanup.wait()
        outputs = []
        if code == 0:
            for artifact in arguments.get("outputs", []):
                path = safe_child(root.resolve(), artifact["path"])
                with open_regular(path) as stream:
                    outputs.append(
                        await save(context, artifact["output"], stream, artifact.get("previous"))
                    )
        return {
            "exit_code": code,
            "log_tail": log.decode(errors="replace"),
            "inputs": refs,
            "image": image,
            "outputs": outputs,
        }
