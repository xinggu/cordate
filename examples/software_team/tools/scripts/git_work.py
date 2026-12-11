"""Exchange real Git histories as ordinary shared files. Work in a disposable repository."""

import asyncio
import os
from pathlib import Path
import shutil
import tempfile

from cordate.errors import ResearchError
from cordate.shared_folder import io, relative_path
from cordate.tools.shared_files import save, source


async def git(root, *args, check=True):
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(root.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    process = await asyncio.create_subprocess_exec(
        "git",
        "-c",
        "core.hooksPath=" + os.devnull,
        "-c",
        "user.name=Cordate Team",
        "-c",
        "user.email=team@localhost",
        "-c",
        "commit.gpgSign=false",
        *args,
        cwd=root,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(90):
            out, err = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if check and process.returncode:
        raise ResearchError("git_failed", "Git 无法完成此操作", err[-2000:].decode(errors="replace"))
    return process.returncode, out


async def import_bundle(context, repo, path):
    blob, record = await source(context, path)
    await git(repo, "fetch", "--no-tags", str(blob), "HEAD")
    _, out = await git(repo, "rev-parse", "FETCH_HEAD^{commit}")
    commit = out.decode().strip()
    _, tree = await git(repo, "ls-tree", "-r", "-z", commit)
    for row in tree.rstrip(b"\0").split(b"\0") if tree else ():
        head, name = row.split(b"\t", 1)
        if head.split()[0] not in (b"100644", b"100755"):
            raise ResearchError("git_tree", "项目源码仅接受普通文件")
        relative_path(name.decode())
    return commit, {"material": "shared_files", "id": record["id"]}


async def checkout(context, repo, bundle):
    await git(repo, "init", "-q", "-b", "main")
    commit, ref = await import_bundle(context, repo, bundle)
    await git(repo, "reset", "--hard", commit)
    return ref


async def version(arguments, context):
    if not shutil.which("git"):
        raise ResearchError("git_unavailable", "请在开发节点安装 Git")
    if not arguments["output"].endswith(".bundle"):
        raise ResearchError("invalid_path", "请将 Git 历史保存为 .bundle")
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        repo.mkdir()
        refs = []
        if base := arguments.get("base"):
            refs.append(await checkout(context, repo, base))
        else:
            await git(repo, "init", "-q", "-b", "main")
            await git(repo, "commit", "--allow-empty", "-qm", "Initialize project")
        for branch in arguments.get("merge", []):
            commit, ref = await import_bundle(context, repo, branch)
            refs.append(ref)
            code, _ = await git(repo, "merge", "--no-edit", "--no-ff", commit, check=False)
            if code:
                _, paths = await git(repo, "diff", "--name-only", "--diff-filter=U", "-z")
                conflicts = [p.decode() for p in paths.split(b"\0") if p]
                if not conflicts:
                    raise ResearchError("git_merge", "分支无法合并，请核对共同基线")
                return {"status": "conflict", "paths": conflicts, "inputs": refs}
        for change in arguments.get("files", []):
            path = relative_path(change["path"])
            target = repo / path
            if "source" not in change:
                await git(repo, "rm", "--", path)
                continue
            blob, record = await source(context, change["source"])
            target.parent.mkdir(parents=True, exist_ok=True)
            await io(shutil.copyfile, blob, target)
            refs.append({"material": "shared_files", "id": record["id"]})
            await git(repo, "add", "--", path)
        code, _ = await git(repo, "diff", "--cached", "--quiet", check=False)
        if code:
            await git(repo, "commit", "-qm", arguments["message"])
        _, rev = await git(repo, "rev-parse", "HEAD")
        bundle = Path(tmp) / "project.bundle"
        await git(repo, "bundle", "create", str(bundle), "HEAD", "refs/heads/main")
        with bundle.open("rb") as stream:
            file = await save(context, arguments["output"], stream, arguments.get("previous"))
        return {"status": "committed", "commit": rev.decode().strip(), "file": file, "inputs": refs}
