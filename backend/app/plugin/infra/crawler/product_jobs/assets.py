"""Private, offline catalogue of localized listing assets. Only the claim worker writes here."""

import base64
import hashlib
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from app.plugin.module_product.dianxiaomi_workflow import PendingListing

from .schema import ProductReference

LANGUAGES = {"en": "英文", "ru": "俄文"}
FOLDERS = ("主图", "SKU图", "详情")


def _directory(path):
    if path.is_symlink():
        raise ValueError("unexpected archive symlink")
    path.mkdir(mode=0o750, exist_ok=True)
    return path


def _picture(pool, target, encoded):
    if not encoded:
        return None
    content = base64.b64decode(encoded, validate=True)
    if not content.startswith(b"\xff\xd8\xff") or not content.endswith(b"\xff\xd9"):
        raise ValueError("invalid JPEG")
    digest = hashlib.sha256(content).hexdigest()
    folder = _directory(pool / digest[:2])
    obj = folder / (digest + ".jpg")
    if obj.is_symlink():
        raise ValueError("unexpected image symlink")
    if not obj.exists():
        tmp = tempfile.NamedTemporaryFile(dir=folder, delete=False)
        try:
            with tmp:
                tmp.write(content)
            if os.name == "posix":
                os.chmod(tmp.name, 0o440)
            os.replace(tmp.name, obj)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    elif obj.read_bytes() != content:
        raise ValueError("image checksum mismatch")
    try:
        os.link(obj, target)
    except OSError:
        if obj.stat().st_nlink == 1:
            obj.unlink()
        raise
    return target.relative_to(target.parents[1]).as_posix()


def _row(sheet, *values):
    sheet.append(values)
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"  # Never evaluate supplier text as Excel formulas.


def _image_row(sheet, path, original, *fields):
    link = None if path else original
    _row(sheet, *fields, path, link)
    if link:
        cell = sheet.cell(sheet.max_row, len(fields) + 2)
        cell.hyperlink = link
        cell.style = "Hyperlink"


def _write(stage, pool, offer, url, listing):
    from openpyxl import Workbook

    for name in FOLDERS:
        (stage / name).mkdir()
    book = Workbook()
    info = book.active
    info.title = "产品信息"
    _row(info, "1688 offerId", "OA 商家编码", "1688 商品链接", "标题", "描述", "材质", "发货地", "电源方式")
    _row(info, offer, listing.merchant_code, url, listing.title, listing.description, listing.material,
         listing.shipping_origin, listing.power_supply)
    specs = book.create_sheet("规格")
    _row(specs, "SKU", "规格名", "供货价（元）", "库存", "重量（kg）", "长（cm）", "宽（cm）", "高（cm）",
         "加工图相对路径", "未加工图片链接")
    images = book.create_sheet("图片")
    _row(images, "用途", "序号", "加工图相对路径", "未加工图片链接")
    by_url = {item.url: item for item in (*listing.images, *listing.sku_images)}
    for index, variant in enumerate(listing.variants, 1):
        img = by_url.get(variant.image)
        path = _picture(pool, stage / "SKU图" / f"{index:03}.jpg", img.translated_jpeg if img else None)
        pack = variant.package
        _image_row(specs, path, variant.image, variant.sku_code, variant.name, variant.supply_price_cny,
                   variant.stock, pack.weight_kg, pack.length_cm, pack.width_cm, pack.height_cm)
    # 1688 adds a cache timestamp to repeated gallery images in the description.
    def key(src):
        parsed = urlsplit(src)
        return parsed._replace(query="").geturl() if re.fullmatch(r"__r__=[0-9]+", parsed.query) else src

    translated = {key(item.url): item.translated_jpeg for item in by_url.values() if item.translated_jpeg}
    for role, urls in (("主图", listing.gallery_urls), ("详情", listing.detail_urls)):
        if not urls:
            _row(images, role, "未取得来源图片", None, None)
        for index, src in enumerate(urls, 1):
            path = _picture(pool, stage / role / f"{index:03}.jpg", translated.get(key(src)))
            _image_row(images, path, src, role, index)
    for sheet in book:
        sheet.freeze_panes = "A2"
        for column in sheet.columns:
            sheet.column_dimensions[column[0].column_letter].width = min(65, max(16, max(
                len(str(cell.value or "")) for cell in column
            ) + 4))
    book.save(stage / "产品信息.xlsx")


def _discard(folder, pool):
    # Only release content owned by this generated snapshot. Other products may share it.
    objects = set()
    for name in FOLDERS:
        for path in (folder / name).glob("*.jpg"):
            if not path.is_symlink() and path.is_file():
                key = hashlib.sha256(path.read_bytes()).hexdigest()
                objects.add(pool / key[:2] / (key + ".jpg"))
    shutil.rmtree(folder)
    for obj in objects:
        if obj.exists() and not obj.is_symlink() and obj.stat().st_nlink == 1:
            obj.unlink()


def archive_product(root, url, listing, language="en"):
    url = ProductReference(platform="1688", url=url).url
    offer = url.rsplit("/", 1)[1].removesuffix(".html")
    if not listing.localized_images or not listing.images:
        return
    pool = _directory(root / ".objects")
    name = LANGUAGES[language]
    parent = _directory(root / offer)
    target = parent / name
    previous = parent / f".{name}.previous"
    for path in (target, previous):
        if path.is_symlink() or (path.exists() and not (path / ".collector-assets").is_file()):
            raise ValueError("unmanaged asset folder")
    if previous.exists() and not target.exists():
        previous.rename(target)
    if previous.exists():
        _discard(previous, pool)
    stage = Path(tempfile.mkdtemp(prefix=f".{name}.", dir=parent))
    try:
        _write(stage, pool, offer, url, listing)
        (stage / ".collector-assets").touch()
        if target.exists():
            target.rename(previous)
        try:
            stage.rename(target)
        except OSError:
            if previous.exists():
                previous.rename(target)
            raise
        if previous.exists():
            _discard(previous, pool)
    finally:
        if stage.exists():
            _discard(stage, pool)


def archive_batch(root, request):
    for url, prepared in (request.get("listings") or {}).items():
        try:
            if not prepared.get("listing"):
                continue
            # Partial AI results may update a draft, never replace a complete offline package.
            if any(issue.get("field", "").startswith((
                "产品标题", "英文描述", "规格名称", "商品图", "响应", "重试", "英文刊登资料及筛图",
            )) for issue in prepared.get("issues", [])):
                continue
            if not root.is_mount() or not (root / ".product-assets").is_file():
                raise RuntimeError("archive volume missing")
            archive_product(root, url, PendingListing.model_validate(prepared["listing"]))
        except Exception as exc:
            logging.getLogger(__name__).warning("商品资料归档失败：%s", type(exc).__name__)
