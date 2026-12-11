"""Render approved stills or clips into a silent or scored MP4 and publish its attachment."""

import asyncio
import shutil
import tempfile
from pathlib import Path

from cordate.errors import ResearchError
from cordate.tools.shared_files import save, source


async def run(binary, *arguments):
    p = await asyncio.create_subprocess_exec(
        binary,
        "-nostdin",
        "-y",
        "-loglevel",
        "error",
        *arguments,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(180):
            _, err = await p.communicate()
        if p.returncode:
            raise ResearchError(
                "render_failed",
                "FFmpeg 无法生成镜头",
                err[-2000:].decode(errors="replace"),
            )
    finally:
        if p.returncode is None:
            p.kill()
            await p.wait()


async def render(arguments, context):
    binary = shutil.which("ffmpeg")
    if not binary:
        try:
            from imageio_ffmpeg import get_ffmpeg_exe

            binary = get_ffmpeg_exe()
        except (ImportError, RuntimeError) as exc:
            raise ResearchError(
                "render_unconfigured",
                "请在渲染节点安装 FFmpeg，或安装 cordate-profiles[film]",
            ) from exc
    if not arguments["output"].lower().endswith(".mp4"):
        raise ResearchError("invalid_path", "成片路径应以 .mp4 结尾")
    sizes = {
        "16:9": (960, 540),
        "9:16": (540, 960),
        "1:1": (720, 720),
        "4:3": (960, 720),
        "3:4": (720, 960),
        "21:9": (1008, 432),
    }
    width, height = sizes[arguments.get("aspect_ratio", "16:9")]
    formats = {
        ".png": "png_pipe",
        ".jpg": "jpeg_pipe",
        ".jpeg": "jpeg_pipe",
        ".ppm": "ppm_pipe",
        ".mp4": "mov",
        ".mov": "mov",
        ".webm": "matroska",
    }
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        inputs = []
        segments = []
        for shot in arguments["shots"]:
            path = shot["path"]
            fmt = formats.get(Path(path).suffix.lower())
            if not fmt:
                raise ResearchError(
                    "invalid_media", "镜头支持 PNG、JPEG、PPM、MP4、MOV 和 WebM"
                )
            blob, rec = await source(context, path)
            inputs.append({"material": "shared_files", "id": rec["id"]})
            has_audio = False
            if not fmt.endswith("_pipe") and not arguments.get("audio"):
                try:
                    await run(
                        binary,
                        "-protocol_whitelist",
                        "file",
                        "-f",
                        fmt,
                        "-i",
                        str(blob),
                        "-map",
                        "0:a:0",
                        "-frames:a",
                        "1",
                        "-f",
                        "null",
                        "-",
                    )
                    has_audio = True
                except ResearchError as exc:
                    if "matches no streams" not in str(exc.details).lower():
                        raise
            segments.append((shot, fmt, blob, has_audio))
        keep_audio = any(item[3] for item in segments)
        for i, (shot, fmt, blob, has_audio) in enumerate(segments):
            opts = (
                ["-loop", "1", "-framerate", "24"]
                if fmt.endswith("_pipe")
                else ["-stream_loop", "-1"]
            )
            silence = (
                ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
                if keep_audio and not has_audio
                else []
            )
            audio_out = (
                [
                    "-map",
                    "0:a:0" if has_audio else "1:a:0",
                    "-af",
                    "apad",
                    "-ar",
                    "48000",
                    "-ac",
                    "2",
                    "-c:a",
                    "aac",
                ]
                if keep_audio
                else ["-an"]
            )
            await run(
                binary,
                "-protocol_whitelist",
                "file",
                "-f",
                fmt,
                *opts,
                "-i",
                str(blob),
                *silence,
                "-map",
                "0:v:0",
                "-t",
                str(shot["seconds"]),
                "-vf",
                f"fps=24,scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1",
                *audio_out,
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(root / f"{i}.mp4"),
            )
        index = root / "shots.txt"
        index.write_text("".join(f"file '{i}.mp4'\n" for i in range(len(inputs))))
        audio = []
        if path := arguments.get("audio"):
            fmt = {".wav": "wav", ".mp3": "mp3", ".m4a": "mov"}.get(
                Path(path).suffix.lower()
            )
            if not fmt:
                raise ResearchError("invalid_media", "音轨支持 WAV、MP3 和 M4A")
            track, rec = await source(context, path)
            inputs.append({"material": "shared_files", "id": rec["id"]})
            audio = [
                "-protocol_whitelist",
                "file",
                "-f",
                fmt,
                "-i",
                str(track),
                "-map",
                "0:v",
                "-map",
                "1:a",
                "-af",
                "apad",
                "-shortest",
                "-c:a",
                "aac",
            ]
        movie = root / "final.mp4"
        await run(
            binary,
            "-protocol_whitelist",
            "file",
            "-f",
            "concat",
            "-safe",
            "1",
            "-i",
            str(index),
            *audio,
            "-c:v",
            "copy",
            "-movflags",
            "+faststart",
            str(movie),
        )
        with movie.open("rb") as stream:
            result = await save(
                context,
                arguments["output"],
                stream,
                arguments.get("previous"),
                "video/mp4",
            )
        return {
            "file": result,
            "inputs": inputs,
            "seconds": sum(s["seconds"] for s in arguments["shots"]),
        }
