"""序列帧图集构建：拆格、锚点对齐、锁轮廓、调色板、合图与导出。"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageChops, ImageFilter, ImageStat


@dataclass
class BuildOptions:
    """图集构建参数。"""

    cols: int = 4
    rows: int = 2
    anchor: str = "bottom"
    pad: int = 0
    thresh: int = 32
    lock_outline: bool = False
    feather: int = 3
    palette: int = 0
    fps: int = 24
    loop: bool = True
    gutter: int = 4
    raw: bool = False
    # 是否用掩码互相关做精修（比纯 bbox 锚点稳得多）。
    register: bool = True
    # 时序平滑强度：0 关闭，1 只滤单帧跳变，2 更强。
    smooth: int = 1
    # 是否额外导出 overlay.png（所有帧轮廓叠加），用于目视检查残余偏移。
    overlay: bool = True
    # 对齐时画布四周额外留出的余量比例。留多了会撑大交付宽度，
    # 单行多帧时尤其明显，所以做成可配。
    margin_ratio: float = 0.15


@dataclass
class BuildResult:
    """构建产物与验收指标。"""

    frame_count: int
    frame_size: tuple[int, int]
    pivot: tuple[int, int]
    spritesheet: Path
    manifest: Path
    frames: list[Path] = field(default_factory=list)
    contact: Path | None = None
    gif: Path | None = None
    overlay: Path | None = None
    metrics: dict = field(default_factory=dict)
    alignment: dict = field(default_factory=dict)


def _hsv_to_rgb(h: float, s: float, v: float) -> tuple[int, int, int]:
    """极简 HSV 转 RGB，只用于给叠加图分配可区分的颜色。"""
    i = int(h * 6) % 6
    f = h * 6 - int(h * 6)
    p = round(255 * v * (1 - s))
    q = round(255 * v * (1 - f * s))
    t = round(255 * v * (1 - (1 - f) * s))
    full = round(255 * v)
    return [
        (full, t, p),
        (q, full, p),
        (p, full, t),
        (p, q, full),
        (t, p, full),
        (full, p, q),
    ][i]


def _alpha_mask(img: Image.Image, thresh: int) -> Image.Image:
    """把 alpha 二值化成 0/255 掩码，阈值之上才算实体像素。"""
    return img.getchannel("A").point(lambda v: 255 if v > thresh else 0)


def _largest_component_bbox(mask: Image.Image) -> tuple[int, int, int, int] | None:
    """取 alpha 最大连通域的包围盒，丢掉悬浮碎屑和分离的投影。

    PIL 没有连通域标记，这里用腐蚀去掉细碎噪点后再取 bbox：
    碎屑和投影通常在形态学开运算后消失，主体轮廓保留。
    """
    raw = mask.getbbox()
    if raw is None:
        return None
    # 开运算（先腐蚀后膨胀）去掉小连通域，核大小按图像尺寸自适应。
    radius = max(1, round(min(mask.size) / 128))
    size = radius * 2 + 1
    opened = mask.filter(ImageFilter.MinFilter(size)).filter(ImageFilter.MaxFilter(size))
    bbox = opened.getbbox()
    if bbox is None:
        return raw
    # 开运算会把细肢、天线、细长尾巴这类结构削掉，bbox 因此明显小于真实内容。
    # 一旦缩水超过 40%，说明腐蚀吃过头了，宁可信原始 bbox：
    # 接地线、质心和防裁切边界都依赖它，bbox 偏小会直接算歪。
    raw_w, raw_h = raw[2] - raw[0], raw[3] - raw[1]
    new_w, new_h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    if new_w < raw_w * 0.6 or new_h < raw_h * 0.6:
        return raw
    return bbox


def grid_edges(length: int, count: int) -> list[int]:
    """把一条边等分成 count 段，返回 count+1 个边界坐标。

    用 round(length * i / count) 而不是“整除后累加”：长度不能被 count 整除时，
    整除会让误差一路累积（到最后一格整体偏几像素），这里把余数均摊到各段，
    单段误差不超过 0.5px 且不累积，切出来的格子严格覆盖整张图、不丢像素。
    """
    if count <= 0:
        raise ValueError("格数必须为正整数")
    if length < count:
        raise ValueError(f"边长 {length} 小于格数 {count}，无法切分")
    return [round(length * index / count) for index in range(count + 1)]


def split_grid(
    img: Image.Image,
    cols: int,
    rows: int,
    *,
    thresh: int = 32,
) -> tuple[list[Image.Image], tuple[int, int]]:
    """按等分网格严格切图，返回帧列表与单格尺寸。

    边界由 grid_edges 计算：图片尺寸能被格数整除时就是 512×512 这种整齐切法，
    不能整除时余数均摊到各段（相邻格最多差 1px），不会像整除累加那样越切越偏。
    这里只取格内像素，不再用自适应窗口跨到邻格：模型把尾巴画越界是质检问题，
    应该报 issue 并重跑，不能靠把相邻格内容切进来假装修好。`thresh` 仅为兼容旧调用保留。
    """
    if cols <= 0 or rows <= 0:
        raise ValueError("cols 与 rows 必须为正整数")
    rgba = img.convert("RGBA")
    xs = grid_edges(rgba.width, cols)
    ys = grid_edges(rgba.height, rows)

    frames = [
        rgba.crop((xs[col], ys[row], xs[col + 1], ys[row + 1]))
        for row in range(rows)
        for col in range(cols)
    ]
    return frames, (xs[1] - xs[0], ys[1] - ys[0])


# 二值掩码转逐字节 0/1，供行内区间查找直接对字节串做 find。
_ALPHA_TO_BIT = bytes.maketrans(b"\x00\xff", b"\x00\x01")


def _runs_per_row(mask: Image.Image) -> list[list[tuple[int, int]]]:
    """逐行提取实体像素的连续区间，返回每行的 [start, end) 列表。

    2000×1400 的画布逐像素判断在纯 Python 下要十几秒，改成对整行字节串
    调用 find 定位区间，扫描交给 C 层，整张图只需百毫秒级。
    """
    width, height = mask.size
    raw = mask.tobytes().translate(_ALPHA_TO_BIT)
    rows: list[list[tuple[int, int]]] = []
    for y in range(height):
        line = raw[y * width : (y + 1) * width]
        spans: list[tuple[int, int]] = []
        start = line.find(b"\x01")
        while start != -1:
            end = line.find(b"\x00", start)
            if end == -1:
                end = width
            spans.append((start, end))
            start = line.find(b"\x01", end)
        rows.append(spans)
    return rows


def _components(rows: list[list[tuple[int, int]]], gap: int) -> list[tuple[int, int, int, int]]:
    """用并查集把逐行区间合并成连通域，返回每个连通域的外接框。

    相邻两行的区间只要水平距离不超过 gap 就判为连通，这样抗锯齿造成的
    一两像素断裂不会把一只手或一条尾巴拆成独立的一帧。
    """
    parent: list[int] = []
    meta: list[tuple[int, int, int]] = []
    ids: list[list[int]] = []

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(first: int, second: int) -> None:
        root_a, root_b = find(first), find(second)
        if root_a != root_b:
            parent[root_b] = root_a

    for y, spans in enumerate(rows):
        row_ids: list[int] = []
        for start, end in spans:
            parent.append(len(parent))
            meta.append((y, start, end))
            row_ids.append(len(meta) - 1)
        ids.append(row_ids)
        if y == 0:
            continue
        for index, (start, end) in enumerate(spans):
            for previous, (prev_start, prev_end) in enumerate(rows[y - 1]):
                if prev_start - gap <= end and start - gap <= prev_end:
                    union(row_ids[index], ids[y - 1][previous])

    groups: dict[int, list[int]] = {}
    for index in range(len(meta)):
        groups.setdefault(find(index), []).append(index)
    boxes: list[tuple[int, int, int, int]] = []
    for members in groups.values():
        tops = [meta[index][0] for index in members]
        lefts = [meta[index][1] for index in members]
        rights = [meta[index][2] for index in members]
        boxes.append((min(lefts), min(tops), max(rights), max(tops) + 1))
    return boxes


def _box_gap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> int:
    """两个外接框之间的最短距离，重叠或相接时为 0。"""
    dx = max(0, max(a[0], b[0]) - min(a[2], b[2]))
    dy = max(0, max(a[1], b[1]) - min(a[3], b[3]))
    return max(dx, dy)


def _merge_boxes(
    boxes: list[tuple[int, int, int, int]], gap: int
) -> list[tuple[int, int, int, int]]:
    """把贴近的小碎块并进大框，避免分离的手、飘带被拆成独立帧。

    只在较小框面积不足较大框四分之一时才合并：两个真实角色面积相当，
    哪怕靠得再近也不会被并成一帧，这正是 12 帧密集布局里丢帧的原因。
    """
    merged = list(boxes)
    changed = True
    while changed:
        changed = False
        result: list[tuple[int, int, int, int]] = []
        for box in merged:
            box_area = (box[2] - box[0]) * (box[3] - box[1])
            for index, other in enumerate(result):
                other_area = (other[2] - other[0]) * (other[3] - other[1])
                smaller = min(box_area, other_area)
                larger = max(box_area, other_area)
                if _box_gap(box, other) <= gap and smaller <= larger * 0.25:
                    result[index] = (
                        min(box[0], other[0]),
                        min(box[1], other[1]),
                        max(box[2], other[2]),
                        max(box[3], other[3]),
                    )
                    changed = True
                    break
            else:
                result.append(box)
        merged = result
    return merged


def _reading_order(
    boxes: list[tuple[int, int, int, int]]
) -> list[tuple[int, int, int, int]]:
    """按从上到下、从左到右排序外接框，让帧序与网格的阅读方向一致。"""
    if not boxes:
        return []
    heights = sorted(box[3] - box[1] for box in boxes)
    unit = max(1, round(heights[len(heights) // 2] * 0.6))
    return sorted(boxes, key=lambda box: (round(((box[1] + box[3]) * 0.5) / unit), box[0]))


def split_by_alpha(
    img: Image.Image,
    *,
    thresh: int = 32,
    link_ratio: float = 0.004,
    merge_ratio: float = 0.010,
    min_area_ratio: float = 0.015,
) -> list[Image.Image]:
    """按透明区域自动切出每一帧，完全不依赖网格坐标。

    生图模型不可能严格按等分格子画满，所以这里不按坐标均分：把 alpha
    连通域的外接框当作一帧，把贴近的碎块并进大框（飘带、粒子、分离的手），
    丢掉面积过小的噪点，最后按阅读顺序排序。图片多大、几行几列都不重要。
    连通容差比合并容差小：前者决定两帧是否粘连，后者只负责把碎块捡回来。
    """
    rgba = img.convert("RGBA")
    mask = _alpha_mask(rgba, thresh)
    if mask.getbbox() is None:
        return []
    short_side = min(rgba.size)
    link_gap = max(2, round(short_side * link_ratio))
    merge_gap = max(4, round(short_side * merge_ratio))
    boxes = _components(_runs_per_row(mask), link_gap)
    areas = [(box[2] - box[0]) * (box[3] - box[1]) for box in boxes]
    biggest = max(areas) if areas else 0
    kept = [box for box, area in zip(boxes, areas) if area >= biggest * min_area_ratio]
    if not kept:
        kept = boxes
    return [rgba.crop(box) for box in _reading_order(_merge_boxes(kept, merge_gap))]


# GIF 只支持 1 bit 透明，alpha 只能二值判定；阈值取 128，
# 半透明描边归到透明一侧，否则边缘会被当成实色，缩放后出现脏边。
_GIF_ALPHA_CUT = 128
# 透明索引固定用调色板最后一格，避免和量化出的真实颜色抢位。
_GIF_TRANSPARENT_INDEX = 255


def _gif_frame(frame: Image.Image, scale: int = 1) -> Image.Image:
    """把 RGBA 帧转成带透明索引的 GIF 调色板帧。

    GIF 没有 alpha 通道，只能指定某个调色板索引整体透明。之前压白底的做法
    放到深色界面或引擎里会带一圈白边，所以这里保留二进制透明：透明像素改写成
    末位索引，再通过 info["transparency"] 告诉编码器哪个索引是透明的。
    """
    rgba = frame.convert("RGBA")
    if scale > 1:
        # 只用整数倍放大预览图：放大交付帧会破坏像素采样的一致性。
        rgba = rgba.resize((rgba.width * scale, rgba.height * scale), Image.LANCZOS)
    # 留一格给透明，真实内容只量化为 255 色；量化色数不足时索引不会用到 255。
    paletted = rgba.convert("RGB").quantize(
        colors=_GIF_TRANSPARENT_INDEX, method=Image.Quantize.MEDIANCUT
    )
    # 调色板可能有缺省位（量化色数不足 255），补齐到 256 格再写入透明位。
    palette = (paletted.getpalette() or [])[: 256 * 3]
    palette += [0] * (256 * 3 - len(palette))
    paletted.putpalette(palette)

    transparent = rgba.getchannel("A").point(lambda v: 255 if v <= _GIF_ALPHA_CUT else 0)
    paletted.paste(_GIF_TRANSPARENT_INDEX, transparent)
    # disposal=2 表示每帧画完清回背景，避免上一帧的像素残留。
    paletted.info.update({"transparency": _GIF_TRANSPARENT_INDEX, "disposal": 2})
    return paletted


def save_gif(
    frames: list[Image.Image],
    path: str | Path,
    *,
    fps: int = 24,
    loop: bool = True,
    scale: int = 1,
) -> Path:
    """把帧序列导出为保留透明背景的 GIF，返回文件路径。

    scale 只用于预览放大，不影响交付帧；帧数不因缩放变化。
    """
    if not frames:
        raise ValueError("没有可用的帧")
    images = [_gif_frame(frame, scale) for frame in frames]
    options: dict = {
        "save_all": True,
        "append_images": images[1:],
        "duration": max(20, round(1000 / max(1, fps))),
        "disposal": 2,
        "optimize": False,
    }
    if loop:
        options["loop"] = 0
    target = Path(path)
    images[0].save(target, **options)
    return target


class SheetBuilder:
    """负责从单帧列表生成对齐后的瓦片图、单帧、联系图、GIF 与 manifest。"""

    def __init__(self, options: BuildOptions | None = None) -> None:
        self.opts = options or BuildOptions()
        self.frames: list[Image.Image] = []
        self.canvas_w = 0
        self.canvas_h = 0
        self.pivot = (0, 0)
        self.alignment: dict = {}

    # ---------- 处理步骤 ----------

    def _ground_line(self, mask: Image.Image, bbox: tuple[int, int, int, int]) -> int:
        """稳健接地线：取底部满足最小像素密度的最低行，忽略零星噪点。

        直接用 bbox 底边会把一粒灰尘、投影尖或尾巴尖当成脚底，
        导致整帧被抬高。这里要求该行实体像素数达到宽度的 5%（至少 2 个）。
        """
        width = max(1, bbox[2] - bbox[0])
        need = max(2, round(width * 0.05))
        pixels = mask.load()
        left, right = max(0, bbox[0]), min(mask.width - 1, bbox[2] - 1)
        bottom = min(mask.height - 1, bbox[3] - 1)
        for y in range(bottom, max(-1, bbox[1] - 1), -1):
            count = 0
            for x in range(left, right + 1):
                if pixels[x, y]:
                    count += 1
                    if count >= need:
                        return y
        return bottom

    def _centroid_x(self, mask: Image.Image, bbox: tuple[int, int, int, int]) -> float:
        """水平质心：用整块实体像素的 x 质心，对腿部姿势不敏感。

        比“底部条带 min/max 中点”稳，因为后者在双腿分开程度每帧不同时会左右漂。
        """
        total = 0
        weighted = 0
        pixels = mask.load()
        for y in range(max(0, bbox[1]), min(mask.height, bbox[3])):
            for x in range(max(0, bbox[0]), min(mask.width, bbox[2])):
                if pixels[x, y]:
                    total += 1
                    weighted += x
        if not total:
            return (bbox[0] + bbox[2]) * 0.5
        return weighted / total

    @staticmethod
    def _pad_to_canvas(frame: Image.Image, width: int, height: int) -> Image.Image:
        """把帧贴到统一画布左上角：内容坐标不变，尺寸对齐到画布。"""
        if frame.size == (width, height):
            return frame
        canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        canvas.alpha_composite(frame, (0, 0))
        return canvas

    def _translate(self, frame: Image.Image, dx: float, dy: float) -> Image.Image:
        """把画面内容整体平移 (dx, dy) 像素。

        整数位移直接搬像素（paste），完全不重采样：对齐只改位置，不改像素采样。
        只有极少数亚像素位移才退回仿射插值，避免把整帧插糊。
        """
        if abs(dx) < 1e-6 and abs(dy) < 1e-6:
            return frame
        ix, iy = round(dx), round(dy)
        if abs(dx - ix) < 1e-6 and abs(dy - iy) < 1e-6:
            out = Image.new("RGBA", frame.size, (0, 0, 0, 0))
            out.paste(frame, (ix, iy))
            return out
        return frame.transform(
            frame.size,
            Image.AFFINE,
            (1, 0, -dx, 0, 1, -dy),
            resample=Image.BICUBIC,
        )

    def _register_offset(
        self,
        base_mask: Image.Image,
        mask: Image.Image,
        search: int,
    ) -> tuple[float, float]:
        """用掩码互相关估计 mask 相对 base_mask 的位移，返回 (dx, dy)。

        先把两张掩码降到约 64px 做粗搜，再回到原分辨率做一次细化。
        纯 PIL 实现，靠 ImageChops.difference + ImageStat 计算差异能量。
        """
        def best_shift(a: Image.Image, b: Image.Image, radius: int) -> tuple[int, int]:
            best = (0, 0)
            best_score = None
            for dy in range(-radius, radius + 1):
                for dx in range(-radius, radius + 1):
                    shifted = b.transform(
                        b.size, Image.AFFINE, (1, 0, -dx, 0, 1, -dy), resample=Image.NEAREST
                    )
                    score = sum(ImageStat.Stat(ImageChops.difference(a, shifted)).mean)
                    if best_score is None or score < best_score:
                        best_score = score
                        best = (dx, dy)
            return best

        # 粗搜：降采样到长边约 64px，搜索范围按比例换算，向上取整保证覆盖。
        long_side = max(base_mask.size)
        factor = max(1, round(long_side / 64))
        small_a = base_mask.resize((max(1, base_mask.width // factor), max(1, base_mask.height // factor)))
        small_b = mask.resize((max(1, mask.width // factor), max(1, mask.height // factor)))
        # 用 ceil 而非整除，避免缩小后搜索范围不够导致只找到局部最优。
        coarse_radius = max(1, math.ceil(search / factor))
        cdx, cdy = best_shift(small_a, small_b, coarse_radius)

        # 细化：回到原分辨率，在粗搜结果附近小范围微调。
        fdx, fdy = cdx * factor, cdy * factor
        fine = 2
        best = (fdx, fdy)
        best_score = None
        for dy in range(fdy - fine, fdy + fine + 1):
            for dx in range(fdx - fine, fdx + fine + 1):
                shifted = mask.transform(
                    mask.size, Image.AFFINE, (1, 0, -dx, 0, 1, -dy), resample=Image.NEAREST
                )
                score = sum(ImageStat.Stat(ImageChops.difference(base_mask, shifted)).mean)
                if best_score is None or score < best_score:
                    best_score = score
                    best = (dx, dy)
        return float(best[0]), float(best[1])

    def _smooth(self, values: list[float]) -> list[float]:
        """对一维序列做中值平滑，只在出现跳变时替换，避免抹平真实动作。

        仅用于「纯锚点」模式：那里没有互相关兜底，单帧锚点算歪需要压制。
        配准模式不使用它，因为配准算出的偏移本身就是要应用的修正量。
        """
        if self.opts.smooth <= 0 or len(values) < 3:
            return values
        out = list(values)
        for index in range(1, len(values) - 1):
            median = sorted(values[index - 1 : index + 2])[1]
            # 与中位数偏离超过相邻帧平均变化的两倍才判定为跳变。
            neighbors = abs(values[index + 1] - values[index - 1])
            if abs(values[index] - median) > max(1.0, neighbors):
                out[index] = median
        return out

    def align_anchor(self) -> None:
        """把所有帧对齐到统一画布：稳健接地线 + 水平质心 + 互相关精修 + 时序平滑。"""
        if not self.frames:
            return
        # 画布要在最大帧尺寸之外再留出平移余量，否则对齐后内容会被裁掉。
        # 余量按互相关搜索范围与 pad 共同决定，保证最大可能的位移也放得下。
        max_w = max(frame.width for frame in self.frames)
        max_h = max(frame.height for frame in self.frames)
        slack = max(8, round(min(max_w, max_h) * max(0.0, self.opts.margin_ratio)))
        margin = slack + self.opts.pad
        canvas_w = max_w + margin * 2
        canvas_h = max_h + margin * 2

        # 先把每帧贴到同一尺寸的画布上，再做掩码与互相关。
        # 各帧尺寸不一定相同（切图除不尽时相邻格差 1px、外部传入的散帧更是随意），
        # 而互相关内部用 ImageChops 做差：尺寸不一致时低版本 Pillow 直接报
        # images do not match，高版本会静默裁到较小的一张，配准结果因此偏掉。
        # 贴到统一画布后两者都消失，且内容坐标不变，后续锚点/位移的含义保持一致。
        self.frames = [self._pad_to_canvas(frame, canvas_w, canvas_h) for frame in self.frames]

        masks = [_alpha_mask(frame, self.opts.thresh) for frame in self.frames]
        boxes = [_largest_component_bbox(mask) or (0, 0, frame.width, frame.height)
                 for mask, frame in zip(masks, self.frames)]
        has_content = [mask.getbbox() is not None for mask in masks]

        if self.opts.anchor == "bottom":
            grounds = [self._ground_line(mask, box) for mask, box in zip(masks, boxes)]
            centers = [self._centroid_x(mask, box) for mask, box in zip(masks, boxes)]
        else:
            grounds = [(box[1] + box[3]) * 0.5 for box in boxes]
            centers = [(box[0] + box[2]) * 0.5 for box in boxes]

        # 接地线不能贴在画布最底一行：ground 之下的投影、尾巴尖这类稀疏像素
        # 会被直接裁掉，所以底部留出 slack 像素，pivot 也和这条线保持一致。
        ground_target = canvas_h - self.opts.pad - slack

        # 初值一律来自逐帧锚点：每帧各自居中对齐，与第 1 帧无关，
        # 因此第 1 帧本身画歪也不会把整套帧带偏。
        dxs = [canvas_w * 0.5 - c for c in centers]
        dys = [
            (ground_target - g) if self.opts.anchor == "bottom" else (canvas_h * 0.5 - g)
            for g in grounds
        ]

        if self.opts.register and len(self.frames) > 1:
            # 互相关只做“残余精修”，不负责找绝对位移。
            # 直接把原始掩码丢进去是不行的：搜索半径只有画布短边的 6%，
            # 而帧内大小不一致会让锚点偏移远超这个范围，粗搜会在边界饱和，
            # 结果是整帧错位。这里先按锚点把掩码搬到同一位置，再量剩下的偏差。
            search = max(2, round(min(canvas_w, canvas_h) * 0.06))
            normalized = [
                mask.transform(mask.size, Image.AFFINE, (1, 0, -dx, 0, 1, -dy), resample=Image.NEAREST)
                for mask, dx, dy in zip(masks, dxs, dys)
            ]
            for index in range(1, len(self.frames)):
                rdx, rdy = self._register_offset(normalized[0], normalized[index], search)
                # 不做中值过滤：单帧跳变正是要被拉回的目标，过滤掉反而留下偏移。
                dxs[index] += rdx
                dys[index] += rdy
        else:
            # 不用配准时，锚点位移本身就是全部修正，交给时序平滑抑制单帧跳变。
            dxs = self._smooth(dxs)
            dys = self._smooth(dys)

        # 位移一律取整：对齐只搬像素，不做重采样，交付帧才不会被插值变糊。
        dxs = [round(dx) for dx in dxs]
        dys = [round(dy) for dy in dys]

        # 防裁切：按质心/接地线摆位后，单侧长尾、伸出的手臂或配准余量都可能把
        # 内容推过画布边界。这里统一扩边并整体平移，所有帧同步移动，
        # 帧间相对位置不变，也就不会因为某一帧被裁而破坏对齐。
        pad_left = pad_top = pad_right = pad_bottom = 0
        bounds = [
            (box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy)
            for box, dx, dy, ok in zip(boxes, dxs, dys, has_content) if ok
        ]
        if bounds:
            pad_left = max(0, math.ceil(-min(item[0] for item in bounds)))
            pad_top = max(0, math.ceil(-min(item[1] for item in bounds)))
            pad_right = max(0, math.ceil(max(item[2] for item in bounds) - canvas_w))
            pad_bottom = max(0, math.ceil(max(item[3] for item in bounds) - canvas_h))
        if pad_left or pad_top or pad_right or pad_bottom:
            grown_w = canvas_w + pad_left + pad_right
            grown_h = canvas_h + pad_top + pad_bottom
            dxs = [dx + pad_left for dx in dxs]
            dys = [dy + pad_top for dy in dys]
            self.frames = [self._pad_to_canvas(frame, grown_w, grown_h) for frame in self.frames]
            canvas_w, canvas_h = grown_w, grown_h

        self.canvas_w, self.canvas_h = canvas_w, canvas_h
        self.frames = [
            self._translate(frame, dx, dy) for frame, dx, dy in zip(self.frames, dxs, dys)
        ]

        self.alignment = {
            "mode": "registration" if self.opts.register else "anchor",
            "per_frame": [
                {
                    "index": index,
                    "dx": round(dxs[index], 2),
                    "dy": round(dys[index], 2),
                    "ground": grounds[index],
                    "center": round(centers[index], 2),
                }
                for index in range(len(self.frames))
            ],
        }
        # 用对齐后重新测得的锚点做残余偏移统计，作为验收指标。
        if self.opts.anchor == "bottom":
            self.pivot = (round(canvas_w * 0.5 + pad_left), round(ground_target + pad_top))
        else:
            self.pivot = (round(canvas_w * 0.5 + pad_left), round(canvas_h * 0.5 + pad_top))
        self._measure_drift(self.pivot[0], self.pivot[1])

    def _measure_drift(self, target_x: float, target_y: float) -> None:
        """测量对齐后各帧锚点的残余离散度，写进对齐报告。

        对齐的目标是让所有帧的锚点落在同一位置，所以用各帧锚点相对
        目标画布位置的偏差的离散程度来衡量，而不是绝对距离。
        target_x/target_y 是交付时 pivot 所在的坐标，与放置位移同一坐标系。
        """
        masks = [_alpha_mask(frame, self.opts.thresh) for frame in self.frames]
        boxes = [_largest_component_bbox(mask) or (0, 0, frame.width, frame.height)
                 for mask, frame in zip(masks, self.frames)]
        if self.opts.anchor == "bottom":
            grounds = [self._ground_line(mask, box) for mask, box in zip(masks, boxes)]
            centers = [self._centroid_x(mask, box) for mask, box in zip(masks, boxes)]
        else:
            grounds = [(box[1] + box[3]) * 0.5 for box in boxes]
            centers = [(box[0] + box[2]) * 0.5 for box in boxes]
        if not grounds:
            return
        # 每帧锚点与目标位置的偏差，再统计这组偏差自身的离散度。
        off_x = [c - target_x for c in centers]
        off_y = [g - target_y for g in grounds]
        mean_x = sum(off_x) / len(off_x)
        mean_y = sum(off_y) / len(off_y)
        residual = [math.hypot(x - mean_x, y - mean_y) for x, y in zip(off_x, off_y)]
        rms = math.sqrt(sum(d * d for d in residual) / len(residual))
        worst = max(residual)
        self.alignment.update(
            {
                "max_drift_px": round(worst, 2),
                "rms_drift_px": round(rms, 2),
                "verdict": "stable" if worst <= 2.0 else ("minor" if worst <= 5.0 else "unstable"),
            }
        )

    def apply_lock_outline(self) -> None:
        """把第 1 帧的边缘颜色回填到其余帧的同一位置，抑制轮廓抖动。

        只在“第 1 帧和第 N 帧都不透明”的像素上回填：姿势不同时两帧轮廓本来
        就不重合，强行按坐标覆盖会把别的部位颜色涂过来，形成鬼影。
        因此默认关闭，需要时再显式打开。
        """
        if not self.opts.lock_outline or len(self.frames) < 2:
            return
        base = self.frames[0]
        base_alpha = _alpha_mask(base, self.opts.thresh)
        # 取轮廓内侧的一圈边缘：该处第 1 帧一定不透明，颜色有效，不会带入透明区的黑色。
        size = self.opts.feather * 2 + 1
        edge = ImageChops.subtract(base_alpha, base_alpha.filter(ImageFilter.MinFilter(size)))
        base_rgb = base.convert("RGB")
        locked = [base]
        for frame in self.frames[1:]:
            out_rgb = frame.convert("RGB")
            # 只有两帧都判为实体的像素才回填，避免在姿势差异处涂出错位色块。
            both = ImageChops.multiply(edge, _alpha_mask(frame, self.opts.thresh))
            out_rgb.paste(base_rgb, None, both)
            locked.append(Image.merge("RGBA", (*out_rgb.split(), frame.getchannel("A"))))
        self.frames = locked

    def quantize_palette(self) -> None:
        """把所有帧量化到同一套 N 色调色板。"""
        if self.opts.palette <= 0 or not self.frames:
            return
        # 先把所有帧纵向拼成一张图，再整体量化，保证每帧使用同一套颜色。
        combined = Image.new("RGB", (self.frames[0].width, self.frames[0].height * len(self.frames)))
        for index, frame in enumerate(self.frames):
            combined.paste(frame.convert("RGB"), (0, index * frame.height))
        quantized = combined.quantize(colors=self.opts.palette, method=Image.Quantize.MEDIANCUT)
        result = []
        for frame in self.frames:
            rgba = frame.convert("RGB").quantize(palette=quantized).convert("RGBA")
            rgba.putalpha(frame.getchannel("A"))
            result.append(rgba)
        self.frames = result

    # ---------- 产物 ----------

    def build_spritesheet(self) -> Image.Image:
        """横向拼接为瓦片图，帧间留 gutter 透明间隔。"""
        n = len(self.frames)
        width = self.canvas_w * n + self.opts.gutter * (n + 1)
        height = self.canvas_h + self.opts.gutter * 2
        sheet = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        for index, frame in enumerate(self.frames):
            # 直通模式下帧尺寸可能和画布不一致，先贴到画布大小再拼，避免错位。
            if frame.size != (self.canvas_w, self.canvas_h):
                padded = Image.new("RGBA", (self.canvas_w, self.canvas_h), (0, 0, 0, 0))
                padded.paste(frame, (0, 0), frame)
                frame = padded
            # 先把边缘颜色向外渗一圈：引擎侧缩放/mipmap 时才不会把透明区混成黑边。
            bled = self._bleed_edges(frame, radius=2)
            x = self.opts.gutter + index * (self.canvas_w + self.opts.gutter)
            # 每帧单独贴到透明层再合成，避免 alpha 叠加出现暗边。
            layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
            layer.paste(bled, (x, self.opts.gutter))
            sheet = Image.alpha_composite(sheet, layer)
        return sheet

    def _bleed_edges(self, img: Image.Image, radius: int = 2) -> Image.Image:
        """把不透明像素的颜色向外渗 radius 像素，alpha 保持 0。

        缩放/插值只看 RGB：透明区域的 RGB 若还是 (0,0,0)，边缘就会混出黑边。
        这里逐圈把已有颜色的 RGB 拷贝到透明邻域，只改颜色不改 alpha，
        可见轮廓完全不变，留给引擎侧缩放或 mipmap 使用时不出黑边。
        """
        if radius <= 0:
            return img
        rgba = img.convert("RGBA")
        alpha = rgba.getchannel("A")
        color = rgba.convert("RGB")
        # filled 标记“哪些像素已经有正确颜色”，逐圈向外扩张。
        filled = alpha.point(lambda v: 255 if v > 0 else 0)
        neighbors = ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
        for _ in range(radius):
            grown = filled.filter(ImageFilter.MaxFilter(3))
            new_pixels = ImageChops.subtract(grown, filled)
            if new_pixels.getbbox() is None:
                break
            picked = None
            for dx, dy in neighbors:
                layer = Image.new("RGB", rgba.size, (0, 0, 0))
                layer.paste(color, (dx, dy))
                valid = Image.new("L", rgba.size, 0)
                valid.paste(filled, (dx, dy))
                picked = layer if picked is None else Image.composite(layer, picked, valid)
            color = Image.composite(picked, color, new_pixels)
            filled = ImageChops.lighter(filled, new_pixels)
        out = color.convert("RGBA")
        out.putalpha(alpha)
        return out

    def build_contact(self) -> Image.Image | None:
        """按 4 列排列所有帧，便于目视检查一致性。"""
        if not self.frames:
            return None
        cols = min(4, len(self.frames))
        rows = math.ceil(len(self.frames) / cols)
        contact = Image.new("RGBA", (self.canvas_w * cols, self.canvas_h * rows), (0, 0, 0, 0))
        for index, frame in enumerate(self.frames):
            row, col = divmod(index, cols)
            contact.paste(frame, (col * self.canvas_w, row * self.canvas_h), frame)
        return contact

    def build_overlay(self) -> Image.Image | None:
        """把所有帧的半透明轮廓叠在同一个画布上，用于一眼看出残余偏移。

        每帧用不同色相着色，叠得越集中说明对齐越好；出现彩色重影即表示还有位移。
        """
        if len(self.frames) < 2:
            return None
        overlay = Image.new("RGBA", (self.canvas_w, self.canvas_h), (0, 0, 0, 0))
        count = len(self.frames)
        for index, frame in enumerate(self.frames):
            # 沿色轮均匀取色，保证相邻帧颜色区分明显。
            hue = index / count
            color = _hsv_to_rgb(hue, 0.85, 1.0)
            mask = _alpha_mask(frame, self.opts.thresh)
            # 半透明叠加，重叠区域会自然加深，便于判断偏移方向。
            tinted = Image.new("RGBA", frame.size, (*color, 110))
            tinted.putalpha(mask.point(lambda v: 110 if v else 0))
            overlay = Image.alpha_composite(overlay, tinted)
        return overlay

    def metrics(self) -> dict:
        """计算帧尺寸范围与首末帧差异，作为验收指标。"""
        if len(self.frames) < 2:
            return {}
        # 按最终帧重新测量，指标反映的是真正交付的图集。
        boxes = []
        for frame in self.frames:
            mask = _alpha_mask(frame, self.opts.thresh)
            boxes.append(mask.getbbox() or (0, 0, frame.width, frame.height))
        widths = [right - left for left, _, right, _ in boxes]
        heights = [bottom - top for _, top, _, bottom in boxes]
        diff = ImageChops.difference(self.frames[0].convert("RGB"), self.frames[-1].convert("RGB"))
        edge_diff = sum(ImageStat.Stat(diff).mean) / 3.0
        return {
            "bbox_width": [min(widths), max(widths)],
            "bbox_height": [min(heights), max(heights)],
            "first_last_diff": round(edge_diff, 2),
        }

    def _manifest(self, name: str, sheet: Image.Image) -> dict:
        """生成与引擎无关的图集描述。"""
        # index 与文件名、issues 里的“第 N 帧”统一成 1 基，避免对着问题找不到文件。
        frames = [
            {
                "index": index + 1,
                "x": self.opts.gutter + index * (self.canvas_w + self.opts.gutter),
                "y": self.opts.gutter,
                "w": self.canvas_w,
                "h": self.canvas_h,
            }
            for index in range(len(self.frames))
        ]
        return {
            "name": name,
            "image": "spritesheet.png",
            "frame_count": len(self.frames),
            "frame_width": self.canvas_w,
            "frame_height": self.canvas_h,
            "image_width": sheet.width,
            "image_height": sheet.height,
            "gutter": self.opts.gutter,
            "pivot": {"x": self.pivot[0], "y": self.pivot[1]},
            "fps": self.opts.fps,
            "loop": self.opts.loop,
            "anchor": self.opts.anchor,
            "alignment": self.alignment,
            "frames": frames,
        }

    def _save_gif(self, path: Path) -> None:
        """把帧序列导出为 GIF 预览，保留透明背景。"""
        save_gif(self.frames, path, fps=self.opts.fps, loop=self.opts.loop)

    # ---------- 入口 ----------

    def build(
        self,
        frames: list[Image.Image],
        out_dir: str | Path,
        name: str,
        *,
        gif: bool = True,
        contact: bool = True,
    ) -> BuildResult:
        """执行完整构建流程并写出所有产物。raw 模式只切图合图，不做任何处理。"""
        if not frames:
            raise ValueError("没有可用的帧")
        self.frames = [frame.convert("RGBA") for frame in frames]

        if self.opts.raw:
            # 直通模式下各帧尺寸可能不一致，画布取最大值，避免小帧被裁或大帧溢出。
            self.canvas_w = max(frame.width for frame in self.frames)
            self.canvas_h = max(frame.height for frame in self.frames)
            self.pivot = (self.canvas_w // 2, self.canvas_h)
            # 统一补齐到画布尺寸，让瓦片图、联系图与单帧导出三处保持一致。
            if any(frame.size != (self.canvas_w, self.canvas_h) for frame in self.frames):
                padded_frames = []
                for frame in self.frames:
                    if frame.size == (self.canvas_w, self.canvas_h):
                        padded_frames.append(frame)
                        continue
                    padded = Image.new("RGBA", (self.canvas_w, self.canvas_h), (0, 0, 0, 0))
                    padded.paste(frame, (0, 0), frame)
                    padded_frames.append(padded)
                self.frames = padded_frames
        else:
            # 只做对齐，不做任何缩放：交付帧的像素采样与模型输出完全一致。
            self.align_anchor()
            self.apply_lock_outline()
            self.quantize_palette()

        sheet = self.build_spritesheet()
        contact_img = self.build_contact() if contact else None
        overlay_img = self.build_overlay() if (self.opts.overlay and not self.opts.raw) else None
        metrics = self.metrics() if not self.opts.raw else {}

        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        frame_paths = []
        for index, frame in enumerate(self.frames):
            # 从 1 开始命名：issues 里说的“第 3 帧”就对应 frame-3.png。
            path = out / f"frame-{index + 1}.png"
            frame.save(path)
            frame_paths.append(path)
        sheet_path = out / "spritesheet.png"
        sheet.save(sheet_path)

        contact_path = None
        if contact_img is not None:
            contact_path = out / "contact.png"
            contact_img.save(contact_path)

        overlay_path = None
        if overlay_img is not None:
            overlay_path = out / "overlay.png"
            overlay_img.save(overlay_path)

        gif_path = None
        if gif:
            gif_path = out / "preview.gif"
            self._save_gif(gif_path)

        manifest_path = out / "manifest.json"
        manifest_path.write_text(
            json.dumps(self._manifest(name, sheet), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

        return BuildResult(
            frame_count=len(self.frames),
            frame_size=(self.canvas_w, self.canvas_h),
            pivot=self.pivot,
            spritesheet=sheet_path,
            manifest=manifest_path,
            frames=frame_paths,
            contact=contact_path,
            gif=gif_path,
            overlay=overlay_path,
            metrics=metrics,
            alignment=self.alignment,
        )
