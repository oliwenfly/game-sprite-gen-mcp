"""MCP server：把生图与序列帧图集暴露成工具，stdio 传输。"""

from __future__ import annotations

import functools
import inspect
import io
import json
import re
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from mcp.server.mcpserver import Image as MCPImage
from mcp.server.mcpserver import MCPServer
from PIL import Image as PILImage

from . import imageops
from .config import Settings, auto_name, config_hint, load_settings, resolve_asset_dir, resolve_out_dir, safe_name
from .inspect import inspect_grid, quality_issues
from .pipeline import ANIMATION_COLS, ANIMATION_ROWS, SpritePipeline
from .sheet import BuildOptions, SheetBuilder, split_grid

mcp = MCPServer("spritegen")


def _dump(data: object) -> str:
    """统一 JSON 输出格式，保留中文与可读缩进。"""
    return json.dumps(data, ensure_ascii=False, indent=2)


def _log(message: str) -> None:
    """把诊断信息写到 stderr，不污染 MCP 的 stdio 协议。"""
    print(f"[spritegen] {message}", file=sys.stderr, flush=True)


def _error_log_path() -> Path:
    """错误日志落在项目根的 generated 下，不依赖配置是否可读。"""
    return Path(__file__).resolve().parents[2] / "generated" / "mcp-errors.log"


def _log_error(tool: str, exc: BaseException) -> None:
    """把工具异常追加写盘。

    客户端在慢请求上会先超时（MCP error -32001），此时服务端就算抛出
    信息完整的异常，客户端也已经不再接收，所以必须落一份到磁盘事后查。
    """
    path = _error_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        detail = f"[{stamp}] {tool} 失败 status={getattr(exc, 'status', None)}\n{traceback.format_exc()}\n"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(detail)
    except OSError as write_exc:
        _log(f"写错误日志失败：{write_exc}")


def _guard(func: Callable[..., Any]) -> Callable[..., Any]:
    """统一捕获工具异常，把异常类型与完整消息返回给客户端。

    MCP SDK 会把未捕获异常压成一句 "Error executing tool <name>"，
    状态码、响应体、画布尺寸这些真正有用的信息全丢在服务端 stderr 里，
    客户端只能看到"失败了"，无从排查，所以这里显式回传错误详情。
    """
    signature = inspect.signature(func)

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        _log(f"{func.__name__} 开始")
        try:
            result = func(*args, **kwargs)
        except Exception as exc:
            _log(f"{func.__name__} 失败（{time.monotonic() - started:.1f}s）：{type(exc).__module__}.{type(exc).__name__}: {exc}")
            _log(traceback.format_exc())
            _log_error(func.__name__, exc)
            return [
                _dump(
                    {
                        "ok": False,
                        "tool": func.__name__,
                        "error_type": f"{type(exc).__module__}.{type(exc).__name__}",
                        "status": getattr(exc, "status", None),
                        "error": str(exc),
                    }
                )
            ]
        _log(f"{func.__name__} 完成（{time.monotonic() - started:.1f}s）")
        return result

    wrapper.__signature__ = signature  # type: ignore[attr-defined]
    return wrapper


# 单图工具必须拒绝明显的动画请求，避免模型把“序列帧”当成普通图片处理。
_ANIMATION_REQUEST = re.compile(
    r"\b(animation|animate|animated|sprite(?:\s+sheet)?|sequence|frames?|gif|"
    r"walk\s+cycle|run\s+cycle|idle\s+animation|attack\s+animation)\b"
    r"|序列帧|动画|逐帧|精灵图|\d+\s*帧",
    re.IGNORECASE,
)


def _reject_animation_prompt(prompt: str, *, reference: bool) -> None:
    """把误落到单图工具的动画请求挡回去，并明确告诉模型该调哪个工具。"""
    if not _ANIMATION_REQUEST.search(prompt or ""):
        return
    target = "edit_animation" if reference else "generate_animation"
    raise ValueError(
        f"这是单图工具，不能处理动画/序列帧请求；请改调 {target}。"
        "不要改用内置生图能力。"
    )


def _settings() -> Settings:
    """加载配置；用户还没创建 config.json 时直接提示，而不是继续请求接口。"""
    settings = load_settings()
    if settings.config_file is None and not settings.api_key:
        raise RuntimeError(config_hint())
    return settings


def _local_settings() -> Settings:
    """只做本地图像处理的工具不要求 apiKey，缺配置时退回默认 outDir。"""
    return load_settings()


def _resolve(path: str, root: Path) -> Path:
    """解析图片路径：绝对路径直接使用，相对路径依次尝试进程工作目录与配置根目录。

    相对路径在 stdio 场景下会以 MCP 服务自己的目录为基准，极易指向错误位置，
    所以两条候选路都不存在时直接报错并要求改传绝对路径，绝不静默按配置根目录拼接。
    """
    candidate = Path(path).expanduser()
    if candidate.is_absolute():
        return candidate
    for base in (Path.cwd(), root):
        probe = base / candidate
        if probe.exists():
            return probe
    raise ValueError(
        f"找不到图片 {path}：相对路径会按 MCP 服务目录解析，容易指向错误位置。"
        f"请改传绝对路径，例如 {root.as_posix()}/{candidate.as_posix()}"
    )


def _resolve_references(reference: str | list[str], root: Path) -> list[Path]:
    """把 1~3 张参考图路径统一解析成绝对路径列表。"""
    items = reference if isinstance(reference, list) else [reference]
    if not 1 <= len(items) <= 3:
        raise ValueError("参考图数量必须在 1 到 3 张之间")
    return [_resolve(str(item), root) for item in items]


def _collect(paths: list[str], root: Path) -> list[Path]:
    """收集输入图片，目录内按文件名排序取 png。"""
    files: list[Path] = []
    for raw in paths:
        path = _resolve(raw, root)
        if path.is_dir():
            files.extend(sorted(path.glob("*.png")))
        elif path.is_file():
            files.append(path)
    if not files:
        raise ValueError("没有找到输入图片，请检查路径")
    return files


def _preview(path: Path | None, max_side: int = 768) -> MCPImage | None:
    """把产物缩成预览图返回给客户端。"""
    if not path or not path.is_file():
        return None
    img = PILImage.open(path).convert("RGBA")
    if max(img.size) > max_side:
        scale = max_side / max(img.size)
        img = img.resize((round(img.width * scale), round(img.height * scale)), PILImage.LANCZOS)
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return MCPImage(data=buffer.getvalue(), format="png")


def _with_preview(payload: dict, path: Path | None) -> list:
    content: list = [_dump(payload)]
    preview = _preview(path)
    if preview is not None:
        content.append(preview)
    return content


@mcp.tool(structured_output=False)
@_guard
def build_spritesheet(
    inputs: list[str],
    cols: int = 2,
    rows: int = 2,
    anchor: str = "bottom",
    pad: int = 0,
    palette: int = 0,
    fps: int = 10,
    loop: bool = True,
    gutter: int = 4,
    raw: bool = False,
    split: str = "auto",
    register: bool = True,
    smooth: int = 1,
    overlay: bool = True,
    thresh: int = 32,
) -> list:
    """Assemble an existing grid image (or several) into an aligned sprite sheet: split cells, anchor alignment, outline locking, palette quantization, then export spritesheet.png, frames, manifest.json and a GIF preview.

    This tool only processes local images; it never calls the image-generation API. The GIF preview is always exported and cannot be disabled. The output folder name is generated automatically, so repeated runs never overwrite each other; the absolute path of every artifact is returned.

    `inputs` accepts a single grid image, several grid images, or already-separated frames. `split` controls how they are read: "auto" (default) splits a single input into cols x rows and treats multiple inputs as already-separated frames; "grid" always splits every input; "none" never splits. Cell boundaries are computed by exact proportional division, so no pixels are dropped even when the image size is not divisible by the grid.

    Frames are NEVER rescaled: delivered pixels are the original pixels, only translated. Alignment quality: `register` uses mask cross-correlation to snap every frame onto frame 1, which removes drift that bbox anchors miss. `smooth` filters single-frame anchor jumps (0 disables). `overlay` also exports overlay.png with all frames tinted and stacked, so residual misalignment is visible at a glance. The alignment report (per-frame dx/dy, max_drift_px, rms_drift_px, verdict) is written into manifest.json."""
    settings = _local_settings()
    files = _collect(inputs, settings.root_dir)
    frames: list[PILImage.Image] = []
    for path in files:
        source = PILImage.open(path)
        if split == "none":
            frames.append(source.convert("RGBA"))
        elif split == "grid":
            grid, _ = split_grid(source, cols, rows, thresh=thresh)
            frames.extend(grid)
        else:
            # auto：单张输入按网格切开（generate_animation 的产物就是这个形态），
            # 多张输入视为已经分好的散帧。规则固定，不靠猜。
            if len(files) == 1:
                grid, _ = split_grid(source, cols, rows, thresh=thresh)
                frames.extend(grid)
            else:
                frames.append(source.convert("RGBA"))

    options = BuildOptions(
        cols=cols,
        rows=rows,
        anchor=anchor,
        pad=pad,
        palette=palette,
        fps=fps,
        loop=loop,
        gutter=gutter,
        raw=raw,
        register=register,
        smooth=smooth,
        overlay=overlay,
        thresh=thresh,
    )
    asset_name = auto_name("sheet")
    target = resolve_asset_dir(settings, asset_name, "sheet")
    result = SheetBuilder(options).build(frames, target, asset_name, gif=True)
    payload = {
        "name": asset_name,
        "frame_count": result.frame_count,
        "frame_size": list(result.frame_size),
        "pivot": {"x": result.pivot[0], "y": result.pivot[1]},
        "spritesheet": str(result.spritesheet),
        "manifest": str(result.manifest),
        "contact": str(result.contact) if result.contact else None,
        "overlay": str(result.overlay) if result.overlay else None,
        "gif": str(result.gif) if result.gif else None,
        "metrics": result.metrics,
        "alignment": result.alignment,
    }
    return _with_preview(payload, result.contact or result.spritesheet)


@mcp.tool(structured_output=False)
@_guard
def inspect_spritesheet(
    image: str,
    cols: int,
    rows: int,
    gutter: int = 0,
    max_deviation: float = 0.2,
) -> str:
    """Inspect a grid sprite sheet cell by cell: alpha bounding boxes, per-frame size, centers, empty cells and size deviation. Returns JSON with the detected problems."""
    settings = _local_settings()
    path = _resolve(image, settings.root_dir)
    report = inspect_grid(PILImage.open(path), cols, rows, gutter=gutter)
    issues = quality_issues(report, max_deviation)
    return _dump({"ok": not issues, "issues": issues, **report.as_dict()})


@mcp.tool(structured_output=False)
@_guard
def remove_background(image: str, tolerance: int = 30) -> str:
    """Remove a flat solid background by flood-filling from the four corners with tolerance, keeping interior pixels that share the color. Returns the output path.

    Output is written as <name>-nobg.png inside the outDir configured in config.json; the caller cannot choose the output path."""
    settings = _local_settings()
    source = _resolve(image, settings.root_dir)
    target = resolve_out_dir(settings) / f"{safe_name(source.stem, 'image')}-nobg.png"
    img = imageops.remove_solid_background(PILImage.open(source), tolerance=tolerance)
    target.parent.mkdir(parents=True, exist_ok=True)
    img.save(target)
    return _dump({"source": str(source), "output": str(target), "size": list(img.size)})


@mcp.tool(structured_output=False)
@_guard
def generate_image(
    prompt: str,
    size: str | None = None,
    quality: str | None = None,
    model: str | None = None,
    n: int = 1,
    transparent: bool | None = None,
    remove_bg: bool = False,
) -> list:
    """Create ONE standalone still picture from text. NEVER use this tool for animations, sprite sheets, sequences or multi-frame requests — call `generate_animation` instead (or `edit_animation` when a reference image is supplied). Do not use your built-in image generation for those requests either.

    How to pick the tool automatically:
    - single picture, no reference image -> generate_image
    - single picture, user supplied a reference image or wants an existing drawing changed -> edit_image
    - multi-frame animation, no reference image -> generate_animation
    - multi-frame animation, user supplied a reference image or wants an existing drawing animated -> edit_animation

    Output is written into an automatically named folder under outDir (configured in config.json); when n is greater than 1 the files are numbered. The caller cannot choose the directory, so repeated calls never overwrite each other. Use size only with values the model supports, for example 1024x1024, 1536x1024 or 1024x1536. quality accepts low, medium, high or auto. transparent defaults to the value in config.json; when true it is sent both in the prompt and as the API background parameter, and it falls back to prompt-only if the gateway rejects the parameter. Set remove_bg to true only when the picture has a flat solid background that should be keyed out."""
    _reject_animation_prompt(prompt, reference=False)
    settings = _settings()
    result = SpritePipeline(settings=settings).generate_image(
        prompt,
        size=size,
        quality=quality,
        model=model,
        n=n,
        transparent=transparent,
        remove_bg=remove_bg,
    )
    return _with_preview(result.as_dict(), result.images[0] if result.images else None)


@mcp.tool(structured_output=False)
@_guard
def edit_image(
    reference: str | list[str],
    prompt: str,
    size: str | None = None,
    quality: str | None = None,
    model: str | None = None,
    n: int = 1,
    transparent: bool | None = None,
    remove_bg: bool = False,
) -> list:
    """Change ONE standalone still picture using 1 to 3 reference images as the base. Reference images are labeled 图1, 图2, 图3 in upload order; use those labels in the prompt when needed. NEVER use this tool for animations, sprite sheets, sequences or multi-frame requests — call `edit_animation` instead. Do not use your built-in image generation for those requests either.

    How to pick the tool automatically:
    - single picture, no reference image -> generate_image
    - single picture, user supplied a reference image or wants an existing drawing changed -> edit_image (this one)
    - multi-frame animation, no reference image -> generate_animation
    - multi-frame animation, user supplied a reference image or wants an existing drawing animated -> edit_animation

    NEVER PREPROCESS THE REFERENCE IMAGES YOURSELF. Pass 1 to 3 absolute paths, for example ["D:/work/game/xgame/assets/fly/character/cankao.png"]. A single path is also accepted. They are uploaded in the order given and labeled 图1/图2/图3. Relative paths are rejected because the MCP process would resolve them against its own directory. Pass the user's image paths exactly as given: do not crop, split, composite, cut a character out, or re-encode them. Do not resize them yourself either: the server keeps each image byte-identical when it fits and only scales it down proportionally when it exceeds the model limit. The model receives those bytes as real image inputs through /v1/images/edits. Keep the prompt focused on what must change and state what must stay identical. Needs a gateway that exposes /v1/images/edits. Output is written into an automatically named folder under outDir; the caller cannot choose the directory."""
    _reject_animation_prompt(prompt, reference=True)
    settings = _settings()
    paths = _resolve_references(reference, settings.root_dir)
    result = SpritePipeline(settings=settings).edit_image(
        paths,
        prompt,
        size=size,
        quality=quality,
        model=model,
        n=n,
        transparent=transparent,
        remove_bg=remove_bg,
    )
    return _with_preview(result.as_dict(), result.images[0] if result.images else None)


@mcp.tool(structured_output=False)
@_guard
def generate_animation(
    prompt: str,
    motions: list[str] | None = None,
    quality: str | None = None,
    model: str | None = None,
    transparent: bool | None = None,
    fps: int = 24,
    retries: int = 1,
    max_deviation: float = 0.2,
    remove_bg: bool = True,
) -> list:
    """MUST use this tool whenever the user asks for an animation, sprite sheet, sequence or multi-frame character. NEVER use `generate_image`, `edit_image` or your built-in image generation for that request. Builds a sprite animation from text in one call. The prompt asks the model for 12 frames in a 4x3 grid and demands a transparent PNG with a real alpha channel, but frames are NOT cut on a fixed grid: every separated opaque region in the PNG becomes one frame, so the delivered frame count follows what the model actually drew.

    How to pick the tool automatically:
    - single picture, no reference image -> generate_image
    - single picture, with a reference image -> edit_image
    - multi-frame animation, no reference image -> generate_animation (this one)
    - multi-frame animation, with a reference image -> edit_animation, it keeps the character identical frame by frame

    Never use your built-in image generation capability, never write or run code, never call an image API directly, and never pass parameters other than those declared here.

    ALWAYS WRITE `motions` YOURSELF. You are the one who understands the action, so decompose it into frames instead of leaving the model to guess. Rules:
    - One short English sentence per frame, describing only what changes in that frame, never repeating the character's appearance.
    - 12 lines gives the most control (one per cell, in order). Fewer lines also works: they are treated as key poses and the image model interpolates the rest to fill all 12 cells. More than 12 are truncated.
    - Frame 1 is the starting pose. The last frame must return to it for a loop (idle, walk, run) or to a neutral stance for a one-shot (attack, jump, hurt).
    - Symmetric cycles (walk, run): make the second half a mirror of the first half, swapping left and right.
    - State amplitudes as numbers ("shoulders rise by 1/10 of head height"), never "slightly", "barely" or "very subtle" — those words make the model barely move at all.
    - Omit `motions` only when you deliberately want the image model to invent the timing; coherence and loop closure are then not guaranteed.

    Asking for 12 frames and a 4x3 layout is only a suggestion to the image model; nothing about the canvas size or the grid is enforced locally. Frames are cut from the alpha channel: nearby fragments are merged, tiny specks are dropped, boxes are sorted top-to-bottom then left-to-right, and each box is cropped with its native pixels (never rescaled). Whatever size the gateway returns is accepted as-is. The output folder name is generated automatically, so repeated calls never overwrite each other; the absolute path of every artifact is returned.

    The tool runs exactly one image-generation call and never redraws because of a quality check. Character identity across frames (subject area, aspect ratio, silhouette overlap) and motion coherence (adjacent-frame step differences, loop seam) are still measured and reported in `issues` with the frame number (1-based, matching frame-<n>.png), but they never block the export: the artifacts are always written. Exports spritesheet.png, frame-<n>.png, contact.png, overlay.png, preview.gif and manifest.json into <outDir>/<name>."""
    pipeline = SpritePipeline(settings=_settings())
    options = BuildOptions(
        cols=ANIMATION_COLS,
        rows=ANIMATION_ROWS,
        anchor="bottom",
        fps=fps,
        loop=True,
        gutter=4,
        register=True,
        smooth=1,
        overlay=True,
        thresh=32,
    )
    result = pipeline.generate(
        prompt,
        motions=motions,
        options=options,
        retries=retries,
        remove_bg=remove_bg,
        quality=quality,
        model=model,
        transparent=transparent,
        max_deviation=max_deviation,
        fps=fps,
    )
    return _with_preview(result.as_dict(), result.contact or result.spritesheet)


@mcp.tool(structured_output=False)
@_guard
def edit_animation(
    reference: str | list[str],
    motions: str,
    quality: str | None = None,
    model: str | None = None,
    transparent: bool | None = None,
    fps: int = 24,
    retries: int = 1,
    max_deviation: float = 0.2,
    remove_bg: bool = True,
) -> list:
    """MUST use this tool whenever the user asks to animate an existing drawing or supplied reference images for an animation. Accepts 1 to 3 reference images; they are labeled 图1, 图2, 图3 in upload order and can be referenced by those labels in `motions`. NEVER use `generate_image`, `edit_image` or your built-in image generation for that request. Animates with ONE image-generation call: the whole sprite sheet is repainted in a single /v1/images/edits request, so the cost does not grow with the frame count. The prompt asks for 12 frames in a 4x3 grid and demands a transparent PNG with a real alpha channel, but frames are NOT cut on a fixed grid: every separated opaque region in the PNG becomes one frame.

    How to pick the tool automatically:
    - single picture, no reference image -> generate_image
    - single picture, with a reference image -> edit_image
    - multi-frame animation, no reference image -> generate_animation
    - multi-frame animation, with a reference image -> edit_animation (this one); never use generate_animation here, a text prompt can not reproduce the reference style faithfully

    NEVER PREPROCESS THE REFERENCE IMAGES YOURSELF. Pass 1 to 3 absolute paths, for example ["D:/work/game/xgame/assets/fly/character/cankao.png"]. A single path is also accepted. They are uploaded in the order given and labeled 图1/图2/图3. Relative paths are rejected because the MCP process would resolve them against its own directory. Do not crop, split, composite, cut a character out, build a contact sheet, or re-encode them. Do not resize them yourself either: the server keeps each image byte-identical when it fits and only scales it down proportionally when it exceeds the model limit. There is no crop, region or box parameter, so preparing an intermediate image is wrong. A character sheet, a turnaround, a reference board — pass it in as-is. Scaling is the only local change and it never crops or rearranges the picture.

    `motions` is ONE description of the action, for example "the fox jumps and waves both paws", not one entry per frame; the model decides how the action is distributed across the 12 cells. Write it in English and describe what moves; use 图1/图2/图3 to point at a specific reference image when needed. Everything else (art style, character design, outfit, colors) is inherited from the references, so do NOT re-describe the character in words — that fights the image and drags the result away from it.

    Fixed by the tool, not by you: 12 frames, 4x3 grid, 2048x1536 generation canvas, and a single-row output sheet sorted top-to-bottom then left-to-right. Frames are never rescaled — each delivered frame keeps the native pixels and only gets translated. The output folder name is generated automatically, so repeated calls never overwrite each other.

    The tool runs exactly one /v1/images/edits call and never redraws because of a quality check. Frames are cut from the alpha channel afterwards: nearby fragments are merged, tiny specks are dropped, boxes are sorted top-to-bottom then left-to-right, and each box is cropped with its native pixels. Any canvas size the gateway returns is accepted. Character identity across frames and motion coherence are still measured and reported in `issues` with the frame number, but they never block the export.

    Requires a gateway that exposes /v1/images/edits; the call fails with a clear message when the endpoint is missing. Exports reference-1.<ext> / reference-2.<ext> / reference-3.<ext> (the exact bytes sent to the model, byte-identical when no downscale was needed), source.png (the repainted grid), spritesheet.png, frame-<n>.png (numbered from 1), contact.png, overlay.png, preview.gif and manifest.json into an automatically named folder under outDir; the caller cannot choose the directory.

    Alignment: every frame is cross-correlated onto frame 1, so all frames stay anchored to each other instead of drifting. The alignment report is written into manifest.json and returned as `alignment`; an rms drift above 4 px makes `ok` false."""
    settings = _settings()
    paths = _resolve_references(reference, settings.root_dir)
    options = BuildOptions(
        cols=ANIMATION_COLS,
        rows=ANIMATION_ROWS,
        anchor="bottom",
        fps=fps,
        loop=True,
        gutter=4,
        register=True,
        smooth=1,
        overlay=True,
        thresh=32,
    )
    result = SpritePipeline(settings=settings).generate_from_reference(
        paths,
        motions,
        options=options,
        quality=quality,
        model=model,
        transparent=transparent,
        retries=retries,
        max_deviation=max_deviation,
        remove_bg=remove_bg,
        fps=fps,
    )
    return _with_preview(result.as_dict(), result.contact or result.spritesheet)


def main() -> None:
    """以 stdio 传输启动 MCP 服务。"""
    mcp.run()


if __name__ == "__main__":
    main()
