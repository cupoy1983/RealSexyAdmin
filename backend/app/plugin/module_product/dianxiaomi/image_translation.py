"""Replace verified text regions without regenerating the product photograph."""

import asyncio
import base64
import json
import logging
from pathlib import Path
from uuid import uuid4
import re
from io import BytesIO
from typing import Literal

import httpx
from pydantic import BaseModel, Field, model_validator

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
    expand_toward: str | None = None
    backdrop: Literal["plain", "panel"] | None = None
    orientation: Literal["horizontal", "vertical"] | None = None
    box: tuple[int, int, int, int] = Field(description="Left, top, right, bottom on a 0–1000 grid")
    source: str = Field(default="", max_length=240)
    english: str = Field(min_length=1, max_length=240)
    short_english: str | None = None
    badge_box: tuple[int, int, int, int] | None = None
    frame_box: tuple[int, int, int, int] | None = None
    protected_boxes: list[tuple[int, int, int, int]] = Field(default_factory=list, max_length=8)

    @model_validator(mode="before")
    @classmethod
    def normalize_original(cls, data):
        if isinstance(data, dict) and "short_english" in data:
            short = data["short_english"]
            short = short.strip() if isinstance(short, str) else ""
            full = str(data.get("english") or "")
            if (str(data.get("source") or "").strip() in UNITS
                    or re.search(rf"\b(?:{ENGLISH_UNITS}|width|length|height|diameter|size|quantity|weight|warning)\b",
                                 full, re.I)
                    or not re.search("[a-zA-Z]", short) or HAN.search(short) or len(short.split()) > 3
                    or len(short) >= len(full.strip())
                    or re.search(r"\d", short + full + str(data.get("source")))):
                short = None
            data = {**data, "short_english": short}
        if not isinstance(data, dict) or str(data.get("source") or "").strip():
            return data
        candidates = {
            text.strip() for key in ("source_text", "original", "original_text", "chinese", "zh", "text")
            if isinstance(text := data.get(key), str) and HAN.search(text)
        }
        return {**data, "source": candidates.pop() if len(candidates) == 1 else ""}


def translated_text(region: TextRegion) -> str:
    if region.source.strip() in UNITS:
        return UNITS[region.source.strip()]
    english = re.sub(rf"(?<=\d)\s*({UNIT_PATTERN})", lambda m: " " + UNITS[m[1]], region.english).strip()
    if HAN.search(english):
        raise ValueError("translation contains Chinese")
    for unit in re.findall(rf"{NUMBER}\s*({UNIT_PATTERN}|(?:{ENGLISH_UNITS})(?![A-Za-z²³]))", region.source, re.I):
        expected = re.escape(UNITS.get(unit, unit))
        if not re.search(rf"(?<![a-z]){expected}(?![\w²³])", english, re.I):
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
        if end_x <= x or end_y <= y:
            continue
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


def _align_caption(image, box, background, count, vertical, occupied):
    """Find a nearby line of square glyphs before expanding the erase mask."""
    from PIL import Image, ImageChops

    if count < 2:
        return None
    l, t, r, b = box
    w, h = (b-t, r-l) if vertical else (r-l, b-t)
    if h < 6 or w < h * 1.25 or w > h * count * 2.5:
        return None
    # Search perpendicular to the baseline even when a predicted edge catches
    # a few strokes. A neighbouring dimension line must not join the rows.
    reach = min(180, max(2*h, round(1.6*w/count)))
    pad = max(2, h//3)
    x, y = max(0, l-(reach if vertical else pad)), max(0, t-(pad if vertical else reach))
    patch = image.crop((x, y, min(image.width, r+(reach if vertical else pad)),
                       min(image.height, b+(pad if vertical else reach))))
    if vertical:
        patch = patch.transpose(Image.Transpose.TRANSPOSE)
    a, c = (t-y, l-x) if vertical else (l-x, t-y)
    diff = ImageChops.difference(patch, Image.new("RGB", patch.size, background)).convert("L")
    mask = diff.point(lambda value: 255 if value >= 90 else 0)
    inset = max(1, w//12)
    rows = mask.crop((a+inset, 0, a+w-inset, mask.height)).getprojection()[1]
    candidates = []
    start = 0
    for end, ink in enumerate([*rows, 0]):
        if ink:
            continue
        size = end-start
        if .55*h <= size <= 1.85*h and .6*w <= count*size <= 1.65*w:
            cols = mask.crop((0, start, mask.width, end)).getprojection()[0]
            # Ignore a thin rule immediately to the left of a label.
            starts = [i for i in range(max(0, a-pad), min(len(cols), a+pad+1))
                      if cols[i] and (not i or not cols[i-1])
                      and all(cols[i:i+max(3, size//5)]) and i+max(3, size//5) <= len(cols)]
            if starts:
                first = min(starts, key=lambda i: abs(i-a))
                expected = first + size * count * 1.07
                stops = [i for i in range(first+1, len(cols)+1)
                         if cols[i-1] and (i == len(cols) or not cols[i])
                         and .86*size*count <= i-first <= 1.22*size*count]
                if stops:
                    last = min(stops, key=lambda i: abs(i-expected))
                    # A solid block has no glyph structure to support re-positioning.
                    if mask.crop((first, start, last, end)).getextrema()[0] == 255:
                        start = end + 1
                        continue
                    rect = ((x+start, y+first, x+end, y+last) if vertical else
                            (x+first, y+start, x+last, y+end))
                    if not any(other != box and other[0] < rect[2] and other[2] > rect[0]
                               and other[1] < rect[3] and other[3] > rect[1] for other in occupied):
                        distance = abs((start+end)-(2*c+h))/2
                        score = distance + abs(size*count-w) * .45
                        candidates.append((score, rect))
        start = end + 1
    candidates.sort()
    if not candidates or (len(candidates) > 1 and candidates[1][0]-candidates[0][0] < h*.25):
        return None
    return candidates[0][1]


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
    """Use pixel geometry first, then ink or the orientation hint for near-square boxes."""
    from PIL import Image, ImageChops

    left, top, right, bottom = box
    w, h = right - left, bottom - top
    if max(w, h) >= 1.5 * min(w, h):
        return h > w
    if count >= 2:
        patch = image.crop(box)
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
    # Only cross the border from ink inside it. Detached numbers and arrows stay intact.
    # A broad colour band that spans the surrounding patch is background.
    # Do not flood-fill a two-tone backdrop as though it were a faint stroke.
    outside = mask.copy()
    outside.paste(0, (x-ox, y-oy, right-ox, end-oy))
    margin_area = patch.width * patch.height - (right-x) * (end-y)
    if outside.histogram()[255] > margin_area * .35:
        image.paste(background, erase)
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
    image.paste(background, erase)
    for point in tails:
        image.putpixel(point, background)


def _cover_strokes(image, box, background, occupied, *, both_axes=False):
    """Include connected side strokes and antialiasing without crossing a gap."""
    from PIL import Image, ImageChops

    l, t, r, b = box
    pad = max(2, round(min(r-l, b-t)*.25))
    a, z = max(0, l-pad), min(image.width, r+pad)
    margin = pad if both_axes else 2
    top, bottom = max(0, t-margin), min(image.height, b+margin)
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
    if both_axes:
        strip = image.crop((l, top, r, bottom))
        diff = ImageChops.difference(strip, Image.new("RGB", strip.size, background)).convert("L")
        rows = diff.point(lambda v: 255 if v >= 65 else 0).getprojection()[1]
        while t > top and rows[t-top] and rows[t-top-1]:
            t -= 1
        while b < bottom and rows[b-top-1] and rows[b-top]:
            b += 1
        top, bottom = max(top, t-2), min(bottom, b+2)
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


def _panel_fit(draw, text, w, h, *, minimum=14, single_limit=None):
    """Try balanced line breaks in reading coordinates, including rotated strips."""
    from PIL import ImageFont
    from textwrap import wrap

    words = [] if single_limit else text.split()
    options = [text]
    splits = sorted(range(1, len(words)), key=lambda k: abs(2 * len(" ".join(words[:k])) - len(text)))
    options.extend(" ".join(words[:k]) + "\n" + " ".join(words[k:]) for k in splits[:4])
    for lines in (3, 4):
        if len(words) >= lines:
            options.append("\n".join(wrap(text, -(-len(text)//lines), break_long_words=False,
                                           break_on_hyphens=False)))
    low, high = minimum, min(single_limit or h * 2, h * 2, 320)
    best = None
    while low <= high:
        size = (low + high) // 2
        font = ImageFont.load_default(size=size)
        for label in dict.fromkeys(options):
            x0, y0, x1, y1 = draw.multiline_textbbox((0, 0), label, font, align="center")
            if x1 - x0 <= w and y1 - y0 <= h:
                best = size, label, font, (x0, y0, x1, y1)
                low = size + 1
                break
        else:
            high = size - 1
    return best


def _round_badge(image, artwork, badge, text, occupied, short_text=None, trace=None):
    """Remove contrasting strokes in the interior using the badge's own radial shading."""
    from math import hypot
    from statistics import median
    from PIL import Image, ImageDraw, ImageFilter

    left, top, right, bottom = badge
    w, h = right - left, bottom - top
    if (not (0 <= left < right <= image.width and 0 <= top < bottom <= image.height)
            or min(w, h) < 24 or not .88 <= w / h <= 1.12):
        raise ValueError("invalid circular badge")
    if any(left < r and l < right and top < b and t < bottom for l, t, r, b in occupied):
        raise ValueError("circular badge overlaps another text region")

    patch = artwork.crop(badge)
    pixels = patch.load()
    distances = [(x, y, hypot((2*x+1-w)/w, (2*y+1-h)/h)) for y in range(h) for x in range(w)]
    ring = [pixels[x, y] for x, y, d in distances if .67 <= d <= .79]
    background = tuple(round(median(channel)) for channel in zip(*ring))
    spread = median(max(abs(c - a) for c, a in zip(pixel, background)) for pixel in ring)
    if spread > 30:
        raise ValueError("circular badge background is not uniform enough")
    threshold = max(32, spread * 4)
    bins = [[] for _ in range(10)]
    mask = Image.new("L", patch.size)
    for x, y, d in distances:
        if d > .84:
            continue
        pixel = pixels[x, y]
        difference = max(abs(c - a) for c, a in zip(pixel, background))
        if difference > threshold:
            mask.putpixel((x, y), 255)
        else:
            bins[int(d * 10)].append(pixel)
    if not mask.getbbox():
        raise ValueError("circular badge text strokes not detected")
    mask = mask.filter(ImageFilter.MaxFilter(2 * max(2, round(min(w, h) * .025)) + 1))
    palette = [tuple(round(median(channel)) for channel in zip(*group)) if group else None for group in bins]
    for x, y, d in distances:
        if d <= .86 and mask.getpixel((x, y)):
            index = int(d * 10)
            color = next((palette[k] for k in range(index, 9) if palette[k] is not None), background)
            pixels[x, y] = color

    draw = ImageDraw.Draw(patch)
    layout_w, layout_h = round(w * .79), round(h * .58)
    fit = _panel_fit(draw, text, layout_w, layout_h)
    if short_text and (not fit or fit[0] < layout_h * .45):
        short_fit = _panel_fit(draw, short_text, layout_w, layout_h)
        if short_fit and (not fit or short_fit[0] > fit[0]):
            fit = short_fit
    if not fit:
        raise ValueError("translation does not fit circular badge")
    _, label, font, (x0, y0, x1, y1) = fit
    draw.multiline_text(((w-x0-x1)//2, (h-y0-y1)//2), label, font=font,
                        fill="#fff0d9" if sum(background) < 384 else "#241e1b", align="center")
    image.paste(patch, (left, top))
    if trace is not None:
        _record_text(trace, label, badge, (w, h), (x0, y0, x1, y1), False)


def _continue_texture(pixels, mask, base):
    """Fill broad marks with nearby matching texture patches, bounded to the repair mask."""
    import cv2
    import numpy as np

    if min(mask.shape) < 38 or int(mask.sum()) < 900:
        return base
    radius = 6 if int(mask.sum()) < 9000 else 8
    size = radius * 2 + 1
    kernel = np.ones((size, size), np.uint8)
    open_pixels = ((mask == 0) * 255).astype(np.uint8)
    valid_centres = cv2.erode(open_pixels, kernel, borderType=cv2.BORDER_CONSTANT, borderValue=0)
    donors = valid_centres[radius:-radius, radius:-radius] != 0
    if np.count_nonzero(donors) < 15:
        return base
    original = cv2.cvtColor(pixels, cv2.COLOR_RGB2LAB).astype(np.float32)
    repaired = original.copy()
    missing = mask.copy()
    yy, xx = np.ogrid[radius:mask.shape[0]-radius, radius:mask.shape[1]-radius]
    padded = cv2.copyMakeBorder(repaired, radius, radius, radius, radius, cv2.BORDER_REFLECT_101)
    # Donors always come from the original, uncontaminated pixels.
    for _ in range(360):
        if not np.any(missing):
            break
        border = missing & cv2.dilate(1-missing, np.ones((3, 3), np.uint8))
        known = cv2.boxFilter((1-missing).astype(np.float32), -1, (size, size), normalize=False)
        ys, xs = np.nonzero(border)
        if not len(ys):
            break
        best = int(np.argmax(known[ys, xs]))
        y, x = int(ys[best]), int(xs[best])
        left, top = max(0,x-radius), max(0,y-radius)
        right, bottom = min(mask.shape[1],x+radius+1), min(mask.shape[0],y+radius+1)
        front = missing[top:bottom, left:right] != 0
        weights = np.zeros((size, size), np.uint8)
        inner = np.s_[top-y+radius:bottom-y+radius,left-x+radius:right-x+radius]
        weights[inner] = (~front).astype(np.uint8)
        if not np.any(weights):
            break
        match = cv2.matchTemplate(original, padded[y:y+size, x:x+size], cv2.TM_SQDIFF, mask=weights)
        match /= max(1, np.count_nonzero(weights))
        match += .008 * ((yy-y)**2 + (xx-x)**2)
        match[~donors] = np.inf
        row, col = np.unravel_index(int(np.argmin(match)), match.shape)
        if not np.isfinite(match[row, col]):
            break
        piece = original[row:row+size, col:col+size][inner]
        repaired[top:bottom, left:right][front] = piece[front]
        padded[top+radius:bottom+radius, left+radius:right+radius][front] = piece[front]
        missing[top:bottom, left:right][front] = 0
    texture = cv2.cvtColor(np.clip(repaired,0,255).astype(np.uint8), cv2.COLOR_LAB2RGB)
    # Keep boundary lighting from the inpaint and put the texture into the interior.
    alpha = np.minimum(cv2.distanceTransform(mask, cv2.DIST_L2, 3) / 3, 1)
    alpha[missing != 0] = 0
    return np.rint(texture * alpha[...,None] + base * (1-alpha[...,None])).astype(np.uint8)


def _restore_caption_background(artwork, area, box, occupied):
    """Find ink and its outline, then restore only the masked pixels from surrounding texture."""
    import cv2
    import numpy as np
    from PIL import Image

    left, top, right, bottom = area
    x, y, r, b = box
    context = max(12, min(34, round(min(r-x, b-y) * .22)))
    ox, oy = max(0, left-context), max(0, top-context)
    end_x, end_y = min(artwork.width, right+context), min(artwork.height, bottom+context)
    pixels = np.asarray(artwork.crop((ox, oy, end_x, end_y)))
    color = cv2.cvtColor(pixels, cv2.COLOR_RGB2LAB).astype(np.float32)
    allowed = np.zeros(color.shape[:2], dtype=bool)
    allowed[top-oy:bottom-oy, left-ox:right-ox] = True
    rim = ~allowed
    neighbouring_ink = np.zeros_like(allowed)
    # Keep other captions and any marked logo, numbers or graphics outside this repair.
    for px, py, pr, pb in occupied:
        if (px, py, pr, pb) == box or pr <= ox or pb <= oy or px >= end_x or py >= end_y:
            continue
        sl = np.s_[max(0, py-oy):min(end_y, pb)-oy, max(0, px-ox):min(end_x, pr)-ox]
        # Adjacent model boxes can overlap in their margins. Only reserve the part
        # outside this caption's own box, so a one-pixel overlap does not leave a seam.
        rim[sl] = False
        allowed[sl] = False
        neighbouring_ink[sl] = True
    allowed[y-oy:b-oy, x-ox:r-ox] = True
    neighbouring_ink[allowed] = False
    sample = color[rim][::3]
    if not len(sample):
        raise ValueError("caption texture has no reference area")

    # Approximate the local background palette rather than erasing every dark pixel.
    # This keeps nearby wood grain or wallpaper lines out of the stroke mask.
    quantized = (sample // 12).astype(np.int32)
    keys = (quantized[:, 0] << 10) | (quantized[:, 1] << 5) | quantized[:, 2]
    _, assignments, counts = np.unique(keys, return_inverse=True, return_counts=True)
    palette = [np.median(sample[assignments == i], axis=0) for i in np.argsort(counts)[-16:]
               if counts[i] >= max(2, len(sample) * .012)] or [np.median(sample, axis=0)]
    distance = np.full(allowed.shape, np.inf, dtype=np.float32)
    for reference in palette:
        distance = np.minimum(distance, np.linalg.norm(color-reference, axis=2))
    threshold = max(15., float(np.percentile(distance[rim], 92)) + 5.)
    rough = ((distance >= threshold) & allowed).astype(np.uint8)
    # Warm light ink with a contrasting red edge can share a colour with some
    # background highlights. Detect the paired fill and outline together.
    hsv = cv2.cvtColor(pixels, cv2.COLOR_RGB2HSV)
    hue, saturation, value = (hsv[..., channel] for channel in range(3))
    edge = (((hue <= 14) | (hue >= 170)) & (saturation >= 132)
            & (value >= 42) & (value <= 178) & allowed).astype(np.uint8)
    light = ((value >= 170) & (color[..., 0] >= 162) & (saturation <= 120) & allowed).astype(np.uint8)
    core_value = value[y-oy:b-oy, x-ox:r-ox]
    dark_label = (r-x) >= (b-y)*2 and float(np.median(core_value)) < 96
    outlined = False
    if not dark_label and edge.sum() > allowed.sum() * .008:
        near_edge = cv2.dilate(edge, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (25, 25)))
        count, light_ids, stats, _ = cv2.connectedComponentsWithStats(light, connectivity=8)
        light_near_edge = np.unique(light_ids[near_edge != 0])
        filled = np.isin(light_ids, [i for i in light_near_edge if 0 < i < count
                                    and stats[i, cv2.CC_STAT_AREA] >= 8]).astype(np.uint8)
        if filled.sum() > allowed.sum() * .025:
            close_to_fill = cv2.dilate(filled, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (23, 23)))
            rough = ((filled | (edge & close_to_fill)) & allowed).astype(np.uint8)
            outlined = True
    bright_text = float(np.mean(core_value >= 183))
    if dark_label and bright_text >= .075:
        # A native dark label can have decorative highlights in the margin.
        # Use the light ink in the text box, while preserving those outside accents.
        centre = np.zeros_like(allowed)
        centre[y-oy:b-oy, x-ox:r-ox] = True
        rough = (((value >= 132) & (saturation < 145) & centre)).astype(np.uint8)
    elif not outlined and bright_text > float(np.mean(value[rim] >= 183)) + .06:
        rough |= ((value >= 164) & (saturation < 137) & allowed).astype(np.uint8)
    components, ids, stats, _ = cv2.connectedComponentsWithStats(rough, connectivity=8)
    seeds = set(np.unique(ids[y-oy:b-oy, x-ox:r-ox])) - {0}
    selected = [i for i in range(1, components) if i in seeds and stats[i, cv2.CC_STAT_AREA] >= 3]
    mask = np.isin(ids, selected).astype(np.uint8)
    if np.any(mask):
        # Close antialiased gaps and remove the stroke's soft fringe.
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
        mask = (cv2.dilate(mask, kernel) * allowed).astype(np.uint8)
        repair = mask | neighbouring_ink.astype(np.uint8)
        restored = cv2.inpaint(pixels, repair, 3.5, cv2.INPAINT_NS)
        if float(np.std(color[...,0][rim])) > 4:
            restored = _continue_texture(pixels, repair, restored)
            # Match the low-frequency tone of a fairly uniform textured background
            # without removing the grain borrowed from its neighboring patches.
            tones = color[...,0][rim]
            low, high = np.percentile(tones, (25, 75))
            if high - low < 18:
                textured = cv2.cvtColor(restored, cv2.COLOR_RGB2LAB).astype(np.float32)
                lighting = cv2.GaussianBlur(textured[...,0], (0, 0), 5)
                grain = textured[...,0] - lighting
                balanced = np.clip(lighting, low-3, high+3) + grain
                textured[...,0] = np.where(mask != 0, balanced, textured[...,0])
                restored = cv2.cvtColor(np.clip(textured,0,255).astype(np.uint8), cv2.COLOR_LAB2RGB)
    else:
        restored = pixels
    crop = np.s_[top-oy:bottom-oy, left-ox:right-ox]
    alpha = np.minimum(cv2.distanceTransform(mask, cv2.DIST_L2, 3) / 1.5, 1)
    return Image.fromarray(restored[crop]), Image.fromarray(np.rint(alpha[crop] * 255).astype(np.uint8))


def _split_caption_margins(regions, boxes):
    """Partition intersecting captions, including nested and coincident detections."""
    for n, region in enumerate(regions):
        if region.badge_box or (region.source and not HAN.search(region.source)):
            continue
        for m in range(n):
            other = regions[m]
            if other.badge_box or (other.source and not HAN.search(other.source)):
                continue
            a, b = list(boxes[m]), list(boxes[n])
            shared = [min(a[k+2], b[k+2]) - max(a[k], b[k]) for k in (0, 1)]
            if min(shared) <= 0:
                continue
            # Prefer the axis along which the centres are furthest apart
            # relative to their combined size. Break ties by reading direction.
            def separation(k):
                span = a[k+2] - a[k] + b[k+2] - b[k]
                return abs(a[k] + a[k+2] - b[k] - b[k+2]) / span

            vertical = region.orientation == "vertical" or (
                not region.orientation and b[3]-b[1] > b[2]-b[0])
            k = max((0, 1) if vertical else (1, 0), key=separation)
            first, second = (a, b) if a[k]+a[k+2] <= b[k]+b[k+2] else (b, a)
            edge = (max(first[k], second[k]) + min(first[k+2], second[k+2])) // 2
            if first[k] < edge < second[k+2]:
                first[k+2] = second[k] = edge
                boxes[m], boxes[n] = tuple(a), tuple(b)


def _record_text(trace, label, area, size, bounds, vertical):
    # Reproduce the drawing origin, including supersampling and clockwise rotation.
    left, top, right, bottom = area
    w, h = size
    x, y, r, b = bounds
    dx, dy = (w-x-r)//2, (h-y-b)//2
    x, y, r, b = x+dx, y+dy, r+dx, b+dy
    if vertical:
        x, y, r, b = h-b, x, h-y, r
        w, h = h, w
    sx, sy = (right-left)/w, (bottom-top)/h
    trace.update(label=label, vertical=vertical, draw_box_px=area,
                 text_box_px=[left+x*sx, top+y*sy, left+r*sx, top+b*sy])


def _horizontal_panel(draw, artwork, area, box, occupied, text, short_text, scale, fixed, guard):
    """Measure the full safe strip, then reserve only the width the label needs."""
    from statistics import median

    left, top, right, bottom = area
    before = after = 0
    if not fixed:
        x, _, r, _ = box
        # Sample above and below the source so adjacent numbers do not set the background.
        rim = [artwork.getpixel((col, row)) for row in (top, bottom-1) for col in range(x, r)]
        background = tuple(round(median(channel)) for channel in zip(*rim, strict=True))
        ink = _cover_strokes(artwork, box, background, occupied)
        x, r = max(left, ink[0]), min(right, ink[2])
        (before, after), _ = _layout_space(artwork, (x, top, r, bottom), background, False, occupied)
        left, right = max(left, x-before), min(right, r+after)
        before -= x-left
        after -= right-r
    width = right-left-2*guard
    h = (bottom-top)*scale
    limit = max(24, round((box[3]-box[1])*scale*1.2))
    available = (width+before+after)*scale
    for label, compression in ((text, 1), (text, .8), (short_text, .8)):
        if not label:
            continue
        fit = _panel_fit(draw, label, available/compression, h, minimum=24, single_limit=limit)
        if not fit:
            continue
        x0, _, x1, _ = fit[3]
        extra = max(0, min(before+after, (x1-x0+scale-1)//scale+8-width))
        shift = _expansion_shift(extra, before, after, before, after, False, None)
        return (left-shift, top, right+extra-shift, bottom), fit
    return (left-before, top, right+after, bottom), None


def _render_caption(image, artwork, box, occupied, text, vertical, short_text=None, *, frame=None, trace=None, expanded=False):
    """Keep an existing frame intact or place a new panel over unframed lettering."""
    from math import ceil
    from PIL import Image, ImageDraw

    x, y, r, b = box
    short_side = min(r-x, b-y)
    pad = max(4, min(32, round(short_side * .25)))
    end_pad = max(pad, min(56, round(short_side * .46)))
    if expanded:
        pad = max(pad, min(48, max(14, short_side // 2)))
        end_pad = max(end_pad, min(120, max(40, short_side)))
    left, top, right, bottom = frame or (
        max(0, x-(pad if vertical else end_pad)), max(0, y-(end_pad if vertical else pad)),
        min(image.width, r+(pad if vertical else end_pad)), min(image.height, b+(end_pad if vertical else pad))
    )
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
    area = (left, top, right, bottom)
    if frame and not (left <= x < r <= right and top <= y < b <= bottom):
        return _render_caption(image, artwork, box, occupied, text, vertical, short_text, trace=trace)
    width, height = right-left, bottom-top
    light = False
    narrow_frame = frame is not None and not vertical and width >= height * 3
    repair_x, repair_y = x, y
    if frame:
        interior = artwork.crop(area)
        ink = (x-left, y-top, r-left, b-top)
        if narrow_frame:
            from statistics import median

            # In shallow labels the dark glyph outline can match the fill.
            # Rebuild the whole lettering strip using the local shading above and below it.
            # Use the entire inner strip, even when the last glyph was missed.
            side_guard = min(round(height * .56), width // 6)
            repair_x = min(x, left + side_guard)
            repair_r = max(r, right - side_guard)
            repair_y, repair_b = top, bottom
            shading = []
            for edge_y in (top, bottom-1):
                color = tuple(round(median(artwork.getpixel((col, edge_y))[c]
                                           for col in range(repair_x, repair_r))) for c in range(3))
                shading.append(Image.new("RGB", (repair_r-repair_x, 1), color))
            above, below = shading
            repair_height = repair_b-repair_y
            restored = Image.new("RGB", (repair_r-repair_x, repair_height))
            for row in range(repair_height):
                restored.paste(Image.blend(above, below, (row+1)/(repair_height+1)), (0, row))
            ink_mask = None
        else:
            try:
                restored, ink_mask = _restore_caption_background(interior, ink, ink, [])
                if not ink_mask.getbbox():
                    return _render_caption(image, artwork, box, occupied, text, vertical, short_text, trace=trace)
            except ValueError:
                return _render_caption(image, artwork, box, occupied, text, vertical, short_text, trace=trace)
        histogram = interior.convert("L").histogram()
        light = sum(histogram[155:]) > interior.width * interior.height / 2
    if vertical:
        width, height = height, width
    scale = 2
    draw = ImageDraw.Draw(Image.new("L", (1, 1)))
    fit = None
    if not vertical and len(text.split()) > 1:
        area, fit = _horizontal_panel(draw, artwork, area, box, occupied, text, short_text,
                                    scale, bool(frame), side_guard if narrow_frame else 0)
        left, top, right, bottom = area
        width = right-left
    w, h = width * scale, height * scale
    patch = Image.new("RGBA", (w, h))
    fit_width = (width - 2 * side_guard) * scale if narrow_frame else w
    # Only compress the glyphs, never the panel or its ornaments.
    target = max(24, round(h * .45))
    single = fit is not None
    if not fit:
        fit = _panel_fit(draw, text, fit_width, h, minimum=24)
    if not single and (not fit or fit[0] < target):
        squeezed = _panel_fit(draw, text, fit_width * 1.25, h, minimum=24)
        if squeezed and (not fit or squeezed[0] > fit[0]):
            fit = squeezed
    if not single and short_text and (not fit or fit[0] < target):
        compact = _panel_fit(draw, short_text, fit_width * 1.25, h, minimum=24)
        if compact and (not fit or compact[0] > fit[0]):
            fit = compact
    if not fit and not expanded:
        return _render_caption(image, artwork, box, occupied, text, vertical, short_text,
                               trace=trace, expanded=True)
    if not fit:
        fit = _panel_fit(draw, short_text or text, fit_width * 1.25, h, minimum=8)
    if not fit:
        raise ValueError("translation does not fit the text region")
    _, label, font, (x0, y0, x1, y1) = fit
    if not frame:
        draw = ImageDraw.Draw(patch)
        radius = min(18, max(4, round(min(width, height) * .11))) * scale
        stroke = max(1, min(2, round(min(width, height) * .015))) * scale
        draw.rounded_rectangle((0, 0, w-1, h-1), radius=radius, fill="#35191d",
                               outline="#efd0a0", width=stroke)
    glyph_w = max(fit_width, ceil(x1-x0))
    glyphs = Image.new("RGBA", (glyph_w, h))
    ImageDraw.Draw(glyphs).multiline_text(((glyph_w-x0-x1)//2, (h-y0-y1)//2), label, font=font,
                                         fill="#201a17" if light else "#fff0d9", align="center")
    patch.alpha_composite(glyphs.resize((fit_width, h), Image.Resampling.LANCZOS), ((w-fit_width)//2, 0))
    patch = patch.resize((width, height), Image.Resampling.LANCZOS)
    if vertical:
        patch = patch.transpose(Image.Transpose.ROTATE_270)
    if frame:
        image.paste(restored, (repair_x, repair_y), ink_mask)
    else:
        # Near another caption or the photo edge, the rounded corners can
        # expose the ends of the Chinese strokes even when the rectangle fits.
        corners = ((x-left, y-top), (r-left-1, y-top), (x-left, b-top-1), (r-left-1, b-top-1))
        if any(patch.getpixel(point)[3] < 255 for point in corners):
            image.paste("#35191d", box)
    image.paste(patch, (left, top), patch)
    if trace is not None:
        inset = (w-fit_width)//(2*scale)
        _record_text(trace, label, (left+inset, top, right-inset, bottom), (glyph_w, h),
                     (x0, y0, x1, y1), vertical)
        trace["draw_box_px"] = area
    occupied.append((left, top, right, bottom))
    return


def _expansion_shift(extra, before, after, max_before, max_after, vertical, hint):
    """Return the part of the extension going left (or up for rotated text)."""
    first, last = ("up", "down") if vertical else ("left", "right")
    if hint in (first, last) and abs(before - after) <= max(2, max(before, after) // 10):
        prefer_first = hint == first
    elif before == after:
        prefer_first = None
    else:
        prefer_first = before > after
    free = min(extra, before + after)
    preferred = free // 2 if prefer_first is None else (free if prefer_first else 0)
    shift = min(before, max(free - after, preferred))
    shift += (extra - free) // 2
    return min(max_before, max(extra - max_after, shift))


def _place_region(image, artwork, region, box, occupied, labels, trace=None):
    from PIL import ImageFont

    width, height = image.size
    x0, y0, x1, y1 = region.box
    if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000):
        raise ValueError("invalid text coordinates")
    left, top, right, bottom = box
    if region.source and not HAN.search(region.source):
        return False
    if re.search(r"[A-Za-z0-9]", region.source):
        raise ValueError("mixed text region")
    text = translated_text(region)
    w, h = right - left, bottom - top
    if not text or min(w, h) < 1:
        raise ValueError("invalid text coordinates")
    if region.badge_box:
        x, y, r, b = region.badge_box
        badge = (x * width // 1000, y * height // 1000, r * width // 1000, b * height // 1000)
        if not (badge[0] <= left < right <= badge[2] and badge[1] <= top < bottom <= badge[3]):
            raise ValueError("text lies outside the circular badge")
        occupied.remove(box)
        _round_badge(image, artwork, badge, text, occupied, region.short_english, trace)
        occupied.append(badge)
        return True
    # Median avoids a nearby white arrow dominating an otherwise black margin.
    margin = [(x, y) for x in (left - 1, right) for y in range(top, bottom) if 0 <= x < width]
    margin += [(x, y) for y in (top - 1, bottom) for x in range(left, right) if 0 <= y < height]
    colors = [artwork.getpixel(point) for point in margin]
    if not colors:
        raise ValueError("text region has no background")
    background = tuple(sorted(channel)[len(colors) // 2] for channel in zip(*colors, strict=True))
    count = len(HAN.findall(region.source))
    vertical = _reading_direction(artwork, box, background, region.orientation, count)
    if region.frame_box:
        x, y, r, b = region.frame_box
        frame = None
        # Include connected outlines before deciding whether the old frame is reusable.
        box = _cover_strokes(artwork, box, background, occupied, both_axes=True)
        left, top, right, bottom = box
        if 0 <= x < r <= 1000 and 0 <= y < b <= 1000:
            outer = (x * width // 1000, y * height // 1000, r * width // 1000, b * height // 1000)
            if outer[0] <= left < right <= outer[2] and outer[1] <= top < bottom <= outer[3]:
                inset = max(1, min(8, round(min(outer[2]-outer[0], outer[3]-outer[1]) * .09)))
                frame = (min(outer[0]+inset, left), min(outer[1]+inset, top),
                         max(outer[2]-inset, right), max(outer[3]-inset, bottom))
        _render_caption(image, artwork, box, occupied, text, vertical, region.short_english, frame=frame, trace=trace)
        return True
    contrast = sum(max(abs(a-b) for a, b in zip(pixel, background)) > 38 for pixel in colors)
    if region.backdrop == "panel" or (
        region.backdrop is None and min(w, h) >= 40 and contrast > len(colors) * .4
        and len({tuple(c // 32 for c in pixel) for pixel in colors}) >= 10
    ):
        _render_caption(image, artwork, box, occupied, text, vertical, region.short_english, trace=trace)
        return True
    occupied.remove(box)
    aligned = _align_caption(artwork, box, background, count, vertical, occupied)
    if aligned:
        box = aligned
        # A model edge can run along an arrow, biasing the original median.
        l, t, r, b = box
        rim = [artwork.getpixel((x, y)) for x in (l-2, r+1) if 0 <= x < width for y in range(t, b)]
        rim += [artwork.getpixel((x, y)) for y in (t-2, b+1) if 0 <= y < height for x in range(l, r)]
        if rim:
            background = tuple(sorted(ch)[len(rim)//2] for ch in zip(*rim, strict=True))
    else:
        box = _snap_label_row(artwork, box, background, occupied, vertical)
        if count:
            box = _complete_label(artwork, box, background, vertical, count, occupied)
    erase = _cover_strokes(artwork, box, background, occupied)
    left, top, right, bottom = box
    w, h = right - left, bottom - top
    occupied.append(box)
    if vertical:
        w, h = h, w
    layout = box
    if aligned:
        layout = (left, erase[1], right, erase[3]) if vertical else (erase[0], top, erase[2], bottom)
    (before, after), (max_before, max_after) = _layout_space(artwork, layout, background, vertical, occupied)
    protect_numbers = not vertical and count != 1 and after < h // 2 and before > h // 2
    if protect_numbers:
        before = max(0, before - 4)
        after = max(0, after - 4)
    allowance = 0 if protect_numbers else 10
    available = w + min(max_before + max_after, before + after + allowance)
    minimum = max(12, round(h * .55))
    for candidate, squeeze in [(text, 1), (text, .8), (region.short_english, .8)]:
        if not candidate:
            continue
        for size in range(min(round(h * 1.2), 180), minimum - 1, -1):
            font = ImageFont.load_default(size=size)
            x, y, far_x, far_y = font.getbbox(candidate)
            if (far_x-x)*squeeze <= available and far_y-y <= h:
                extra = max(0, min(available, far_x-x) - w)
                text = candidate
                break
        else:
            continue
        break
    else:
        # Keep unmarked adjacent measurements outside even an expanded fallback panel.
        reserved = occupied.copy()
        if vertical:
            reserved.extend([(0, 0, width, max(0, erase[1]-before)),
                             (0, min(height, erase[3]+after), width, height)])
        else:
            reserved.extend([(0, 0, max(0, erase[0]-before), height),
                             (min(width, erase[2]+after), 0, width, height)])
        _render_caption(image, artwork, erase, reserved, text, vertical, region.short_english, trace=trace)
        occupied.append(reserved[-1])
        return True
    fill = "black" if sum(background) > 384 else "white"
    shift = _expansion_shift(extra, before, after, max_before, max_after, vertical, region.expand_toward)
    w += extra
    if vertical:
        top -= shift
    else:
        left -= shift
    # Keep the erase margin independent of the English font size.
    _erase_and_check(image, box, erase, background, occupied)
    labels.append((text, vertical, left, top, w, h, size, fill))
    occupied.append((left, top, left + (h if vertical else w), top + (w if vertical else h)))
    return True


def replace_text(raw: bytes, regions: list[TextRegion], *, failures=None, diagnostic=None) -> str:
    if diagnostic is None:
        return _render_text(raw, regions, failures)
    report = {"model_grid": 1000, "coordinates": "left, top, right, bottom",
              "regions": [{"index": n, "model": region.model_dump()} for n, region in enumerate(regions, 1)]}
    result = None
    try:
        result = _render_text(raw, regions, failures, report)
        return result
    finally:
        try:
            folder = diagnostic / uuid4().hex[:12]
            folder.mkdir(parents=True)
            suffix = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}.get(report.get("format"), "bin")
            (folder / f"original.{suffix}").write_bytes(raw)
            if result:
                (folder / "translated.jpg").write_bytes(base64.b64decode(result))
            (folder / "coordinates.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf8")
        except Exception:
            logging.getLogger(__name__).warning("图片坐标诊断写入失败", exc_info=True)


def _render_text(raw, regions, failures, report=None):
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    with Image.open(BytesIO(raw)) as source:
        if source.width * source.height > 16_000_000 or getattr(source, "is_animated", False):
            raise ValueError("unsupported image dimensions or animation")
        if report is not None:
            report.update(format=source.format, original_px=source.size)
        image = ImageOps.exif_transpose(source).convert("RGB")
    if image.width > 1200:
        image = image.resize((1200, max(1, round(image.height * 1200 / image.width))), Image.Resampling.LANCZOS)
    width, height = image.size
    artwork = image.copy()
    boxes = [(x * width // 1000, y * height // 1000, r * width // 1000, b * height // 1000)
             for x, y, r, b in (region.box for region in regions)]
    protected = {
        (x * width // 1000, y * height // 1000, r * width // 1000, b * height // 1000)
        for region in regions for x, y, r, b in region.protected_boxes
        if 0 <= x < r <= 1000 and 0 <= y < b <= 1000
    }
    if report is not None:
        report["canvas_px"] = image.size
        for row, source_box in zip(report["regions"], boxes, strict=True):
            row["model_box_px"] = source_box
    _split_caption_margins(regions, boxes)
    occupied = [*boxes, *sorted(protected)]
    labels = []
    errors = []
    placed = 0
    label_traces = []
    for index, (region, box) in enumerate(zip(regions, boxes, strict=True), 1):
        reserved = occupied.copy()
        trace = report["regions"][index-1] if report is not None else None
        if trace is not None:
            trace.update(split_box_px=box, draw_box_px=None, text_box_px=None)
        try:
            x, y, r, b = box
            if any(x < pr and px < r and y < pb and py < b for px, py, pr, pb in protected):
                raise ValueError("text box overlaps protected artwork")
            count = len(labels)
            rendered = _place_region(image, artwork, region, box, reserved, labels, trace)
            if trace is not None:
                trace["status"] = "drawn" if rendered else "skipped"
                if len(labels) > count:
                    label_traces.append(trace)
            placed += rendered
            occupied = reserved
        except (ValueError, OSError, OverflowError) as exc:
            if trace is not None:
                trace.update(status="failed", reason=str(exc)[:160])
            errors.append((index, exc))
    if errors and not placed:
        raise errors[0][1]
    if failures is not None:
        failures.extend(errors)
    # Fit each label first. Repeated captions at similar scales share a font,
    # without letting a single tiny outlier shrink the entire image.
    for n, (text, vertical, left, top, w, h, size, fill) in enumerate(labels):
        sizes = [other_size for label, axis, _, _, _, height, other_size, _ in labels
                 if label.casefold() == text.casefold() and axis == vertical
                 and max(height, h) <= 1.6 * min(height, h)]
        common = min(value for value in sizes if value >= max(sizes) * .65)
        font = ImageFont.load_default(size=min(size, common))
        x, y, far_x, far_y = font.getbbox(text)
        glyph_w = max(w, far_x-x)
        patch = Image.new("RGBA", (glyph_w, h))
        position = ((glyph_w - far_x - x) // 2, (h - far_y - y) // 2)
        ImageDraw.Draw(patch).text(position, text, font=font, fill=fill)
        if glyph_w > w:
            patch = patch.resize((w, h), Image.Resampling.LANCZOS)
        if vertical:
            patch = patch.transpose(Image.Transpose.ROTATE_270)
        image.paste(patch, (left, top), patch)
        if report is not None:
            area = (left, top, left+patch.width, top+patch.height)
            _record_text(label_traces[n], text, area, (glyph_w, h), (x, y, far_x, far_y), vertical)

    output = BytesIO()
    image.save(output, format="JPEG", quality=88, optimize=True)
    if output.tell() > MAX_BYTES:
        raise ValueError("translated image is too large")
    return base64.b64encode(output.getvalue()).decode("ascii")


async def translate_image(url: str, regions: list[TextRegion], *, diagnostic=None) -> tuple[str, list[tuple[int, Exception]]]:
    async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                raw.extend(chunk)
                if len(raw) > MAX_BYTES * 5:
                    raise ValueError("source image is too large")
    failures = []
    jpeg = await asyncio.to_thread(replace_text, bytes(raw), regions, failures=failures, diagnostic=diagnostic)
    return jpeg, failures
