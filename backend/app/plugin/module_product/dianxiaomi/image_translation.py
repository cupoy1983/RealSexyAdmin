"""Replace verified text regions without regenerating the product photograph."""

import asyncio
import base64
import re
from io import BytesIO
from typing import Literal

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
    backdrop: Literal["plain", "panel"] | None = None
    orientation: Literal["horizontal", "vertical"] | None = None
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


def _layout_space(image, box, background, vertical, occupied):
    """Measure clear space and limited overlap separately along the reading axis."""
    from PIL import Image, ImageChops, ImageDraw

    left, top, right, bottom = box
    strip = (left, 0, right, image.height) if vertical else (0, top, image.width, bottom)
    if vertical:
        # Ignore thin dimension lines along the outside of the text column.
        inset = (right - left) // 5
        strip = (left + inset, 0, right - inset, image.height)
    pixels = image.crop(strip)
    diff = ImageChops.difference(pixels, Image.new("RGB", pixels.size, background))
    # This mask only protects neighbouring content. It never rejects the source box.
    threshold = 65 if vertical else 24
    mask = diff.point(lambda value: 255 if value > threshold else 0)
    protected = Image.new("L", pixels.size)
    draw = ImageDraw.Draw(protected)
    for x, y, end_x, end_y in occupied:
        draw.rectangle((x - strip[0], y - strip[1], end_x - strip[0] - 1, end_y - strip[1] - 1),
                       fill=255)
    start, end = (top, bottom) if vertical else (left, right)

    def space(layer):
        if vertical:
            layer = layer.transpose(Image.Transpose.TRANSPOSE)
        before = layer.crop((0, 0, start, layer.height)).getbbox() if start else None
        after = layer.crop((end, 0, layer.width, layer.height)).getbbox() if end < layer.width else None
        return (max(0, start - before[2] - 2) if before else start,
                max(0, after[0] - 2) if after else layer.width - end)

    limits = space(protected)
    clear = tuple(min(a, b) for a, b in zip(space(mask), limits, strict=True))
    return clear, limits


def _snap_label_row(image, box, background, occupied, vertical=False):
    """Recover a plain label whose predicted box landed in the adjacent blank row."""
    from PIL import Image, ImageChops

    if vertical:
        # Transpose the local search window only, even for long detail images.
        l, t, r, b = box
        offset = max(0, l - 2*(r-l))
        crop = image.crop((offset, t, min(image.width, r+2*(r-l)), b))
        candidate = _snap_label_row(
            crop.transpose(Image.Transpose.TRANSPOSE), (0, l-offset, b-t, r-offset),
            background, [(y-t, x-offset, end-t, right-offset) for x, y, right, end in occupied],
        )
        return candidate[1]+offset, t, candidate[3]+offset, b
    l, t, r, b = box
    h = b - t
    top, bottom = max(0, t - 2*h), min(image.height, b + 2*h)
    for x, y, right, end in occupied:
        if x < r and right > l:
            if end <= t:
                top = max(top, end)
            if y >= b:
                bottom = min(bottom, y)
    strip = image.crop((l, top, r, bottom))
    diff = ImageChops.difference(strip, Image.new("RGB", strip.size, background)).convert("L")
    mask = diff.point(lambda v: 255 if v >= 75 else 0)
    rows = mask.getprojection()[1]
    if sum(rows[t-top:b-top]) > h * .2:
        return box
    candidates = []
    start = 0
    for end, ink in enumerate([*rows, 0]):
        if ink:
            continue
        if .5*h <= end-start <= 1.6*h:
            bounds = mask.crop((0, start, r-l, end)).getbbox()
            if bounds and bounds[2]-bounds[0] >= (r-l)*.6:
                candidates.append((l, top+start, r, top+end))
        start = end + 1
    if len(candidates) > 1:
        raise ValueError("ambiguous text position")
    if not candidates and not any(rows[t-top:b-top]) and any(rows):
        raise ValueError("unresolved text position")
    return candidates[0] if candidates else box


def _reading_direction(image, box, background, direction, count):
    """Use visible ink proportions when the text axis is unambiguous."""
    from PIL import Image, ImageChops

    patch = image.crop(box)
    w, h = patch.size
    if count >= 2:
        diff = ImageChops.difference(patch, Image.new("RGB", patch.size, background)).convert("L")
        bounds = diff.point(lambda value: 255 if value >= 75 else 0).getbbox()
        if bounds:
            x, y, r, b = bounds
            if (r-x)*(b-y) >= w*h*.35:
                w, h = r-x, b-y
        if max(w, h) >= 1.65 * min(w, h):
            return h > w
    return direction == "vertical" if direction else h > w


def _erase_and_check(image, box, erase, background, occupied):
    """Remove low-contrast stroke tails still connected across the erase boundary."""
    from PIL import Image, ImageChops

    l, t, r, b = box
    pad = min(24, max(4, round(min(r-l, b-t)*.4)))
    x, y, right, end = erase
    area = (max(0, x-pad), max(0, y-pad), min(image.width, right+pad), min(image.height, end+pad))
    patch = image.crop(area)
    mask = ImageChops.difference(patch, Image.new("RGB", patch.size, background)).convert("L")
    mask = mask.point(lambda value: 255 if value >= 36 else 0)
    ox, oy = area[:2]
    for a, c, d, e in occupied:
        if (a, c, d, e) != box and (d <= l or a >= r or e <= t or c >= b):
            if a < area[2] and d > ox and c < area[3] and e > oy:
                mask.paste(0, (a-ox, c-oy, d-ox, e-oy))
    image.paste(background, erase)
    # Only cross the border from ink inside it. Detached numbers and arrows stay intact.
    # A broad colour band that spans the surrounding patch is background.
    # Do not flood-fill a two-tone backdrop as though it were a faint stroke.
    outside = mask.copy()
    outside.paste(0, (x-ox, y-oy, right-ox, end-oy))
    margin_area = patch.width * patch.height - (right-x) * (end-y)
    if outside.histogram()[255] > margin_area * .35:
        return
    pixels = mask.load()

    def ink(i, j):
        return ox <= i < area[2] and oy <= j < area[3] and pixels[i-ox, j-oy]

    todo = []
    for i in range(x, right):
        if ink(i, y):
            todo.append((i, y-1))
        if ink(i, end-1):
            todo.append((i, end))
    for j in range(y, end):
        if ink(x, j):
            todo.append((x-1, j))
        if ink(right-1, j):
            todo.append((right, j))
    mask.paste(0, (x-ox, y-oy, right-ox, end-oy))
    tails = set()
    while todo:
        i, j = todo.pop()
        if not ink(i, j):
            continue
        pixels[i-ox, j-oy] = 0
        tails.add((i, j))
        if len(tails) > min(8000, (r-l)*(b-t)//3):
            # A large connected area can be artwork rather than a character.
            raise ValueError("unresolved text edge")
        todo.extend(((i-1, j), (i+1, j), (i, j-1), (i, j+1)))
    for point in tails:
        image.putpixel(point, background)


def _cover_strokes(image, box, background, occupied):
    """Include connected side strokes and antialiasing without crossing a gap."""
    from PIL import Image, ImageChops

    l, t, r, b = box
    pad = max(2, round(min(r-l, b-t)*.25))
    a, z = max(0, l-pad), min(image.width, r+pad)
    top, bottom = max(0, t-2), min(image.height, b+2)
    for x, y, right, end in occupied:
        if y < b and end > t:
            if right <= l:
                a = max(a, right)
            if x >= r:
                z = min(z, x)
        if x < z and right > a:
            if end <= t:
                top = max(top, end)
            if y >= b:
                bottom = min(bottom, y)
    strip = image.crop((a, t, z, b))
    diff = ImageChops.difference(strip, Image.new("RGB", strip.size, background)).convert("L")
    cols = diff.point(lambda v: 255 if v >= 65 else 0).getprojection()[0]
    while l > a and cols[l-a] and cols[l-a-1]:
        l -= 1
    while r < z and cols[r-a-1] and cols[r-a]:
        r += 1
    return max(a, l-1), top, min(z, r+1), bottom


def _complete_label(image, box, background, vertical, count, occupied):
    """Follow clipped strokes towards the bottom of horizontal or stacked Han text."""
    from PIL import Image, ImageChops

    left, top, right, bottom = box
    width, height = right - left, bottom - top
    glyph = min(width, height / count * 1.8) if vertical else min(height * 1.3, width / count)
    expected = glyph * count if vertical else glyph
    # Centre estimates can also start inside the first stroke.
    pad = round(glyph * .22)
    start = max(0, top - pad)
    edge = min(image.width, right + pad)
    for x, y, r, b in occupied:
        if x < right and r > left and b <= top:
            start = max(start, b)
        if y < bottom and b > top and x >= right:
            edge = min(edge, x)
    inset = width // 10
    probe = image.crop((left + inset, start, right - inset, bottom))
    delta = ImageChops.difference(probe, Image.new("RGB", probe.size, background)).convert("L")
    rows = delta.point(lambda v: 255 if v >= 75 else 0).getprojection()[1]
    if any(rows[:top - start]) and any(rows[top - start:top - start + max(1, pad)]):
        top = start + rows.index(1)
    if not vertical and edge > right:
        probe = image.crop((right - 1, top, edge, bottom))
        delta = ImageChops.difference(probe, Image.new("RGB", probe.size, background)).convert("L")
        columns = delta.point(lambda v: 255 if v >= 75 else 0).getprojection()[0]
        if columns[0]:
            while right < edge and columns[1 + right - box[2]]:
                right += 1
    box = left, top, right, bottom
    # The model can place the entire box above the actual label. Follow ink
    # from the first visible row, stopping at the gap before a measurement.
    limit = min(image.height, bottom + round(glyph * 1.3), top + round(expected + glyph * .8))
    for x, y, r, _ in occupied:
        if x < right and r > left and y >= bottom:
            limit = min(limit, y)
    if limit <= bottom:
        return box
    inset = width // 10
    strip = image.crop((left + inset, top, right - inset, limit))
    diff = ImageChops.difference(strip, Image.new("RGB", strip.size, background)).convert("L")
    rows = diff.point(lambda v: 255 if v >= 75 else 0).getprojection()[1]
    if not any(rows[bottom - top:bottom - top + max(1, round(glyph * .1))]):
        return box
    if any(rows):
        start_ink = rows.index(1)
        # Do not treat the blank between two stacked characters as the end.
        minimum = start_ink + round(expected * .72)
        for pos in range(max(bottom - top, minimum), len(rows)):
            if rows[pos] or pos < 1:
                continue
            if not any(rows[pos:pos + max(2, round(glyph * .12))]):
                return left, top, right, top + pos
    gap = max(1, round(glyph * .14))
    end = bottom
    for y in range(bottom, limit):
        if y - end > (min(gap, max(1, round(glyph * .08))) if end == bottom else gap):
            break
        if rows[y - top]:
            end = y + 1
    return left, top, right, end


def _panel(image, box, occupied, text, vertical, background):
    """Cover the headline and its outline, keeping neighbouring labels clear."""
    from PIL import Image, ImageDraw, ImageFont

    x, y, r, b = box
    pad = max(3, round(min(r - x, b - y) * .16))
    left, top = max(0, x - pad), max(0, y - pad)
    right, bottom = min(image.width, r + pad), min(image.height, b + pad)
    for a, c, d, e in occupied:
        if a < right and d > left:
            if e <= y:
                top = max(top, e)
            if c >= b:
                bottom = min(bottom, c)
        if c < bottom and e > top:
            if d <= x:
                left = max(left, d)
            if a >= r:
                right = min(right, a)
    width, height = right - left, bottom - top
    if vertical:
        width, height = height, width
    scale = 2
    w, h = width * scale, height * scale
    ink = tuple(int(channel * .35) + tint for channel, tint in zip(background, (32, 7, 15)))
    patch = Image.new("RGBA", (w, h))
    draw = ImageDraw.Draw(patch)
    radius = min(pad * scale, min(w, h) // 6)
    draw.rounded_rectangle((0, 0, w - 1, h - 1), radius, fill=ink,
                           outline="#f2cba1", width=max(1, radius // 7))
    words = text.split()
    options = [text] + [" ".join(words[:k]) + "\n" + " ".join(words[k:]) for k in range(1, len(words))]
    if vertical:
        options = [text]
    for size in range(min(h, 320), 13, -2):
        font = ImageFont.load_default(size=size)
        for label in options:
            x0, y0, x1, y1 = draw.multiline_textbbox((0, 0), label, font, align="center")
            if x1 - x0 <= w * .88 and y1 - y0 <= h * .8:
                draw.multiline_text(((w-x0-x1)//2, (h-y0-y1)//2), label, font=font,
                                    fill="#fff0d9", align="center", stroke_width=max(1, size//60))
                patch = patch.resize((width, height), Image.Resampling.LANCZOS)
                if vertical:
                    patch = patch.transpose(Image.Transpose.ROTATE_270)
                image.paste(patch, (left, top), patch)
                occupied.append((left, top, right, bottom))
                return
    raise ValueError("translation does not fit the text region")


def replace_text(raw: bytes, regions: list[TextRegion]) -> str:
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    with Image.open(BytesIO(raw)) as source:
        if source.width * source.height > 16_000_000 or getattr(source, "is_animated", False):
            raise ValueError("unsupported image dimensions or animation")
        image = ImageOps.exif_transpose(source).convert("RGB")
    if image.width > 1200:
        image = image.resize((1200, max(1, round(image.height * 1200 / image.width))), Image.Resampling.LANCZOS)
    width, height = image.size
    artwork = image.copy()
    boxes = [(x * width // 1000, y * height // 1000, r * width // 1000, b * height // 1000)
             for x, y, r, b in (region.box for region in regions)]
    occupied = list(boxes)
    labels = []
    for region, box in zip(regions, boxes, strict=True):
        x0, y0, x1, y1 = region.box
        if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000):
            raise ValueError("invalid text coordinates")
        left, top, right, bottom = box
        if not HAN.search(region.source):
            continue
        if re.search(r"[A-Za-z0-9]", region.source):
            raise ValueError("mixed text region")
        text = translated_text(region)
        w, h = right - left, bottom - top
        if not text or min(w, h) < 1:
            raise ValueError("invalid text coordinates")
        # Median avoids a nearby white arrow dominating an otherwise black margin.
        margin = [(x, y) for x in (left - 1, right) for y in range(top, bottom) if 0 <= x < width]
        margin += [(x, y) for y in (top - 1, bottom) for x in range(left, right) if 0 <= y < height]
        colors = [artwork.getpixel(point) for point in margin]
        if not colors:
            raise ValueError("text region has no background")
        background = tuple(sorted(channel)[len(colors) // 2] for channel in zip(*colors, strict=True))
        vertical = region.orientation == "vertical" if region.orientation else h > w
        contrast = sum(max(abs(a-b) for a, b in zip(pixel, background)) > 38 for pixel in colors)
        if region.backdrop == "panel" or (
            region.backdrop is None and min(w, h) >= 40 and contrast > len(colors) * .4
            and len({tuple(c // 32 for c in pixel) for pixel in colors}) >= 10
        ):
            _panel(image, box, occupied, text, vertical, background)
            continue
        count = len(HAN.findall(region.source))
        vertical = _reading_direction(artwork, box, background, region.orientation, count)
        box = _snap_label_row(artwork, box, background, occupied, vertical)
        box = _complete_label(artwork, box, background, vertical, count, occupied)
        erase = _cover_strokes(artwork, box, background, occupied)
        left, top, right, bottom = box
        w, h = right - left, bottom - top
        occupied.append(box)
        if vertical:
            w, h = h, w
        (before, after), (max_before, max_after) = _layout_space(artwork, box, background, vertical, occupied)
        protect_numbers = not vertical and count >= 2 and after < h // 2 and before > h // 2
        if protect_numbers:
            before = max(0, before - 4)
            after = max(0, after - 4)
        for size in range(max(8, min(round(h * 1.2), 180)), 7, -1):
            font = ImageFont.load_default(size=size)
            x, y, far_x, far_y = font.getbbox(text)
            # Total overlap is bounded across both sides, not per side.
            extra = max(0, far_x - x - w)
            allowance = 0 if protect_numbers else min((far_x - x) // 10, min(w, h) // 2)
            if extra <= min(max_before + max_after, before + after + allowance) and far_y - y <= h:
                break
        else:
            raise ValueError("translation does not fit the text region")
        fill = "black" if sum(background) > 384 else "white"
        if extra <= before + after:
            shift = min(before, max(extra // 2, extra - after))
        else:
            # Exhaust free space before letting glyphs cross a decorative edge.
            shift = min(max_before, max(extra - max_after, before + (extra - before - after) // 2))
        if vertical and before > shift:
            shift += min(before - shift, max(2, h // 5))
        w += extra
        if vertical:
            top -= shift
        else:
            left -= shift
        # Keep the erase margin independent of the English font size.
        _erase_and_check(image, box, erase, background, occupied)
        labels.append((text, vertical, left, top, w, h, size, fill))
        occupied.append((left, top, left + (h if vertical else w), top + (w if vertical else h)))
    # Fit each label first. Repeated captions at similar scales share a font,
    # without letting a single tiny outlier shrink the entire image.
    for text, vertical, left, top, w, h, size, fill in labels:
        sizes = [other_size for label, axis, _, _, _, height, other_size, _ in labels
                 if label.casefold() == text.casefold() and axis == vertical
                 and max(height, h) <= 1.6 * min(height, h)]
        common = min(value for value in sizes if value >= max(sizes) * .65)
        font = ImageFont.load_default(size=min(size, common))
        x, y, far_x, far_y = font.getbbox(text)
        patch = Image.new("RGBA", (w, h))
        position = ((w - far_x - x) // 2, (h - far_y - y) // 2)
        ImageDraw.Draw(patch).text(position, text, font=font, fill=fill)
        if vertical:
            patch = patch.transpose(Image.Transpose.ROTATE_270)
        image.paste(patch, (left, top), patch)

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
