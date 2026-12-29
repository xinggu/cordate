"""Resident research files. The execution binding supplies the instance and read scope."""
import base64
import binascii
import os
import secrets
import stat
from contextlib import ExitStack, contextmanager, suppress
from heapq import nsmallest
from pathlib import PureWindowsPath

from ..config.loader import WORKSPACE_TOOLS as TOOLS
from ..errors import ResearchError
from ..spaces import INSTANCE_FILES
from .builtins import obj, text

PAGE = 200
MAX_BYTES = 1024 * 1024


def specs():
    path = text("Relative file or subdirectory, e.g. drafts/lemma.tex")
    encoding = text("Default utf-8. Use base64 for binary files.", enum=["utf-8", "base64"])
    return {
        name: {"id": name, "description": description, "implementation": name,
               "input_schema": obj(fields, required), "output_schema": obj(extra=True)}
        for name, description, fields, required in (
            ("workspace.list", "List this resident instance's private files. Pass after for the next page.",
             {"path": path, "after": text("Last name on the preceding page")}, ()),
            ("workspace.read", "Read a file from this instance's private research directory.",
             {"path": path, "encoding": encoding}, ("path",)),
            ("workspace.write", "保存私有工作进度，后续轮次可继续读取。",
             {"path": path, "text": text("Complete file contents in the chosen encoding"), "encoding": encoding},
             ("path", "text")),
        )
    }


def _parts(path):
    parts = path.split("/") if path else []
    if len(path) > 4096 or any(part in ("", ".", "..") or chr(0) in part for part in parts):
        raise ResearchError("invalid_path", "请使用私有目录内的相对路径")
    if os.name == "nt" and any(
        set(part).intersection('<>:"\\\\|?*') or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
        for part in parts
    ):
        raise ResearchError("invalid_path", "文件名包含系统保留字符")
    return parts


def _link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


@contextmanager
def _directory(root, parts, create=False):
    if os.name == "nt":
        # Windows does not support dir_fd. The framework is the sole writer of this tree.
        folder = root
        for name in parts:
            folder = folder / name
            if create:
                folder.mkdir(mode=0o700, exist_ok=True)
            info = folder.lstat()
            if _link(info) or not stat.S_ISDIR(info.st_mode):
                raise ResearchError("invalid_path", "目录包含无效链接")
        yield folder
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        fd = os.dup(root) if isinstance(root, int) else os.open(root, flags)
        stack.callback(os.close, fd)
        for name in parts:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(name, mode=0o700, dir_fd=fd)
            fd = os.open(name, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


def ensure_directory(root, instance):
    with _directory(root, [INSTANCE_FILES, instance], create=True):
        pass


def _list(folder, after):
    with os.scandir(folder) as entries:
        page = nsmallest(PAGE + 1, (entry.name for entry in entries if entry.name > after))
    files = []
    for name in page[:PAGE]:
        with suppress(FileNotFoundError):
            info = os.stat(name, dir_fd=folder, follow_symlinks=False) if isinstance(folder, int) else (folder / name).lstat()
            if not _link(info) and (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                files.append({"name": name, "directory": stat.S_ISDIR(info.st_mode)})
    return {"files": files, "next": page[PAGE - 1] if len(page) > PAGE else None}


def _read(folder, name, encoding):
    fd = folder if isinstance(folder, int) else None
    path = name if fd is not None else folder / name
    before = os.stat(path, dir_fd=fd, follow_symlinks=False)
    if _link(before) or not stat.S_ISREG(before.st_mode):
        raise ResearchError("invalid_path", "只能读取本目录中的普通文件")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags, dir_fd=fd), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not os.path.samestat(info, before) or info.st_nlink != 1:
            raise ResearchError("invalid_path", "文件归属发生变化")
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ResearchError("file_size", "文件超过单次工具读取上限")
    return {"text": base64.b64encode(data).decode("ascii") if encoding == "base64" else data.decode("utf-8")}


def _write(folder, name, data):
    fd = folder if isinstance(folder, int) else None
    temp = ".write-" + secrets.token_hex(16)
    temp_path = temp if fd is not None else folder / temp
    final_path = name if fd is not None else folder / name
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    stream = os.fdopen(os.open(temp_path, flags, 0o600, dir_fd=fd), "wb")
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, final_path, src_dir_fd=fd, dst_dir_fd=fd)
        if fd is not None:
            os.fsync(fd)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp_path, dir_fd=fd)


def access(root, instance, scope, tool, args):
    parts = _parts(args.get("path", ""))
    listing = tool == "workspace.list"
    if not listing and not parts:
        raise ResearchError("invalid_path", "请填写相对文件名")
    try:
        with _directory(root, [INSTANCE_FILES, instance, scope], create=True) as base:
            with _directory(base, parts if listing else parts[:-1], create=tool == "workspace.write") as folder:
                if listing:
                    return _list(folder, args.get("after", ""))
                encoding = args.get("encoding", "utf-8")
                if tool == "workspace.read":
                    return _read(folder, parts[-1], encoding)
                if tool != "workspace.write":
                    raise ResearchError("invalid_tool", "未知的私有文件操作")
                data = base64.b64decode(args["text"], validate=True) if encoding == "base64" else args["text"].encode()
                _write(folder, parts[-1], data)
                return {"path": args["path"], "bytes": len(data)}
    except (OSError, UnicodeError, binascii.Error) as exc:
        raise ResearchError("workspace_file", "无法在本实例的可读范围内访问该文件，请检查文件路径和编码") from exc
