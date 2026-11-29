"""OpenAI 兼容的图片生成接口客户端。"""

from __future__ import annotations

import base64
import io
import math

import httpx
from PIL import Image

from .config import Settings

# 部分第三方网关会拦截默认的 python-httpx UA，这里伪装成浏览器规避 403。
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

# 网关只认标准图片类型，按真实字节判断后再标 multipart，避免把 jpg 标成 png。
_FORMAT_MIME = {
    "PNG": ("png", "image/png"),
    "JPEG": ("jpg", "image/jpeg"),
    "WEBP": ("webp", "image/webp"),
}


class ImageAPIError(RuntimeError):
    """生图接口返回错误，status 为 HTTP 状态码（本地错误时为 None）。"""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ReferenceTooLargeError(ImageAPIError):
    """兼容保留；参考图超限现在自动等比缩放，不再抛这个异常。"""


# 主流生图接口对单边和总像素都有上限，超出会直接 400 或静默裁切。
# 这里取保守值：单边 4096、总像素 4194304（2048×2048）。
MAX_REFERENCE_SIDE = 4096
MAX_REFERENCE_PIXELS = 2048 * 2048


def sniff_image(data: bytes) -> tuple[str, str]:
    """按字节判断图片真实格式，返回 (扩展名, MIME)；无法识别时按 PNG 处理。"""
    try:
        with Image.open(io.BytesIO(data)) as probe:
            fmt = (probe.format or "").upper()
    except Exception:  # noqa: BLE001 - 识别失败时走保守默认值
        return "png", "image/png"
    return _FORMAT_MIME.get(fmt, ("png", "image/png"))


def prepare_reference(data: bytes, label: str = "参考图") -> tuple[bytes, tuple[int, int]]:
    """把参考图处理成模型可接受的尺寸，返回实际上传的字节与尺寸。

    未超限时不改写原图字节；超限时只做等比缩放，不裁剪、不拆分、不抠图、
    不改变画幅内容。缩放后仍按原格式编码，避免把透明图压成 JPEG 丢 alpha。
    """
    with Image.open(io.BytesIO(data)) as img:
        width, height = img.size
        pixels = width * height
        if (
            width <= MAX_REFERENCE_SIDE
            and height <= MAX_REFERENCE_SIDE
            and pixels <= MAX_REFERENCE_PIXELS
        ):
            return data, (width, height)

        factor = min(
            MAX_REFERENCE_SIDE / width,
            MAX_REFERENCE_SIDE / height,
            math.sqrt(MAX_REFERENCE_PIXELS / pixels),
        )
        size = (max(1, round(width * factor)), max(1, round(height * factor)))
        ext, _ = sniff_image(data)
        fmt = {"png": "PNG", "jpg": "JPEG", "webp": "WEBP"}.get(ext, "PNG")
        has_alpha = (
            "A" in img.getbands()
            or img.mode in ("RGBA", "LA")
            or "transparency" in img.info
        )
        fitted = img.convert("RGBA" if has_alpha else "RGB").resize(size, Image.LANCZOS)
        if fmt == "JPEG" and fitted.mode == "RGBA":
            fitted = fitted.convert("RGB")
        buffer = io.BytesIO()
        fitted.save(buffer, format=fmt)
        return buffer.getvalue(), size


def _decode_item(item: dict, base: str = "", headers: dict[str, str] | None = None) -> bytes:
    """把接口返回项还原成图片字节，下载失败时把 URL 与 HTTP 状态一起报出。

    网关多数只回 url 不回 b64_json，这条下载路一旦失败就是 httpx 自己的异常，
    原样冒泡出去只有一句 "Client error '401 Unauthorized'"，看不出是哪张图、
    也看不出网关返回了什么，所以这里统一包成 ImageAPIError 并附上 URL。
    """
    if item.get("b64_json"):
        return base64.b64decode(item["b64_json"])
    url = str(item.get("url") or "").strip()
    if not url:
        raise ImageAPIError(f"返回项既没有 b64_json 也没有 url：{str(item)[:300]}")
    if url.startswith("/") and base:
        url = f"{base.rstrip('/')}{url}"
    try:
        resp = httpx.get(url, headers=headers or {"User-Agent": USER_AGENT}, timeout=120, follow_redirects=True)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        failed = getattr(exc, "response", None)
        raise ImageAPIError(
            f"下载接口返回的图片失败：{url}（{type(exc).__name__}: {exc}）",
            status=getattr(failed, "status_code", None),
        ) from exc
    if not resp.content:
        raise ImageAPIError(f"下载接口返回的图片是空内容：{url}", status=resp.status_code)
    return resp.content


class ImageClient:
    """极简客户端，覆盖 /v1/images/generations（文生图）与 /v1/images/edits（图生图）。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _auth_headers(self) -> dict[str, str]:
        """鉴权与 UA 头；multipart 请求的 Content-Type 交给 httpx 自己补。"""
        return {
            "Authorization": f"Bearer {self.settings.api_key}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }

    def _json_headers(self) -> dict[str, str]:
        """JSON 请求头。"""
        return {**self._auth_headers(), "Content-Type": "application/json"}

    def _timeout(self) -> httpx.Timeout:
        return httpx.Timeout(self.settings.timeout_s)

    def generate(
        self,
        prompt: str,
        *,
        size: str | None = None,
        quality: str | None = None,
        model: str | None = None,
        n: int = 1,
        background: str | None = None,
        output_format: str | None = None,
    ) -> tuple[list[bytes], str]:
        """文生图，返回图片字节列表与模型名。

        透明背景由流水线在提示词里要求模型直出，这里不按 settings.transparent 改接口参数；
        background / output_format 只在调用方显式传入时透传。"""
        target_model = model or self.settings.model
        payload: dict[str, object] = {
            "model": target_model,
            "prompt": prompt,
            "quality": quality or self.settings.quality,
        }
        # 尺寸只在调用方显式指定时透传；序列帧用自己的固定画布常量。
        if size:
            payload["size"] = size
        if n > 1:
            payload["n"] = n
        if background:
            payload["background"] = background
            # 透明背景只有 PNG 支持 alpha，显式要透明时补上输出格式。
            if background == "transparent" and not output_format:
                output_format = "png"
        if output_format:
            payload["output_format"] = output_format

        endpoint = f"{self.settings.api_base}/v1/images/generations"
        with httpx.Client(timeout=self._timeout(), follow_redirects=True) as client:
            resp = client.post(endpoint, json=payload, headers=self._json_headers())
        return self._collect(resp, endpoint, target_model)

    def edit(
        self,
        prompt: str,
        images: bytes | list[bytes],
        *,
        size: str | None = None,
        quality: str | None = None,
        model: str | None = None,
        n: int = 1,
        background: str | None = None,
        output_format: str | None = None,
    ) -> tuple[list[bytes], str]:
        """图生图，以参考图为底按提示词重绘，走 /v1/images/edits，返回图片字节列表与模型名。"""
        blobs = [images] if isinstance(images, bytes) else list(images)
        if not blobs:
            raise ImageAPIError("图生图至少需要一张参考图")
        if len(blobs) > 3:
            raise ImageAPIError("图生图最多支持 3 张参考图")
        target_model = model or self.settings.model
        payload: dict[str, str] = {
            "model": target_model,
            "prompt": prompt,
            "quality": quality or self.settings.quality,
        }
        # 与文生图一致：只在调用方显式指定时透传尺寸。
        if size:
            payload["size"] = size
        if n > 1:
            payload["n"] = str(n)
        if background:
            payload["background"] = background
            # 透明背景只有 PNG 支持 alpha，显式要透明时补上输出格式。
            if background == "transparent" and not output_format:
                output_format = "png"
        if output_format:
            payload["output_format"] = output_format
        # 单图字段名是 image，多图按 OpenAI 约定用 image[] 数组。
        field = "image" if len(blobs) == 1 else "image[]"
        files = []
        for index, blob in enumerate(blobs):
            # 按真实字节标 MIME 与扩展名，严格的网关不会因为格式不符拒绝请求。
            ext, mime = sniff_image(blob)
            files.append((field, (f"reference-{index}.{ext}", blob, mime)))
        endpoint = f"{self.settings.api_base}/v1/images/edits"
        with httpx.Client(timeout=self._timeout(), follow_redirects=True) as client:
            resp = client.post(endpoint, data=payload, files=files, headers=self._auth_headers())
        return self._collect(resp, endpoint, target_model)

    def _collect(self, resp: httpx.Response, endpoint: str, model: str) -> tuple[list[bytes], str]:
        """校验响应并提取图片字节；200 但结构不对时把原始响应体一起带出来。"""
        if resp.status_code in (404, 405):
            body = resp.text[:500] or "(空响应)"
            raise ImageAPIError(
                f"端点 {endpoint} 不存在或不支持该方法（{resp.status_code}）：{body}；"
                "当前网关可能没有开放这个接口（例如缺少 /v1/images/edits）",
                status=resp.status_code,
            )
        if resp.status_code >= 400:
            body = resp.text[:500] or "(空响应)"
            raise ImageAPIError(
                f"接口返回 {resp.status_code}：{body}；端点 {endpoint}，模型 {model}",
                status=resp.status_code,
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise ImageAPIError(
                f"接口返回的不是 JSON：{resp.text[:300]}；端点 {endpoint}",
                status=resp.status_code,
            ) from exc
        if not isinstance(data, dict):
            raise ImageAPIError(f"接口返回的 JSON 不是对象：{str(data)[:400]}；端点 {endpoint}", status=resp.status_code)
        items = data.get("data") or []
        if not items:
            raise ImageAPIError(
                f"接口没有返回图片：{str(data)[:400]}；端点 {endpoint}，模型 {model}",
                status=resp.status_code,
            )
        base = self.settings.api_base
        blobs: list[bytes] = []
        for item in items:
            if not isinstance(item, dict):
                raise ImageAPIError(f"返回项不是对象：{str(item)[:300]}；端点 {endpoint}")
            url = str(item.get("url") or "")
            same_host = bool(url) and url.startswith(("/", base))
            blobs.append(_decode_item(item, base, self._auth_headers() if same_host else None))
        return blobs, str(data.get("model") or model)


def load_image(data: bytes) -> Image.Image:
    """把图片字节解码为 RGBA 图像。"""
    return Image.open(io.BytesIO(data)).convert("RGBA")
