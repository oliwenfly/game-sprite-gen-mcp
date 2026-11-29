"""图片后处理：纯色背景去除、alpha 裁边、左右无缝拼接。"""

from __future__ import annotations

from PIL import Image, ImageChops, ImageDraw

# 洪水填充的标记色：用极少出现在角色上的品红，填充后刚好可作为“背景”掩码。
MARKER = (255, 0, 255)


def has_alpha(img: Image.Image) -> bool:
    """判断图片是否真的有可用的透明区域。"""
    if img.mode not in ("RGBA", "LA"):
        return False
    low, _ = img.getchannel("A").getextrema()
    return low < 255


# 透明像素占比达到这个比例，才认为模型真的直出了透明背景。
# 生图模型常在四角残留极少量 alpha（实测有 0.03% 就触发），
# 若只按"有没有 alpha < 255"判断，会误以为背景已透明而跳过整个去背流程，
# 结果是整张网格保留背景色，每格都铺满。
MIN_TRANSPARENT_RATIO = 0.05


def alpha_coverage(img: Image.Image, thresh: int = 250) -> float:
    """返回 alpha 低于 thresh 的像素占比。"""
    rgba = img.convert("RGBA")
    total = rgba.width * rgba.height
    if not total:
        return 0.0
    hist = rgba.getchannel("A").histogram()
    return sum(hist[:thresh]) / total


def remove_solid_background(img: Image.Image, tolerance: int = 18) -> Image.Image:
    """用四角色键去除纯色背景，返回 RGBA 图像。

    从四个角分别做容差洪水填充，只清除与边缘连通的区域，
    因此角色内部的同色像素（例如白色眼白）不会被误删。
    只有透明像素占比足够高时才认为已直出 alpha 并原样返回。
    """
    rgba = img.convert("RGBA")
    if has_alpha(rgba) and alpha_coverage(rgba) >= MIN_TRANSPARENT_RATIO:
        return rgba

    rgb = rgba.convert("RGB")
    corners = [
        (0, 0),
        (rgb.width - 1, 0),
        (0, rgb.height - 1),
        (rgb.width - 1, rgb.height - 1),
    ]
    for xy in corners:
        # 有的角本身已被前一角填充覆盖，跳过以免重复填充标记色。
        if rgb.getpixel(xy) == MARKER:
            continue
        ImageDraw.floodfill(rgb, xy, MARKER, thresh=tolerance)

    # 与标记色做差：全黑处就是被填充的背景，转成 alpha=0，其余保留 alpha=255。
    marker = Image.new("RGB", rgb.size, MARKER)
    alpha = ImageChops.difference(rgb, marker).convert("L").point(lambda v: 0 if v == 0 else 255)
    rgba.putalpha(alpha)
    return rgba


def trim_alpha(img: Image.Image, pad: int = 0, max_side: int = 0, thresh: int = 0) -> Image.Image | None:
    """按 alpha 裁掉空白边界，可选留边与限制最大边长。没有不透明像素时返回 None。"""
    rgba = img.convert("RGBA")
    # 先把 alpha 二值化再求包围盒，避免半透明羽化像素干扰裁边边界。
    mask = rgba.getchannel("A").point(lambda v: 255 if v > thresh else 0)
    bbox = mask.getbbox()
    if not bbox:
        return None
    left = max(0, bbox[0] - pad)
    top = max(0, bbox[1] - pad)
    right = min(rgba.width, bbox[2] + pad)
    bottom = min(rgba.height, bbox[3] + pad)
    out = rgba.crop((left, top, right, bottom))
    if max_side and max(out.size) > max_side:
        scale = max_side / max(out.size)
        out = out.resize((max(1, round(out.width * scale)), max(1, round(out.height * scale))), Image.LANCZOS)
    return out


def make_seamless(img: Image.Image, out_size: tuple[int, int] | None = None, top: int = 0) -> Image.Image:
    """左半部分与其镜像拼接成左右可平铺的图，可选缩放到目标尺寸并在顶部留空。"""
    rgba = img.convert("RGBA")
    w, h = rgba.size
    # 取左半部分和它的水平镜像拼成整图，左右边缘的像素因此天然衔接。
    half = rgba.crop((0, 0, w // 2, h))
    mirrored = Image.new("RGBA", (w, h))
    mirrored.paste(half, (0, 0))
    mirrored.paste(half.transpose(Image.FLIP_LEFT_RIGHT), (w // 2, 0))

    if not out_size:
        return mirrored
    out_w, out_h = out_size
    body = mirrored.resize((out_w, max(1, out_h - top)), Image.LANCZOS)
    canvas = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
    canvas.paste(body, (0, top))
    return canvas


def flatten(img: Image.Image, color: tuple[int, int, int, int] = (255, 255, 255, 255)) -> Image.Image:
    """把透明图像压到纯色底上，返回 RGB，供 GIF 等不支持 alpha 的格式使用。"""
    canvas = Image.new("RGBA", img.size, color)
    canvas.alpha_composite(img.convert("RGBA"))
    return canvas.convert("RGB")
