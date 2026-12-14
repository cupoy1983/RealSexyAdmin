"""Replace verified text regions without regenerating the product photograph."""

import asyncio
import base64
import re
from io import BytesIO

import httpx
from pydantic import BaseModel, Field

UNITS = {
    "毫米": "mm", "厘米": "cm", "公分": "cm", "米": "m", "千米": "km", "公里": "km",
    "毫克": "mg", "克": "g", "千克": "kg", "公斤": "kg", "毫升": "mL", "升": "L",
    "英寸": "in", "英尺": "ft", "磅": "lb", "盎司": "oz", "微米": "µm",
    "斤": "jin", "两": "liang", "吨": "t", "液量盎司": "fl oz", "加仑": "gal",
    "平方毫米": "mm²", "平方厘米": "cm²", "平方米": "m²", "立方厘米": "cm³",
    "立方米": "m³", "摄氏度": "°C", "华氏度": "°F", "件": "pcs", "个": "pcs", "套": "sets", "盒": "boxes",
    "双": "pairs", "对": "pairs", "包": "packs", "袋": "bags", "箱": "cartons", "瓶": "bottles",
}
UNIT_PATTERN = "|".join(sorted(UNITS, key=len, reverse=True))
ENGLISH_UNITS = "|".join(re.escape(unit) for unit in sorted(set(UNITS.values()), key=len, reverse=True))
NUMBER = r"[+-]?\d+(?:[.,]\d+)*"
HAN = re.compile(r"[\u3400-\u9fff\U00020000-\U000323af]")
MAX_BYTES = 2_000_000


class TextRegion(BaseModel):
    box: tuple[int, int, int, int] = Field(description="Left, top, right, bottom on a 0–1000 grid")
    source: str = Field(min_length=1, max_length=240)
    english: str = Field(min_length=1, max_length=240)


def translated_text(region: TextRegion) -> str:
    if region.source.strip() in UNITS:
        return UNITS[region.source.strip()]
    english = re.sub(rf"(?<=\d)\s*({UNIT_PATTERN})", lambda m: " " + UNITS[m[1]], region.english).strip()
    if HAN.search(english) or re.findall(NUMBER, region.source) != re.findall(NUMBER, english):
        raise ValueError("translation changed numbers or contains Chinese")
    for value, unit in re.findall(rf"({NUMBER})\s*({UNIT_PATTERN}|(?:{ENGLISH_UNITS})(?![A-Za-z²³]))", region.source, re.I):
        expected = re.escape(UNITS.get(unit, unit))
        if not re.search(rf"(?<![\d.]){re.escape(value)}\s*{expected}(?![\w²³])", english, re.I):
            raise ValueError("translation changed the unit")
    return english


def replace_text(raw: bytes, regions: list[TextRegion]) -> str:
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    with Image.open(BytesIO(raw)) as source:
        if source.width * source.height > 16_000_000 or getattr(source, "is_animated", False):
            raise ValueError("unsupported image dimensions or animation")
        image = ImageOps.exif_transpose(source).convert("RGB")
    image.thumbnail((1600, 1600))
    draw = ImageDraw.Draw(image)
    width, height = image.size
    artwork = image.copy()
    for region in regions:
        x0, y0, x1, y1 = region.box
        if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000):
            raise ValueError("invalid text coordinates")
        left, top, right, bottom = x0 * width // 1000, y0 * height // 1000, x1 * width // 1000, y1 * height // 1000
        text = translated_text(region)
        margin = [(x, y) for x in (left - 1, right) for y in range(top, bottom) if 0 <= x < width]
        margin += [(x, y) for y in (top - 1, bottom) for x in range(left, right) if 0 <= y < height]
        colors = [artwork.getpixel(point) for point in margin]
        if not colors:
            raise ValueError("text region has no background")
        textured = any(max(channel) - min(channel) > 32 for channel in zip(*colors, strict=True))
        if textured:
            # A bounded dimension callout may cross the product edge. Never infer or repaint the object.
            if not (re.fullmatch(r"内直径\s*\d+(?:\.\d+)?\s*(?:cm|mm|厘米|毫米)", region.source.strip(), re.I)
                    and re.fullmatch(r"Inner diameter:?\s*\d+(?:\.\d+)?\s*(?:cm|mm)", text, re.I)
                    and 8 <= y1 - y0 <= 55 and 60 <= x1 - x0 <= 300):
                raise ValueError("text overlaps a textured area")
            background = (255, 255, 255)
        else:
            background = tuple(sum(channel) // len(colors) for channel in zip(*colors, strict=True))
        for size in range(min(bottom - top, 180), 7, -1):
            font = ImageFont.load_default(size=size)
            x, y, far_x, far_y = font.getbbox(text)
            if far_x - x <= right - left and far_y - y <= bottom - top:
                break
        else:
            raise ValueError("translation does not fit the text region")
        draw.rectangle((left, top, right - 1, bottom - 1), fill=background)
        fill = "black" if sum(background) > 384 else "white"
        dx = (right - left - far_x + x) // 2 if textured else 0
        dy = (bottom - top - far_y + y) // 2 if textured else 0
        draw.text((left - x + dx, top - y + dy), text, font=font, fill=fill)
    output = BytesIO()
    image.save(output, format="JPEG", quality=88, optimize=True)
    if output.tell() > MAX_BYTES:
        raise ValueError("translated image is too large")
    return base64.b64encode(output.getvalue()).decode("ascii")


async def translate_image(url: str, regions: list[TextRegion]) -> str:
    async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                raw.extend(chunk)
                if len(raw) > MAX_BYTES * 5:
                    raise ValueError("source image is too large")
    return await asyncio.to_thread(replace_text, bytes(raw), regions)
