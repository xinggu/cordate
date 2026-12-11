"""Agent access to shared attachments, using the execution's projected state facade."""

import base64
import binascii
import io

from ..errors import ResearchError
from ..config.loader import FILE_MATERIAL_KINDS
from ..shared_folder import MATERIAL, io as disk_io, relative_path
from .builtins import obj, text


def specs():
    path = text("Relative path in the project shared folder")
    encoding = text("Content encoding, default utf-8", enum=["utf-8", "base64"])
    previous = text("Current record ID, required to replace an existing version")
    material = text("File material identifier; defaults to shared_files")
    return {
        name: {
            "id": name,
            "implementation": name,
            "description": description,
            "input_schema": obj(fields, required),
            "output_schema": obj(extra=True),
        }
        for name, description, fields, required in (
            (
                "shared.read",
                "按材料与相对路径读取文件，返回文件版本编号和内容。",
                {"path": path, "encoding": encoding, "material": material},
                ("path",),
            ),
            (
                "shared.write",
                "保存文件；替换同名文件时提供已读版本编号。",
                {
                    "path": path,
                    "text": text("Complete contents"),
                    "encoding": encoding,
                    "previous": previous,
                    "material": material,
                },
                ("path", "text"),
            ),
        )
    }


async def find(context, path, material=MATERIAL):
    path = relative_path(path)
    states = context._registry.state.config.states
    if states.get(material, {}).get("kind") not in FILE_MATERIAL_KINDS:
        raise ResearchError("not_found_or_not_visible", "没有可访问的文件材料")
    page = await context.state.call(
        "state.query", {"material": material, "filter": {"domain.path": path}, "limit": 1}
    )
    return next(iter(page["items"]), None)


async def source(context, path, material=MATERIAL):
    record = await find(context, path, material)
    if not record or record.get("record_type") != "file" or "content_ref" not in record:
        raise ResearchError("not_found_or_not_visible", "没有可读的共享文件")
    # The state facade has already projected the record through every live permission layer.
    content = await disk_io(context._registry.state._content_exists, record["content_ref"])
    await context.checkpoint()
    return content, record


async def save(context, path, stream, previous=None, mime="application/octet-stream", material=MATERIAL):
    path = relative_path(path)
    existing = await find(context, path, material)
    if (existing or {}).get("id") != previous:
        raise ResearchError("conflict", "该路径已有其他版本，请重新读取后保存")
    action = "replace" if previous else "append"
    schema = await context.state.call("state.describe", {"material": material})
    if action not in schema["allowed_actions"]:
        raise ResearchError("permission_denied", "此角色没有对应的共享文件写入权限")
    content = await disk_io(context._registry.state.import_content_stream, stream, mime, context.identity)
    entry = {"record_type": "file", "domain": {"path": path}, "content_ref": content}
    args = {"material": material}
    if previous:
        args.update(id=previous, replacement=entry, reason="更新共享文件")
    else:
        args["entry"] = entry
    result = await context.state.call("state." + action, args)
    if result["status"] != "committed":
        error = result.get("error") or {}
        raise ResearchError(
            error.get("code", "folder_pending"), error.get("message", "文件等待同步"), result
        )
    return {
        "material": material,
        "id": result["result"]["record_ids"][0],
        "path": path,
        "content_ref": content,
    }


async def access(args, context):
    encoding = args.get("encoding", "utf-8")
    material = args.get("material", MATERIAL)
    try:
        if context._tool_id == "shared.read":
            path, record = await source(context, args["path"], material)
            if record["content_ref"]["size"] > 512 * 1024:
                raise ResearchError("file_size", "大文件请通过共享目录或媒体工具处理")
            data = await disk_io(path.read_bytes)
            return {
                "id": record["id"],
                "path": args["path"],
                "text": base64.b64encode(data).decode() if encoding == "base64" else data.decode(),
            }
        data = (
            base64.b64decode(args["text"], validate=True)
            if encoding == "base64"
            else args["text"].encode()
        )
        return await save(context, args["path"], io.BytesIO(data), args.get("previous"), material=material)
    except (binascii.Error, UnicodeError) as exc:
        raise ResearchError("invalid_encoding", "请检查文件编码") from exc
