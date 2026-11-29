"""图片后处理：纯色背景去除、边缘去混色、透明底压平。"""

from __future__ import annotations

from PIL import Image, ImageChops, ImageDraw, ImageFilter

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


def remove_solid_background(img: Image.Image, tolerance: int = 30) -> Image.Image:
    """用四角色键去除纯色背景，返回 RGBA 图像。

    从四个角分别做容差洪水填充，只清除与边缘连通的区域，
    因此角色内部的同色像素（例如白色眼白）不会被误删。
    只有透明像素占比足够高时才认为已直出 alpha 并原样返回。
    """
    rgba = img.convert("RGBA")
    if has_alpha(rgba) and alpha_coverage(rgba) >= MIN_TRANSPARENT_RATIO:
        return rgba

    rgb = rgba.convert("RGB")
    width, height = rgb.size
    seeds: list[tuple[int, int]] = []
    for x in range(width):
        seeds.append((x, 0))
        seeds.append((x, height - 1))
    for y in range(1, height - 1):
        seeds.append((0, y))
        seeds.append((width - 1, y))
    for xy in seeds:
        if rgb.getpixel(xy) == MARKER:
            continue
        ImageDraw.floodfill(rgb, xy, MARKER, thresh=tolerance)

    # 与标记色做差：全黑处就是被填充的背景，转成 alpha=0，其余保留 alpha=255。
    marker = Image.new("RGB", rgb.size, MARKER)
    alpha = ImageChops.difference(rgb, marker).convert("L").point(lambda v: 0 if v == 0 else 255)
    rgba.putalpha(alpha)
    # 二值化后的最外圈仍是背景与角色的混色（白底就泛白），换成内侧颜色。
    return defringe(rgba)


def defringe(rgba: Image.Image, ring: int = 1) -> Image.Image:
    """把紧贴透明区的一圈像素换成内侧颜色，去掉背景混色留下的白边/彩边。

    抠图后最外圈像素是“角色色 × 背景色”的混合，在白底下就是一层浅色光圈，
    放到深色游戏背景里会非常明显。这里只改 RGB、不动 alpha：
    可见轮廓和像素采样都不变，只是把那一圈的颜色换成角色自身的颜色。
    """
    alpha = rgba.getchannel("A")
    filled = alpha.point(lambda v: 255 if v > 0 else 0)
    if filled.getbbox() is None:
        return rgba
    color = rgba.convert("RGB")
    neighbors = ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
    for _ in range(max(1, ring)):
        # 向内收缩一圈，两者相减正好得到“最外圈”。
        core = filled.filter(ImageFilter.MinFilter(3))
        edge = ImageChops.subtract(filled, core)
        if edge.getbbox() is None:
            break
        picked = None
        for dx, dy in neighbors:
            layer = Image.new("RGB", rgba.size, (0, 0, 0))
            layer.paste(color, (dx, dy))
            valid = Image.new("L", rgba.size, 0)
            valid.paste(core, (dx, dy))
            picked = layer if picked is None else Image.composite(layer, picked, valid)
        color = Image.composite(picked, color, edge)
        filled = core
    out = color.convert("RGBA")
    out.putalpha(alpha)
    return out


def flatten(img: Image.Image, color: tuple[int, int, int, int] = (255, 255, 255, 255)) -> Image.Image:
    """把透明图像压到纯色底上，返回 RGB，供 GIF 等不支持 alpha 的格式使用。"""
    canvas = Image.new("RGBA", img.size, color)
    canvas.alpha_composite(img.convert("RGBA"))
    return canvas.convert("RGB")
