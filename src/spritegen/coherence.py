"""帧间一致性与连贯性质检。

结构质检（inspect.py）只看"格子填没填满、尺寸差多少"，看不出模型把
同一套动画画成了八个不同角色。这里补两道门：

- 一致性：每帧的主体面积、宽高比、剪影重合度是否属于同一个角色。
  模型画成特写、只画尾巴、换了个角色，都会让这三项离群。
- 连贯性：相邻帧的差异是否平滑。正常动画的差异曲线应当连续，
  一旦某帧突然大跳，播放时就是幻灯片。

两者都只依赖 alpha 掩码和像素统计，纯本地计算，不调用任何接口。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median

from PIL import Image, ImageChops

# 一致性阈值：按实测标定。
# 合格样本的主体面积偏离在 13% 以内、宽高比偏离在 16% 以内、剪影 IoU ≥ 0.61；
# 画崩的样本（特写混排、空帧）三项分别达到 100% / 100% / 0.00。
MAX_AREA_DEVIATION = 0.35
MAX_ASPECT_DEVIATION = 0.30
MIN_SILHOUETTE_IOU = 0.45

# 连贯性阈值：相邻帧差异的变异系数。
# 平滑动作的差异曲线几乎是一条平线，跳变动作则忽大忽小。
MAX_DIFF_VARIATION = 0.85
# 循环缝允许比常规相邻差大多少倍。超过说明首末帧接不上。
MAX_SEAM_RATIO = 2.5
# 相邻帧差异低于这个值视为"这一帧根本没动"，通常是模型把两格画成一样。
MIN_STEP_DIFF = 0.5


@dataclass
class FrameStat:
    """单帧的可测量特征。"""

    index: int
    area: float          # 主体像素占整帧的比例
    aspect: float        # 主体包围盒的宽/高
    bbox: tuple[int, int, int, int] | None
    empty: bool = False


@dataclass
class CoherenceReport:
    """一致性与连贯性的完整报告。"""

    frames: list[FrameStat] = field(default_factory=list)
    area_deviation: float = 0.0
    aspect_deviation: float = 0.0
    silhouette_iou: float = 1.0
    step_diffs: list[float] = field(default_factory=list)
    seam_diff: float = 0.0
    diff_variation: float = 0.0
    issues: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "area_deviation": round(self.area_deviation, 3),
            "aspect_deviation": round(self.aspect_deviation, 3),
            "silhouette_iou": round(self.silhouette_iou, 3),
            "diff_variation": round(self.diff_variation, 3),
            "seam_diff": round(self.seam_diff, 2),
            "step_diffs": [round(value, 2) for value in self.step_diffs],
            "issues": self.issues,
        }


def _mask(frame: Image.Image, thresh: int) -> Image.Image:
    """alpha 二值化成 0/255 掩码。"""
    return frame.getchannel("A").point(lambda v: 255 if v > thresh else 0)


def _frame_stat(frame: Image.Image, index: int, thresh: int) -> FrameStat:
    """量一帧的主体面积、宽高比和包围盒。"""
    mask = _mask(frame, thresh)
    bbox = mask.getbbox()
    total = frame.width * frame.height
    if bbox is None or not total:
        return FrameStat(index=index, area=0.0, aspect=0.0, bbox=None, empty=True)
    # 掩码只有 0/255 两档，直方图最后一格就是主体像素数。
    area = mask.histogram()[255] / total
    width = bbox[2] - bbox[0]
    height = bbox[3] - bbox[1]
    aspect = width / height if height else 0.0
    return FrameStat(index=index, area=area, aspect=aspect, bbox=bbox)


def _relative_deviation(values: list[float]) -> float:
    """一组数值相对中位数的最大偏离比例。"""
    positive = [value for value in values if value > 0]
    if len(positive) < 2:
        return 0.0
    mid = median(positive)
    if mid <= 0:
        return 0.0
    return max(abs(value - mid) / mid for value in positive)


def _iou(a: Image.Image, b: Image.Image) -> float:
    """两张掩码的交并比，用来判断剪影是否还是同一个角色。"""
    intersection = sum(ImageChops.multiply(a, b).histogram()[255:])
    union = sum(ImageChops.lighter(a, b).histogram()[255:])
    return intersection / union if union else 0.0


def _mean_diff(a: Image.Image, b: Image.Image) -> float:
    """两帧的平均像素差（0–255），用作"变化幅度"。"""
    diff = ImageChops.difference(a.convert("RGB"), b.convert("RGB"))
    # 用缩略图算均值，大图逐像素统计没必要，而且慢一个数量级。
    small = diff.resize((64, 64), Image.BILINEAR)
    histogram = small.convert("L").histogram()
    total = sum(histogram)
    if not total:
        return 0.0
    weighted = sum(value * count for value, count in enumerate(histogram))
    return weighted / total


def inspect_coherence(
    frames: list[Image.Image],
    *,
    thresh: int = 32,
    loop: bool = True,
    max_area_deviation: float = MAX_AREA_DEVIATION,
    max_aspect_deviation: float = MAX_ASPECT_DEVIATION,
    min_iou: float = MIN_SILHOUETTE_IOU,
    max_diff_variation: float = MAX_DIFF_VARIATION,
) -> CoherenceReport:
    """检查一组帧是不是同一个角色的同一个连续动作。"""
    report = CoherenceReport()
    if len(frames) < 2:
        return report

    stats = [_frame_stat(frame, index, thresh) for index, frame in enumerate(frames)]
    report.frames = stats

    empties = [stat.index for stat in stats if stat.empty]
    if empties:
        report.issues.append(
            f"第 {', '.join(str(i + 1) for i in empties)} 帧是空白的，模型没有画满所有格子"
        )
        # 有空帧时后面的统计没有意义，直接返回。
        return report

    report.area_deviation = _relative_deviation([stat.area for stat in stats])
    report.aspect_deviation = _relative_deviation([stat.aspect for stat in stats])

    if report.area_deviation > max_area_deviation:
        worst = max(stats, key=lambda s: abs(s.area - median([x.area for x in stats])))
        report.issues.append(
            f"第 {worst.index + 1} 帧主体占比与其余帧相差 {report.area_deviation:.0%}，"
            "疑似被画成特写或角色大小不一致"
        )
    if report.aspect_deviation > max_aspect_deviation:
        worst = max(stats, key=lambda s: abs(s.aspect - median([x.aspect for x in stats])))
        report.issues.append(
            f"第 {worst.index + 1} 帧主体宽高比与其余帧相差 {report.aspect_deviation:.0%}，"
            "疑似姿势崩坏或被裁切"
        )

    masks = [_mask(frame, thresh) for frame in frames]
    # 逐帧与第 1 帧比剪影，取最差的一帧作为一致性指标。
    ious = [_iou(masks[0], mask) for mask in masks[1:]]
    report.silhouette_iou = min(ious) if ious else 1.0
    if report.silhouette_iou < min_iou:
        worst_index = ious.index(report.silhouette_iou) + 2
        report.issues.append(
            f"第 {worst_index} 帧与第 1 帧的剪影重合度只有 {report.silhouette_iou:.0%}，"
            "疑似换成了另一个角色或姿势完全走样"
        )

    diffs = [_mean_diff(frames[i], frames[i + 1]) for i in range(len(frames) - 1)]
    report.step_diffs = diffs
    mean_diff = sum(diffs) / len(diffs) if diffs else 0.0
    if mean_diff > 0:
        spread = max(diffs) - min(diffs)
        report.diff_variation = spread / mean_diff
        if report.diff_variation > max_diff_variation:
            worst_index = diffs.index(max(diffs)) + 1
            report.issues.append(
                f"第 {worst_index}→{worst_index + 1} 帧的跳变明显大于其余帧"
                f"（差异波动 {report.diff_variation:.2f}），动作不连贯"
            )
        # 相邻帧几乎完全一样，说明模型偷懒复制了一格，播放时会卡住。
        stalled = [i + 1 for i, value in enumerate(diffs) if value < MIN_STEP_DIFF]
        if stalled:
            report.issues.append(
                f"第 {', '.join(str(i) for i in stalled)} 帧与前一帧几乎没有变化，动作会卡顿"
            )

    if loop:
        # 循环动画的最后一帧接回第一帧，落差不应远超常规相邻帧。
        report.seam_diff = _mean_diff(frames[-1], frames[0])
        if mean_diff > 0 and report.seam_diff > mean_diff * MAX_SEAM_RATIO:
            report.issues.append(
                f"首末帧差异 {report.seam_diff:.1f} 远超相邻帧平均 {mean_diff:.1f}，"
                "循环会看到跳帧"
            )

    return report


def quality_issues(report: CoherenceReport) -> list[str]:
    """把报告转成人类可读的问题列表，空列表表示通过。"""
    return list(report.issues)
