import base64
import os
from io import BytesIO
from pathlib import Path

import pytest
from openpyxl import load_workbook
from PIL import Image

from app.plugin.infra.crawler.product_jobs import assets
from app.plugin.module_product.dianxiaomi_workflow import PendingListing

URL = "https://detail.1688.com/offer/123.html"


def listing(color="red"):
    buffer = BytesIO()
    Image.new("RGB", (18, 18), color).save(buffer, format="JPEG")
    url = "https://example.org/sku.jpg"
    return PendingListing(
        merchant_code="00120", title="=example", localized_images=True,
        gallery_urls=[url], detail_urls=[url + "?__r__=123", "https://example.org/plain.jpg"],
        images=[dict(url=url, white_background=False, translated_jpeg=base64.b64encode(buffer.getvalue()).decode()),
                dict(url="https://example.org/plain.jpg")],
        variants=[dict(sku_code="TEST-01", name="L", supply_price_cny=1, stock=3,
                       package=dict(weight_kg=.2), image=url),
                  dict(sku_code="TEST-02", name="S", supply_price_cny=1, stock=3,
                       package={}, image="https://example.org/plain-sku.jpg")],
    )


def test_product_assets_shared_images_and_excel(tmp_path):
    for lang in ("en", "ru"):
        assets.archive_product(tmp_path, URL, listing(), lang)
    product = tmp_path / "123/英文"
    image = product / "主图/001.jpg"
    assert os.path.samefile(image, product / "SKU图/001.jpg")
    assert os.path.samefile(image, product / "详情/001.jpg")
    assert os.path.samefile(image, tmp_path / "123/俄文/详情/001.jpg")
    assert not (product / "详情/002.jpg").exists()
    book = load_workbook(product / "产品信息.xlsx")
    assert book["产品信息"]["A2"].value == "123"
    assert book["产品信息"]["B2"].value == "00120"
    assert book["产品信息"]["C2"].value == URL
    assert book["产品信息"]["D2"].data_type == "s"
    assert book["规格"]["J1"].value == book["图片"]["D1"].value == "未加工图片链接"
    assert book["规格"]["J2"].value is None
    assert book["规格"]["I3"].value is None
    assert book["规格"]["J3"].hyperlink.target == "https://example.org/plain-sku.jpg"
    assert book["图片"]["D2"].value is None and book["图片"]["D3"].value is None
    assert book["图片"]["D4"].hyperlink.target == "https://example.org/plain.jpg"
    assert book["规格"]["I2"].value == "SKU图/001.jpg"
    assert book["图片"]["C4"].value is None
    book.close()

    assets.archive_product(tmp_path, URL, listing("blue"))
    assert {p.name for p in (tmp_path / "123").iterdir()} == {"英文", "俄文"}
    assert not os.path.samefile(image, tmp_path / "123/俄文/详情/001.jpg")
    assert len(list((tmp_path / ".objects").rglob("*.jpg"))) == 2
    assets.archive_product(tmp_path, URL, listing("blue"), "ru")
    assert len(list((tmp_path / ".objects").rglob("*.jpg"))) == 1
    assert os.path.samefile(image, tmp_path / "123/俄文/详情/001.jpg")


def test_failed_archive_preserves_previous_and_missing_mount_skips(tmp_path, monkeypatch, caplog):
    job = {"listings": {URL: {"listing": listing().model_dump()}}}
    (tmp_path / ".product-assets").touch()
    assets.archive_batch(tmp_path, job)
    assert "归档失败" in caplog.text and not (tmp_path / "123").exists()
    monkeypatch.setattr(Path, "is_mount", lambda self: True)
    assets.archive_batch(tmp_path, job)
    path = tmp_path / "123/英文/产品信息.xlsx"
    before = path.read_bytes()
    bad = listing()
    bad.images[0].translated_jpeg = "YWJj"
    with pytest.raises(ValueError):
        assets.archive_product(tmp_path, URL, bad)
    assert path.read_bytes() == before
    assert not list(path.parent.parent.glob(".英文.*"))
    with pytest.raises(ValueError):
        assets.archive_product(tmp_path, "https://example.org/offer/123.html", listing())


def test_gallery_and_description_are_never_inferred_from_sku(tmp_path):
    item = listing()
    item.gallery_urls = ["https://example.org/main.jpg"]
    item.detail_urls = []
    assets.archive_product(tmp_path, URL, item)
    path = tmp_path / "123/英文"
    book = load_workbook(path / "产品信息.xlsx")
    assert book["图片"]["D2"].hyperlink.target == item.gallery_urls[0]
    assert book["图片"]["B3"].value == "未取得来源图片"
    assert not list((path / "详情").iterdir())
    assert (path / "SKU图/001.jpg").is_file()
    book.close()


def test_incomplete_ai_output_does_not_replace_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "is_mount", lambda self: True)
    (tmp_path / ".product-assets").touch()
    prepared = {"listing": listing().model_dump(), "issues": [{"field": "规格名称2"}]}
    assets.archive_batch(tmp_path, {"listings": {URL: prepared}})
    assert not (tmp_path / "123").exists()
