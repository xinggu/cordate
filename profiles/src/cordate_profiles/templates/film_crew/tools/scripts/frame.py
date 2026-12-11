"""Draw a storyboard frame with editable geometry, and attach the resulting PNG."""

from io import BytesIO

from cordate.errors import ResearchError
from cordate.tools.shared_files import save


async def draw(arguments, context):
    try:
        from PIL import Image, ImageDraw
    except ImportError as exc:
        raise ResearchError("drawing_unavailable", "请在制作节点安装 cordate-profiles[film]") from exc
    if not arguments["output"].lower().endswith(".png"):
        raise ResearchError("invalid_path", "分镜图路径应以 .png 结尾")
    frame = Image.new("RGB", (960, 540), arguments["background"])
    pen = ImageDraw.Draw(frame)
    for layer in arguments["layers"]:
        points = [tuple(point) for point in layer["points"]]
        color = layer["color"]
        shape = layer["shape"]
        if shape == "polygon":
            pen.polygon(points, fill=color)
        elif shape == "line":
            pen.line(points, fill=color, width=4)
        else:
            getattr(pen, shape)(points[:2], fill=color)
    output = BytesIO()
    frame.save(output, format="PNG")
    output.seek(0)
    return await save(context, arguments["output"], output, arguments.get("previous"), "image/png")
