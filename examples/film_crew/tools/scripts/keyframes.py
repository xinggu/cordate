"""Reference-conditioned image generation and pixel-based comparison of shared frames."""

import base64
import json
import os
from io import BytesIO
from pathlib import Path

import httpx

from cordate.errors import ResearchError
from cordate.shared_folder import io
from cordate.tools.shared_files import save, source


async def image_url(context, name):
    file, record = await source(context, name)
    mime = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }.get(Path(name).suffix.lower())
    if not mime or record["content_ref"]["size"] > 8 * 1024 * 1024:
        raise ResearchError(
            "invalid_frame", "参考画面需使用 8 MiB 以内的 PNG、JPEG 或 WebP"
        )
    encoded = base64.b64encode(await io(file.read_bytes)).decode()
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{mime};base64,{encoded}"},
    }, {"material": "shared_files", "id": record["id"]}


def connection(model_name):
    key, model = os.getenv("CORDATE_IMAGE_API_KEY"), os.getenv(model_name)
    if not key or not model:
        raise ResearchError(
            "image_unconfigured",
            f"请在制作节点配置 CORDATE_IMAGE_API_KEY 和 {model_name}",
        )
    return {"Authorization": "Bearer " + key}, model


async def generate_frame(args, context):
    from PIL import Image

    headers, model = connection("CORDATE_IMAGE_MODEL")
    if Path(args["output"]).suffix.lower() != ".png":
        raise ResearchError("invalid_path", "生成画面应保存为 PNG")
    payload = {
        "model": model,
        "prompt": args["prompt"],
        "n": 1,
        "aspect_ratio": args.get("aspect_ratio", "16:9"),
    }
    references = [await image_url(context, name) for name in args.get("references", [])]
    if references:
        payload["input_references"] = [item for item, _ in references]
    await context.checkpoint()
    async with httpx.AsyncClient(timeout=300) as client:
        response = await client.post(
            "https://openrouter.ai/api/v1/images", json=payload, headers=headers
        )
        response.raise_for_status()
    try:
        encoded = response.json()["data"][0]["b64_json"]
        if encoded.startswith("data:"):
            encoded = encoded.split(",", 1)[1]
        with Image.open(BytesIO(base64.b64decode(encoded, validate=True))) as img:
            img.load()
            size = list(img.size)
            output = BytesIO()
            img.save(output, format="PNG")
    except (
        KeyError,
        IndexError,
        ValueError,
        TypeError,
        OSError,
        AttributeError,
    ) as exc:
        raise ResearchError("invalid_frame", "服务未返回可解码的画面") from exc
    output.seek(0)
    result = await save(
        context, args["output"], output, args.get("previous"), "image/png"
    )
    return {
        "file": result,
        "size": size,
        "references": [ref for _, ref in references],
        "model": model,
    }


async def select_frame(args, context):
    headers, model = connection("CORDATE_VISION_MODEL")
    content = [{"type": "text", "text": "Target description: " + args["description"]}]
    for name in args.get("references", []):
        image, _ = await image_url(context, name)
        content.extend([{"type": "text", "text": "Reference: " + name}, image])
    refs = []
    for i, name in enumerate(args["candidates"]):
        image, ref = await image_url(context, name)
        content.extend([{"type": "text", "text": f"Candidate {i}"}, image])
        refs.append(ref)
    await context.checkpoint()
    prompt = (
        "Assess character consistency, spatial consistency and accuracy to the target description "
        "using the actual images. Return JSON with index (zero-based candidate) and reason."
    )
    async with httpx.AsyncClient(timeout=120) as client:
        response = await client.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers=headers,
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": content},
                ],
                "response_format": {"type": "json_object"},
            },
        )
        response.raise_for_status()
    try:
        verdict = json.loads(response.json()["choices"][0]["message"]["content"])
        index, reason = verdict["index"], verdict["reason"]
        if (
            type(index) is not int
            or not 0 <= index < len(refs)
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            raise ValueError("invalid selection")
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ResearchError(
            "invalid_selection", "视觉服务未返回有效候选编号和判断依据"
        ) from exc
    return {"index": index, "selected": refs[index], "reason": reason, "model": model}
