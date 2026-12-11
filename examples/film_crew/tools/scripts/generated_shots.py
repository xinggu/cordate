"""Submit a shot once and use its project-bound receipt to collect the resulting video."""

import hashlib
import hmac
import os
import re
import tempfile

import httpx

from cordate.errors import ResearchError
from cordate.shared_folder import io
from cordate.tools.shared_files import save

from .keyframes import image_url

API = "https://openrouter.ai/api/v1/videos"


def credentials():
    key, model = os.getenv("CORDATE_VIDEO_API_KEY"), os.getenv("CORDATE_VIDEO_MODEL")
    if not key or not model:
        raise ResearchError(
            "video_unconfigured",
            "生成动态镜头需要在制作节点配置 CORDATE_VIDEO_API_KEY 和 CORDATE_VIDEO_MODEL",
        )
    return key, model


def receipt(key, project, job):
    return hmac.new(
        key.encode(), ("cordate-shot\0" + project + "\0" + job).encode(), hashlib.sha256
    ).hexdigest()


async def request_shot(args, context):
    key, model = credentials()
    payload = {
        "model": model,
        "prompt": args["prompt"],
        "duration": args["seconds"],
        "aspect_ratio": args.get("aspect_ratio", "16:9"),
        "resolution": args.get("resolution", "720p"),
        "generate_audio": args.get("generate_audio", True),
    }
    if "last_frame" in args and "first_frame" not in args:
        raise ResearchError("invalid_frame", "使用尾帧时还需要首帧")
    for kind in ("first_frame", "last_frame"):
        if frame := args.get(kind):
            image, _ = await image_url(context, frame)
            payload.setdefault("frame_images", []).append({**image, "frame_type": kind})
    await context.checkpoint()
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(
            API, json=payload, headers={"Authorization": "Bearer " + key}
        )
        response.raise_for_status()
        job = response.json().get("id")
    if not isinstance(job, str) or not re.fullmatch(r"[\w-]{1,256}", job, re.ASCII):
        raise ResearchError(
            "invalid_receipt", "服务未返回可识别的镜头任务编号，请先在供应商端核对提交"
        )
    return {
        "job": job,
        "ticket": receipt(key, context.identity.project_id, job),
        "model": model,
    }


async def collect_shot(args, context):
    key, _ = credentials()
    job = args["job"]
    if not re.fullmatch(r"[\w-]{1,256}", job, re.ASCII) or not hmac.compare_digest(
        args["ticket"].encode(), receipt(key, context.identity.project_id, job).encode()
    ):
        raise ResearchError("invalid_receipt", "请使用本项目生成镜头时返回的回执")
    if not args["output"].lower().endswith(".mp4"):
        raise ResearchError("invalid_path", "镜头输出路径应以 .mp4 结尾")
    headers = {"Authorization": "Bearer " + key}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.get(API + "/" + job, headers=headers)
        r.raise_for_status()
        state = r.json().get("status")
        if state in ("failed", "cancelled", "expired"):
            raise ResearchError("video_job_failed", "镜头任务结束，状态为 " + state)
        if state != "completed":
            return {"status": "pending", "job": job}
        # httpx strips Authorization when following a redirect to another origin.
        async with client.stream(
            "GET",
            API + "/" + job + "/content",
            params={"index": 0},
            headers=headers,
            follow_redirects=True,
        ) as response:
            response.raise_for_status()
            with tempfile.TemporaryFile() as output:
                async for chunk in response.aiter_bytes(262144):
                    await context.checkpoint()
                    await io(output.write, chunk)
                output.seek(0)
                if b"ftyp" not in output.read(32):
                    raise ResearchError(
                        "invalid_media", "服务返回的文件缺少 MP4 文件头"
                    )
                output.seek(0)
                file = await save(
                    context, args["output"], output, args.get("previous"), "video/mp4"
                )
                return {"status": "completed", "job": job, "file": file}
