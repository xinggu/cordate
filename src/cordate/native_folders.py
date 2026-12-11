"""Native file manager actions for the trusted local operator."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

from .errors import ResearchError


def open_folder(path):
    path = Path(path)
    if path.is_symlink() or not path.is_dir():
        raise ResearchError("folder_offline", "目录已离线或不存在", {"path": str(path)})
    path = path.resolve()
    try:
        if os.name == "nt":
            os.startfile(str(path))
        else:
            program = "/usr/bin/open" if sys.platform == "darwin" else "xdg-open"
            subprocess.run(
                [program, str(path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=True,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ResearchError(
            "folder_open_failed", "请在本机文件管理器中打开此路径", {"path": str(path)}
        ) from exc
    return {"opened": True, "path": str(path)}


def choose_folder():
    if sys.platform == "darwin":
        args = [
            "/usr/bin/osascript",
            "-e",
            'try\nreturn POSIX path of (choose folder with prompt "选择工作台目录")\non error number -128\nreturn ""\nend try',
        ]
    elif os.name != "nt" and shutil.which("zenity"):
        args = ["zenity", "--file-selection", "--directory"]
    else:
        args = [
            sys.executable,
            "-c",
            "import tkinter as t; from tkinter.filedialog import askdirectory; r=t.Tk(); r.withdraw(); print(askdirectory(parent=r,mustexist=True)); r.destroy()",
        ]
    try:
        result = subprocess.run(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
        )
    except OSError as exc:
        raise ResearchError("folder_picker_unavailable", "本机目录选择器不可用，可直接填写绝对路径") from exc
    if result.returncode and not (args[0] == "zenity" and result.returncode == 1):
        raise ResearchError("folder_picker_unavailable", "本机目录选择器不可用，可直接填写绝对路径")
    value = result.stdout.rstrip("\r\n")
    return {"path": str(Path(value).resolve()) if value else None}
