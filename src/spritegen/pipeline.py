"""完整流水线：生成 → 去背 → 质检 → 重试 → 拆帧对齐 → 合图导出。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

from . import imageops
from .api import ImageAPIError, ImageClient, load_image, prepare_reference, sniff_image
from .coherence import CoherenceReport, inspect_coherence
from .config import Settings, auto_name, load_settings, resolve_asset_dir
from .inspect import GridReport, inspect_grid, quality_issues
from .sheet import BuildOptions, BuildResult, SheetBuilder, split_grid

# 序列帧的帧数与网格是硬常量：8 帧、4 列 × 2 行。
# 这个数值来自实测——8 帧是模型一次画完整张网格还能保持角色一致的上限，
# 再往上（12/16 帧）空帧、跨格、每格换脸的概率会陡增。
# 调用方无论怎么在提示词里写帧数，都会被下面的规格段覆盖。
ANIMATION_FRAMES = 8
ANIMATION_COLS = 4
ANIMATION_ROWS = 2

# 生成画布：4×2 网格，首选 2048×1024（每格 512×512）。
# 部分网关只接受自己支持的尺寸，拒绝时会按下面的候选表降级一次，
# 只要比例仍是 4:2，等分切格就依然成立。
ANIMATION_CANVAS = (2048, 1024)
ANIMATION_CANVAS_SIZE = "2048x1024"
ANIMATION_CANVAS_FALLBACKS = (ANIMATION_CANVAS_SIZE, "1536x1024")

# 画布比例容差：很多网关不接受 2048x1024，会按自己支持的最大尺寸返回
# （例如 1536x1024）。只要比例仍是 4:2，等分切格依然成立，没必要直接失败；
# 比例真不对才报错，因为那意味着模型没按 4×2 排版。
ANIMATION_ASPECT_TOLERANCE = 0.03

# 只有错误信息里点到这两个参数，才认为透明参数本身不被支持。
ALPHA_PARAM_HINT = re.compile(r"background|output_format|output format|transparent", re.IGNORECASE)


def require_animation_canvas(
    image: Image.Image,
    cols: int = ANIMATION_COLS,
    rows: int = ANIMATION_ROWS,
) -> None:
    """校验画布比例是 cols:rows（实际像素尺寸不限），绝不拉伸或重切错误画布。"""
    if image.height <= 0:
        raise ImageAPIError(f"生成画布尺寸异常：{image.width}×{image.height}")
    expected = cols / rows
    actual = image.width / image.height
    if abs(actual - expected) / expected > ANIMATION_ASPECT_TOLERANCE:
        raise ImageAPIError(
            f"生成画布是 {image.width}×{image.height}（宽高比 {actual:.2f}），"
            f"序列帧要求 {cols}:{rows}（宽高比 {expected:.2f}）的画布，"
            f"例如 {ANIMATION_CANVAS[0]}×{ANIMATION_CANVAS[1]}。"
            "本地不会拉伸或重切错误画布，请重试。"
        )


MAX_REFERENCE_IMAGES = 3


def reference_paths(reference: str | Path | list[str | Path] | tuple[str | Path, ...]) -> list[Path]:
    """把单张或多张参考图统一成 1~3 个本地路径。"""
    items = reference if isinstance(reference, (list, tuple)) else [reference]
    if not 1 <= len(items) <= MAX_REFERENCE_IMAGES:
        raise ValueError(f"参考图数量必须在 1 到 {MAX_REFERENCE_IMAGES} 张之间")
    paths = [Path(item).expanduser().resolve() for item in items]
    missing = [str(path) for path in paths if not path.is_file()]
    if missing:
        raise FileNotFoundError(f"参考图不存在：{'、'.join(missing)}")
    return paths


def with_reference_labels(prompt: str, count: int) -> str:
    """在提示词开头声明图1/图2/图3的编号，按上传顺序对应。"""
    labels = "、".join(f"图{i} (image {i})" for i in range(1, count + 1))
    names = "/".join(f"图{i}" for i in range(1, count + 1))
    return (
        f"Reference images are attached in upload order: {labels}. "
        f"When the prompt mentions {names}, it refers to the image with that number.\n\n{prompt}"
    )


# 交付帧不做任何缩放：模型输出的像素采样原样保留，只做对齐与拼接。
# 因此这里没有“目标身高”，角色在游戏里多大由生成时的画布与模型画多大决定。

# 对齐残差门槛（rms，像素）。合格样本实测约 1.7，画歪的样本 6.4 以上。
# 用 rms 而不是 max：max 只反映最差一帧，而抬脚、跳跃这类姿势本就该偏离地面线。
ALIGNMENT_RMS_LIMIT = 4.0

# 网格模板里的背景描述：要透明通道就直接要 alpha，否则要纯色便于本地抠图。
BACKDROP_SOLID = "flat uniform single-color background"
BACKDROP_TRANSPARENT = (
    "fully transparent background with a real alpha channel, no floor, no cast shadow, "
    "no frame and clean edges without white halo"
)

# 每次都追加的网格规格。放在用户描述之后，并且显式覆盖用户提到的帧数，
# 否则用户写"做 12 帧"就会把固定 8 帧的规则顶掉。
PROMPT_TEMPLATE = (
    "Sprite sheet of {frames} animation frames of ONE AND THE SAME character, "
    "laid out as a rigid grid of {cols} columns and {rows} rows of equal cells. "
    "Ignore any frame count or grid layout mentioned earlier in this description: "
    "this sheet has exactly {frames} frames in exactly {cols} columns and {rows} rows. "
    "Each cell contains exactly one complete small copy of the character, "
    "drawn at the same small size in every cell, feet resting on the same horizontal ground line, "
    "centered in its own cell, with a clear empty margin around it so no cell ever touches its neighbor. "
    "Never draw a single large character spanning several cells, "
    "never crop a character at a cell edge, never merge two cells, never leave a cell empty. "
    "Full body visible in every cell, identical scale and identical art style in every cell, "
    "the same face, outfit, proportions and colors in every cell, "
    "{backdrop}, no text, no watermark, no grid lines, "
    "no shadow between cells."
)

# 首次生成不合格时追加的强化提示，重点约束空格、居中和大小一致。
RETRY_HINT = (
    " This time pay special attention to: the grid must be strictly {cols} columns by {rows} rows, "
    "exactly one complete character centered in each cell, no empty cells, no merged cells, "
    "and the same character size in every cell."
)

# 调用方给了逐帧描述时，用这段把它们编号后注入。
MOTIONS_EXACT = "Draw exactly these {count} frames, one per cell, in this order:"
# 帧数不足 8 时明确要求模型自己补间，否则它可能只画几格、剩下留空。
MOTIONS_EXPAND = (
    "These are the key poses of ONE continuous action, in order. "
    "Expand them into exactly {frames} frames filling all {frames} cells of the grid, "
    "interpolating the missing in-between poses yourself:"
)

# 逐帧编辑时的背景要求：参考图里可能带场景，必须替换成可抠的纯白。
WHITE_BACKDROP = "a flat pure white background, no scenery, no sky, no clouds, no floor"

# 整张网格编辑模板：一次调用让模型把整张序列帧图集重画出来，成本与帧数无关。
# 刻意不写任何具体角色特征（帽子、尾巴、毛色等），否则换成别的角色时
# 这些约束会和参考图互相矛盾，导致画面被强行改成模板里描述的角色。
SHEET_EDIT_TEMPLATE = (
    "Redraw this sprite sheet with the character performing: {motion}. "
    "Keep the same grid layout as the reference image: exactly {cols} columns and {rows} rows, "
    "exactly {frames} equal cells, same cell size and same cell boundaries, "
    "one complete character centered inside each cell, full body visible in every cell, "
    "no cell left empty and no cell containing two characters. "
    "Everything else stays identical to the reference image: same art style and line quality, "
    "same character design, same face and expression details, same clothing, accessories and colors, "
    "same proportions, same lighting, same camera angle and framing. "
    "Keep the same character size and the same ground line in every cell so the frames line up. "
    "Every cell must hold exactly one complete small copy of the character with a clear empty margin "
    "around it; never draw one large character spanning several cells and never crop a character "
    "at a cell boundary. "
    "Replace the background with {backdrop}. "
    "No text, no watermark, no border, no grid lines, no shadow between cells."
)

# 整张网格重试时追加的强化提示，重点约束格子数量与空帧。
SHEET_RETRY_HINT = (
    " This time pay special attention to: keep exactly the same grid as the reference image, "
    "exactly one complete character centered in each cell, no empty cells, no extra cells, "
    "and the same character size in every cell."
)


@dataclass
class AnimationResult:
    """一次序列帧生成的完整结果。"""

    model: str
    attempts: int
    source: Path
    spritesheet: Path
    manifest: Path
    frame_count: int
    frame_size: tuple[int, int]
    pivot: tuple[int, int]
    report: dict
    name: str = ""
    issues: list[str] = field(default_factory=list)
    contact: Path | None = None
    gif: Path | None = None
    overlay: Path | None = None
    metrics: dict = field(default_factory=dict)
    alignment: dict = field(default_factory=dict)
    coherence: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "ok": not self.issues,
            "name": self.name,
            "model": self.model,
            "attempts": self.attempts,
            "frame_count": self.frame_count,
            "frame_size": list(self.frame_size),
            "pivot": {"x": self.pivot[0], "y": self.pivot[1]},
            "source": str(self.source),
            "spritesheet": str(self.spritesheet),
            "manifest": str(self.manifest),
            "contact": str(self.contact) if self.contact else None,
            "gif": str(self.gif) if self.gif else None,
            "overlay": str(self.overlay) if self.overlay else None,
            "issues": self.issues,
            "metrics": self.metrics,
            "alignment": self.alignment,
            "coherence": self.coherence,
            "report": self.report,
        }


@dataclass
class SingleImageResult:
    """单张图片（文生图或改图）的结果。"""

    model: str
    mode: str
    size: tuple[int, int]
    transparent: bool
    images: list[Path] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "ok": not self.issues,
            "mode": self.mode,
            "model": self.model,
            "size": list(self.size),
            "transparent": self.transparent,
            "images": [str(path) for path in self.images],
            "issues": self.issues,
        }


@dataclass
class ReferenceAnimationResult:
    """以参考图为底整张重绘后的序列帧结果。"""

    model: str
    attempts: int
    references: list[Path]
    source: Path
    spritesheet: Path
    manifest: Path
    frame_count: int
    frame_size: tuple[int, int]
    pivot: tuple[int, int]
    report: dict
    name: str = ""
    issues: list[str] = field(default_factory=list)
    contact: Path | None = None
    gif: Path | None = None
    overlay: Path | None = None
    metrics: dict = field(default_factory=dict)
    alignment: dict = field(default_factory=dict)
    coherence: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "ok": not self.issues,
            "mode": "reference",
            "name": self.name,
            "model": self.model,
            "attempts": self.attempts,
            "reference": str(self.references[0]),
            "references": [str(path) for path in self.references],
            "source": str(self.source),
            "frame_count": self.frame_count,
            "frame_size": list(self.frame_size),
            "pivot": {"x": self.pivot[0], "y": self.pivot[1]},
            "spritesheet": str(self.spritesheet),
            "manifest": str(self.manifest),
            "contact": str(self.contact) if self.contact else None,
            "gif": str(self.gif) if self.gif else None,
            "overlay": str(self.overlay) if self.overlay else None,
            "issues": self.issues,
            "metrics": self.metrics,
            "alignment": self.alignment,
            "coherence": self.coherence,
            "report": self.report,
        }


class SpritePipeline:
    """把生图接口与本地图像处理串成一条可重试的流水线。"""

    def __init__(self, settings: Settings | None = None, client: object | None = None) -> None:
        self.settings = settings or load_settings()
        self.client = client or ImageClient(self.settings)
        # 网关不支持 background/output_format 参数时置位，之后不再重复试探。
        self._alpha_params_unsupported = False

    def _alpha_kwargs(self, use_alpha: bool) -> dict[str, str]:
        """透明背景除了写进提示词，再显式传接口参数，让模型真正直出 alpha 通道。

        网关不认识这两个参数时通常返回 4xx，这里捕获一次后降级为纯提示词方式，
        避免每次调用都因为同一个参数失败。"""
        if not use_alpha or self._alpha_params_unsupported:
            return {}
        return {"background": "transparent", "output_format": "png"}

    def _call_with_alpha(self, method, *args, use_alpha: bool, **kwargs):
        """调用生图接口，透明参数被网关拒绝时自动去掉参数重试一次。"""
        extra = self._alpha_kwargs(use_alpha)
        try:
            return method(*args, **extra, **kwargs)
        except ImageAPIError as exc:
            # 只有“明确像是这两个参数不被接受”的 4xx 才降级；5xx 是真故障直接抛。
            # 尺寸不支持、内容审核、限流同样是 4xx，但它们跟透明参数无关，
            # 去掉 background 再试一次只会白花一次请求，还会静默关掉透明输出。
            if not extra or not exc.status or not 400 <= exc.status < 500:
                raise
            if not ALPHA_PARAM_HINT.search(str(exc)):
                raise
            self._alpha_params_unsupported = True
            return method(*args, **kwargs)

    def _call_with_size_fallback(self, method, *args, use_alpha: bool, **kwargs):
        """尺寸不被网关接受时按候选表降级重试，比例仍是 4:2 就能正常切格。"""
        last: ImageAPIError | None = None
        for size in ANIMATION_CANVAS_FALLBACKS:
            try:
                return self._call_with_alpha(method, *args, use_alpha=use_alpha, size=size, **kwargs)
            except ImageAPIError as exc:
                # 只有错误信息确实在说 size，才认为是尺寸不被支持，换下一个尺寸。
                if not exc.status or not 400 <= exc.status < 500 or "size" not in str(exc).lower():
                    raise
                last = exc
        assert last is not None
        raise last

    @staticmethod
    def compose_prompt(
        prompt: str,
        cols: int = ANIMATION_COLS,
        rows: int = ANIMATION_ROWS,
        transparent: bool = False,
        motions: list[str] | None = None,
    ) -> str:
        """在用户提示词后补上网格、一致性与背景约束。

        motions 非空时按编号注入逐帧描述：正好 8 行就当逐格脚本，
        不足 8 行则声明为关键帧并要求模型自行补间。两者都不改网格。
        """
        suffix = PROMPT_TEMPLATE.format(
            frames=cols * rows,
            cols=cols,
            rows=rows,
            backdrop=BACKDROP_TRANSPARENT if transparent else BACKDROP_SOLID,
        )
        head = prompt.strip().rstrip(".")
        parts = [f"{head}. {suffix}" if head else suffix]
        block = SpritePipeline.compose_motions(motions, cols * rows)
        if block:
            parts.append(block)
        return " ".join(parts)

    @staticmethod
    def compose_motions(motions: list[str] | None, frames: int = ANIMATION_FRAMES) -> str:
        """把逐帧描述拼成提示词片段；没有描述时返回空串，让模型自由发挥。"""
        if not motions:
            return ""
        # 清掉空行，并剥掉调用方可能自己加的 "frame 1:" 前缀，避免重复编号。
        items = []
        for raw in motions:
            text = str(raw).strip().rstrip(".")
            if not text:
                continue
            text = re.sub(r"^(?:frame|cell)\s*\d+\s*[:.\-]\s*", "", text, flags=re.IGNORECASE)
            items.append(text)
        if not items:
            return ""
        # 网格固定 8 格，多写的行截断掉，否则模型会试图塞进更多帧。
        items = items[:frames]
        if len(items) == frames:
            intro = MOTIONS_EXACT.format(count=frames)
        else:
            intro = MOTIONS_EXPAND.format(frames=frames)
        lines = [f"frame {index + 1}: {text}" for index, text in enumerate(items)]
        return intro + " " + " ".join(lines)

    def generate(
        self,
        prompt: str,
        *,
        motions: list[str] | None = None,
        options: BuildOptions | None = None,
        retries: int = 1,
        remove_bg: bool = True,
        quality: str | None = None,
        model: str | None = None,
        transparent: bool | None = None,
        max_deviation: float = 0.2,
        fps: int = 10,
    ) -> AnimationResult:
        """生成固定 8 帧（4×2）的序列帧，质检不合格时重试。

        帧数与网格是常量，调用方无法通过参数或提示词改掉。
        motions 只是可选的关键帧提词：给了就按编号注入，不给就让模型自由发挥。
        产物目录名自动随机生成，调用方不能指定，也就不会覆盖已有产物。
        交付帧不做缩放，尺寸就是生成画布等分后的格子大小。
        """
        self.settings.require_key()
        cols, rows = ANIMATION_COLS, ANIMATION_ROWS
        opts = options or BuildOptions()
        opts.cols, opts.rows = cols, rows
        opts.fps = fps
        use_alpha = self.settings.transparent if transparent is None else transparent

        asset_name = auto_name("anim")
        target = resolve_asset_dir(self.settings, asset_name, "anim")
        target.mkdir(parents=True, exist_ok=True)

        best: tuple[Image.Image, GridReport, list[str], str, CoherenceReport | None] | None = None
        attempts = 0
        canvas_error: ImageAPIError | None = None
        for attempt in range(max(0, retries) + 1):
            attempts = attempt + 1
            text = self.compose_prompt(prompt, cols, rows, use_alpha, motions)
            # 重试时追加更明确的约束，引导模型修正空格、跨格与尺寸不一致。
            if attempt > 0:
                text += RETRY_HINT.format(cols=cols, rows=rows)
            blobs, used_model = self._call_with_size_fallback(
                self.client.generate,
                text,
                use_alpha=use_alpha,
                quality=quality,
                model=model,
                n=1,
            )
            base = load_image(blobs[0])
            try:
                require_animation_canvas(base)
            except ImageAPIError as exc:
                # 画布比例不对是这次画错了，留着余下的重试次数比直接失败更划算。
                canvas_error = exc
                continue
            image = self._key_out(base, remove_bg)
            report = inspect_grid(image, cols, rows, thresh=opts.thresh)
            issues = quality_issues(report, max_deviation)
            # 结构过关才值得跑一致性检查：空帧、满格这些问题会让后续统计失真。
            coherence: CoherenceReport | None = None
            if not issues:
                frames, _ = split_grid(image, cols, rows, thresh=opts.thresh)
                coherence = self._check_frames(frames, opts.thresh, opts.loop)
                issues = list(coherence.issues)
            # 记录问题数最少的一版，即使最终都不合格也输出其中最好的结果。
            if best is None or len(issues) < len(best[2]):
                best = (image, report, issues, used_model, coherence)
            if not issues:
                break

        if best is None:
            raise canvas_error or ImageAPIError("生成失败：没有拿到可用的画布")
        image, report, issues, used_model, coherence = best
        # 保留去背后的原始网格图，方便后续追溯或重新构建。
        source = target / "source.png"
        image.save(source)

        frames, _ = split_grid(image, cols, rows, thresh=opts.thresh)
        built: BuildResult = SheetBuilder(opts).build(frames, target, asset_name, gif=True)
        # 对齐残差是交付质量的硬指标：rms 抖动超过 ALIGNMENT_RMS_LIMIT 的图集不该被当成成功。
        issues = list(issues) + self._alignment_issues(built.alignment)

        return AnimationResult(
            model=used_model,
            attempts=attempts,
            source=source,
            spritesheet=built.spritesheet,
            manifest=built.manifest,
            frame_count=built.frame_count,
            frame_size=built.frame_size,
            pivot=built.pivot,
            report=report.as_dict(),
            name=asset_name,
            issues=issues,
            contact=built.contact,
            gif=built.gif,
            overlay=built.overlay,
            metrics=built.metrics,
            alignment=built.alignment,
            coherence=coherence.as_dict() if coherence else {},
        )

    @staticmethod
    def _key_out(base: Image.Image, remove_bg: bool) -> Image.Image:
        """去背决策：调用方关掉去背、但模型没给透明通道时仍然去背。

        否则整张网格保留背景，质检必然报“每格铺满、背景未去除”，
        白白多烧几轮生图，最后还交付一张带背景的图集。
        """
        if not remove_bg or imageops.has_alpha(base):
            return base
        return imageops.remove_solid_background(base)

    @staticmethod
    def _check_frames(frames: list[Image.Image], thresh: int, loop: bool) -> CoherenceReport:
        """对齐后再跑一致性/连贯性检查。

        必须先拆帧：一致性看的是"每格是不是同一个角色"，在整张网格上量会被
        格子间距干扰。还必须先对齐：模型把角色在格内画偏二三十像素时，
        未对齐的相邻帧差异会把“位移”算成“动作跳变”，剪影重合度也被压低，
        于是误报、多烧一次完整生图。这里只在内存里对齐，不落盘。
        """
        builder = SheetBuilder(BuildOptions(thresh=thresh, register=True))
        builder.frames = [frame.copy() for frame in frames]
        builder.align_anchor()
        return inspect_coherence(builder.frames, thresh=thresh, loop=loop)

    @staticmethod
    def _alignment_issues(alignment: dict) -> list[str]:
        """把对齐残差转成问题列表。

        用 rms 而不是 max 做门槛：max 只反映最差的一帧，而那一帧常常是
        抬脚、跳跃这类本来就该偏离地面线的姿势，单看它会误伤合格结果。
        实测合格样本 rms 约 1.7，画歪的样本 6.4 以上，区分度足够。
        """
        rms = alignment.get("rms_drift_px")
        worst = alignment.get("max_drift_px")
        if not isinstance(rms, (int, float)) or rms <= ALIGNMENT_RMS_LIMIT:
            return []
        detail = f"rms {rms:.1f}px"
        if isinstance(worst, (int, float)):
            detail += f"、最差 {worst:.1f}px"
        return [
            f"对齐后仍有明显帧间偏移（{detail}），播放时角色会抖动；"
            "通常是模型把某一帧画歪了（比例变了或被裁切），需要重跑"
        ]

    @staticmethod
    def content_bbox(image: Image.Image, thresh: int = 10) -> tuple[int, int, int, int] | None:
        """按 alpha 计算单张图的内容包围盒。"""
        mask = image.getchannel("A").point(lambda v: 255 if v > thresh else 0)
        return mask.getbbox()

    def generate_from_reference(
        self,
        reference: str | Path | list[str | Path] | tuple[str | Path, ...],
        motions: list[str] | str,
        *,
        options: BuildOptions | None = None,
        quality: str | None = None,
        model: str | None = None,
        transparent: bool | None = None,
        retries: int = 1,
        max_deviation: float = 0.2,
        remove_bg: bool = True,
        fps: int = 12,
    ) -> ReferenceAnimationResult:
        """以参考图为底整张重绘：只调用一次接口，让模型把整张网格画出来。

        参考图支持 1~3 张，按上传顺序在提示词里标成图1、图2、图3；
        无论几张都只发一次 /v1/images/edits，成本与帧数无关。
        帧数与网格固定 8 帧 4×2，产物目录名自动随机生成。
        交付帧不做缩放，尺寸就是生成画布等分后的格子大小。
        """
        self.settings.require_key()
        sources = reference_paths(reference)
        cols, rows = ANIMATION_COLS, ANIMATION_ROWS
        opts = options or BuildOptions()
        opts.cols, opts.rows = cols, rows
        opts.fps = fps
        asset_name = auto_name("anim")
        target = resolve_asset_dir(self.settings, asset_name, "anim")
        target.mkdir(parents=True, exist_ok=True)

        # 参考图只在超限时等比缩放；不裁剪、不拆分、不去背、不合成。
        # 按上传顺序编号，未超限则原样上传，确保用户给的图就是模型看到的图。
        ref_blobs: list[bytes] = []
        ref_paths: list[Path] = []
        for index, source in enumerate(sources, 1):
            blob, _ = prepare_reference(source.read_bytes(), f"图{index} {source.name} ")
            ref_blobs.append(blob)
            # 存一份实际上传的字节供追溯；未缩放时与用户给的字节完全一致。
            # 扩展名按真实字节判断，JPEG 参考图不会被写成 .png 骗人。
            ext, _ = sniff_image(blob)
            ref_path = target / f"reference-{index}.{ext}"
            ref_path.write_bytes(blob)
            ref_paths.append(ref_path)

        use_alpha = self.settings.transparent if transparent is None else transparent
        backdrop = BACKDROP_TRANSPARENT if use_alpha else WHITE_BACKDROP
        # motions 既接受列表（按帧描述），也接受一句话（整体描述）。
        motion_text = self._motion_text(motions)
        prompt_body = with_reference_labels(
            self.compose_sheet_edit(motion_text, cols, rows, backdrop),
            len(ref_blobs),
        )

        best: tuple[Image.Image, GridReport, list[str], str, CoherenceReport | None] | None = None
        attempts = 0
        canvas_error: ImageAPIError | None = None
        for attempt in range(max(0, retries) + 1):
            attempts = attempt + 1
            text = prompt_body if attempt == 0 else prompt_body + SHEET_RETRY_HINT
            blobs, used_model = self._call_with_size_fallback(
                self.client.edit,
                text,
                ref_blobs,
                use_alpha=use_alpha,
                quality=quality,
                model=model,
            )
            base = load_image(blobs[0])
            try:
                require_animation_canvas(base)
            except ImageAPIError as exc:
                # 画布比例不对是这次画错了，留着余下的重试次数比直接失败更划算。
                canvas_error = exc
                continue
            image = self._key_out(base, remove_bg)
            report = inspect_grid(image, cols, rows, thresh=opts.thresh)
            issues = quality_issues(report, max_deviation)
            coherence: CoherenceReport | None = None
            if not issues:
                frames, _ = split_grid(image, cols, rows, thresh=opts.thresh)
                coherence = self._check_frames(frames, opts.thresh, opts.loop)
                issues = list(coherence.issues)
            # 记录问题数最少的一版，即使都不合格也输出其中最好的结果。
            if best is None or len(issues) < len(best[2]):
                best = (image, report, issues, used_model, coherence)
            if not issues:
                break

        if best is None:
            raise canvas_error or ImageAPIError("生成失败：没有拿到可用的画布")
        image, report, issues, used_model, coherence = best
        # 保留整张网格原图，方便追溯或重新切帧。
        source_path = target / "source.png"
        image.save(source_path)

        frames, _ = split_grid(image, cols, rows, thresh=opts.thresh)
        built: BuildResult = SheetBuilder(opts).build(frames, target, asset_name, gif=True)
        issues = list(issues) + self._alignment_issues(built.alignment)
        return ReferenceAnimationResult(
            model=used_model,
            attempts=attempts,
            references=ref_paths,
            source=source_path,
            spritesheet=built.spritesheet,
            manifest=built.manifest,
            frame_count=built.frame_count,
            frame_size=built.frame_size,
            pivot=built.pivot,
            name=asset_name,
            issues=issues,
            report=report.as_dict(),
            contact=built.contact,
            gif=built.gif,
            overlay=built.overlay,
            metrics=built.metrics,
            alignment=built.alignment,
            coherence=coherence.as_dict() if coherence else {},
        )

    @staticmethod
    def _motion_text(motions: list[str] | str) -> str:
        """把 motions 归一化成一段给模型看的动作描述。"""
        if isinstance(motions, str):
            text = motions.strip()
            if not text:
                raise ValueError("motions 不能为空，请描述要做成动画的动作")
            return text
        items = [str(item).strip().rstrip(".") for item in motions if str(item).strip()]
        if not items:
            raise ValueError("motions 不能为空，至少要给一帧的动作描述")
        # 列表形式按顺序拼成“逐格变化”，让模型知道每格该画什么。
        return "; ".join(f"cell {index + 1}: {item}" for index, item in enumerate(items))

    @staticmethod
    def compose_sheet_edit(motion: str, cols: int, rows: int, backdrop: str) -> str:
        """拼出整张网格编辑的提示词：动作在前，网格结构与一致性约束在后。"""
        return SHEET_EDIT_TEMPLATE.format(
            motion=motion.strip().rstrip("."),
            frames=cols * rows,
            cols=cols,
            rows=rows,
            backdrop=backdrop,
        )

    @staticmethod
    def _save_images(blobs: list[bytes], target: Path, stem: str, remove_bg: bool) -> list[Path]:
        """把接口返回的图片落盘；一次多张时按序号命名，避免互相覆盖。"""
        paths: list[Path] = []
        multi = len(blobs) > 1
        for index, blob in enumerate(blobs):
            image = load_image(blob)
            if remove_bg:
                image = imageops.remove_solid_background(image)
            path = target / (f"{stem}-{index + 1}.png" if multi else f"{stem}.png")
            image.save(path)
            paths.append(path)
        return paths

    def generate_image(
        self,
        prompt: str,
        *,
        size: str | None = None,
        quality: str | None = None,
        model: str | None = None,
        n: int = 1,
        transparent: bool | None = None,
        remove_bg: bool = False,
    ) -> SingleImageResult:
        """文生图：生成独立图片，不切格、不拼图集。透明背景写进提示词并透传接口参数。"""
        self.settings.require_key()
        text = prompt.strip()
        if not text:
            raise ValueError("prompt 不能为空")
        use_alpha = self.settings.transparent if transparent is None else transparent
        if use_alpha:
            text = f"{text.rstrip('.')}. {BACKDROP_TRANSPARENT}."
        asset_name = auto_name("image")
        target = resolve_asset_dir(self.settings, asset_name, "image")
        target.mkdir(parents=True, exist_ok=True)
        blobs, used_model = self._call_with_alpha(
            self.client.generate,
            text,
            use_alpha=use_alpha,
            size=size,
            quality=quality,
            model=model,
            n=max(1, min(n, 4)),
        )
        paths = self._save_images(blobs, target, asset_name, remove_bg)
        return SingleImageResult(
            model=used_model,
            mode="text_to_image",
            size=Image.open(paths[0]).size,
            transparent=use_alpha,
            images=paths,
            issues=self._image_issues(paths),
        )

    def edit_image(
        self,
        reference: str | Path | list[str | Path] | tuple[str | Path, ...],
        prompt: str,
        *,
        size: str | None = None,
        quality: str | None = None,
        model: str | None = None,
        n: int = 1,
        transparent: bool | None = None,
        remove_bg: bool = False,
    ) -> SingleImageResult:
        """改图：以 1~3 张参考图为底按提示词重绘独立图片，走 /v1/images/edits。

        参考图按上传顺序标成图1、图2、图3，提示词可以直接用这些编号指代。
        """
        self.settings.require_key()
        text = prompt.strip()
        if not text:
            raise ValueError("prompt 不能为空")
        sources = reference_paths(reference)
        # 与序列帧共用同一套缩放规则：未超限原样上传，超限只等比缩放。
        ref_blobs = [
            prepare_reference(source.read_bytes(), f"图{index} {source.name} ")[0]
            for index, source in enumerate(sources, 1)
        ]
        use_alpha = self.settings.transparent if transparent is None else transparent
        text = with_reference_labels(text, len(ref_blobs))
        if use_alpha:
            text = f"{text.rstrip('.')}. {BACKDROP_TRANSPARENT}."
        asset_name = auto_name("edited")
        target = resolve_asset_dir(self.settings, asset_name, "edited")
        target.mkdir(parents=True, exist_ok=True)
        blobs, used_model = self._call_with_alpha(
            self.client.edit,
            text,
            ref_blobs,
            use_alpha=use_alpha,
            size=size,
            quality=quality,
            model=model,
            n=max(1, min(n, 4)),
        )
        paths = self._save_images(blobs, target, asset_name, remove_bg)
        return SingleImageResult(
            model=used_model,
            mode="edit_image",
            size=Image.open(paths[0]).size,
            transparent=use_alpha,
            images=paths,
            issues=self._image_issues(paths),
        )

    @classmethod
    def _image_issues(cls, paths: list[Path]) -> list[str]:
        """检查落盘后的图片是否整张空白。"""
        issues: list[str] = []
        for path in paths:
            image = Image.open(path).convert("RGBA")
            if cls.content_bbox(image) is None:
                issues.append(f"{path.name}：整张图没有内容")
        return issues
