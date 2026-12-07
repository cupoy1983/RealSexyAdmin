"""Use the ship-from city and the shop's visible warehouse names to pick a JIT warehouse."""

import math
import re


# Approximate city centers. A province-only label uses its capital as a reference.
PROVINCES = {
    "安徽": (31.82, 117.23), "北京": (39.90, 116.41), "重庆": (29.56, 106.55),
    "福建": (26.07, 119.30), "甘肃": (36.06, 103.83), "广东": (23.13, 113.26),
    "广西": (22.82, 108.37), "贵州": (26.65, 106.63), "海南": (20.04, 110.20),
    "河北": (38.04, 114.51), "河南": (34.75, 113.62), "黑龙江": (45.80, 126.53),
    "湖北": (30.59, 114.30), "湖南": (28.23, 112.94), "吉林": (43.82, 125.32),
    "江苏": (32.06, 118.80), "江西": (28.68, 115.86), "辽宁": (41.81, 123.43),
    "内蒙古": (40.84, 111.75), "宁夏": (38.49, 106.23), "青海": (36.62, 101.78),
    "山东": (36.65, 117.12), "山西": (37.87, 112.55), "陕西": (34.34, 108.94),
    "上海": (31.23, 121.47), "四川": (30.57, 104.07), "天津": (39.12, 117.20),
    "西藏": (29.65, 91.14), "新疆": (43.83, 87.62), "云南": (25.05, 102.71),
    "浙江": (30.27, 120.15), "台湾": (25.03, 121.57), "香港": (22.32, 114.17),
    "澳门": (22.20, 113.55),
}
CITIES = dict(zip(
    "合肥 北京 重庆 福州 兰州 广州 南宁 贵阳 海口 石家庄 郑州 哈尔滨 武汉 长沙 长春 南京 南昌 沈阳 呼和浩特 银川 西宁 济南 太原 西安 上海 成都 天津 拉萨 乌鲁木齐 昆明 杭州 台北 香港 澳门".split(),
    PROVINCES.values(), strict=True,
))
CITIES.update({
    "青岛": (36.07, 120.38), "东莞": (23.02, 113.75), "深圳": (22.54, 114.06),
    "义乌": (29.31, 120.08), "金华": (29.08, 119.65), "宁波": (29.87, 121.55),
    "嘉兴": (30.75, 120.76), "苏州": (31.30, 120.59), "无锡": (31.57, 120.30),
    "厦门": (24.48, 118.09), "泉州": (24.87, 118.68), "佛山": (23.02, 113.12),
    "中山": (22.52, 113.39), "惠州": (23.11, 114.42), "潮州": (23.66, 116.62),
    "赣州": (25.85, 114.93),
})


def _matches(text, places):
    return {name for name in places if name in text}


def _coordinates(text):
    for places in (CITIES, PROVINCES):
        matches = _matches(text, places)
        if len(matches) == 1:
            return places[matches.pop()]
        if matches:
            return None
    return None


def choose_jit_warehouse(origin, labels):
    if not origin or not labels:
        return None
    province = next((name for name in PROVINCES if origin.startswith(name)), "")
    city_text = re.sub(r"^(?:省|市|自治区|壮族自治区|回族自治区|维吾尔自治区)?\s*", "", origin[len(province):])
    city = re.match(r"([^市\s]{2,8})市", city_text)
    cities = {city[1]} if city else _matches(origin, CITIES)
    if len(cities) == 1:
        matches = [label for label in labels if next(iter(cities)) in label]
        if matches:
            return matches[0] if len(matches) == 1 else None

    source = _coordinates(origin)
    if source is None:
        return None
    latitude, longitude = source
    distances = []
    for label in labels:
        location = _coordinates(label)
        if location is not None:
            lat, lon = location
            distance = math.hypot(lat - latitude, (lon - longitude) * math.cos(math.radians((lat + latitude) / 2)))
            distances.append((distance, label))
    distances.sort()
    if not distances or (len(distances) > 1 and math.isclose(distances[0][0], distances[1][0], abs_tol=0.001)):
        return None
    return distances[0][1]
